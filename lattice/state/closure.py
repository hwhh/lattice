"""How work that gives up is left: closed as failed when it is a whole ask nothing waits for, else stuck while the rest of its ask runs on."""

from collections.abc import Collection
import sqlite3

from lattice.domain.graph import RESOLVED_STATUSES, WorkGraph
from lattice.domain.scrub import one_line
from lattice.worker.ladder import PREREQUISITE_REFUSED

from .comments import insert_comment
from .discovery import repair_source
from .events import sqlite_text
from .issues import cancel_open, later_parts
from .park import CLOSED, STUCK
from .rows import get_issue, load_graph
from .workflow import Context, ask_tree, delete_dependency


def _open_tree(tx: Context, rows: dict[str, sqlite3.Row], issue_id: str) -> list[str]:
    return [issue for issue in ask_tree(tx.db, issue_id) if rows[issue]["status"] not in RESOLVED_STATUSES]


def _needed(graph: WorkGraph, rows: dict[str, sqlite3.Row], tree: list[str], told: Collection[str]) -> bool:
    """Whether open work outside the tree waits for some of it, but for the issues `told` that it is not coming. A canceled issue counts as
    resolved, so any other work would run on output that never came."""
    return any(rows[dependent]["status"] not in RESOLVED_STATUSES and dependent not in tree and dependent not in told
               for issue in tree for dependent in graph.dependents(issue))


def _reporters(tx: Context, issue_id: str) -> dict[str, str]:
    """The issues whose build reported this one as the prerequisite they need, with the claim that did; none for an issue the owner filed."""
    return dict(tx.db.execute(
        """SELECT d.source_issue_id, d.source_claim_id FROM discovery_reports d JOIN claims c ON c.id = d.source_claim_id
           WHERE d.target_issue_id = ? AND d.kind = 'blocker' AND c.kind = 'blocked'
             AND EXISTS (SELECT 1 FROM discovery_reports f WHERE f.target_issue_id = d.target_issue_id AND f.kind = 'blocker' AND f.created = 1)
           ORDER BY c.rowid""", (issue_id,)))


def giving_up(tx: Context, issue_id: str, code: str) -> str:
    """The code a release that gives up is stored under. Only a whole ask that no other work waits for is closed: a part of one, or a
    prerequisite, waits as stuck and holds up what needs it alone. A stopped publish part is closed: the owner presses Publish again. So is a
    repair, whatever stopped it: the live check that filed it runs again and files the next one, or asks the owner. A prerequisite Lattice refuses
    whole is closed when only the builds that reported it wait for it: they run again, told why."""
    graph, rows = load_graph(tx.db)
    issue, checked = rows[issue_id], repair_source(tx.db, issue_id)
    if issue["publish_for"] is not None:
        return STUCK if _needed(graph, rows, [issue_id, *later_parts(tx, get_issue(tx.db, issue_id))], ()) else CLOSED
    told = {*([checked] if checked else ()), *(_reporters(tx, issue_id) if code == CLOSED else ())}
    if issue["parent_id"] is not None or _needed(graph, rows, _open_tree(tx, rows, issue_id), told):
        return STUCK
    return CLOSED if checked is not None else code


def close_failed(tx: Context, issue_id: str, reply: str) -> None:
    """The issue `giving_up` closed (a whole ask, a stopped publish part, a repair or a refused prerequisite) and its open tree go to canceled,
    with `reply` as its closure comment. A publish part takes the later parts of its ask along. The builds
    that reported it as a prerequisite no longer wait: each of those runs becomes a failed one with `reply` as its reason, which the next is told."""
    _, rows = load_graph(tx.db)
    for reporter, claim_id in _reporters(tx, issue_id).items():
        delete_dependency(tx, get_issue(tx.db, reporter), get_issue(tx.db, issue_id))
        tx.db.execute("UPDATE claims SET kind = 'retry', code = NULL, end_reason = ? WHERE id = ?",
                      (sqlite_text(f"{PREREQUISITE_REFUSED}; Lattice said: {one_line(reply, 800)}"), claim_id))
    cancel_open(tx, [*_open_tree(tx, rows, issue_id), *later_parts(tx, get_issue(tx.db, issue_id))])
    insert_comment(tx, issue_id, author_role="system", author="lattice", body=reply, kind="closure", notify_pm=False)
