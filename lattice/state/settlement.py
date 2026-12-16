"""Settle typed stage completions and releases or replay their stored receipts."""

from dataclasses import replace
import json
import sqlite3
from typing import Literal, NotRequired, TypedDict

from ..domain.merged import LANDING
from ..domain.planning import MAX_PLAN_DEPTH, plan_depth
from ..domain.scrub import named
from ..domain.timeline import assess_plan_timeline
from .assignments import NativeCompletion, published_origin, record_assignment, record_provenance
from .closure import close_failed
from .comments import insert_comment, notify_backlog_overlap_in_tx
from .dependencies import insert_dependency
from .discovery import DiscoveryItem, file_blockers, file_discoveries, file_repair
from .errors import conflict, invalid_field
from .events import ISSUES_TOPIC, QUEUE_TOPIC, emit, iso_timestamp, sqlite_text
from .issues import assert_acyclic, insert_issue
from .park import CLOSED, PREVERIFY_WAITS, PreverifyReceipt, tabled
from .publish import unpublished_note
from .queue import (
    DispatchConfig, QueueScope, _assert_scoped_live, _claim_unknown, assert_live, find_claim, find_scoped_claim, landed,
)
from .result_json import MAX_RESULT_BYTES, iter_result_json, result_size
from .rows import get_issue, load_graph
from .workflow import Context, close_open_spans, emit_issue_updated, end_claim, return_to_todo, write

ADVANCE_EDGES = {
    "plan": ("close", "build", "answer"),
    "build": ("verify", "plan"),
    "verify": ("merge", "build", "verify"),
    "merge": ("build", "verify"),
    "answer": (),
}

type JSONValue = None | bool | str | int | float | list[JSONValue] | dict[str, JSONValue]


class PublishedChild(TypedDict):
    key: str
    title: str
    description: str
    stage: Literal["build", "plan"]


class PublishedEdge(TypedDict):
    issue: str
    dependsOn: str


class ChangeFiling(TypedDict):
    title: str
    description: str


class StageCompleteRequest(TypedDict):
    token: str
    outcome: Literal["advanced", "done"]
    nextStage: NotRequired[Literal["plan", "build", "verify", "merge", "answer", "close"]]
    reason: str
    result: JSONValue
    discovered: NotRequired[list[DiscoveryItem]]
    children: NotRequired[list[PublishedChild]]
    edges: NotRequired[list[PublishedEdge]]
    change: NotRequired[ChangeFiling]
    assumption: NotRequired[str]
    start: NotRequired[str]


class ReleaseQuestion(TypedDict):
    q: str
    options: list[str]
    recommendation: str
    blocking: bool


class OracleAnswer(TypedDict):
    index: int
    answer: str
    evidence: list[str]


class OracleAnswered(TypedDict):
    verdict: Literal["answered"]
    answers: list[OracleAnswer]


class OracleNonanswer(TypedDict):
    verdict: Literal["owner-only", "unknown", "failed"]
    reason: NotRequired[str]


class _ReleaseBase(TypedDict):
    token: str
    reason: str


class RetryRelease(_ReleaseBase):
    kind: Literal["retry", "usage"]
    record: NotRequired[JSONValue]


class WaitRelease(_ReleaseBase):
    kind: Literal["wait"]
    code: str


class OwnerRelease(_ReleaseBase):
    kind: Literal["owner"]
    code: str
    questions: NotRequired[list[ReleaseQuestion]]
    oracle: NotRequired[OracleAnswered | OracleNonanswer]
    record: NotRequired[dict[str, JSONValue]]  # `{"resume": ...}`, kept beside the questions


class BlockedDiscovery(TypedDict):
    discovered: list[DiscoveryItem]
    result: JSONValue


class BlockedRelease(_ReleaseBase):
    kind: Literal["blocked"]
    blocked: BlockedDiscovery


class RepairRelease(_ReleaseBase):
    kind: Literal["repair"]
    repair: dict[str, JSONValue]  # a failed live check's `listed` findings, how many were `omitted`, and the `reply` that closes the ask


type StageReleaseRequest = RetryRelease | WaitRelease | OwnerRelease | BlockedRelease | RepairRelease

# The one question stored when a blocked report has no evidenced prerequisite.
_BLOCKED_QUESTION: ReleaseQuestion = {
    "q": "The blocked report has no evidenced prerequisite. What is required before this work can continue?",
    "options": [],
    "recommendation": "Provide concrete blocker evidence or revise the task.",
    "blocking": True,
}


def _with_kept(record: dict, kept: object) -> dict:
    """The park's record with the candidate it keeps (an owner release's `record`), unless that would not fit beside the answers."""
    with_kept = {**record, **(kept if isinstance(kept, dict) else {})}
    return with_kept if result_size(with_kept) <= MAX_RESULT_BYTES else record


def _answered_record(questions: list[ReleaseQuestion], answers: list[OracleAnswer], now: str) -> dict:
    ordered = sorted(answers, key=lambda item: item["index"])
    return {
        "questions": questions,
        "answers": [{"index": item["index"], "answer": item["answer"]} for item in ordered],
        "answeredAt": now,
        "answeredBy": "oracle",
        "evidence": [{"index": item["index"], "cites": item["evidence"]} for item in ordered],
    }


def _receipt(
    tx: Context, issue_id: str, claim_id: str, *, replayed: bool,
    allowed_projects: set[str] | None = None,
) -> dict:
    issue = get_issue(tx.db, issue_id)
    targets = []
    for ordinal, target_id, identifier, kind, created, project_id in tx.db.execute(
        """SELECT r.ordinal, r.target_issue_id, r.target_identifier, r.kind, r.created, i.project_id
           FROM discovery_reports r LEFT JOIN issues i ON i.id = r.target_issue_id
           WHERE r.source_claim_id = ? ORDER BY r.ordinal""",
        (claim_id,),
    ):
        if allowed_projects is not None and project_id not in allowed_projects:
            raise _claim_unknown()
        targets.append({"ordinal": ordinal, "targetIssueId": target_id, "targetIdentifier": identifier,
                        "kind": kind, "created": created == 1})
    receipt = {"replayed": replayed, "issue": issue}
    if targets:
        receipt["targets"] = targets
    return receipt


def settlement_receipt(receipt: dict) -> dict:
    """The settlement response: the receipt with its issue cut to the fields a worker may see."""
    issue = receipt["issue"]
    projected = {
        "replayed": receipt["replayed"],
        "issue": {key: issue[key] for key in ("id", "identifier", "status", "stage")},
    }
    if "targets" in receipt:
        projected["targets"] = receipt["targets"]
    return projected


def _has_legacy_discovery(result: JSONValue) -> bool:
    output = result.get("output") if isinstance(result, dict) else None
    return isinstance(output, dict) and "discovered" in output and output["discovered"] != []


def _is_published_parent(tx: Context, issue_id: str) -> bool:
    return tx.db.execute(
        """SELECT 1 FROM claims WHERE issue_id = ? AND stage = 'plan'
           AND state = 'completed' AND next_stage = 'close'""", (issue_id,),
    ).fetchone() is not None


def _publish_children(
    tx: Context, parent_id: str, children: list[PublishedChild], edges: list[PublishedEdge],
) -> dict[str, str]:
    """Publish a plan's DAG inside the completing transaction, so any refusal rolls the completion back."""
    if tx.db.execute("SELECT 1 FROM issues WHERE parent_id = ? LIMIT 1", (parent_id,)).fetchone():
        raise conflict("already_published", "This issue already has sub-issues; its plan was published before")
    parent = get_issue(tx.db, parent_id)
    if any(child["stage"] == "plan" for child in children):
        graph, issues = load_graph(tx.db)
        depth = plan_depth(issues[ancestor]["stage"] for ancestor in graph.ancestors(parent_id))
        if depth >= MAX_PLAN_DEPTH:
            raise conflict("depth_cap", f'{parent["identifier"]} is at plan depth {depth}; '
                           f"a plan child would exceed depth {MAX_PLAN_DEPTH}")
    ids = {}
    inherited = parent.get("executionSettings")
    for child in children:
        payload: dict = {
            "title": sqlite_text(child["title"]), "description": sqlite_text(child["description"]),
            "stage": child["stage"], "parentId": parent_id, "priority": parent["priority"],
        }
        if inherited is not None:
            payload["executionSettings"] = inherited
        ids[child["key"]] = insert_issue(tx, payload, "publication")["id"]  # ty: ignore[invalid-argument-type]
    for edge in edges:
        insert_dependency(tx, ids[edge["issue"]], ids[edge["dependsOn"]])
    assert_acyclic(tx)
    return ids


def _file_change(tx: Context, claim: sqlite3.Row, request: StageCompleteRequest) -> None:
    """File a mixed ask's change as an ordinary issue beside its answered question, in the answer's own transaction."""
    if "change" not in request:
        return
    if claim["stage"] != "answer" or request["outcome"] != "done":
        raise conflict("invalid_transition", "Only a done answer files a change")
    change, question = request["change"], get_issue(tx.db, claim["issue_id"])
    filed = insert_issue(tx, {
        "projectId": question["projectId"], "title": sqlite_text(change["title"]),
        "description": sqlite_text(change["description"]), "priority": question["priority"], "stage": "plan",
    })
    tx.db.execute(
        """INSERT INTO discovery_reports
           (source_claim_id, ordinal, source_issue_id, source_identifier, target_issue_id, target_identifier,
            kind, created, evidence, file_keys) VALUES (?, 0, ?, ?, ?, ?, 'follow-up', 1, '[]', '[]')""",
        (claim["id"], question["id"], question["identifier"], filed["id"], filed["identifier"]),
    )
    emit_issue_updated(tx, filed["id"], ["discovery"])


def _post_assumption(tx: Context, claim: sqlite3.Row, request: StageCompleteRequest) -> None:
    """The reading a scope took of a vague ask, posted on the ask in the scope's own transaction, so a replayed completion posts it
    once. It is the session's text, so it is stored as a system comment that no one is notified of."""
    if "assumption" not in request:
        return
    if claim["stage"] != "plan":
        raise conflict("invalid_transition", "Only a plan completion posts an assumption")
    insert_comment(tx, claim["issue_id"], author_role="system", author="lattice", body=f"Assumed: {request['assumption']}", notify_pm=False)


def _post_start(tx: Context, claim: sqlite3.Row, request: StageCompleteRequest) -> None:
    """Where the folders' work starts from, posted on the root ask once however often its scope runs: a part's scope leaves it to the ask's."""
    if "start" not in request:
        return
    if claim["stage"] != "plan":
        raise conflict("invalid_transition", "Only a plan completion posts a start")
    issue = get_issue(tx.db, claim["issue_id"])
    if issue["parentId"] is not None:
        return
    body = request["start"] + unpublished_note(tx.db, issue["projectId"])
    said = tx.db.execute("SELECT 1 FROM issue_comments WHERE issue_id = ? AND author_role = 'system' AND substr(body, 1, ?) = ?",
                         (issue["id"], len(request["start"]), request["start"])).fetchone()
    if said is None:
        insert_comment(tx, issue["id"], author_role="system", author="lattice", body=body, notify_pm=False)


def _settlement_claim(
    tx: Context, issue_ref: str, token: str, machine: tuple[DispatchConfig, QueueScope] | None,
) -> tuple[sqlite3.Row, set[str] | None]:
    if machine is None:
        return find_claim(tx, issue_ref, token), None
    config, scope = machine
    claim, project_repos = find_scoped_claim(tx, config, scope, issue_ref, token)
    return claim, {project for project, repo in project_repos.items() if repo == scope.repo}


def _child_origins(
    tx: Context, claim: sqlite3.Row, request: StageCompleteRequest, native: NativeCompletion | None,
) -> dict[str, str]:
    """The origin each build child of a settling plan is bound to, found before anything is published so a refusal leaves
    nothing behind. A one-member project binds them to its repo; a project of several to the member each chunk names, and
    refuses a plan for a published child that has no recorded filing, which could not bind its leaves."""
    issue = get_issue(tx.db, claim["issue_id"])
    if native is None or claim["stage"] != "plan" or issue["projectId"] != native.project:
        return {}
    if native.members is not None and issue["origin"] == "publication" and published_origin(tx.db, issue["id"], native) is None:
        raise conflict("invalid_transition", f"{issue['identifier']} has no recorded filing, so its plan cannot bind its leaves")
    origins = {}
    for child in request.get("children", []):
        if child["stage"] != "build":
            continue
        repo = json.loads(child["description"]).get("repo") if native.members is not None else None
        if (origin := native.origin_of(repo)) is None:
            raise conflict("invalid_transition", f"chunk {child['key']} names {repo!r}, which is not a deliverable member")
        origins[child["key"]] = origin
    return origins


def _bind_native(
    tx: Context, claim: sqlite3.Row, request: StageCompleteRequest, native: NativeCompletion, children: dict[str, str],
    origins: dict[str, str],
) -> None:
    issue_id, claim_id = claim["issue_id"], claim["id"]
    issue = get_issue(tx.db, issue_id)
    if issue["projectId"] != native.project:
        return
    if native.assignment_id is not None:
        tx.db.execute(
            """UPDATE claims SET assignment_id = (SELECT id FROM leaf_assignments
               WHERE id = ? AND leaf = ? AND project = ? AND github IN (SELECT value FROM json_each(?))) WHERE id = ?""",
            (native.assignment_id, issue_id, native.project, json.dumps(native.origins), claim_id),
        )
        return
    if claim["stage"] != "plan":
        return
    origin = published_origin(tx.db, issue_id, native)
    if origin is None and issue["origin"] != "ordinary":
        return
    source_issue, chunk_plan, chunk = origin or (issue_id, None, None)
    result = request["result"]
    if request.get("nextStage") == "build" and native.github is not None and isinstance(result, dict) and isinstance(scope := result.get("scope"), dict):
        # A re-scoped published issue can still have the original plan envelope as its description.
        # Its newly accepted scoped goal and criteria are the leaf brief for this revision.
        description = str(scope["goal"]) if origin else native.description
        record_assignment(tx.db, native.project, native.github, claim_id, issue_id, source_issue, chunk_plan, chunk, native.title, description, scope)
    for child in request.get("children", []):
        key = child["key"]
        record_provenance(tx.db, native.project, claim_id, children[key], source_issue, key)
        if key not in origins:  # a split child is planned again, and its own plan binds its leaves
            continue
        data = json.loads(child["description"])
        # The accepted leaf criteria already include its cited bad inputs. The plan's slug and wider goal stay local.
        brief = json.dumps({name: data[name] for name in ("demo", "files", "criteria", "gate_cmd")})
        record_assignment(tx.db, native.project, origins[key], claim_id, children[key], source_issue, claim_id, key,
                          child["title"], brief, data["scope"])


def _stamp_timeline(tx: Context, stage: str, parent_id: str, result: JSONValue, child_ids: dict[str, str]) -> None:
    """Populate `estimate_days`, `start_date`, and `due_date` from the accepted plan's wave DAG unless owner-set."""
    if stage != "plan":
        return
    today = tx.now().date()
    raw = result.get("chunks") if isinstance(result, dict) else None
    chunks = [item for item in raw if isinstance(item, dict)] if isinstance(raw, list) else []
    timeline = assess_plan_timeline(chunks, today=today)
    tx.db.execute(
        """UPDATE issues SET
             estimate_days = COALESCE(estimate_days, ?),
             start_date = COALESCE(start_date, ?),
             due_date = COALESCE(due_date, ?)
           WHERE id = ?""",
        (timeline.estimate_days, timeline.start_date, timeline.due_date, parent_id),
    )
    for key, child_id in child_ids.items():
        sched = timeline.chunks.get(key)
        if sched is not None:
            tx.db.execute(
                "UPDATE issues SET estimate_days = ?, start_date = ?, due_date = ? WHERE id = ?",
                (sched.estimate_days, sched.start_date, sched.due_date, child_id),
            )


def _notify_merge_overlap(tx: Context, stage: str, issue_id: str, result: JSONValue) -> None:
    """Idempotently notify deferred/open backlog issues when a settled or recovered merge modifies files they cite."""
    if stage != "merge" or not isinstance(result, dict):
        return
    merge_sha, raw_files = result.get("merge"), result.get("files")
    if not isinstance(merge_sha, str) or not merge_sha or not isinstance(raw_files, list):
        return
    paths = [item for item in raw_files if isinstance(item, str)]
    if not paths:
        return
    issue = get_issue(tx.db, issue_id)
    project_key = issue["identifier"].partition("-")[0]
    pr_num = result.get("pr")
    label = f"PR #{pr_num} ({named(issue['title'])})" if type(pr_num) is int else f"{named(issue['title'])} at {merge_sha[:12]}"
    notify_backlog_overlap_in_tx(tx, project_key, paths, label, merge_key=f"merge:{merge_sha[:40]}")


def _with_tree(tx: Context, stage: str, issue_id: str, result: JSONValue) -> JSONValue:
    """A verify's result with the ids of the issue's descendants it settled over, which its proof is for. When they do not fit the
    cap on a stored result, the result without its Done when, so it proves nothing rather than a tree it did not record."""
    if stage != "verify" or not isinstance(result, dict):
        return result
    tree: list[JSONValue] = [*sorted(load_graph(tx.db)[0].descendants(issue_id))]
    recorded = {**result, "tree": tree}
    if result_size(recorded) <= MAX_RESULT_BYTES:
        return recorded
    return {key: value for key, value in result.items() if key != "doneWhen"}


def _awaits_live_check(issue: dict) -> bool:
    """Whether the issue is done only after its live check: one with no parent, but for a publish part, whose ask has had its own."""
    return issue["parentId"] is None and issue["publishFor"] is None


def complete_stage_job(
    ctx: Context, issue_ref: str, request: StageCompleteRequest, *,
    machine: tuple[DispatchConfig, QueueScope] | None = None, native: NativeCompletion | None = None,
) -> dict:
    """Settle validated inputs; machine callers must also prove scope under the writer lock."""
    def complete(tx: Context) -> dict:
        claim, allowed_projects = _settlement_claim(tx, issue_ref, request["token"], machine)
        issue_id, claim_id = claim["issue_id"], claim["id"]
        if claim["state"] == "completed":
            return _receipt(tx, issue_id, claim_id, replayed=True, allowed_projects=allowed_projects)
        if machine is None:
            assert_live(tx, claim)
        else:
            _assert_scoped_live(tx, claim)

        stage, outcome, next_stage = claim["stage"], request["outcome"], request.get("nextStage")
        done = outcome == "done"
        allowed = (stage in ("merge", "verify", "answer") and "nextStage" not in request
                   if done else next_stage in ADVANCE_EDGES[stage])
        if not allowed:
            destination = f" to {next_stage}" if next_stage else ""
            raise conflict("invalid_transition", f"Cannot complete {stage} with outcome {outcome}{destination}")
        if stage == "merge" and done and _awaits_live_check(get_issue(tx.db, issue_id)):
            raise conflict("invalid_transition", "Cannot complete merge done: an issue with no parent is done only after its live check")
        parent = stage == "verify" and _is_published_parent(tx, issue_id)
        if stage == "verify" and done != (parent or landed(tx.db, issue_id)):
            raise conflict("invalid_transition", f"Cannot complete verify with outcome {outcome}: "
                           "only a published parent's verify, or the live check of a merged change, completes done")
        if "discovered" in request:
            if done or (stage, next_stage) not in (("build", "verify"), ("verify", "merge"), ("verify", "build")):
                raise conflict("invalid_transition", "Fresh follow-ups require build-to-verify or verify-to-merge/build")
            file_discoveries(tx, get_issue(tx.db, issue_id), claim_id, request["discovered"])

        now = iso_timestamp(tx.now())
        result = _with_tree(tx, stage, issue_id, request["result"])
        stored = "".join(iter_result_json(result))
        tx.db.execute(
            """UPDATE claims SET state = 'completed', end_reason = ?, ended_at = ?,
                      outcome = ?, next_stage = ?, result = ?, code = NULL WHERE id = ?""",  # a merge's landing mark goes: its result says what landed
            (sqlite_text(request["reason"]), now, outcome, next_stage, stored, claim_id),
        )
        close_open_spans(tx, claim_id)
        if done:
            tx.db.execute(
                "UPDATE issues SET status = 'done', completed_at = ?, stage = ?, updated_at = ? WHERE id = ?",
                (now, "close" if parent else None, now, issue_id),
            )
        else:
            tx.db.execute("UPDATE issues SET stage = ?, status = 'todo', updated_at = ? WHERE id = ?",
                          (next_stage, now, issue_id))
        origins = _child_origins(tx, claim, request, native)
        children = request.get("children", [])
        ids = _publish_children(tx, issue_id, children, request.get("edges", [])) if "children" in request else {}
        _stamp_timeline(tx, stage, issue_id, result, ids)
        _notify_merge_overlap(tx, stage, issue_id, result)
        if native is not None:
            _bind_native(tx, claim, request, native, ids, origins)
        _file_change(tx, claim, request)
        _post_assumption(tx, claim, request)
        _post_start(tx, claim, request)
        if stage == "build" and "discovered" not in request and _has_legacy_discovery(result):
            emit(tx, ISSUES_TOPIC, issue_id, "issue.discovered_dropped", {
                "issueId": issue_id, "claimId": claim_id, "reason": "legacy-output-discovered",
            })
        receipt = _receipt(tx, issue_id, claim_id, replayed=False, allowed_projects=allowed_projects)
        emit_issue_updated(tx, issue_id, ["status", "stage"])
        emit(tx, QUEUE_TOPIC, issue_id, "job.completed", {
            "issueId": issue_id, "identifier": receipt["issue"]["identifier"], "agent": claim["agent"],
            "outcome": outcome, "stage": stage, "nextStage": next_stage,
        })
        return receipt

    return write(ctx, complete)


def _blocked_release(tx: Context, claim: sqlite3.Row, blocked: BlockedDiscovery) -> Literal["owner", "blocked"]:
    """File an evidenced blocker and wait on it, or park for the owner with the legacy blocked question."""
    issue_id, claim_id = claim["issue_id"], claim["id"]
    if claim["stage"] != "build":
        raise conflict("invalid_transition", "Blocked discovery requires a build claim")
    items = blocked["discovered"]
    record = {"blocked": blocked["result"]}
    if any(item["kind"] == "blocker" and item["evidence"] for item in items):
        record["targets"] = file_blockers(tx, get_issue(tx.db, issue_id), claim_id, items)
        kind = "blocked"
    else:
        kind = "owner"
        record["questions"] = [_BLOCKED_QUESTION]
        worst_answer = record | {"answers": [{"index": 0, "answer": "\x00" * 2000}],
                                 "answeredAt": "9999-12-31T23:59:59.999Z"}
        if sum(len(part.encode("utf-8")) for part in iter_result_json(worst_answer)) > MAX_RESULT_BYTES:
            raise invalid_field("queue request", "blocked.result", "leaves insufficient room for the owner answer")
        emit(tx, ISSUES_TOPIC, issue_id, "issue.discovered_dropped", {
            "issueId": issue_id, "claimId": claim_id, "ordinals": list(range(len(items))),
            "reason": "no-evidenced-blocker",
        })
    stored = "".join(iter_result_json(record))
    if len(stored.encode("utf-8")) > MAX_RESULT_BYTES:
        raise invalid_field("queue request", "blocked.result", "exceeds the result byte limit")
    tx.db.execute("UPDATE claims SET result = ? WHERE id = ?", (stored, claim_id))
    tx.db.execute("UPDATE issues SET stage = 'build', updated_at = ? WHERE id = ?", (iso_timestamp(tx.now()), issue_id))
    emit_issue_updated(tx, issue_id, ["stage"])
    return kind


def _repair_release(tx: Context, claim: sqlite3.Row, repair: dict[str, JSONValue]) -> Literal["blocked"]:
    """A failed live check's release: file its one repair, make the ask wait on it and keep the record, which stays at verify.
    Only a live check (a published parent's verify, or the verify of a merged change) may release one."""
    issue_id = claim["issue_id"]
    if claim["stage"] != "verify" or not (_is_published_parent(tx, issue_id) or landed(tx.db, issue_id)):
        raise conflict("invalid_transition", "Only the live check of merged work can file a repair")
    targets = file_repair(tx, get_issue(tx.db, issue_id), claim["id"], repair)
    stored = "".join(iter_result_json({"blocked": repair, "targets": targets}))
    if len(stored.encode("utf-8")) > MAX_RESULT_BYTES:
        raise invalid_field("queue request", "repair", "exceeds the result byte limit")
    tx.db.execute("UPDATE claims SET result = ? WHERE id = ?", (stored, claim["id"]))
    return "blocked"


def _leave_issue(tx: Context, issue_id: str, kind: str, code: str | None, questions: list | None, now: str) -> None:
    """What a released claim leaves its issue as: closed as failed (its one question is the reply), parked or waiting in the
    backlog, or back in todo."""
    if code == CLOSED:
        close_failed(tx, issue_id, questions[0]["q"])  # ty: ignore[not-subscriptable]
    elif kind in ("owner", "wait"):
        tx.db.execute("UPDATE issues SET status = 'backlog', updated_at = ? WHERE id = ?", (now, issue_id))
        emit_issue_updated(tx, issue_id, ["status"])
    else:
        return_to_todo(tx, issue_id)


def release_stage_job(
    ctx: Context, issue_ref: str, request: StageReleaseRequest, *,
    machine: tuple[DispatchConfig, QueueScope] | None = None,
    preverify: PreverifyReceipt | None = None,
) -> dict:
    """Release validated inputs, with machine scope checked under the writer lock."""
    def release(tx: Context) -> dict:
        claim, allowed_projects = _settlement_claim(tx, issue_ref, request["token"], machine)
        issue_id, claim_id = claim["issue_id"], claim["id"]
        if claim["state"] == "released":
            return _receipt(tx, issue_id, claim_id, replayed=True, allowed_projects=allowed_projects)
        if machine is None:
            assert_live(tx, claim)
        else:
            _assert_scoped_live(tx, claim)

        reason = request["reason"]
        kind = request["kind"]
        # A merge's landing mark outlives a retry (its merge call may have landed); a park or wait is decided on a fresh read and names its own code.
        kept = LANDING if claim["code"] == LANDING else None
        code = request["code"] if request["kind"] in ("owner", "wait") else kept  # ty: ignore[invalid-typed-dict-key]
        if request["kind"] == "blocked":
            kind, code = _blocked_release(tx, claim, request["blocked"]), tabled("blocked")
        elif request["kind"] == "repair":
            kind = _repair_release(tx, claim, request["repair"])
        end_claim(tx, claim_id, "released", sqlite_text(reason))
        questions = request.get("questions") if request["kind"] == "owner" else None
        oracle = request.get("oracle") if request["kind"] == "owner" else None
        if preverify is not None:
            published = tx.db.execute(
                """SELECT c.id, a.id, a.github FROM claims c
                   LEFT JOIN leaf_assignments a ON a.id = c.assignment_id AND a.leaf = c.issue_id
                   WHERE c.issue_id = ? AND c.state = 'completed' AND c.stage IN ('build', 'merge', 'verify') AND c.next_stage = 'verify'
                   ORDER BY c.claimed_at DESC, c.rowid DESC LIMIT 1""",
                (issue_id,),
            ).fetchone()
            if ((claim["stage"], kind, issue_id) != ("verify", "owner", preverify["issue"]) or code not in PREVERIFY_WAITS
                or questions is not None or oracle is not None or published is None
                or tuple(published) != (preverify["handoff"], preverify["assignment"], preverify["origin"])):
                raise invalid_field("queue request", "code", "does not match the claimed preverification wait")
        tx.db.execute(
            "UPDATE claims SET kind = ?, code = ?, oracle_verdict = ? WHERE id = ?",
            (kind, code, oracle["verdict"] if oracle else None, claim_id),
        )
        now = iso_timestamp(tx.now())
        answered = (
            _answered_record(questions, oracle["answers"], now)
            if questions is not None and oracle is not None and oracle["verdict"] == "answered"
            else None
        )
        stored = preverify if preverify is not None else request.get("record") if request["kind"] == "retry" else None
        if stored is not None:
            tx.db.execute("UPDATE claims SET result = ? WHERE id = ?",
                          ("".join(iter_result_json(stored)), claim_id))
        if questions is not None:
            record = _with_kept(answered if answered is not None else {"questions": questions}, request.get("record"))
            result = "".join(iter_result_json(record))  # the encoder every size check measures
            if answered is not None and len(result.encode("utf-8")) > MAX_RESULT_BYTES:
                raise invalid_field("queue request", "oracle.answers", "is too large to store; shorten the answers")
            tx.db.execute("UPDATE claims SET result = ? WHERE id = ?", (result, claim_id))

        park = kind == "owner" and code != CLOSED  # a closure is the outcome, not a question for the owner
        _leave_issue(tx, issue_id, kind, code, questions, now)
        identifier = get_issue(tx.db, issue_id)["identifier"]
        emit(tx, QUEUE_TOPIC, issue_id, "job.released", {
            "issueId": issue_id, "identifier": identifier, "agent": claim["agent"],
            "reason": reason, "park": park, "claimId": claim_id,
            "questions": len(questions) if questions is not None and code != CLOSED else 0,
        })
        if answered is not None:
            as_oracle = replace(tx, actor="oracle")
            return_to_todo(as_oracle, issue_id, "backlog")
            emit(as_oracle, QUEUE_TOPIC, issue_id, "job.answered", {
                "issueId": issue_id, "identifier": identifier, "claimId": claim_id,
            })
        return _receipt(tx, issue_id, claim_id, replayed=False, allowed_projects=allowed_projects)

    return write(ctx, release)
