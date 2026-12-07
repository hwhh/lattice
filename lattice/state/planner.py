"""Owner handoff and description reply from an exact park."""

import sqlite3

from ..domain.planning import is_plannable
from .errors import conflict
from .events import iso_timestamp, sqlite_text
from .issues import UpdateIssueInput, update_issue_in_transaction
from .park import PARK_INPUT_ACTIONS, answer_with_text, current_park, park_remedy, parse_park_record, store_redirect
from .result_json import MAX_RESULT_BYTES
from .rows import get_issue, load_graph
from .workflow import Context, emit_issue_updated, has_pending_publication, write


def _park_details(tx: Context, claim_id: str) -> tuple[str | None, bool]:
    code, has_result, stored = tx.db.execute(
        """SELECT code, result IS NOT NULL,
                  CASE WHEN length(CAST(result AS BLOB)) <= ? THEN CAST(result AS BLOB) END
           FROM claims WHERE id = ?""",
        (MAX_RESULT_BYTES, claim_id),
    ).fetchone()
    if not has_result:
        return code, False
    try:
        record = parse_park_record(stored.decode("utf-8")) if stored is not None else None
    except UnicodeDecodeError:
        return code, True
    return code, record is None or "answers" not in record


def _completed_build(db: sqlite3.Connection, issue_id: str) -> bool:
    return db.execute(
        """SELECT 1 FROM claims WHERE issue_id = ? AND stage = 'build' AND state = 'completed'
           AND CASE WHEN next_stage = 'plan' AND json_valid(result) THEN json_extract(result, '$.trigger')
                    END IS NOT 'intake' LIMIT 1""",
        (issue_id,),
    ).fetchone() is not None


def _merged(db: sqlite3.Connection, issue_id: str) -> bool:
    """Whether a merge run of the issue landed its change (`lattice.domain.merged.is_merge`)."""
    return db.execute(
        """SELECT 1 FROM claims WHERE issue_id = ? AND stage = 'merge' AND state = 'completed' AND json_valid(result)
           AND json_extract(result, '$.merge') IS NOT NULL AND json_extract(result, '$.merge') NOT IN (0, '') LIMIT 1""",
        (issue_id,),
    ).fetchone() is not None


_MERGED_PARKS = frozenset({"merged-unverified"})  # parks whose PR GitHub reports merged


def send_to_planner(ctx: Context, ref: str, park_claim_id: str | None, direction: str) -> dict:
    """The owner's redirect: store `direction` on the issue's park, answering its questions with it when it asked any, and send
    the unmerged leaf back to planning, after a completed build too. A park that says its PR merged is not redirected. The plan
    binds a fresh assignment, so nothing verified or approved before is reused. `park_claim_id` is the park the caller saw
    (None: the current one)."""
    def send(tx: Context) -> dict:
        issue = get_issue(tx.db, ref)
        park = current_park(tx, issue)
        if not park:
            raise conflict("not_parked", f"Issue {ref} is not parked")
        if park_claim_id is not None and park["parkClaimId"] != park_claim_id:
            raise conflict("stale_park", "Changed since you looked; nothing was done")
        issue_id, claim_id = issue["id"], park["parkClaimId"]
        code, stored = tx.db.execute("SELECT code, result FROM claims WHERE id = ?", (claim_id,)).fetchone()
        graph, issues = load_graph(tx.db)
        if code in _MERGED_PARKS or _merged(tx.db, issue_id) or has_pending_publication(tx.db, issue_id) or not is_plannable(
            has_children=bool(graph.children(issue_id)),
            nearest_first=(issues[ancestor]["stage"] for ancestor in graph.ancestors(issue_id)),
        ):
            raise conflict("not_sendable", f'{issue["identifier"]} cannot be sent to the planner')
        text = sqlite_text(direction)  # API and CLI both end here; a lone surrogate would not encode into the prompt
        if parse_park_record(stored) is not None:
            answer_with_text(tx, ref, claim_id, text)
        store_redirect(tx, claim_id, text)
        tx.db.execute(
            "UPDATE issues SET stage = 'plan', status = 'todo', updated_at = ? WHERE id = ?",
            (iso_timestamp(tx.now()), issue_id),
        )
        emit_issue_updated(tx, issue_id, ["stage", "status"])
        return get_issue(tx.db, issue_id)

    return write(ctx, send)


def reply_to_park(ctx: Context, ref: str, park_claim_id: str, description: str | None) -> dict:
    def reply(tx: Context) -> dict:
        issue = get_issue(tx.db, ref)
        if current_park(tx, issue).get("parkClaimId") != park_claim_id:
            raise conflict("stale_park", "Changed since you looked; nothing was done")
        issue_id = issue["id"]
        code, blocked = _park_details(tx, park_claim_id)
        _, action, _ = park_remedy(code, None)
        if (code == "approve-merge" or action not in PARK_INPUT_ACTIONS
                or blocked or issue["claim"] is not None or has_pending_publication(tx.db, issue_id)
                or _completed_build(tx.db, issue_id)):
            raise conflict("not_replyable", f'{issue["identifier"]} cannot be requeued by editing its description')
        fields: UpdateIssueInput = {"status": "todo"}
        if description is not None:
            fields["description"] = description
        return update_issue_in_transaction(tx, ref, fields)

    return write(ctx, reply)
