"""One issue, including its pictures, per owner submission."""

from hashlib import sha256
import json

from .attachments import insert_attachment
from .comments import insert_comment
from .continuation import continue_answer
from .errors import conflict
from .issues import CreateIssueInput, create_issue, insert_issue
from .rows import get_issue
from .workflow import Context, write


def _recommendation(tx: Context, fields: CreateIssueInput, answer_id: str) -> dict:
    row = tx.db.execute("SELECT issue_id FROM claims WHERE id = ?", (answer_id,)).fetchone()
    if not row or (source := get_issue(tx.db, row[0]))["projectId"] != fields.get("projectId"):
        raise conflict("stale_answer", "The answer is no longer available in this project.")
    issue, note = continue_answer(tx, source, None, fields["description"].strip(), answer_id)
    if issue is None:
        raise conflict("followup_blocked", note)
    if not tx.db.execute("SELECT 1 FROM issue_comments WHERE issue_id = ? AND followup_id = ? AND author = 'recommendation'",
                         (source["id"], issue["id"])).fetchone():
        insert_comment(tx, source["id"], author_role="system", author="recommendation", body=f"Started follow-up {issue['identifier']}.",
                       notify_pm=False, followup=issue)
    return issue


def submit_issue(ctx: Context, fields: CreateIssueInput, submission_id: str | None, pictures: list[dict], answer_id: str | None = None) -> dict:
    if submission_id is None:
        return create_issue(ctx, fields, "owner")

    # Compare the original inputs, even after the owner edits the issue or removes a picture.
    images = [(p["name"], p["contentType"], sha256(p["data"]).hexdigest()) for p in pictures]
    # Keep fingerprints of ordinary submissions stable across upgrades.
    inputs = [fields, images] if answer_id is None else [fields, images, answer_id]
    fingerprint = sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
    key = (ctx.actor_account_id, submission_id)

    def submit(tx: Context) -> dict:
        prior = tx.db.execute(
            "SELECT fingerprint, issue_id FROM issue_submissions WHERE owner = ? AND submission_id = ?", key,
        ).fetchone()
        if prior:
            if prior[0] != fingerprint:
                raise conflict("submission_conflict", "This submission was already used for a different ask")
            return get_issue(tx.db, prior[1])

        issue = _recommendation(tx, fields, answer_id) if answer_id else insert_issue(tx, fields, filed_by="owner")
        for picture in pictures:
            insert_attachment(tx, issue["id"], picture)
        tx.db.execute(
            "INSERT INTO issue_submissions (owner, submission_id, fingerprint, issue_id) VALUES (?, ?, ?, ?)",
            (*key, fingerprint, issue["id"]),
        )
        return issue

    return write(ctx, submit)
