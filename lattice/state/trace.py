"""Read the issue trace under one refreshed workspace snapshot."""

from collections import defaultdict
from datetime import UTC, datetime, timedelta
import json

from ..domain.scrub import scrub_all
from ..worker.prices import session_cost
from ..worker.scope import carried_scope
from ..worker.skills import MODES
from ..domain.timeline import assess_plan_timeline
from ..domain.trace_spans import build_span_tree, completeness, run_cost, run_tokens, sessions_of
from ..domain.waits import canceled_at, classify_waits, milliseconds
from .assignments import claim_repos
from .board import (
    STAGES, _park_reason, latest_pr, leaf_projection, parked_at, paused_stages, refreshed_snapshot,
)
from .dispatcher import dispatcher_status
from .events import iso_timestamp
from .issue_runs import read_runs
from .ownership import workflows
from .park import is_park, park_priority, parse_park_record
from .projects import get_project
from .publish import publish_card
from .result_json import MAX_RESULT_BYTES, iter_result_json
from .rows import get_issue, get_issues_by_id, load_graph
from .token_counts import model_name, priced_counts, session_counts
from .trace_story import (
    agent_words, answered_decisions, child_edges, classify_run, duration, live_check_ids, owner_wait, plan_summary, progress, proof_of, pull_number, run_said,
    scope_words, source_story,
)
from .work import _step
from .workflow import Context

_COUNTERS = ("input", "output", "cacheRead", "cacheCreation")
_SPAN_FIELDS = ("id", "parentId", "kind", "name", "program", "startMs", "endMs", "status",
                "inputTokens", "outputTokens", "cacheReadTokens", "cacheCreationTokens", "attrs")


def _cost(model: bytes | None, counts, turns) -> float | None:
    """A session's cost from its stored model label, four stored counts and turns: None when it cannot be priced."""
    return session_cost(model_name(model), dict(zip(_COUNTERS, priced_counts(model, counts), strict=True)), turns)


def _events(db, issue_id: str) -> list[dict]:
    return [{"seq": seq, "type": kind, "payload": payload, "createdAt": created}
            for seq, kind, payload, created in db.execute(
                """SELECT seq,type,payload,created_at FROM outbox WHERE key = ? OR
                    (key IN (SELECT value FROM json_each(?)) AND type IN ('stage.paused','stage.resumed'))
                   ORDER BY seq""",
                (issue_id, json.dumps(STAGES)),
            )]


def read_statuses(db, created_at: str, end_at: str) -> list[dict]:
    try:
        start = datetime.fromisoformat(created_at) - timedelta(seconds=1200)
        earliest = iso_timestamp(start if start.tzinfo else start.replace(tzinfo=UTC))
    except (ValueError, OverflowError):
        earliest = ""
    # The last report before the cut-off too: a worker that reported "paused" and exited long before the issue
    # existed is still the reign over its first wait.
    return [{"state": state, "since": since, "seenAt": seen, "intervalSeconds": interval}
            for state, since, seen, interval in db.execute(
                """SELECT state,since,seen_at,interval_seconds FROM dispatcher_status
                   WHERE since <= ? AND (seen_at >= ? OR id = (
                       SELECT id FROM dispatcher_status WHERE seen_at < ? ORDER BY seen_at DESC,id DESC LIMIT 1))
                   ORDER BY since,id""", (end_at, earliest, earliest),
            )]


def read_spans(db, issue_ids: list[str]) -> dict[str, list[dict]]:
    result = defaultdict(list)
    for claim_id, *fields, model, turns in db.execute(
        """WITH public_trace_spans AS (
               SELECT s.claim_id, replace(s.span_id, c.token, '[lease]') AS span_id,
                      replace(s.parent_id, c.token, '[lease]') AS parent_id,
                      s.kind, s.name, s.program, s.start_ms, s.end_ms, s.status,
                      s.input_tokens, s.output_tokens, s.cache_read_tokens, s.cache_creation_tokens,
                      CASE WHEN s.kind = 'session' AND length(CAST(s.attrs AS BLOB)) <= ?
                                AND json_valid(s.attrs) THEN
                           CASE WHEN NOT EXISTS (
                                     SELECT key FROM json_each(s.attrs)
                                      WHERE key IN ('model', 'subtype') GROUP BY key HAVING count(*) > 1
                                ) THEN CAST(json_remove(s.attrs,
                                     CASE WHEN c.token <> '' AND instr(CAST(json_extract(s.attrs, '$.model') AS BLOB),
                                                                      CAST(c.token AS BLOB)) > 0 THEN '$.model' ELSE '$[0]' END,
                                     CASE WHEN c.token <> '' AND instr(CAST(json_extract(s.attrs, '$.subtype') AS BLOB),
                                                                      CAST(c.token AS BLOB)) > 0 THEN '$.subtype' ELSE '$[0]' END
                                ) AS BLOB) END END AS attrs,
                      CASE WHEN json_valid(s.attrs) AND json_type(s.attrs, '$.model') = 'text' THEN CAST(json_extract(s.attrs, '$.model') AS BLOB) END AS model,
                      CASE WHEN json_valid(s.attrs) AND json_type(s.attrs, '$.turns') = 'integer' THEN json_extract(s.attrs, '$.turns') END AS turns
                 FROM run_spans s JOIN claims c ON c.id = s.claim_id
                WHERE c.issue_id IN (SELECT value FROM json_each(?)) AND s.start_ms IS NOT NULL
           )
           SELECT * FROM public_trace_spans ORDER BY claim_id, start_ms, span_id""",
        (MAX_RESULT_BYTES, json.dumps(issue_ids)),
    ):
        span = dict(zip(_SPAN_FIELDS, fields, strict=True))
        if span["kind"] == "session":
            stored = (span["inputTokens"], span["outputTokens"], span["cacheReadTokens"], span["cacheCreationTokens"])
            span["inputTokens"], span["outputTokens"], span["cacheReadTokens"], span["cacheCreationTokens"] = session_counts(model, stored)
            span["costUsd"] = _cost(model, stored, turns)
        result[claim_id].append(span)
    return result


def _cancellations(db, issue_ids: list[str]) -> dict[str, str | None]:
    events = defaultdict(list)
    for key, seq, kind, payload, created in db.execute(
        """SELECT key,seq,type,payload,created_at FROM outbox WHERE key IN (SELECT value FROM json_each(?))
           AND type IN ('issue.created','issue.updated') ORDER BY seq""", (json.dumps(issue_ids),),
    ):
        events[key].append({"seq": seq, "type": kind, "payload": payload, "createdAt": created})
    return {key: canceled_at(rows) for key, rows in events.items()}


def _tree_sessions(db, issue_ids: list[str]):
    """Each session of the tree's runs: its claim, stored model, four stored counts, and turns."""
    for claim_id, model, turns, *values in db.execute(
        """SELECT s.claim_id,CASE WHEN json_valid(s.attrs) AND json_type(s.attrs, '$.model') = 'text' THEN CAST(json_extract(s.attrs, '$.model') AS BLOB) END,
                  CASE WHEN json_valid(s.attrs) AND json_type(s.attrs, '$.turns') = 'integer' THEN json_extract(s.attrs, '$.turns') END,
                  s.input_tokens,s.output_tokens,s.cache_read_tokens,s.cache_creation_tokens
           FROM run_spans s JOIN claims c ON c.id=s.claim_id
           WHERE c.issue_id IN (SELECT value FROM json_each(?)) AND s.kind='session'""", (json.dumps(issue_ids),),
    ):
        yield claim_id, model, values, turns


def _tree_tokens(sessions) -> dict[str, int | None]:
    counts = {}
    for claim_id, model, stored, _ in sessions:
        values = session_counts(model, stored)
        total = counts.get(claim_id, 0)
        counts[claim_id] = total + sum(values) if total is not None and all(type(n) is int and n >= 0 for n in values) else None
    return counts


def _tree_cost(sessions) -> tuple[float | None, bool]:
    """The sum of the priced sessions (None when none is), and whether any session could not be priced."""
    costs = [_cost(model, stored, turns) for _, model, stored, turns in sessions]
    priced = [cost for cost in costs if cost is not None]
    return (round(sum(priced), 6) if priced else None), len(priced) < len(costs)


def _trace_run(run, spans, now, live):
    tree = build_span_tree(run, spans, now)
    sessions = sessions_of(tree) if tree is not None else []
    attrs = [session.get("attrs", {}) for session in sessions]
    turns = [row["turns"] for row in attrs if "turns" in row]
    keys = ("id", "stage", "agent", "state", "outcome", "nextStage", "claimedAt", "endedAt")
    return {**{key: run[key] for key in keys},
            "said": run_said(run),
            "durationMs": duration(run, now), "liveCheck": run["id"] in live, "view": classify_run(run),
            "completeness": completeness(run, spans), "tokens": run_tokens(tree), "costUsd": run_cost(tree),
            "turns": sum(turns) if turns else None,  # ty: ignore[no-matching-overload]
            "models": list(dict.fromkeys(row["model"] for row in attrs if "model" in row)), "spans": tree}


def _step_history(runs):
    # The shared step/leaf format takes newest-first runs with a serialized result.
    return [run | {
        "end_reason": run["endReason"], "ended_at": run["endedAt"], "next_stage": run["nextStage"],
        "result": "".join(iter_result_json(run["result"])),
    } for run in reversed(runs)]


def _park(issue, history):
    latest = history[0] if history else None
    if not parked_at(issue, latest):
        return None
    step = _step(latest, _park_reason(latest), history, latest_pr(history))
    record = parse_park_record(latest["result"])  # ty: ignore[not-subscriptable]
    questions = record["questions"] if record is not None and "answers" not in record else []
    return {"identifier": issue["identifier"], "title": issue["title"], "claimId": latest["id"],  # ty: ignore[not-subscriptable]
            "stage": latest["stage"], "step": step, "priority": park_priority(latest["code"], latest["stage"], latest["end_reason"]),  # ty: ignore[not-subscriptable]
            "questions": [{key: question[key] for key in ("q", "options", "recommendation")} for question in questions]}


def _part(issue):
    return {"identifier": issue["identifier"], "title": issue["title"]}


def _plan_timeline(runs: list[dict], today) -> dict | None:
    for run in reversed(runs):
        if run.get("stage") != "plan" or run.get("state") != "completed":
            continue
        res = run.get("result")
        if isinstance(res, dict) and isinstance(res.get("chunks"), list):
            return assess_plan_timeline(res["chunks"], today=today).as_dict()
        if isinstance(res, dict) and isinstance(res.get("scope"), dict):
            return assess_plan_timeline([], today=today).as_dict()
    return None


def _skill(issue: dict, runs: list[dict]) -> dict | None:
    """The mode the issue runs: what its newest completed plan run recorded of its route, else, for a published part, the mode its
    carried scope names (picked by Lattice); None for no mode ("none"), an unknown or a missing value."""
    plan = next((run for run in reversed(runs) if (run["stage"], run["state"]) == ("plan", "completed")), None)
    record = plan["result"] if plan else None
    if isinstance(record, dict) and "skill" in record:
        name, forced = record["skill"], record.get("skillForced")
        return {"name": name, "forced": forced} if name in MODES and type(forced) is bool else None
    scope = carried_scope(issue["description"]) if issue["origin"] == "publication" else None
    return {"name": scope.skill, "forced": False} if scope and scope.skill in MODES else None


def get_trace(ctx: Context, ref: str, *, refresh_leases: bool = True) -> dict:
    with refreshed_snapshot(ctx, refresh_leases=refresh_leases) as frozen:
        return _assemble(frozen, ref)


def _pull_links(db, tree_ids, named) -> dict[int, str | None]:
    """Each named pull request's link: only when every issue naming it, by its non-merge runs, was bound to one repository."""
    bound, votes, repos = claim_repos(db, tree_ids), {}, {}
    for item_id, number, run in named:
        found = votes.setdefault((number, item_id), set())
        if run["stage"] != "merge":  # a merge settles without a binding: the part's earlier runs say where the pull request is
            found.add(bound.get(run["id"]))
    for (number, _), found in votes.items():
        repos.setdefault(number, set()).update(found or {None})
    return {number: f"https://github.com/{found.pop()}/pull/{number}" if len(found) == 1 and None not in found else None
            for number, found in repos.items()}


def _assemble(ctx: Context, ref: str) -> dict:
    db = ctx.db
    now = ctx.now()
    now_at = iso_timestamp(now)
    now_ms = milliseconds(now_at)
    issue = get_issue(db, ref)
    issue_id = issue["id"]
    graph, graph_rows = load_graph(db)
    ancestors = graph.ancestors(issue_id)
    roots, groups = workflows(db, graph, graph_rows)
    ask = roots[issue_id]
    planned = set(graph.descendants(issue_id))
    # Verification is tied to the plan tree. The root chat also includes repairs and new prerequisites, each with its own tree.
    descendants = groups.get(issue_id, []) if ask == issue_id else planned
    sources = get_issues_by_id(db, [ask, *ancestors, *descendants])
    ordered = sorted((sources[item] for item in descendants), key=lambda item: item["number"])
    open_issues = [item for item in ordered if item["status"] != "canceled"]
    direct = set(graph.children(issue_id)) | {item["id"] for item in ordered if not item["parentId"]}
    tree = [issue, *ordered]
    tree_ids = [item["id"] for item in tree]
    histories = read_runs(db, tree_ids)
    runs = histories.get(issue_id, [])
    step_histories = {item_id: _step_history(history) for item_id, history in histories.items()}
    issue_history = step_histories.get(issue_id, [])
    spans = read_spans(db, [issue_id])
    events = _events(db, issue_id)
    resolved_at = issue["completedAt"] if issue["status"] == "done" else None
    if issue["status"] == "canceled":
        resolved_at = canceled_at(events)
    end_at = resolved_at or now_at
    timing = classify_waits(created_at=issue["createdAt"], end_at=end_at, current_stage=issue["stage"],
                            runs=runs, events=events, statuses=read_statuses(db, issue["createdAt"], end_at))

    live_checks = live_check_ids(runs)
    traced = [_trace_run(run, spans.get(run["id"], ()), now_ms, live_checks) for run in runs]
    measured = [run["tokens"] for run in traced if run["tokens"] is not None]
    totals = {key: sum(tokens[key] for tokens in measured) for key in _COUNTERS} if measured else None
    status = dispatcher_status(ctx)
    to_leaf = leaf_projection(graph, graph_rows, paused=paused_stages(db), live=status["liveness"] == "live")

    def leaf(item):
        value = to_leaf(item, step_histories.get(item["id"], ()), graph.readiness(item["id"]))
        value["claimId"] = item["claim"]["id"] if value["state"] == "running" and item["claim"] else None
        value["canceled"] = item["status"] == "canceled"
        if value["canceled"]:  # the board reads a canceled issue as queued; a trace row says it stopped
            value |= {"state": "blocked", "reason": {"class": "status", "label": "Canceled", "action": None}, "blockedBy": []}
        return value

    owner_park = _park(issue, issue_history)
    parks = [owner_park] if owner_park is not None else []
    for item in open_issues:
        if (park := _park(item, step_histories.get(item["id"], ()))) is not None:
            parks.append(park)

    canceled_ids = [item["id"] for item in ordered if item["status"] == "canceled"] if issue["status"] != "canceled" else []
    cuts = _cancellations(db, canceled_ids)
    tree_runs, story, decisions, run_parts, named = [], [], [], [], []
    waiting_on_owner = 0
    for item in tree:
        item_id = item["id"]
        part = None if item_id == issue_id else _part(item)
        history = histories.get(item_id, [])
        cut = (cuts.get(item_id) or item["updatedAt"]) if item_id in canceled_ids else None
        children = [graph_rows[child]["title"] for child in graph.children(item_id)]
        story.extend(source_story(item, part, children, history, cut, now_ms))
        waiting_on_owner += owner_wait(history, cut, end_at)
        decisions.extend(row | _part(item) for row in answered_decisions(history))
        tree_runs.extend(history)
        named.extend((item_id, number, run) for run in history if (number := pull_number(run)) is not None)
        if part and history:
            run_parts.append(part)
    if issue["status"] == "canceled" and resolved_at:
        story.append({"kind": "canceled", "at": resolved_at, "part": None})
    story.sort(key=lambda row: milliseconds(row["at"]) or 0)
    transcribed = {claim_id for (claim_id,) in db.execute(
        """SELECT DISTINCT claim_id FROM session_transcript
           WHERE kind IN ('assistant', 'truncated') AND claim_id IN (SELECT id FROM claims WHERE issue_id IN (SELECT value FROM json_each(?)))""",
        (json.dumps(tree_ids),))}
    said = agent_words(story, {None if item["id"] == issue_id else item["identifier"]: histories.get(item["id"], [])
                        for item in tree}, transcribed, issue["identifier"])
    decisions.sort(key=lambda row: milliseconds(row["answeredAt"]) or 0)
    parts = [item for item in open_issues if not graph.children(item["id"])] if descendants else [issue]
    sessions = list(_tree_sessions(db, tree_ids))
    token_counts = _tree_tokens(sessions)
    cost, cost_partial = _tree_cost(sessions)
    covered = [value for run in tree_runs if (value := token_counts.get(run["id"])) is not None]
    pulls = _pull_links(db, tree_ids, named)
    project = get_project(db, issue["projectId"])
    start_ms, end_ms = milliseconds(issue["createdAt"]), milliseconds(end_at)
    visible = {member: sources[child]["identifier"] for child in direct for member in (child, *graph.descendants(child))}
    edges, linked = child_edges(((item, blocker) for item in descendants for blocker in graph.blockers(item)), visible)
    plan = plan_summary(runs)
    # Which chunk of the current plan published each child, as the publishing plan claim recorded it.
    chunk_ids = dict(db.execute(
        "SELECT leaf, chunk FROM leaf_provenance WHERE plan_claim = ? AND leaf IN (SELECT value FROM json_each(?))",
        (plan["runId"] if plan else None, json.dumps(list(direct)))).fetchall()) if direct else {}
    changed_at = [milliseconds(sources[id_]["updatedAt"]) or 0 for id_ in planned]
    return {
        "issue": issue | {"resolvedAt": resolved_at},
        "park": owner_park["step"] if owner_park else None, "parkClaimId": owner_park["claimId"] if owner_park else None,
        "parks": parks, "decisions": decisions, "plan": scrub_all(plan), "edges": edges, "proof": scrub_all(proof_of(runs, changed_at, planned)),
        "timeline": _plan_timeline(runs, now.date()), "skill": _skill(issue, runs),
        "story": story, "said": said,
        "progress": progress(parts, histories, bool(descendants)), "waitingOnOwnerMs": waiting_on_owner,
        "effort": {"runs": len(tree_runs), "runMs": sum(duration(run, now_ms) for run in tree_runs),
                   "tokens": sum(covered), "covered": len(covered), "of": len(tree_runs),
                   "costUsd": cost, "costPartial": cost_partial},
        "prs": [{"number": number, "url": url} for number, url in sorted(pulls.items())],
        "runParts": run_parts, **scope_words(issue["description"]), "liveness": status["liveness"],
        "project": {key: project[key] for key in ("key", "name", "color")},
        "blockedBy": [graph.label(item) for item in graph.readiness(issue_id).blocker_ids],
        "ask": _part(sources[ask]) if ask != issue_id else None,
        "publish": publish_card(ctx, issue, project["name"]), "leaf": leaf(issue),
        "ancestors": [_part(sources[item]) for item in reversed(ancestors)],  # the ask first, the parent last
        "children": [leaf(item) | {"linked": linked[item["identifier"]], "chunkId": chunk_ids.get(item["id"])} for item in ordered if item["id"] in direct],
        "hasParts": bool(planned),
        "leaves": [leaf(item) for item in parts] if descendants else [],
        "ring": {"stage": issue["stage"], "state": "done" if issue["status"] == "done" else
                 "running" if issue["claim"] else "queued"},
        "pr": latest_pr(issue_history), "now": now_at,
        "leadTimeMs": max(0, end_ms - start_ms) if start_ms is not None and end_ms is not None else None,
        **timing, "neededOwner": max(sum(is_park(run["kind"], run["code"]) for run in runs),
                                    sum(row["class"] == "parked" for row in timing["waits"])),
        "tokens": totals, "tokenCoverage": {"covered": len(measured), "of": len(runs)}, "runs": traced,
        # `runs` is in clock order; the controller's latest claim is the last inserted, which a clock that stepped back moves.
        "latestRunId": max(runs, key=lambda run: run["seq"])["id"] if runs else None,
    }
