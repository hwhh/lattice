"""Close an ask as failed: the ask, its open sub-issues and every open ask that depends on it, in the caller's transaction."""

import json
import sqlite3

from lattice.domain.graph import RESOLVED_STATUSES, WorkGraph
from lattice.domain.scrub import named

from .comments import insert_comment
from .issues import cancel_open
from .rows import load_graph
from .ownership import LIVE_CHECK_FAILED
from .workflow import Context, ask_tree


def _root(graph: WorkGraph, issue_id: str) -> str:
    ancestors = graph.ancestors(issue_id)
    return ancestors[-1] if ancestors else issue_id


def _open_tree(tx: Context, rows: dict[str, sqlite3.Row], root: str) -> list[str]:
    return [issue for issue in ask_tree(tx.db, root) if rows[issue]["status"] not in RESOLVED_STATUSES]


def _failed_check(tx: Context, dependent: str, prerequisite: str) -> str:
    """The reply stored with the failed live check of `dependent` that filed `prerequisite` as its repair, else "": the merged
    change is still on the base branch, which the closed repair's own words do not say."""
    row = tx.db.execute(
        """SELECT c.result FROM discovery_reports d JOIN claims c ON c.id = d.source_claim_id
           WHERE d.source_issue_id = ? AND d.target_issue_id = ? AND c.kind = 'blocked' AND c.end_reason = ?
           ORDER BY c.rowid DESC LIMIT 1""", (dependent, prerequisite, LIVE_CHECK_FAILED),
    ).fetchone()
    return json.loads(row[0])["blocked"]["reply"] if row else ""


def close_failed(tx: Context, issue_id: str, reply: str) -> None:
    """The ask holding `issue_id` and its open tree go to canceled, with `reply` as the ask's system closure comment. An ask is
    open work: a canceled one counts as resolved to whatever depends on it, which would then run on output that never came,
    so every open ask depending on a closed one, transitively, closes too, each with a reply naming the failed prerequisite."""
    graph, rows = load_graph(tx.db)
    root = _root(graph, issue_id)
    # each closed ask, with the name of the closed ask it waited on ("" for the failed one) and, when its own failed live
    # check filed that ask as its repair, that check's reply
    closed = {root: ("", "")}
    pending = [root]
    while pending:
        ask = pending.pop()
        for member in _open_tree(tx, rows, ask):  # a completed member's output exists: what depends on it can run
            for dependent in graph.dependents(member):
                if rows[dependent]["status"] in RESOLVED_STATUSES:
                    continue
                if (dependent_ask := _root(graph, dependent)) not in closed:
                    closed[dependent_ask] = (named(rows[ask]["title"]), _failed_check(tx, dependent, member))
                    pending.append(dependent_ask)
    cancel_open(tx, list(dict.fromkeys(issue for ask in closed for issue in _open_tree(tx, rows, ask))))  # a repair is in its own tree and its ask's
    for ask, (prerequisite, failed_check) in closed.items():
        body = reply if not prerequisite else (
            f"{failed_check}\n\n" if failed_check else "") + (
            f"Closed because {prerequisite}, which it depends on, was closed as failed, so it cannot run on that output. "
            "Follow up to try again.")
        insert_comment(tx, ask, author_role="system", author="lattice", body=body, kind="closure", notify_pm=False)
