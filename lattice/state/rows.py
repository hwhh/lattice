"""Issue snapshots and the ordered workspace projection used for readiness."""

import json
import re
import sqlite3

from lattice.domain.graph import Dependency, GraphIssue, WorkGraph

from .errors import not_found
from .ownership import OWNER_LINK

_IDENTIFIER = re.compile(r"([A-Za-z][A-Za-z0-9]*)-([0-9]+)")

_ISSUE_SELECT = """
SELECT i.id, i.project_id, i.parent_id, i.number, p.key AS project_key,
       i.title, i.description, i.status, i.priority, i.assignee, i.estimate_days,
       i.start_date, i.due_date, i.execution_settings, i.completed_at, i.created_at, i.updated_at,
       i.stage, i.origin, i.discovery_depth, i.filed_by, i.paused_at, i.publish_for, i.publish_head,
       c.id AS claim_id, c.agent AS claim_agent, c.claimed_at, c.lease_expires_at,
       (SELECT json_object('sourceIssueId', r.source_issue_id,
                           'sourceIdentifier', r.source_identifier, 'kind', r.kind)
        FROM discovery_reports r WHERE r.target_issue_id = i.id AND r.created = 1
        ORDER BY r.source_claim_id, r.ordinal LIMIT 1) AS discovery
FROM issues i
JOIN projects p ON p.id = i.project_id
LEFT JOIN claims c ON c.issue_id = i.id AND c.state = 'active'
WHERE i.id = COALESCE(?, (
    SELECT candidate.id FROM issues candidate
    JOIN projects project ON project.id = candidate.project_id
    WHERE project.key = ? AND candidate.number = ?
)) OR i.id IN (SELECT value FROM json_each(?))
"""


def get_issue(db: sqlite3.Connection, ref: str) -> dict:
    match = _IDENTIFIER.fullmatch(ref)
    # The reference binds a JavaScript Number, including when the digits exceed SQLite's integer range.
    lookup = (None, match[1].upper(), float(match[2])) if match else (ref, None, None)
    cursor = db.cursor()
    cursor.row_factory = sqlite3.Row
    row = cursor.execute(
        _ISSUE_SELECT,
        (*lookup, None),
    ).fetchone()
    if row is None:
        raise not_found(f"Issue {ref}")
    return _issue(row)


def closing_reply(db: sqlite3.Connection, issue_id: str) -> str | None:
    """The reply Lattice closed the issue with (its latest system closure comment), None when Lattice did not close it."""
    row = db.execute(
        "SELECT body FROM issue_comments WHERE issue_id = ? AND kind = 'closure' AND author_role = 'system' ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (issue_id,),
    ).fetchone()
    return row[0] if row else None


def get_issues_by_id(db: sqlite3.Connection, issue_ids: list[str]) -> dict[str, dict]:
    cursor = db.cursor()
    cursor.row_factory = sqlite3.Row
    return {row["id"]: _issue(row) for row in cursor.execute(
        _ISSUE_SELECT, (None, None, None, json.dumps(issue_ids)),
    )}


def _issue(row: sqlite3.Row) -> dict:
    issue = {
        "id": row["id"],
        "projectId": row["project_id"],
        "parentId": row["parent_id"],
        "number": row["number"],
        "identifier": f'{row["project_key"]}-{row["number"]}',
        "title": row["title"],
        "description": row["description"],
        "status": row["status"],
        "priority": row["priority"],
        "assignee": row["assignee"],
        "estimateDays": row["estimate_days"],
        "startDate": row["start_date"],
        "dueDate": row["due_date"],
        "completedAt": row["completed_at"],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
        "claim": None,
        "stage": row["stage"],
        "origin": row["origin"],
        "filedBy": row["filed_by"],
        "pausedAt": row["paused_at"],
        "publishFor": row["publish_for"],
        "publishHead": row["publish_head"],
        "discoveryDepth": row["discovery_depth"],
    }
    if all(row[key] for key in ("claim_id", "claim_agent", "claimed_at", "lease_expires_at")):
        issue["claim"] = {
            "id": row["claim_id"], "agent": row["claim_agent"],
            "claimedAt": row["claimed_at"], "leaseExpiresAt": row["lease_expires_at"],
        }
    if row["discovery"]:
        issue["discovery"] = json.loads(row["discovery"])
    if row["execution_settings"]:
        try:
            issue["executionSettings"] = json.loads(row["execution_settings"])
        except ValueError:
            pass
    return issue


def load_graph(db: sqlite3.Connection) -> tuple[WorkGraph, dict[str, sqlite3.Row]]:
    cursor = db.cursor()
    cursor.row_factory = sqlite3.Row
    rows = cursor.execute(
        f"""SELECT i.id, i.parent_id, i.status, p.key AS project_key, i.number,
                  i.project_id, i.title, i.priority, i.stage, i.ready_at,
                  i.assignee, i.due_date, i.created_at, i.paused_at, i.publish_for, {OWNER_LINK} AS repair_for,
                  CASE WHEN c.id <> '' AND c.agent <> '' AND c.claimed_at <> '' AND c.lease_expires_at <> ''
                       THEN c.agent END AS claimed_by,
                  CASE WHEN c.id <> '' AND c.agent <> '' AND c.claimed_at <> '' AND c.lease_expires_at <> ''
                       THEN c.lease_expires_at END AS lease_expires_at
           FROM issues i
           JOIN projects p ON p.id = i.project_id
           LEFT JOIN claims c ON c.issue_id = i.id AND c.state = 'active'
           ORDER BY i.project_id, i.number"""
    )
    issues = {row["id"]: row for row in rows}
    graph = WorkGraph(
        (GraphIssue(
            row["id"], row["parent_id"], row["status"],
            f'{row["project_key"]}-{row["number"]}', row["claimed_by"], row["paused_at"], row["repair_for"],
        ) for row in issues.values()),
        (Dependency(*row) for row in db.execute("SELECT issue_id, depends_on_id FROM dependencies")),
    )
    return graph, issues
