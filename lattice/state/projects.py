"""Project reads and writes on the frozen SQLite workflow."""

from collections.abc import Callable
import json
import sqlite3
from typing import Any, NotRequired, TypedDict
from uuid import uuid4

from .errors import conflict, not_found
from .events import ISSUES_TOPIC, emit, iso_timestamp
from .rows import load_graph
from .workflow import Context, retire_from_queue, write

PROJECT_LOOKUP = """
SELECT id, key, name, description, color, execution_settings AS executionSettings,
       created_at AS createdAt, updated_at AS updatedAt
FROM projects WHERE id = ? OR key = ?
"""
_PROJECT_COLORS = ("#5e6ad2", "#26b5ce", "#4cb782", "#f2c94c", "#f2994a", "#eb5757", "#bb87fc")


class ProjectInput(TypedDict):
    name: str
    key: str
    description: NotRequired[str]
    color: NotRequired[str]
    executionSettings: NotRequired[str | None]


class ProjectUpdate(TypedDict, total=False):
    name: str
    description: str
    color: str
    executionSettings: str | None


def _decode_project(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    raw = data.pop("executionSettings", None)
    if isinstance(raw, str) and raw:
        try:
            data["executionSettings"] = json.loads(raw)
        except ValueError:
            pass
    return data


def get_project(db: sqlite3.Connection, ref: str) -> dict[str, Any]:
    cursor = db.cursor()
    cursor.row_factory = sqlite3.Row
    project = cursor.execute(PROJECT_LOOKUP, (ref, ref.upper())).fetchone()
    if project is None:
        raise not_found(f"Project {ref}")
    return _decode_project(project)


def list_projects(db: sqlite3.Connection) -> list[dict[str, Any]]:
    cursor = db.cursor()
    cursor.row_factory = sqlite3.Row
    return [_decode_project(row) for row in cursor.execute(
        """SELECT id, key, name, description, color, execution_settings AS executionSettings,
                  created_at AS createdAt, updated_at AS updatedAt
           FROM projects ORDER BY created_at""",
    )]


def create_project(ctx: Context, fields: ProjectInput) -> dict[str, str]:
    return write(ctx, lambda tx: insert_project(tx, fields))


def insert_project(tx: Context, fields: ProjectInput) -> dict[str, str]:
    """Create a project within the caller's write transaction."""
    key = fields["key"].upper()
    if tx.db.execute("SELECT 1 FROM projects WHERE key = ?", (key,)).fetchone():
        raise conflict("key_taken", f"Project key {key} is already in use")
    count, = tx.db.execute("SELECT COUNT(*) FROM projects").fetchone()
    now = iso_timestamp(tx.now())
    project_id = str(uuid4())
    description = fields.get("description")
    color = fields.get("color")
    tx.db.execute(
        """INSERT INTO projects (id, key, name, description, color, execution_settings, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (project_id, key, fields["name"], "" if description is None else description,
         _PROJECT_COLORS[count % len(_PROJECT_COLORS)] if color is None else color,
         fields.get("executionSettings"), now, now),
    )
    project = get_project(tx.db, project_id)
    emit(tx, ISSUES_TOPIC, project_id, "project.created", {"project": project})
    return project


def update_project(ctx: Context, ref: str, fields: ProjectUpdate) -> dict[str, Any]:
    def update(tx: Context) -> dict[str, Any]:
        project = get_project(tx.db, ref)
        project_id = project["id"]
        cur_exec = tx.db.execute("SELECT execution_settings FROM projects WHERE id = ?", (project_id,)).fetchone()[0]
        next_exec = fields["executionSettings"] if "executionSettings" in fields else cur_exec
        tx.db.execute(
            "UPDATE projects SET name = ?, description = ?, color = ?, execution_settings = ?, updated_at = ? WHERE id = ?",
            (fields.get("name", project["name"]), fields.get("description", project["description"]),
             fields.get("color", project["color"]), next_exec, iso_timestamp(tx.now()), project_id),
        )
        updated = get_project(tx.db, project_id)
        emit(tx, ISSUES_TOPIC, project_id, "project.updated", {"project": updated})
        return updated

    return write(ctx, update)


def delete_project(ctx: Context, ref: str, last: Callable[[dict[str, Any]], None]) -> None:
    """Delete a project and its issues; `last` is given the project just before the commit, and what it raises undoes the delete."""
    def delete(tx: Context) -> None:
        project = get_project(tx.db, ref)
        project_id, key = project["id"], project["key"]
        graph, issues = load_graph(tx.db)
        external_dependents = tx.db.execute(
            """SELECT DISTINCT d.issue_id AS id FROM dependencies d
               JOIN issues blocker ON blocker.id = d.depends_on_id
               JOIN issues dependent ON dependent.id = d.issue_id
               WHERE blocker.project_id = ? AND dependent.project_id <> ?""",
            (project_id, project_id),
        )
        unresolved = [graph.label(issue_id) for issue_id, in external_dependents if not graph.is_resolved(issue_id)]
        if unresolved:
            raise conflict(
                "has_dependents",
                f"Issues in other projects depend on {key}: {', '.join(unresolved)}",
                {"dependents": unresolved},
            )

        issue_ids = [issue_id for issue_id, issue in issues.items() if issue["project_id"] == project_id]
        retire_from_queue(tx, issue_ids)
        tx.db.execute("DELETE FROM projects WHERE id = ?", (project_id,))
        for issue_id in issue_ids:
            emit(tx, ISSUES_TOPIC, issue_id, "issue.deleted", {"issueId": issue_id, "identifier": graph.label(issue_id)})
        emit(tx, ISSUES_TOPIC, project_id, "project.deleted", {"projectId": project_id, "key": key})
        last(project)

    write(ctx, delete)
