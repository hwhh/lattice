"""Owner retries of the exact parks displayed in the browser."""

from typing import Literal

from .errors import DomainError
from .park import PARK_INPUT_ACTIONS, PARK_RECURRING_HINTS, current_park, park_remedy, parse_park_record
from .result_json import MAX_RESULT_BYTES
from .rows import get_issue
from .workflow import Context, has_pending_publication, return_to_todo, write


def _retry_one(tx: Context, ref: str, claim_id: str) -> Literal["retried", "changed", "not-eligible"]:
    try:
        issue = get_issue(tx.db, ref)
    except DomainError as error:
        if error.status != 404:
            raise
        return "not-eligible"
    if current_park(tx, issue).get("parkClaimId") != claim_id:
        return "changed"
    code, has_result, bounded = tx.db.execute(
        """SELECT code, result IS NOT NULL,
                  CASE WHEN length(CAST(result AS BLOB)) <= ?
                       THEN CASE WHEN json_valid(result) THEN result END END
             FROM claims WHERE id = ?""",
        (MAX_RESULT_BYTES, claim_id),
    ).fetchone()
    if (code in PARK_RECURRING_HINTS or (has_result and bounded is None)
            or has_pending_publication(tx.db, issue["id"])):
        return "not-eligible"
    _, action, _ = park_remedy(code, parse_park_record(bounded))
    if action in PARK_INPUT_ACTIONS:
        return "not-eligible"
    return_to_todo(tx, issue["id"], previous="backlog")
    return "retried"


def retry_issues(ctx: Context, items: list[tuple[str, str]]) -> dict:
    return write(ctx, lambda tx: {
        "results": [{"id": ref, "outcome": _retry_one(tx, ref, claim)} for ref, claim in items],
    })
