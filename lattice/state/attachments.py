"""Pictures on an issue: checked against their bytes, kept in the attachments table, never part of a path or header."""

import base64
from collections.abc import Sequence
import sqlite3
from uuid import uuid4

from .errors import conflict, not_found
from .events import iso_timestamp
from .queue_inputs import refuse, request_fields, request_text
from .rows import get_issue
from .workflow import Context, write

MAX_BYTES = 3_000_000
MAX_PER_ISSUE = 8
_SIGNATURES = (
    ("image/png", b"\x89PNG\r\n\x1a\n"),
    ("image/jpeg", b"\xff\xd8\xff"),
    ("image/gif", b"GIF87a"),
    ("image/gif", b"GIF89a"),
)


def sniff(data: bytes) -> str | None:
    """The picture type the first bytes say, or None. SVG is not one: it can hold script."""
    for content_type, signature in _SIGNATURES:
        if data.startswith(signature):
            return content_type
    return "image/webp" if data[:4] == b"RIFF" and data[8:12] == b"WEBP" else None


def attachment_input(body: object) -> dict:
    fields = request_fields(body, ("name", "contentType", "data"), (), label="attachment")
    name = request_text(fields["name"], 200, trim=True, field="name")
    if not isinstance(fields["data"], str):
        raise refuse("data", label="attachment")
    try:
        data = base64.b64decode(fields["data"], validate=True)
    except ValueError:
        raise refuse("data", "must be base64", label="attachment") from None
    if not data or len(data) > MAX_BYTES:
        raise refuse("data", f"must be 1 to {MAX_BYTES} bytes", label="attachment")
    kind = sniff(data)
    if kind is None or kind != fields["contentType"]:
        raise refuse("contentType", "does not match the bytes", label="attachment")
    return {"name": name, "contentType": kind, "data": data}


def _attachment(row: sqlite3.Row | tuple) -> dict:
    id, issue_id, name, content_type, size, created_at = row
    return {"id": id, "issueId": issue_id, "name": name, "contentType": content_type, "size": size, "createdAt": created_at}


def add_attachment(ctx: Context, ref: str, fields: dict) -> dict:
    def insert(tx: Context) -> dict:
        issue = get_issue(tx.db, ref)
        count, = tx.db.execute("SELECT COUNT(*) FROM attachments WHERE issue_id = ?", (issue["id"],)).fetchone()
        if count >= MAX_PER_ISSUE:
            raise conflict("too_many_attachments", f"{issue['identifier']} already has {MAX_PER_ISSUE} pictures")
        return insert_attachment(tx, issue["id"], fields)

    return write(ctx, insert)


def insert_attachment(tx: Context, issue_id: str, fields: dict) -> dict:
    """Store a validated picture after the caller has checked room for it."""
    return _attachment(tx.db.execute(
        "INSERT INTO attachments (id, issue_id, name, content_type, size, data, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id, issue_id, name, content_type, size, created_at",
        (str(uuid4()), issue_id, fields["name"], fields["contentType"], len(fields["data"]), fields["data"],
         iso_timestamp(tx.now())),
    ).fetchone())


def copy_pictures(tx: Context, source: str, target: str) -> None:
    rows = tx.db.execute("SELECT name, content_type, size, data FROM attachments WHERE issue_id = ? ORDER BY created_at, rowid", (source,)).fetchall()
    now = iso_timestamp(tx.now())
    tx.db.executemany(
        "INSERT INTO attachments (id, issue_id, name, content_type, size, data, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        [(str(uuid4()), target, *row, now) for row in rows],
    )


def list_attachments(ctx: Context, ref: str) -> list[dict]:
    issue = get_issue(ctx.db, ref)
    rows = ctx.db.execute("SELECT id, issue_id, name, content_type, size, created_at FROM attachments WHERE issue_id = ? ORDER BY created_at, rowid", (issue["id"],))
    return [_attachment(row) for row in rows]


def pictures_for(ctx: Context, issue_ids: Sequence[str]) -> tuple[tuple[str, bytes], ...]:
    """The stored type and bytes of each issue's pictures, the issues in the order given, oldest first within an issue."""
    return tuple(
        (content_type, bytes(data)) for issue_id in issue_ids for content_type, data in ctx.db.execute(
            "SELECT content_type, data FROM attachments WHERE issue_id = ? ORDER BY created_at, rowid", (issue_id,),
        )
    )


def read_attachment(db: sqlite3.Connection, attachment_id: str) -> tuple[str, bytes]:
    row = db.execute("SELECT content_type, data FROM attachments WHERE id = ?", (attachment_id,)).fetchone()
    if row is None:
        raise not_found(f"Attachment {attachment_id}")
    return row[0], bytes(row[1])


def delete_attachment(ctx: Context, attachment_id: str) -> None:
    deleted = write(ctx, lambda tx: tx.db.execute("DELETE FROM attachments WHERE id = ?", (attachment_id,)).rowcount)
    if not deleted:
        raise not_found(f"Attachment {attachment_id}")
