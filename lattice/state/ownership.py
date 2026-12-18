"""Which issue's ask an issue is part of: its parent, or for a failed live check's repair the issue that check judged, or for a publish part
the finished ask it publishes."""

import sqlite3

from lattice.domain.graph import RESOLVED_STATUSES, WorkGraph

# The reason of a failed live check's release (lattice/stages/verify.py). It is the controller's own: an agent's reason is
# `parked:<its status>`, so no agent can make its release pass for a failed live check.
LIVE_CHECK_FAILED = "live check failed"

# The id of the issue that issue `i` belongs to with no parent: the issue whose failed live check filed it as its repair, or the ask it
# publishes; NULL for any other issue.
OWNER_LINK = f"""coalesce(i.publish_for, (SELECT d.source_issue_id FROM discovery_reports d JOIN claims c ON c.id = d.source_claim_id
         WHERE d.target_issue_id = i.id AND c.kind = 'blocked' AND c.end_reason = '{LIVE_CHECK_FAILED}'))"""

# Every issue with the issue whose ask it is part of.
OWNED = f"owned(id, parent_id) AS (SELECT i.id, coalesce(i.parent_id, {OWNER_LINK}) FROM issues i)"


def workflows(db: sqlite3.Connection, graph: WorkGraph, rows: dict[str, sqlite3.Row]) -> tuple[dict[str, str], dict[str, list[str]]]:
    """The ask each issue serves. A blocker joins the workflow only when filed for it, never when reused.
    These links describe the conversation and branch, not which issues wait or pause together."""
    filed = dict(db.execute("SELECT target_issue_id, source_issue_id FROM discovery_reports WHERE kind = 'blocker' AND created = 1"))

    def root(issue: str) -> str:
        seen = set()
        while True:
            top = (graph.owners(issue) or [issue])[-1]
            source = filed.get(top)
            if top in seen or not source or graph.get(source) is None:  # a source can be deleted or moved under its own prerequisite
                return top
            # Stopping an ask leaves an ordinary blocker runnable. Its questions must still be reachable.
            if rows[source]["status"] in RESOLVED_STATUSES and rows[top]["status"] not in RESOLVED_STATUSES:
                return top
            seen.add(top)
            issue = source

    roots = {issue: root(issue) for issue in graph.ids()}
    parts: dict[str, list[str]] = {}
    for member, ask in roots.items():
        # A publish job belongs to the chat but has its own card and never counts as work left on the finished ask.
        if member != ask and not rows[member]["publish_for"]:
            parts.setdefault(ask, []).append(member)
    return roots, parts
