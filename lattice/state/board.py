"""Project graph, issue and work-card projections for the browser board."""

from collections import defaultdict
from contextlib import contextmanager
from dataclasses import replace
from itertools import islice
import json
import re
import sqlite3
from unicodedata import iter_graphemes

from lattice.domain.merged import is_merge

from .dispatcher import dispatcher_report, report_is_live
from .park import _TRIM, CLOSED, is_park, park_remedy, parse_park_record
from .projects import get_project
from .queue import _rank
from .result_json import MAX_RESULT_BYTES
from .ownership import workflows
from .rows import closing_reply, get_issues_by_id, load_graph
from .workflow import Context, refresh

_VERBS = {"plan": "planning", "build": "building", "verify": "verifying", "merge": "merging",
          "answer": "answering", "close": "closing"}
STAGES = tuple(stage for stage in _VERBS if stage != "close")
_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_SPACE = re.compile(r"[\x00-\x1f\x7f-\x9f" + re.escape(_TRIM) + "]+")


def _clean(text: str, limit: int = 120) -> str:
    line = _SPACE.sub(" ", _ANSI.sub("", text)).strip(" ")
    return "".join(map(str, islice(iter_graphemes(line), limit)))


def _park_reason(run) -> dict:
    if run["code"] == CLOSED:  # a closure is an outcome with a reply, never a question to answer
        return {"class": "closed", "label": "Closed as failed", "action": None}
    label, action, question = park_remedy(run["code"], parse_park_record(run["result"]), run["end_reason"])
    if label is None:
        label = _clean(run["end_reason"] or "") or "parked"
    question = _clean(question, 200) if question is not None else None
    return {"class": "needs-you", "label": _clean(f"Needs you · {label}"), "action": action,
            **({"question": question} if question else {})}


def _ordinal(position: int) -> str:
    if position == 1:
        return "next"
    suffix = "th" if 11 <= position % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(position % 10, "th")
    return f"{position}{suffix}"


def _status(label: str) -> dict:
    return {"class": "status", "label": label, "action": None}


def hold_label(reason: str | None) -> str:
    """A usage limit, or what else held the claim: the reason says which."""
    return "Usage hold" if not reason or reason.startswith("usage") else f"Waiting · {reason}"


def _queued(issue, latest, positions) -> dict:
    """Why no worker has taken an issue that is ready: what held its last claim, but for a usage limit, which the team's own state says, or its place in line."""
    stage = issue["stage"]
    if latest is not None and latest["kind"] == "usage" and (held := hold_label(latest["end_reason"])) != "Usage hold":
        return {"class": "usage-hold", "label": _clean(held), "action": None}
    if stage and issue["id"] in positions:
        return _status(f"Queued · {_ordinal(positions[issue['id']])} for {stage}")
    return _status("Queued" if stage else "Queued · not staged")


def _leaf_state(issue, graph, readiness, history, parked, live, paused, positions):
    stage = issue["stage"]
    latest = history[0] if history else None
    if issue["status"] == "done":
        return "done", _status("Merged" if any(map(merged_run, history)) else "Done")
    if readiness.state == "paused":
        return "paused", _status(readiness.reasons[0])
    if issue["claim"]:
        return "running", _status(f"Agent working · {_VERBS.get(stage, 'working')}" if live
                                  else "Claimed · controller not reporting")
    if parked:
        return "needs-you", _park_reason(latest)
    if issue["status"] == "backlog":
        return "queued", _status("In backlog")
    if readiness.state == "waiting_on_children":
        count = sum(not graph.is_resolved(child) for child in graph.children(issue["id"]))
        noun = "sub-issue" if count == 1 else "sub-issues"
        return "blocked", _status(f"Waiting on {count} {noun}")
    if readiness.blocker_ids:
        return "blocked", _status(f"Blocked by {', '.join(map(graph.label, readiness.blocker_ids))}")
    if stage in paused:
        return "paused", _status(f"{stage.capitalize()} stage paused")
    return "queued", _queued(issue, latest, positions)


def result_object(stored: str | None) -> dict:
    if not stored:
        return {}
    try:
        value = json.loads(stored)
    except (ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _result_pr(stored: str | None) -> int | None:
    value = result_object(stored)
    context = value.get("context")
    for pr in (value.get("pr"), context.get("pr") if isinstance(context, dict) else None):
        if type(pr) in (int, float) and 1 <= pr <= 2**53 - 1 and pr % 1 == 0:  # ty: ignore[unsupported-operator]
            return int(pr)  # ty: ignore[invalid-argument-type]
    return None


def merged_run(run) -> bool:
    return is_merge(run["stage"], run["state"], result_object(run["result"]))


def history_by_issue(db, issue_ids: list[str]) -> dict[str, list[sqlite3.Row]]:
    cursor = db.cursor()
    cursor.row_factory = sqlite3.Row
    history = defaultdict(list)
    for run in cursor.execute(
        """SELECT id,issue_id,stage,state,kind,code,outcome,next_stage,end_reason,ended_at,
                  CASE WHEN length(CAST(result AS BLOB)) <= ? THEN result END AS result
           FROM claims WHERE issue_id IN (SELECT value FROM json_each(?))
           ORDER BY claimed_at DESC,rowid DESC""",
        (MAX_RESULT_BYTES, json.dumps(issue_ids)),
    ):
        history[run["issue_id"]].append(run)
    return history


def latest_pr(history) -> int | None:
    return next((pr for run in history if (pr := _result_pr(run["result"])) is not None), None)


def parked_at(issue, latest) -> bool:
    return issue["status"] == "backlog" and latest is not None and is_park(latest["kind"], latest["code"])


def leaf_projection(graph, graph_rows, *, paused, live):
    positions = {}
    for stage in STAGES:
        ranked = sorted((row for row in graph_rows.values()
                         if row["stage"] == stage and graph.readiness(row["id"]).state == "ready"),
                        key=lambda row: _rank(graph, row))
        positions.update((row["id"], index) for index, row in enumerate(ranked, 1))

    def to_leaf(issue, history, readiness) -> dict:
        latest = history[0] if history else None
        parked = parked_at(issue, latest)
        state, reason = _leaf_state(issue, graph, readiness, history, parked, live, paused, positions)
        if state == "running":
            since = issue["claim"]["claimedAt"]
        elif state == "done":
            since = issue["completedAt"] or issue["updatedAt"]
        else:
            since = (latest["ended_at"] if latest is not None else None) or issue["createdAt"]
        reworks = sum(
            run["state"] == "completed" and run["stage"] in STAGES and run["next_stage"] in STAGES
            and STAGES.index(run["next_stage"]) < STAGES.index(run["stage"]) and run["next_stage"] != "verify"
            for run in history
        )
        return {
            "identifier": issue["identifier"], "title": issue["title"], "stage": issue["stage"],
            "state": state, "reason": reason, "pr": latest_pr(history), "since": since, "reworks": reworks,
            "blockedBy": [] if state == "done" else list(map(graph.label, readiness.blocker_ids)),
        }

    return to_leaf


def paused_stages(db) -> set[str]:
    return {stage for stage, in db.execute("SELECT name FROM stages WHERE paused=1") if stage in STAGES}


def _closed(db, issue, history) -> str | None:
    """How a canceled ask that went to agents ended: "failed" when Lattice closed it, else "stopped"; None for any other issue."""
    if issue["status"] != "canceled" or issue["parentId"] is not None or issue["publishFor"] is not None or not history:
        return None
    return "failed" if closing_reply(db, issue["id"]) is not None else "stopped"


def _board(ctx: Context, ref: str) -> dict:
    db = ctx.db
    project = get_project(db, ref)
    graph, graph_rows = load_graph(db)
    roots, _ = workflows(db, graph, graph_rows)
    inside = [row["id"] for row in graph_rows.values() if row["project_id"] == project["id"]]
    members = set(inside)
    linked = [{"issueId": source, "dependsOnId": target} for source, target
              in db.execute("SELECT issue_id,depends_on_id FROM dependencies")
              if source in members or target in members]
    external = list(dict.fromkeys(
        identifier for edge in linked for identifier in edge.values() if identifier not in members
    ))
    shown = inside + external
    issues = get_issues_by_id(db, shown)
    histories = history_by_issue(db, shown)
    leaf_for = leaf_projection(graph, graph_rows, paused=paused_stages(db),
                               live=report_is_live(dispatcher_report(db), ctx.now()))

    def view(issue_id: str) -> dict:
        issue = issues[issue_id]
        readiness = graph.readiness(issue_id)
        history = histories.get(issue_id, ())
        parked = parked_at(issue, history[0] if history else None)
        leaf = None
        if issue["status"] != "canceled":
            full_leaf = leaf_for(issue, history, readiness)
            leaf = {key: full_leaf[key] for key in ("state", "stage", "reason", "pr", "blockedBy")}
            leaf["claimed"] = bool(history)
        return {**issue, "askId": roots[issue_id], "readiness": {"state": readiness.state, "reasons": readiness.reasons,
                                      "blockerIds": readiness.blocker_ids}, "parked": parked, "leaf": leaf,
                "closed": _closed(db, issue, history)}

    return {"project": project, "issues": [view(issue_id) for issue_id in inside],
            "external": [view(issue_id) for issue_id in external], "dependencies": linked}


@contextmanager
def refreshed_snapshot(ctx: Context, *, refresh_leases: bool = True):
    """Read a coherent snapshot, with legacy lease housekeeping for browser reads."""
    now = ctx.now()
    frozen = replace(ctx, now=lambda: now)
    if refresh_leases:
        refresh(frozen)
    ctx.db.execute("BEGIN")
    try:
        yield frozen
    finally:
        ctx.db.execute("ROLLBACK")


def get_board(ctx: Context, ref: str) -> dict:
    with refreshed_snapshot(ctx) as frozen:
        return _board(frozen, ref)
