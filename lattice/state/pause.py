"""Pause and resume an ask: the queue skips it and its parts until the owner resumes it. Only a root ask can be paused; a part is a conflict. Pausing a paused ask, or resuming a running one, is a conflict."""

from lattice.domain.graph import RESOLVED_STATUSES

from .errors import conflict
from .events import iso_timestamp
from .rows import get_issue
from .workflow import Context, emit_issue_updated, write


def set_paused(ctx: Context, ref: str, paused: bool) -> dict:
    """Stamp or clear the issue's pause. The write's readiness pass revokes the claims of everything it now holds back."""

    def change(tx: Context) -> dict:
        issue = get_issue(tx.db, ref)
        if issue["parentId"] is not None:
            raise conflict("not_root", f'{issue["identifier"]} is a part of another issue; pause or resume its ask instead')
        if issue["status"] in RESOLVED_STATUSES:
            raise conflict("issue_resolved", f'{issue["identifier"]} is {issue["status"]} and cannot be paused or resumed')
        if (issue["pausedAt"] is not None) == paused:
            raise conflict("pause_unchanged", f'{issue["identifier"]} is already {"paused" if paused else "running"}')
        now = iso_timestamp(tx.now())
        tx.db.execute("UPDATE issues SET paused_at = ?, updated_at = ? WHERE id = ?", (now if paused else None, now, issue["id"]))
        emit_issue_updated(tx, issue["id"], ["pausedAt"])
        return get_issue(tx.db, issue["id"])

    issue = write(ctx, change)
    # The write's readiness pass may have taken a claim back since `change` read the issue: answer with what a GET now reads.
    return get_issue(ctx.db, issue["id"])
