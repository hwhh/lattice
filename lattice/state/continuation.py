"""Turn an owner message on a settled answer into a separate, reviewed change."""

import json
from typing import Never

from lattice.domain.graph import RESOLVED_STATUSES
from lattice.domain.scrub import one_line, scrub_all

from .attachments import copy_pictures
from .deliveries import created
from .events import sqlite_text
from .issues import insert_issue
from .publish import publish_card
from .rows import get_issue
from .workflow import Context

MAX_CONTEXT = 50_000  # the planner's ordinary ask budget
RECENT = 10
UNPUBLISHED = ("I didn't start a change. This work is on its own branch and may be missing from a new ask. "
               "Use Publish here if you want it included, then wait for publication to finish.")


def _invalid_json_constant(_: str) -> Never:
    raise ValueError("Invalid JSON in completed answer result")


def stage_answers(ctx: Context, issue_id: str) -> list[dict] | None:
    """The answers of the issue's newest completed answer run."""
    # The legacy stable descending timestamp sort starts with runs in ascending rowid order.
    row = ctx.db.execute(
        """SELECT result FROM claims WHERE issue_id = ? AND stage = 'answer' AND state = 'completed'
           ORDER BY claimed_at DESC, rowid ASC LIMIT 1""",
        (issue_id,),
    ).fetchone()
    if not row or not row[0]:
        return None
    result = json.loads(row[0], parse_constant=_invalid_json_constant)
    if not isinstance(result, dict) or result.get("verdict") != "answered":
        return None
    items = result.get("answers")
    if not isinstance(items, list) or not items:
        return None

    answers = []
    for item in items:
        if not isinstance(item, dict):
            return None
        answer, evidence = item.get("answer"), item.get("evidence", [])
        if not isinstance(answer, str) or not answer:
            return None
        if not isinstance(evidence, list) or any(not isinstance(cite, str) or not cite for cite in evidence):
            return None
        answers.append({"answer": answer, "evidence": evidence})
    return answers


def previous(tx: Context, issue_id: str, message_id: str | None) -> list[tuple[str, dict]]:
    """Only earlier messages and their changes, even when a batch of posts arrived before the first reply."""
    rows = tx.db.execute(
        """SELECT c.id, c.author_role, c.body, c.change FROM issue_comments c
           LEFT JOIN issue_comments m ON c.change IS NOT NULL AND m.id = c.reply_to
           WHERE c.issue_id = ? AND (? IS NULL OR COALESCE(m.rowid, c.rowid) < (SELECT rowid FROM issue_comments WHERE id = ?))
           ORDER BY c.rowid DESC LIMIT ?""",
        (issue_id, message_id, message_id, RECENT),
    ).fetchall()
    return [(cid, {"authorRole": role, "body": body, "change": json.loads(change) if change else None}) for cid, role, body, change in reversed(rows)]


def quoted_context(tx: Context, issue: dict) -> str | None:
    """Editing the ask supersedes the original quote, including when trying it again."""
    quoted, = tx.db.execute("SELECT continuation_context FROM issues WHERE id = ?", (issue["id"],)).fetchone()
    if not quoted:
        return None
    original = created(tx.db, issue["id"])
    if any(issue[key] != original.get(key) for key in ("title", "description")):
        return None
    return quoted


def _related(tx: Context, source: dict) -> list[dict]:
    """Earlier changes filed alongside this answer, including a mixed ask's original change."""
    ids = tx.db.execute(
        """SELECT followup_id FROM issue_comments WHERE issue_id = ? AND followup_id IS NOT NULL
           UNION SELECT target_issue_id FROM discovery_reports JOIN issues ON issues.id = target_issue_id
             WHERE source_issue_id = ? AND kind = 'follow-up' AND created = 1 AND target_issue_id IS NOT NULL""",
        (source["id"], source["id"]),
    )
    return [get_issue(tx.db, row[0]) for row in ids]


def _stopped_since(tx: Context, source_id: str, message_id: str, related: list[dict]) -> bool:
    # A retry or an edit changes the words. The link and outbox order survive both.
    return tx.db.execute(
        """SELECT 1 FROM outbox
           WHERE key IN (SELECT value FROM json_each(?))
             AND seq > (SELECT seq FROM outbox WHERE key = ? AND type = 'issue.commented'
                        AND json_extract(payload, '$.comment.id') = ?)
             AND type = 'issue.updated' AND json_extract(payload, '$.actor') = 'owner'
             AND json_extract(payload, '$.issue.status') = 'canceled'
             AND 'status' IN (SELECT value FROM json_each(payload, '$.changes'))
           LIMIT 1""",
        (json.dumps([issue["id"] for issue in related]), source_id, message_id),
    ).fetchone() is not None


def prior_work(tx: Context, source: dict, body: str, message_id: str | None = None) -> tuple[dict | None, str]:
    """Reuse the same open request or refuse conflicting work, including for a retry."""
    if source["status"] != "done" or source["parentId"] or source["publishFor"]:
        return None, "I didn't start work. Only a completed answer can start a follow-up here."
    card = publish_card(tx, source, "")
    if card and any(repo["state"] != "published" for repo in card["repos"]):
        return None, UNPUBLISHED
    related = _related(tx, source)
    if message_id and related and _stopped_since(tx, source["id"], message_id, related):
        return None, "I didn't start work because you stopped a follow-up after sending this message."
    for earlier in related:
        if earlier["status"] not in RESOLVED_STATUSES:
            if earlier["description"] == body:
                return earlier, "This request is already in progress."
            return None, f"There's already work under {earlier['identifier']}. Send changes there so they use the same branch."
        card = publish_card(tx, earlier, "")
        if card and any(repo["state"] != "published" for repo in card["repos"]):
            return None, f"Earlier work in {earlier['identifier']} is on a separate branch. Use Publish there before building on it."
    return None, ""


def continue_answer(tx: Context, source: dict, message_id: str | None, body: str, claim_id: str) -> tuple[dict | None, str]:
    """Check the same accepted answer again under the reply's writer lock. Never copy a previous delivery's branch."""
    key = source["id"]
    current = tx.db.execute(
        "SELECT id, stage FROM claims WHERE issue_id = ? AND state = 'completed' ORDER BY rowid DESC LIMIT 1", (key,),
    ).fetchone()
    answers = stage_answers(tx, key)
    if not current or current[0] != claim_id or current[1] != "answer" or not answers or not all(item["evidence"] for item in answers):
        return None, "I couldn't confirm a completed, cited answer for this message. No work started."
    existing, note = prior_work(tx, source, body, message_id)
    if note:
        return existing, note
    quoted = sqlite_text(json.dumps(scrub_all({
        "source": source["identifier"], "title": source["title"], "goal": source["description"],
        "answers": answers, "earlierMessages": [comment for _, comment in previous(tx, key, message_id)],
    }), ensure_ascii=False))
    if len(quoted) > MAX_CONTEXT:
        return None, "The earlier conversation is too long to carry safely. No work started. Specify the findings and citations in a shorter ask."
    followup = insert_issue(tx, {"projectId": source["projectId"], "title": one_line(body, 120), "description": body, "stage": "plan"},
                            filed_by="owner")
    tx.db.execute("UPDATE issues SET continuation_context = ? WHERE id = ?", (quoted, followup["id"]))
    copy_pictures(tx, key, followup["id"])
    return followup, "I queued your request for planning and review."
