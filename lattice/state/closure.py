"""How work that gives up is left: closed with its whole ask, or parked when other work needs it."""

import sqlite3

from lattice.domain.graph import RESOLVED_STATUSES, WorkGraph

from .comments import insert_comment
from .issues import cancel_open, later_parts
from .park import CLOSED, STUCK
from .rows import get_issue, load_graph
from .workflow import Context, ask_tree


def _open_tree(tx: Context, rows: dict[str, sqlite3.Row], issue_id: str) -> list[str]:
    return [issue for issue in ask_tree(tx.db, issue_id) if rows[issue]["status"] not in RESOLVED_STATUSES]


def _needed(graph: WorkGraph, rows: dict[str, sqlite3.Row], tree: list[str]) -> bool:
    """Whether open work outside the tree waits for some of it. A canceled issue counts as resolved, so that work would run on output that never came."""
    return any(rows[dependent]["status"] not in RESOLVED_STATUSES and dependent not in tree
               for issue in tree for dependent in graph.dependents(issue))


def giving_up(tx: Context, issue_id: str, code: str) -> str:
    """The code a release that gives up is stored under. Only a whole ask that no other work waits for is closed: a part of one, or a
    prerequisite, waits as stuck and holds up what needs it alone. A stopped publish part is closed: the owner presses Publish again."""
    graph, rows = load_graph(tx.db)
    issue = rows[issue_id]
    if issue["publish_for"] is not None:
        return CLOSED
    return STUCK if code == STUCK or issue["parent_id"] is not None or _needed(graph, rows, _open_tree(tx, rows, issue_id)) else CLOSED


def close_failed(tx: Context, issue_id: str, reply: str) -> None:
    """The ask and its open tree go to canceled, with `reply` as its closure comment. A publish part takes the later parts of its ask along."""
    _, rows = load_graph(tx.db)
    cancel_open(tx, [*_open_tree(tx, rows, issue_id), *later_parts(tx, get_issue(tx.db, issue_id))])
    insert_comment(tx, issue_id, author_role="system", author="lattice", body=reply, kind="closure", notify_pm=False)
