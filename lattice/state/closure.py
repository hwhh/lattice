"""Close an ask as failed: the ask, its open sub-issues and every open ask that depends on it, in the caller's transaction."""

import sqlite3

from lattice.domain.graph import RESOLVED_STATUSES, WorkGraph

from .comments import insert_comment
from .issues import cancel_open
from .rows import load_graph
from .workflow import Context


def _root(graph: WorkGraph, issue_id: str) -> str:
    ancestors = graph.ancestors(issue_id)
    return ancestors[-1] if ancestors else issue_id


def _open_tree(graph: WorkGraph, rows: dict[str, sqlite3.Row], root: str) -> list[str]:
    return [issue for issue in (root, *graph.descendants(root)) if rows[issue]["status"] not in RESOLVED_STATUSES]


def close_failed(tx: Context, issue_id: str, reply: str) -> None:
    """The ask holding `issue_id` and its open tree go to canceled, with `reply` as the ask's system closure comment. An ask is
    open work: a canceled one counts as resolved to whatever depends on it, which would then run on output that never came,
    so every open ask depending on a closed one, transitively, closes too, each with a reply naming the failed prerequisite."""
    graph, rows = load_graph(tx.db)
    root = _root(graph, issue_id)
    closed = {root: ""}  # each closed ask, with the identifier of the closed ask it waited on ("" for the failed one)
    pending = [root]
    while pending:
        ask = pending.pop()
        for member in _open_tree(graph, rows, ask):  # a completed member's output exists: what depends on it can run
            for dependent in graph.dependents(member):
                if rows[dependent]["status"] in RESOLVED_STATUSES:
                    continue
                if (dependent_ask := _root(graph, dependent)) not in closed:
                    closed[dependent_ask] = graph.label(ask)
                    pending.append(dependent_ask)
    cancel_open(tx, [issue for ask in closed for issue in _open_tree(graph, rows, ask)])
    for ask, prerequisite in closed.items():
        body = reply if not prerequisite else (
            f"Closed because {prerequisite}, which it depends on, was closed as failed, so it cannot run on that output. "
            "Follow up to try again.")
        insert_comment(tx, ask, author_role="system", author="lattice", body=body, kind="closure", notify_pm=False)
