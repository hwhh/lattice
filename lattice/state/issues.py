"""Issue mutations on the frozen SQLite workflow."""

import json
from typing import Any, Literal, Required, TypedDict
from uuid import uuid4

from lattice.domain.graph import RESOLVED_STATUSES, Status

from .errors import conflict, invalid_request
from .events import ISSUES_TOPIC, emit, iso_timestamp
from .projects import get_project
from .rows import get_issue, load_graph
from .workflow import Context, ask_tree, emit_issue_updated, replan_dependents, retire_from_queue, return_to_todo, revoke_claim, write

MAX_DISCOVERY_DEPTH = 2
FiledBy = Literal["owner", "agent"]
_FIELD_UPDATES = {
    "title": "UPDATE issues SET title = ? WHERE id = ?",
    "description": "UPDATE issues SET description = ? WHERE id = ?",
    "priority": "UPDATE issues SET priority = ? WHERE id = ?",
    "assignee": "UPDATE issues SET assignee = ? WHERE id = ?",
    "estimateDays": "UPDATE issues SET estimate_days = ? WHERE id = ?",
    "startDate": "UPDATE issues SET start_date = ? WHERE id = ?",
    "dueDate": "UPDATE issues SET due_date = ? WHERE id = ?",
    "executionSettings": "UPDATE issues SET execution_settings = ? WHERE id = ?",
}


class IssueFields(TypedDict, total=False):
    title: str
    description: str
    status: Status
    priority: Literal[0, 1, 2, 3, 4]
    assignee: str | None
    estimateDays: float | None
    startDate: str | None
    dueDate: str | None
    executionSettings: dict[str, Any] | None


class CreateIssueInput(IssueFields, total=False):
    title: Required[str]  # ty: ignore[invalid-typed-dict-field]
    projectId: str
    parentId: str | None
    stage: Literal["plan", "build", "verify", "merge", "answer"] | None


class UpdateIssueInput(IssueFields, total=False):
    parentId: str | None


def create_issue(ctx: Context, fields: CreateIssueInput, filed_by: FiledBy = "agent") -> dict:
    return write(ctx, lambda tx: insert_issue(tx, fields, filed_by=filed_by))


def insert_issue(
    tx: Context,
    fields: CreateIssueInput,
    origin: Literal["ordinary", "publication"] = "ordinary",
    discovery_depth: int = 0,
    filed_by: FiledBy = "agent",
) -> dict:
    """Create an issue within the caller's write transaction. Only the owner's New request box passes owner."""
    parent_ref = fields.get("parentId")
    parent = get_issue(tx.db, parent_ref) if parent_ref else None
    project_ref = fields.get("projectId")
    if parent is None and not project_ref:
        raise invalid_request("Either projectId or parentId is required")
    project = get_project(tx.db, parent["projectId"] if project_ref is None else project_ref)  # ty: ignore[not-subscriptable]
    if parent is not None:
        _assert_parent_project(parent, project["id"])
    _assert_discovery_depth(discovery_depth)
    discovery_depth = max(discovery_depth, parent["discoveryDepth"] if parent else 0)
    _assert_date_order(fields.get("startDate"), fields.get("dueDate"))

    now = iso_timestamp(tx.now())
    number, = tx.db.execute(
        "UPDATE projects SET issue_seq = issue_seq + 1 WHERE id = ? RETURNING issue_seq", (project["id"],),
    ).fetchone()
    issue_id = str(uuid4())
    status = fields.get("status")
    if status is None:
        status = "todo"
    exec_raw = json.dumps(exec_cfg) if (exec_cfg := fields.get("executionSettings")) is not None else None
    tx.db.execute(
        """INSERT INTO issues (id, project_id, parent_id, number, title, description, status, priority,
                               assignee, estimate_days, start_date, due_date, execution_settings, completed_at,
                               created_at, updated_at, stage, origin, discovery_depth, filed_by)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (issue_id, project["id"], parent["id"] if parent else None, number, fields["title"],
         fields.get("description") or "", status, fields.get("priority") or 0, fields.get("assignee"),
         fields.get("estimateDays"), fields.get("startDate"), fields.get("dueDate"),
         exec_raw,
         now if status == "done" else None, now, now, fields.get("stage"), origin, discovery_depth, filed_by),
    )
    if status not in RESOLVED_STATUSES:
        _reopen_resolved_ancestors(tx, issue_id)
    issue = get_issue(tx.db, issue_id)
    emit(tx, ISSUES_TOPIC, issue_id, "issue.created", {"issue": issue})
    return issue


def update_issue(ctx: Context, ref: str, fields: UpdateIssueInput) -> dict:
    return write(ctx, lambda tx: update_issue_in_transaction(tx, ref, fields))


def update_issue_in_transaction(tx: Context, ref: str, fields: UpdateIssueInput) -> dict:
    issue = get_issue(tx.db, ref)
    next_fields = fields.copy()
    if parent_ref := next_fields.get("parentId"):
        next_fields["parentId"] = get_issue(tx.db, parent_ref)["id"]
    if "executionSettings" in next_fields and (skill := (issue.get("executionSettings") or {}).get("skill")):
        # only creation sets the forced skill, so an edit or clear of the sizing keeps it
        next_fields["executionSettings"] = (next_fields["executionSettings"] or {}) | {"skill": skill}
    changes = [field for field in next_fields if next_fields[field] != issue.get(field)]  # ty: ignore[non-literal-typed-dict-key]
    if not changes:
        return issue

    _assert_date_order(next_fields.get("startDate", issue["startDate"]), next_fields.get("dueDate", issue["dueDate"]))
    if ("title" in changes or "description" in changes) and tx.db.execute(
        "SELECT 1 FROM claims WHERE issue_id = ? AND stage = 'plan' AND state = 'active'", (issue["id"],),
    ).fetchone():
        revoke_claim(tx, issue["id"], "Planning input changed")
        if "status" not in changes:
            return_to_todo(tx, issue["id"])
    if "parentId" in changes:
        _reparent(tx, issue, next_fields["parentId"])
    if "status" in changes:
        _change_status(tx, issue, next_fields["status"])

    for field in changes:
        if field in _FIELD_UPDATES:
            val = next_fields[field]  # ty: ignore[non-literal-typed-dict-key]
            bound = json.dumps(val) if field == "executionSettings" and val is not None else val
            tx.db.execute(_FIELD_UPDATES[field], (bound, issue["id"]))
    tx.db.execute("UPDATE issues SET updated_at = ? WHERE id = ?", (iso_timestamp(tx.now()), issue["id"]))
    updated = get_issue(tx.db, issue["id"])
    emit(tx, ISSUES_TOPIC, issue["id"], "issue.updated", {"issue": updated, "changes": changes})
    return updated


def _change_status(tx: Context, issue: dict, status: Status) -> None:
    if status == "canceled" and issue["status"] == "done":
        raise conflict("issue_resolved", f'{issue["identifier"]} is done and cannot be canceled')
    graph, issues = load_graph(tx.db)
    open_descendants = [
        child for child in graph.descendants(issue["id"]) if issues[child]["status"] not in RESOLVED_STATUSES
    ]
    if status == "done" and open_descendants:
        labels = [graph.label(child) for child in open_descendants]
        raise conflict(
            "unresolved_sub_issues",
            f'{issue["identifier"]} has unresolved sub-issues: {", ".join(labels)}',
            {"subIssues": labels},
        )
    canceled = [member for member in ask_tree(tx.db, issue["id"]) if member != issue["id"] and issues[member]["status"] not in RESOLVED_STATUSES]
    if status == "canceled" and (stuck := replan_dependents(tx, graph, [issue["id"], *canceled])):
        raise conflict("dependent_not_replannable", stuck[0], {"reasons": stuck})
    now = iso_timestamp(tx.now())
    _set_status(tx, issue["id"], status, now)
    if status == "canceled":
        for child in [*canceled, *later_parts(tx, issue)]:
            _set_status(tx, child, "canceled", now)
            emit_issue_updated(tx, child, ["status"])
    if issue["status"] in RESOLVED_STATUSES and status not in RESOLVED_STATUSES:
        _reopen_resolved_ancestors(tx, issue["id"])


def later_parts(tx: Context, issue: dict) -> list[str]:
    """The open publish parts of the same ask that follow `issue` when it is a part. A canceled issue counts as resolved to what depends on it, so a
    part left open would merge its repo though the one before it never was."""
    if issue["publishFor"] is None:
        return []
    rows = tx.db.execute(
        "SELECT id FROM issues WHERE publish_for = ? AND number > ? AND status NOT IN ('done', 'canceled') ORDER BY number",
        (issue["publishFor"], issue["number"]),
    )
    return [row[0] for row in rows]


def cancel_open(tx: Context, issue_ids: list[str]) -> None:
    """Cancel each open issue of `issue_ids`, revoking its claim. The caller names the whole set and has checked that no other
    open work depends on it, so there are no dependents left to send back to planning."""
    now = iso_timestamp(tx.now())
    for issue_id in issue_ids:
        _set_status(tx, issue_id, "canceled", now)
        emit_issue_updated(tx, issue_id, ["status"])


def _set_status(tx: Context, issue_id: str, status: Status, now: str) -> None:
    if status != "in_progress":
        revoke_claim(tx, issue_id, f"Status changed to {status}")
    tx.db.execute(
        """UPDATE issues SET status = ?, updated_at = ?,
                  completed_at = CASE WHEN ? = 'done' THEN COALESCE(completed_at, ?) ELSE NULL END,
                  paused_at = CASE WHEN ? IN ('done', 'canceled') THEN NULL ELSE paused_at END
           WHERE id = ?""",
        (status, now, status, now, status, issue_id),
    )


def _reopen_resolved_ancestors(tx: Context, issue_id: str) -> None:
    graph, issues = load_graph(tx.db)
    now = iso_timestamp(tx.now())
    for ancestor in graph.ancestors(issue_id):
        if issues[ancestor]["status"] in RESOLVED_STATUSES:
            _set_status(tx, ancestor, "todo", now)
            emit_issue_updated(tx, ancestor, ["status"])


def _assert_parent_project(parent: dict, project_id: str) -> None:
    if parent["projectId"] != project_id:
        raise conflict("project_mismatch", f"Sub-issues must belong to the parent's project ({parent['identifier']})")


def _revoke_verifies_above(tx: Context, issue_id: str, reason: str) -> None:
    """A verify claimed on `issue_id` or above it chose what to check from a tree that has since changed."""
    graph, _ = load_graph(tx.db)
    for above in (issue_id, *graph.ancestors(issue_id)):
        if tx.db.execute("SELECT 1 FROM claims WHERE issue_id = ? AND stage = 'verify' AND state = 'active'", (above,)).fetchone():
            revoke_claim(tx, above, reason)
            return_to_todo(tx, above)


def _reparent(tx: Context, issue: dict, parent_ref: str | None) -> None:
    if issue["parentId"]:
        _revoke_verifies_above(tx, issue["parentId"], "Sub-issue removed")
    if parent_ref is None:
        tx.db.execute("UPDATE issues SET parent_id = NULL WHERE id = ?", (issue["id"],))
        return
    parent = get_issue(tx.db, parent_ref)
    _assert_parent_project(parent, issue["projectId"])
    graph, _ = load_graph(tx.db)
    if parent["id"] == issue["id"] or parent["id"] in graph.descendants(issue["id"]):
        raise conflict(
            "hierarchy_cycle",
            f'{parent["identifier"]} is {issue["identifier"]} or one of its sub-issues',
        )
    tx.db.execute("UPDATE issues SET parent_id = ? WHERE id = ?", (parent["id"], issue["id"]))
    assert_acyclic(tx)
    raise_discovery_depth(tx, issue["id"], parent["discoveryDepth"])
    _revoke_verifies_above(tx, parent["id"], "Sub-issue attached")
    if not graph.is_resolved(issue["id"]):
        _reopen_resolved_ancestors(tx, issue["id"])


def _assert_discovery_depth(depth: int) -> None:
    if type(depth) not in (int, float) or not 0 <= depth <= MAX_DISCOVERY_DEPTH or depth != int(depth):
        raise conflict("discovery_depth_cap", f"Discovery depth must be at most {MAX_DISCOVERY_DEPTH}")


def raise_discovery_depth(tx: Context, issue_id: str, depth: int) -> None:
    """Reuse and reparenting preserve the greatest discovery depth throughout the subtree."""
    _assert_discovery_depth(depth)
    graph, _ = load_graph(tx.db)
    now = iso_timestamp(tx.now())
    for child in [issue_id, *graph.descendants(issue_id)]:
        if tx.db.execute(
            "UPDATE issues SET discovery_depth = ?, updated_at = ? WHERE id = ? AND discovery_depth < ?",
            (depth, now, child, depth),
        ).rowcount:
            emit_issue_updated(tx, child, ["discoveryDepth"])


def assert_acyclic(tx: Context) -> None:
    graph, _ = load_graph(tx.db)
    if cycle := graph.find_cycle():
        labels = [graph.label(issue_id) for issue_id in cycle]
        raise conflict("dependency_cycle", f'This would create a dependency cycle: {" → ".join(labels)}', {"cycle": labels})


def delete_issue(ctx: Context, ref: str) -> None:
    def delete(tx: Context) -> None:
        issue = get_issue(tx.db, ref)
        graph, _ = load_graph(tx.db)
        subtree = dict.fromkeys([issue["id"], *graph.descendants(issue["id"])])
        dependents = dict.fromkeys(
            dependent for issue_id in subtree for dependent in graph.dependents(issue_id)
            if dependent not in subtree and not graph.is_resolved(dependent)
        )
        if dependents:
            labels = [graph.label(dependent) for dependent in dependents]
            raise conflict(
                "has_dependents",
                f'Other issues depend on {issue["identifier"]}: {", ".join(labels)}. '
                "Remove those dependencies or cancel the issue instead.",
                {"dependents": labels},
            )
        if issue["parentId"]:
            _revoke_verifies_above(tx, issue["parentId"], "Sub-issue removed")
        retire_from_queue(tx, subtree)
        tx.db.execute("DELETE FROM issues WHERE id = ?", (issue["id"],))
        for issue_id in subtree:
            emit(tx, ISSUES_TOPIC, issue_id, "issue.deleted", {"issueId": issue_id, "identifier": graph.label(issue_id)})

    write(ctx, delete)


def _assert_date_order(start_date: str | None, due_date: str | None) -> None:
    if start_date and due_date and start_date > due_date:
        raise invalid_request("startDate must be on or before dueDate")
