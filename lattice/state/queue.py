"""Queue readiness, claim acquisition, replay and heartbeat on the SQLite workflow."""

from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, timedelta
import json
import secrets
import sqlite3
import sys
from typing import NamedTuple
from uuid import uuid4

from lattice.domain.graph import WorkGraph
from lattice.domain.scrub import cut, scrub
from lattice.domain.merged import is_merge

from lattice.worker.skills import SKILL_NAMES

from .budget import ask_members, ask_spend, awaiting_budget
from .deliveries import created, publications
from .errors import DomainError, conflict, invalid_request
from .discovery import repair_source
from .events import ISSUES_TOPIC, QUEUE_TOPIC, emit, iso_timestamp
from .issues import later_parts
from .file_rule import RULED_STAGES, declared_files, overlaps, snapshot, stored_files
from .ownership import workflows
from .park import STUCK
from .projects import get_project
from .rows import get_issue, load_graph
from .shared import SHARED_CLAIMS, shared_result
from .worker_history import decided_pairs, owner_pairs
from .workflow import (
    Context, claim_stamp, emit_issue_updated, return_to_todo, sweep_expired_claims, write,
)

DEFAULT_REPO = "lattice"
DEFAULT_LEASE_SECONDS = 900
_ANSWER_INFRA_CODE = "infra-streak"


@dataclass(frozen=True, slots=True)
class DispatchConfig:
    capacity: Mapping[str, int]
    repos: Mapping[str, str]
    # None: a project with no mapped repo belongs to no scope, so no worker can claim it.
    default_repo: str | None = DEFAULT_REPO
    # Several slots claim at once: keep issues that share a file from holding build, verify or merge together.
    file_rule: bool = False


@dataclass(frozen=True, slots=True)
class QueueScope:
    agent: str
    repo: str


def _project_repos(tx: Context, config: DispatchConfig) -> dict[str, str | None]:
    repos = {key.upper(): repo for key, repo in config.repos.items()}
    return {project: repos.get(key.upper(), config.default_repo)
            for project, key in tx.db.execute("SELECT id, key FROM projects")}


def _claim_unknown() -> DomainError:
    return conflict("claim_unknown", "Claim is unknown", {"reason": "unknown"})


def _scoped_lookup(lookup: Callable[[sqlite3.Connection, str], dict], db: sqlite3.Connection, ref: str) -> dict:
    try:
        return lookup(db, ref)
    except DomainError as error:
        if error.code != "not_found":
            raise
        raise _claim_unknown() from None


def _scoped_project(db: sqlite3.Connection, project_repos: Mapping[str, str], scope: QueueScope, ref: str | None) -> str | None:
    if ref is None:
        return None
    project = _scoped_lookup(get_project, db, ref)["id"]
    if project_repos.get(project) != scope.repo:
        raise _claim_unknown()
    return project


def _assert_scoped_live(tx: Context, claim: sqlite3.Row) -> None:
    try:
        assert_live(tx, claim)
    except DomainError as error:
        state = error.code.removeprefix("claim_")
        raise conflict(error.code, f"This claim is {state}", {"reason": state}) from None


def _claimable_by(issue: sqlite3.Row, agent: str) -> bool:
    return not issue["assignee"] or issue["assignee"] == agent


def _rank(graph: WorkGraph, issue: sqlite3.Row) -> tuple:
    # Lexical order is chronological for canonical dates and timestamps; the number and UUID break ties.
    return (
        issue["priority"] or 5, -graph.unblock_count(issue["id"]),
        issue["due_date"] is None, issue["due_date"], issue["created_at"],
        issue["number"], issue["id"],
    )


def _summarize(graph: WorkGraph, issues: Iterable[sqlite3.Row], agent: str) -> dict:
    counts = dict.fromkeys(("ready", "blocked", "waiting_on_children", "claimed", "active", "unplanned", "paused", "resolved"), 0)
    assigned = 0
    next_expiry = None
    for issue in issues:
        state = graph.readiness(issue["id"]).state
        if state == "ready" and not _claimable_by(issue, agent):
            assigned += 1
        else:
            counts[state] += 1
        expiry = issue["lease_expires_at"]
        if expiry and (next_expiry is None or expiry < next_expiry):
            next_expiry = expiry
    return {**counts, "readyAssignedToOthers": assigned, "nextLeaseExpiry": next_expiry}


def _requeue_waits(tx: Context, graph: WorkGraph, scope: QueueScope, project_repos: Mapping[str, str]) -> None:
    """Return each released wait of this scope to Todo, except one of a paused ask: it is returned on the first claim after the resume."""
    waits = tx.db.execute(
        """SELECT c.id, c.issue_id, i.project_id FROM claims c JOIN issues i ON i.id = c.issue_id
           WHERE c.agent = ? AND c.kind = 'wait' AND c.requeued_at IS NULL
             AND (c.stage IS NOT 'answer' OR c.code IS NOT ?)
             AND c.rowid = (SELECT rowid FROM claims WHERE issue_id = c.issue_id
                            ORDER BY claimed_at DESC, rowid DESC LIMIT 1)""",
        (scope.agent, _ANSWER_INFRA_CODE),
    ).fetchall()
    for claim_id, issue_id, project_id in waits:
        if project_repos.get(project_id) != scope.repo or graph.readiness(issue_id).state == "paused":
            continue
        tx.db.execute("UPDATE claims SET requeued_at = ? WHERE id = ?", (iso_timestamp(tx.now()), claim_id))
        return_to_todo(tx, issue_id, "backlog")


def _retry_stuck(tx: Context, scope: QueueScope, project_repos: Mapping[str, str]) -> None:
    """Try a stuck part once more, with no answer, when other work of its ask landed since its last attempt began and nothing else of the ask can run:
    what it lacked may be there now. Every try needs a new landing, so they end."""
    stopped = tx.db.execute(
        """SELECT c.id, c.issue_id, i.project_id, c.claimed_at FROM claims c JOIN issues i ON i.id = c.issue_id
           WHERE c.agent = ? AND c.kind = 'owner' AND c.code = ? AND i.status = 'backlog' AND json_extract(c.result, '$.answers') IS NULL
             AND c.rowid = (SELECT max(rowid) FROM claims WHERE issue_id = c.issue_id)""", (scope.agent, STUCK),
    ).fetchall()
    if not stopped:
        return
    (graph, _), asking = load_graph(tx.db), awaiting_budget(tx.db)
    for claim_id, issue_id, project_id, began in stopped:
        if project_repos.get(project_id) != scope.repo or issue_id in asking or graph.paused_by(issue_id):
            continue
        others = ask_members(tx.db, issue_id) - {issue_id}
        merges = tx.db.execute("SELECT result FROM claims WHERE stage = 'merge' AND state = 'completed' AND ended_at > ? AND issue_id IN (SELECT value FROM json_each(?))",
                               (began, json.dumps(list(others))))
        landed_since = any(is_merge("merge", "completed", json.loads(result) if result else None) for result, in merges)
        if landed_since and not any(graph.readiness(other).state in ("ready", "claimed", "active") for other in others):
            tx.db.execute("UPDATE claims SET kind = 'wait', requeued_at = ? WHERE id = ?", (iso_timestamp(tx.now()), claim_id))
            return_to_todo(tx, issue_id, "backlog")


def _inherited_skill(db: sqlite3.Connection, issue: dict) -> str:
    """The skill a Lattice-filed issue's description carried when it was filed, else "": read from its creation event, which
    an owner's edit of the description cannot change."""
    if issue["origin"] != "publication" and not issue.get("discovery"):
        return ""
    row = db.execute("SELECT payload FROM outbox WHERE key = ? AND topic = ? AND type = 'issue.created'",
                     (issue["id"], ISSUES_TOPIC)).fetchone()
    try:
        skill = json.loads(json.loads(row[0])["issue"]["description"])["scope"]["skill"]
    except (TypeError, KeyError, ValueError, RecursionError):  # no creation event, or text that carries no scope
        return ""
    return skill if skill in SKILL_NAMES else ""


def _filed_for(db: sqlite3.Connection, issue_id: str) -> str | None:
    """The issue this one was filed to serve: the one a blocker unblocks, or the one whose failed live check this repairs."""
    found = get_issue(db, issue_id).get("discovery")
    return found["sourceIssueId"] if found and found["kind"] == "blocker" else repair_source(db, issue_id)


def prerequisite_of(db: sqlite3.Connection, graph: WorkGraph, issue_id: str) -> str | None:
    """The whole ask at the end of the prerequisites and repairs that led to this issue, or None when it serves its own ask: they share its branch."""
    asks = [(graph.ancestors(issue_id) or [issue_id])[-1]]
    while source := _filed_for(db, asks[-1]):
        if graph.get(source) is None or (ask := (graph.ancestors(source) or [source])[-1]) in asks:  # deleted, or since moved under its own prerequisite
            break
        asks.append(ask)
    return asks[-1] if len(asks) > 1 else None


def _publish_evidence(db: sqlite3.Connection, head: str, projected: dict) -> None:
    """A resumed fix needs the verification base and engine from this ask's publication, not a check of the same commit elsewhere."""
    ask = projected["publishFor"]["id"] if projected.get("publishResume") == head else None
    found = db.execute("SELECT result FROM claims WHERE stage = 'verify' AND state = 'completed' AND json_extract(result, '$.head') = ? AND json_extract(result, '$.output.verdict') = 'verified' "
                       "AND (? IS NULL OR issue_id IN (SELECT id FROM issues WHERE publish_for = ?)) ORDER BY rowid DESC LIMIT 1", (head, ask, ask)).fetchone()
    proof = json.loads(found[0]) if found else {}
    if ask:
        if base := proof.get("base"):
            projected["publishResumeBase"] = base
        if engine := (proof.get("design") or {}).get("engine"):
            projected["publishResumeEngine"] = engine
    rows = (proof.get("output") or {}).get("evidence")
    projected["publishEvidence"] = [{key: str(row.get(key, "")) for key in ("criterion", "check", "result")} for row in rows[:30] if isinstance(row, dict)] if isinstance(rows, list) else []


def _publish_job(tx: Context, graph: WorkGraph, issue: dict, projected: dict) -> None:
    parts = publications(tx.db, issue["publishFor"])
    part = next(part for part in parts if part.id == issue["id"])
    if resume := part.filed.get("resume"):
        projected["publishResume"] = resume
    if part.filed.get("split"):
        projected["description"] = json.dumps(part.filed)
        projected["publishSource"] = part.source
        if previous := part.filed.get("previous"):
            projected["publishPrevious"] = previous
            prior = next((p for p in parts if p.origin == part.origin and p.source == previous and p.merged), None)
            if prior:
                projected["publishMerge"] = prior.result["merge"]
    projected["publishFor"] = {"id": issue["publishFor"], "identifier": graph.label(issue["publishFor"])}
    projected["publishHead"] = issue["publishHead"]
    projected["publishLater"] = bool(later_parts(tx, issue))
    _publish_evidence(tx.db, part.verified or part.approved, projected)


def _workflow(db: sqlite3.Connection, graph: WorkGraph, issues: dict[str, sqlite3.Row], current: str) -> dict:
    """The root brief and recent answers from other parts, without session transcripts or superseded directions."""
    roots, groups = workflows(db, graph, issues)
    root = roots[current]
    parts = groups.get(root, [])
    members = [part for part in (root, *parts) if part != current and issues[part]["status"] != "canceled"
               and issues[part]["project_id"] == issues[current]["project_id"]]
    recent = []
    if members:
        for part, reason, result in db.execute(
            f"""SELECT c.issue_id, c.end_reason, c.result FROM claims c WHERE {SHARED_CLAIMS}
               AND c.kind = 'owner' AND c.state = 'released' AND json_type(c.result, '$.answers') = 'array'
               ORDER BY c.rowid DESC""", {"parts": json.dumps(members), "root": root}):
            record = shared_result(db, part, reason, result)
            for _, question, answer in owner_pairs(record) + decided_pairs(record):
                recent.append({"part": graph.label(part), "question": cut(scrub(question), 200), "answer": cut(scrub(answer), 200)})
            if len(recent) >= 4:
                break
    return {"id": root, "identifier": graph.label(root), "title": issues[root]["title"],
            "brief": cut(scrub(get_issue(db, root)["description"]), 1000) if root != current else "",
            "recent": recent[:4], "parts": len(parts), "done": sum(issues[part]["status"] == "done" for part in parts)}


def _continuation(tx: Context, issue: dict) -> dict:
    """The quoted answer pertains to the original request alone. Editing the ask supersedes it."""
    if issue["stage"] not in ("plan", "answer"):
        return {}
    quoted, = tx.db.execute("SELECT continuation_context FROM issues WHERE id = ?", (issue["id"],)).fetchone()
    if not quoted:
        return {}
    original = created(tx.db, issue["id"])
    if any(issue[key] != original.get(key) for key in ("title", "description")):
        return {}
    # Only an authorized PM reply confirms delivery. A card can be edited into a question.
    confirmed = tx.db.execute("SELECT 1 FROM issue_comments WHERE followup_id = ? AND reply_to IS NOT NULL AND author_role = 'pm'",
                              (issue["id"],)).fetchone()
    return {"continuation": quoted, "confirmedChange": bool(confirmed)}


def _claim_response(tx: Context, claim: sqlite3.Row, project_repos: Mapping[str, str]) -> dict:
    issue_id = claim["issue_id"]
    graph, issues = load_graph(tx.db)
    project_id = issues[issue_id]["project_id"]
    ancestors = list(reversed(graph.ancestors(issue_id)))
    children = graph.children(issue_id)
    if any(issues[related]["project_id"] != project_id for related in (*ancestors, *children)):
        raise _claim_unknown()

    issue = _scoped_lookup(get_issue, tx.db, graph.label(issue_id))
    if issue["id"] != issue_id:
        raise _claim_unknown()
    projected = {key: issue[key] for key in (
        "id", "identifier", "title", "description", "projectId", "origin", "discoveryDepth", "stage",
    )}
    projected.update(_continuation(tx, issue))
    if "skill" in (settings := issue.get("executionSettings") or {}):
        projected["skill"] = settings["skill"]
    if inherited := _inherited_skill(tx.db, issue):
        projected["inheritedSkill"] = inherited
    discovery = issue.get("discovery")
    if discovery:
        source = issues.get(discovery["sourceIssueId"])
        if source is not None and project_repos[source["project_id"]] == project_repos[project_id]:
            projected["discovery"] = discovery
    if ask := prerequisite_of(tx.db, graph, issue_id):
        projected["prerequisiteOf"] = {"id": ask, "identifier": graph.label(ask)}
    if issue["publishFor"]:
        _publish_job(tx, graph, issue, projected)
    return {
        "job": {
            "workflow": _workflow(tx.db, graph, issues, issue_id),
            "issue": projected,
            "ancestors": [{"id": related, "identifier": graph.label(related), "stage": issues[related]["stage"]}
                          for related in ancestors],
            "children": [{"id": related, "identifier": graph.label(related), "title": issues[related]["title"],
                          "status": issues[related]["status"]}
                         for related in children],
        },
        "claim": {"id": claim["id"], "agent": claim["agent"], "token": claim["token"],
                  "leaseExpiresAt": claim["lease_expires_at"]},
        "summary": None,
    }


def _claim_row(db: sqlite3.Connection) -> sqlite3.Cursor:
    cursor = db.cursor()
    cursor.row_factory = sqlite3.Row
    return cursor


def _tight_siblings(db: sqlite3.Connection, active: set[str], budget: int) -> set[str]:
    """One accounting read per ask with an active build, inside the claim transaction."""
    blocked = set()
    while active:
        spend = ask_spend(db, active.pop())
        active.difference_update(spend.members)
        if spend.tight(budget):
            blocked.update(spend.members)
    return blocked


def _select(
    tx: Context, config: DispatchConfig, scope: QueueScope, project_repos: Mapping[str, str],
    stage: str, project: str | None, budget: int | None, over: Collection[str],
) -> tuple[WorkGraph, list[sqlite3.Row], sqlite3.Row | None, frozenset[str]]:
    db = tx.db
    graph, issues = load_graph(db)
    paused, = db.execute("SELECT paused FROM stages WHERE name = ?", (stage,)).fetchone()
    active = {issue_id for issue_id, claim_project in db.execute(
        """SELECT i.id, i.project_id FROM claims c JOIN issues i ON i.id = c.issue_id
           WHERE c.state = 'active' AND c.stage = ? AND c.lease_expires_at > ?""", (stage, iso_timestamp(tx.now())),
    ) if project_repos.get(claim_project) == scope.repo}
    matching = [issue for issue in issues.values() if issue["stage"] == stage
                and project_repos[issue["project_id"]] == scope.repo
                and (project is None or issue["project_id"] == project)]
    available = not paused and len(active) < config.capacity[stage]
    selected = None
    changed = frozenset[str]()
    if available:
        held = _held_files(tx, graph, project_repos, scope) if config.file_rule and stage in RULED_STAGES else {}
        blocked = set(over)
        if stage == "build" and budget is not None:
            blocked |= _tight_siblings(db, active, budget)
        if stage != "merge":  # a merge launches no session, so finished work still lands
            blocked |= awaiting_budget(db)
        selected = min(
            (issue for issue in matching if issue["id"] not in blocked and _claimable_by(issue, scope.agent)
             and graph.readiness(issue["id"]).state == "ready" and not _clashes(db, issue["id"], held)),
            key=lambda issue: _rank(graph, issue), default=None,
        )
        if selected is not None and selected["id"] in held:
            changed = held[selected["id"]].changed
    return graph, matching, selected, changed


class _Hold(NamedTuple):
    declared: frozenset[str]
    changed: frozenset[str]
    active: bool


def _held_files(tx: Context, graph: WorkGraph, project_repos: Mapping[str, str], scope: QueueScope) -> dict[str, _Hold]:
    """What each in-flight issue of this scope holds, by issue: the files of its latest build, verify or merge claim (the
    snapshot, not the description, which the owner may have edited since). An issue holds them while it has an active claim at
    one of those stages, whatever its history, or when it has no active claim, a build claim on record, a stage among them and
    is ready for its next claim. A waiting issue holds nothing, nor does one whose next session waits for a budget. A new plan resets the edits from the
    previous build."""
    held = {}
    waiting = awaiting_budget(tx.db)
    for issue_id, project, claim_stage, files in tx.db.execute(
        """SELECT i.id, i.project_id, c.stage, c.files FROM claims c JOIN issues i ON i.id = c.issue_id
           WHERE c.state = 'active'"""
    ):
        if claim_stage in RULED_STAGES and project_repos.get(project) == scope.repo and not landed(tx.db, issue_id):
            held[issue_id] = _Hold(*stored_files(files), True)
    ruled = json.dumps(RULED_STAGES)
    for issue_id, project, stage, files in tx.db.execute(
        """SELECT i.id, i.project_id, i.stage,
                  (SELECT c.files FROM claims c
                   WHERE c.issue_id = i.id AND c.stage IN (SELECT value FROM json_each(?))
                   ORDER BY c.rowid DESC LIMIT 1)
           FROM issues i
           WHERE i.stage IN (SELECT value FROM json_each(?))
             AND NOT EXISTS (SELECT 1 FROM claims c WHERE c.issue_id = i.id AND c.state = 'active')
             AND EXISTS (SELECT 1 FROM claims c WHERE c.issue_id = i.id AND c.stage = 'build')""",
        (json.dumps((*RULED_STAGES, "plan")), ruled),
    ):
        if project_repos.get(project) == scope.repo and (stage == "merge" or issue_id not in waiting) and graph.readiness(issue_id).state == "ready" and not landed(tx.db, issue_id):
            held[issue_id] = _Hold(*stored_files(files), False)
    return held


def landed(db: sqlite3.Connection, issue_id: str) -> bool:
    """Whether the issue's latest completed merge claim landed the change (its result holds the merge commit): its live check is
    due or running, and a live check changes no file, so it holds none and is held off by none."""
    row = db.execute(
        "SELECT result FROM claims WHERE issue_id = ? AND stage = 'merge' AND state = 'completed' ORDER BY rowid DESC LIMIT 1",
        (issue_id,),
    ).fetchone()
    return row is not None and is_merge("merge", "completed", json.loads(row[0]) if row[0] else None)


def _started(db: sqlite3.Connection, issue_id: str) -> int:
    """When an issue first started building, as its first build claim's rowid (insertion order, which a wall clock stepping
    back cannot reorder); after every claim if it never has."""
    row = db.execute(
        "SELECT rowid FROM claims WHERE issue_id = ? AND stage = 'build' ORDER BY rowid LIMIT 1", (issue_id,),
    ).fetchone()
    return sys.maxsize if row is None else row[0]


def _clashes(db: sqlite3.Connection, issue_id: str, held: Mapping[str, _Hold]) -> bool:
    """Whether another issue's hold keeps this one off: an active hold whenever its files overlap this one's edits and declaration
    (that read becomes its claim's snapshot), an idle hold only when its issue started building before this one. That order
    is total, so of two idle holders that overlap the earlier is never held off by the later, and none wait on each other for
    ever."""
    others = {other: hold for other, hold in held.items() if other != issue_id}
    if not others or landed(db, issue_id):
        return False
    description, = db.execute("SELECT description FROM issues WHERE id = ?", (issue_id,)).fetchone()
    mine = declared_files(description)
    if issue_id in held:
        mine = held[issue_id].changed.union(mine or ())
    started = _started(db, issue_id)
    for other, hold in others.items():
        if not overlaps(mine, hold.declared | hold.changed):
            continue
        if hold.active or _started(db, other) < started:
            return True
    return False


def claim_next(
    ctx: Context, config: DispatchConfig, scope: QueueScope, *, stage: str, project_id: str | None = None,
    lease_seconds: int | None = None, request_id: str | None = None, budget: int | None = None, over: Collection[str] = (),
) -> dict:
    """Claim using trusted scope and contract-validated dispatch inputs, passing `over` the issues that wait for a provider."""
    if scope.repo != config.default_repo and scope.repo not in config.repos.values():
        raise invalid_request("unknown repo")

    def claim(tx: Context) -> dict:
        project_repos = _project_repos(tx, config)
        project = _scoped_project(tx.db, project_repos, scope, project_id)  # ty: ignore[invalid-argument-type]
        if request_id:
            previous = _claim_row(tx.db).execute(
                """SELECT c.*, i.project_id AS claim_project FROM claims c
                   LEFT JOIN issues i ON i.id = c.issue_id WHERE c.agent = ? AND c.request_id = ?""",
                (scope.agent, request_id),
            ).fetchone()
            if previous is not None:
                actual_project = previous["claim_project"]
                if project_repos.get(actual_project) != scope.repo or (project is not None and project != actual_project):
                    raise _claim_unknown()
                if previous["stage"] != stage:
                    raise invalid_request("requestId was already used for a different stage")
                _assert_scoped_live(tx, previous)
                return _claim_response(tx, previous, project_repos)  # ty: ignore[invalid-argument-type]

        sweep_expired_claims(tx)
        _retry_stuck(tx, scope, project_repos)  # ty: ignore[invalid-argument-type]
        graph, matching, selected, changed = _select(tx, config, scope, project_repos, stage, project, budget, over)  # ty: ignore[invalid-argument-type]

        # The current selection and summary use the graph from before own waits are consumed.
        _requeue_waits(tx, graph, scope, project_repos)  # ty: ignore[invalid-argument-type]
        if selected is None:
            return {"job": None, "claim": None, "summary": _summarize(graph, matching, scope.agent)}

        issue_id = selected["id"]
        now = iso_timestamp(tx.now())
        duration = DEFAULT_LEASE_SECONDS if lease_seconds is None else lease_seconds
        expiry = _lease_expiry(tx, duration)
        claim_id, token = str(uuid4()), secrets.token_urlsafe(24)
        description, = tx.db.execute("SELECT description FROM issues WHERE id = ?", (issue_id,)).fetchone()
        row = _claim_row(tx.db).execute(
            """INSERT INTO claims (id, issue_id, agent, token, request_id, state, claimed_at,
                                   lease_seconds, lease_expires_at, stage, files)
               VALUES (?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?) RETURNING *""",
            (claim_id, issue_id, scope.agent, token, request_id, claim_stamp(tx, issue_id), duration, expiry, stage,
             snapshot(declared_files(description), changed)),
        ).fetchone()
        tx.db.execute("UPDATE issues SET status = 'in_progress', updated_at = ? WHERE id = ?", (now, issue_id))
        emit_issue_updated(tx, issue_id, ["status"])
        emit(tx, QUEUE_TOPIC, issue_id, "job.claimed", {
            "issueId": issue_id, "identifier": graph.label(issue_id), "agent": scope.agent,
            "claimId": claim_id, "leaseExpiresAt": expiry, "stage": stage,
        })
        return _claim_response(tx, row, project_repos)  # ty: ignore[invalid-argument-type]

    return write(ctx, claim)


def find_claim(tx: Context, issue_ref: str, token: str) -> sqlite3.Row:
    issue = get_issue(tx.db, issue_ref)
    claim = _claim_row(tx.db).execute("SELECT * FROM claims WHERE token = ?", (token,)).fetchone()
    if claim is None or claim["issue_id"] != issue["id"]:
        raise conflict("claim_unknown", f'No claim with this token exists for {issue["identifier"]}', {"reason": "unknown"})
    return claim


def find_scoped_claim(
    tx: Context, config: DispatchConfig, scope: QueueScope, issue_ref: str, token: str,
) -> tuple[sqlite3.Row, dict[str, str]]:
    """Resolve the current issue and claim scope inside the caller's write transaction."""
    issue = _scoped_lookup(get_issue, tx.db, issue_ref)
    project_repos = _project_repos(tx, config)
    if project_repos.get(issue["projectId"]) != scope.repo:
        raise _claim_unknown()
    claim = _claim_row(tx.db).execute(
        "SELECT * FROM claims WHERE issue_id = ? AND token = ? AND agent = ?",
        (issue["id"], token, scope.agent),
    ).fetchone()
    if claim is None:
        raise _claim_unknown()
    return claim, project_repos  # ty: ignore[invalid-explicit-return]


def assert_live(tx: Context, claim: sqlite3.Row) -> None:
    state, detail = claim["state"], claim["end_reason"]
    if state == "active":
        if claim["lease_expires_at"] <= iso_timestamp(tx.now()):
            state, detail = "expired", "Lease expired without a heartbeat"
        else:
            return
    message = f"This claim is {state}" + (f": {detail}" if detail else "")
    raise conflict(f"claim_{state}", message, {"reason": state, "detail": detail})


def _lease_expiry(tx: Context, duration: int) -> str:
    return iso_timestamp(tx.now().astimezone(UTC) + timedelta(seconds=duration))


def heartbeat(
    ctx: Context, config: DispatchConfig, scope: QueueScope, issue_ref: str, token: str,
    lease_seconds: int | None = None,
) -> dict:
    def renew(tx: Context) -> dict:
        claim, _ = find_scoped_claim(tx, config, scope, issue_ref, token)
        _assert_scoped_live(tx, claim)
        duration = claim["lease_seconds"] if lease_seconds is None else lease_seconds
        expiry = _lease_expiry(tx, duration)
        tx.db.execute("UPDATE claims SET lease_expires_at = ? WHERE id = ?", (expiry, claim["id"]))
        return {"claimId": claim["id"], "leaseExpiresAt": expiry}

    return write(ctx, renew)
