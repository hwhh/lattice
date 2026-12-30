"""One issue, including its pictures, per owner submission."""

from hashlib import sha256
import json

from .attachments import insert_attachment
from .errors import conflict
from .issues import CreateIssueInput, create_issue, insert_issue
from .rows import get_issue
from .workflow import Context, write


def submit_issue(ctx: Context, fields: CreateIssueInput, submission_id: str | None, pictures: list[dict]) -> dict:
    if submission_id is None:
        return create_issue(ctx, fields, "owner")

    # Compare the original inputs, even after the owner edits the issue or removes a picture.
    images = [(p["name"], p["contentType"], sha256(p["data"]).hexdigest()) for p in pictures]
    fingerprint = sha256(json.dumps([fields, images], sort_keys=True).encode()).hexdigest()
    key = (ctx.actor_account_id, submission_id)

    def submit(tx: Context) -> dict:
        prior = tx.db.execute(
            "SELECT fingerprint, issue_id FROM issue_submissions WHERE owner = ? AND submission_id = ?", key,
        ).fetchone()
        if prior:
            if prior[0] != fingerprint:
                raise conflict("submission_conflict", "This submission was already used for a different ask")
            return get_issue(tx.db, prior[1])

        issue = insert_issue(tx, fields, filed_by="owner")
        for picture in pictures:
            insert_attachment(tx, issue["id"], picture)
        tx.db.execute(
            "INSERT INTO issue_submissions (owner, submission_id, fingerprint, issue_id) VALUES (?, ?, ?, ?)",
            (*key, fingerprint, issue["id"]),
        )
        return issue

    return write(ctx, submit)
