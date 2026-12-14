"""Dependency edits and duplicate cancellation in the frozen write workflow."""

from lattice.domain.graph import RESOLVED_STATUSES
from lattice.domain.scrub import named

from .errors import DomainError, conflict
from .events import iso_timestamp
from .issues import assert_acyclic, update_issue_in_transaction
from .rows import get_issue, load_graph
from .workflow import Context, delete_dependency, emit_dependency, write

# ECMAScript WhiteSpace and LineTerminator code points used by String.trimEnd().
_TRIM_END = "\u0009\u000a\u000b\u000c\u000d\u0020\u00a0\u1680" + (
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000\ufeff"
)


def insert_dependency(tx: Context, ref: str, depends_on_ref: str) -> dict:
    """Insert one edge within a write. The caller checks the graph before committing."""
    issue = get_issue(tx.db, ref)
    blocker = get_issue(tx.db, depends_on_ref)
    if issue["id"] == blocker["id"]:
        raise conflict("dependency_cycle", "An issue cannot depend on itself")
    inserted = tx.db.execute(
        "INSERT OR IGNORE INTO dependencies (issue_id, depends_on_id, created_at) VALUES (?, ?, ?)",
        (issue["id"], blocker["id"], iso_timestamp(tx.now())),
    ).rowcount > 0
    if inserted:
        emit_dependency(tx, "dependency.added", issue, blocker)
    return {"issueId": issue["id"], "dependsOnId": blocker["id"], "inserted": inserted}


def add_dependency(ctx: Context, ref: str, depends_on_ref: str) -> dict:
    def add(tx: Context) -> dict:
        edge = insert_dependency(tx, ref, depends_on_ref)
        if edge.pop("inserted"):
            assert_acyclic(tx)
        return edge

    return write(ctx, add)


def remove_dependency(ctx: Context, ref: str, depends_on_ref: str) -> None:
    def remove(tx: Context) -> None:
        issue = get_issue(tx.db, ref)
        blocker = get_issue(tx.db, depends_on_ref)
        delete_dependency(tx, issue, blocker)

    write(ctx, remove)


def mark_duplicate(ctx: Context, ref: str, duplicate_of_ref: str) -> dict:
    def mark(tx: Context) -> dict:
        issue = get_issue(tx.db, ref)
        original = get_issue(tx.db, duplicate_of_ref)
        graph, _ = load_graph(tx.db)
        issue_id, label = issue["id"], issue["identifier"]
        original_id, original_label = original["id"], original["identifier"]

        def not_duplicable(reason: str) -> DomainError:
            return conflict("not_duplicable", f"{label} cannot be marked a duplicate of {original_label}: {reason}")

        if issue_id == original_id:
            raise not_duplicable("they are the same issue")
        if issue["status"] in RESOLVED_STATUSES:
            raise not_duplicable(f'{label} is already {issue["status"]}')
        if original["status"] in RESOLVED_STATUSES:
            raise not_duplicable(f'{original_label} is already {original["status"]}')
        if issue["parentId"]:
            raise not_duplicable(f"{label} is a sub-issue")
        if any(not graph.is_resolved(child) for child in graph.descendants(issue_id)):
            raise not_duplicable(f"{label} has open sub-issues")

        # An ancestor's wait is inherited by its descendants, so it cannot move to the original.
        ancestors = set(graph.ancestors(original_id))
        dependents = [dependent for dependent in graph.dependents(issue_id) if not graph.is_resolved(dependent)]
        container = next((dependent for dependent in dependents if dependent in ancestors), None)
        if container is not None:
            raise not_duplicable(f"{graph.label(container)} waits on {label} and contains {original_label}")
        for dependent in dependents:
            if dependent != original_id:
                insert_dependency(tx, dependent, original_id)

        note = f"Duplicate of {named(original['title'])}."
        body = issue["description"].rstrip(_TRIM_END)
        updated = update_issue_in_transaction(tx, issue_id, {
            "status": "canceled",
            "description": f"{body}\n\n{note}" if body else note,
        })
        assert_acyclic(tx)
        return updated

    return write(ctx, mark)
