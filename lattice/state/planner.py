"""Owner handoff and description reply from an exact park."""

import json
import secrets
import sqlite3
from uuid import uuid4

from ..domain.graph import RESOLVED_STATUSES
from ..domain.merged import LANDING
from ..domain.planning import is_plannable
from .errors import conflict
from .events import ISSUES_TOPIC, emit, iso_timestamp, sqlite_text
from .issues import UpdateIssueInput, update_issue_in_transaction
from .park import (
    PARK_INPUT_ACTIONS, REDIRECTED, answer_with_text, current_park, park_remedy, parse_park_record, redirect_text, store_redirect,
)
from .result_json import MAX_RESULT_BYTES
from .rows import get_issue, load_graph
from .workflow import Context, claim_stamp, has_pending_publication, revoke_claim, write

_OPEN = ("todo", "in_progress")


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


def _may_have_merged(db: sqlite3.Connection, issue_id: str) -> bool:
    """Whether a merge run may have landed the issue's change: one marked landing, whose merge call may have been made
    (`landing.begin_landing`), active, expired, revoked or released as a retry, which keeps the mark. A completed verify or a merge parked
    for the owner settles the marks before it: the merge had found the change not landed. A merge that still waits, or ended before it
    marked, did not land it; one that completed says what it did, and `_merged` reads a landed one."""
    return db.execute(
        """SELECT 1 FROM claims WHERE issue_id = ? AND stage = 'merge' AND code IS ?
           AND rowid > COALESCE((SELECT max(rowid) FROM claims WHERE issue_id = ? AND ((stage = 'verify' AND state = 'completed')
                                 OR (stage = 'merge' AND state = 'released' AND kind = 'owner'))), 0)
           LIMIT 1""",
        (issue_id, LANDING, issue_id),
    ).fetchone() is not None


def too_late(db: sqlite3.Connection, issue_id: str) -> bool:
    """Whether the issue's change has landed or may have: a change to it is too late."""
    return _merged(db, issue_id) or _may_have_merged(db, issue_id)


def _plannable(tx: Context, issue_id: str) -> bool:
    """Whether the issue is an unmerged leaf that may be planned again."""
    graph, issues = load_graph(tx.db)
    return not _merged(tx.db, issue_id) and not has_pending_publication(tx.db, issue_id) and is_plannable(
        has_children=bool(graph.children(issue_id)),
        nearest_first=(issues[ancestor]["stage"] for ancestor in graph.ancestors(issue_id)),
    )


def redirectable(tx: Context, issue: dict) -> bool:
    """Whether `redirect` takes the issue now."""
    return ((issue["status"] in _OPEN or bool(current_park(tx, issue))) and _plannable(tx, issue["id"])
            and not _may_have_merged(tx.db, issue["id"]))


def _redirect_running(tx: Context, issue: dict, text: str) -> dict:
    """Send open work that is not parked back to planning: stop the session that holds it by revoking its claim, and record the
    direction as one released owner run, which the history reads as it reads a redirected park."""
    issue_id = issue["id"]
    if issue["status"] not in _OPEN or not _plannable(tx, issue_id):
        raise conflict("not_sendable", f'{issue["identifier"]} cannot be sent to the planner')
    reason = "Redirected by the owner"
    revoke_claim(tx, issue_id, reason)
    now = iso_timestamp(tx.now())
    stamp = claim_stamp(tx, issue_id)  # after the revoked claim, whatever the clock says
    tx.db.execute(
        """INSERT INTO claims (id, issue_id, agent, token, state, end_reason, claimed_at, lease_seconds, lease_expires_at, ended_at,
                               stage, kind, code, result)
           VALUES (?, ?, 'owner', ?, 'released', ?, ?, 0, ?, ?, 'plan', 'owner', ?, ?)""",
        (str(uuid4()), issue_id, secrets.token_urlsafe(24), reason, stamp, now, stamp, REDIRECTED, json.dumps({"redirect": text})),
    )
    return _replan(tx, issue_id, text)


def _replan(tx: Context, issue_id: str, direction: str) -> dict:
    tx.db.execute(
        "UPDATE issues SET stage = 'plan', status = 'todo', updated_at = ? WHERE id = ?",
        (iso_timestamp(tx.now()), issue_id),
    )
    issue = get_issue(tx.db, issue_id)
    emit(tx, ISSUES_TOPIC, issue_id, "issue.updated", {"issue": issue, "changes": ["stage", "status"], "redirect": direction})
    return issue


def redirect(tx: Context, ref: str, park_claim_id: str | None, direction: str) -> dict:
    """The owner's redirect: store `direction` on the issue's park, answering its questions with it when it asked any, and send
    the unmerged leaf back to planning, after a completed build too. A leaf that has merged is not redirected. The plan
    binds a fresh assignment, so nothing verified or approved before is reused. `park_claim_id` is the park the caller saw
    (None: the current one). With no park and none named, an open leaf (todo or in progress) is redirected where it stands:
    its session is stopped by revoking its claim (see `_redirect_running`)."""
    text = redirect_text(sqlite_text(direction))  # API and CLI both end here; a lone surrogate would not encode into the prompt
    issue = get_issue(tx.db, ref)
    if issue["status"] not in RESOLVED_STATUSES and _may_have_merged(tx.db, issue["id"]):
        raise conflict("merging", f'{issue["identifier"]} is merging or may have merged; redirect it once that is settled')
    park = current_park(tx, issue)
    if not park and park_claim_id is None:
        return _redirect_running(tx, issue, text)
    if not park:
        raise conflict("not_parked", f"Issue {ref} is not parked")
    if park_claim_id is not None and park["parkClaimId"] != park_claim_id:
        raise conflict("stale_park", "Changed since you looked; nothing was done")
    issue_id, claim_id = issue["id"], park["parkClaimId"]
    stored = tx.db.execute("SELECT result FROM claims WHERE id = ?", (claim_id,)).fetchone()[0]
    if not _plannable(tx, issue_id):
        raise conflict("not_sendable", f'{issue["identifier"]} cannot be sent to the planner')
    if parse_park_record(stored) is not None:
        answer_with_text(tx, ref, claim_id, text)
    store_redirect(tx, claim_id, text)
    return _replan(tx, issue_id, text)


def send_to_planner(ctx: Context, ref: str, park_claim_id: str | None, direction: str) -> dict:
    """`redirect` in a transaction of its own."""
    return write(ctx, lambda tx: redirect(tx, ref, park_claim_id, direction))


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
