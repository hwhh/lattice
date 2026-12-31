"""Issue comments and the replies owed to them, PM notification queue, and SWE-team backlog triage mutations."""

from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import datetime, timedelta
import json
import sqlite3
from typing import Literal
from uuid import uuid4

from lattice.domain.graph import RESOLVED_STATUSES, WorkGraph
from lattice.domain.scrub import scrub

from .board import history_by_issue, parked_at
from .continuation import continue_answer, previous
from .errors import DomainError, conflict, invalid_request
from .events import ISSUES_TOPIC, emit, iso_timestamp, sqlite_text
from .input_text import TRIM
from .issues import update_issue_in_transaction
from .park import current_park
from .planner import redirect, redirectable, too_late
from .rows import get_issue, load_graph
from .workflow import Context, write

AUTHOR_ROLES = ("owner", "pm", "auditor", "planner", "builder", "verifier", "system")
COMMENT_KINDS = ("comment", "triage", "closure", "rebuttal")
TRIAGE_ACTIONS = ("promote", "comment", "defer", "close")
RESOLUTIONS = ("completed", "duplicate", "superseded", "stale", "wontfix")
MAX_COMMENT_CHARS = 16_000
MAX_CHANGE_CHARS = 1000
# End a reply whose change was not made. A reply is at most 400 characters, far under MAX_COMMENT_CHARS.
NOT_CHANGED = "Nothing was changed: that change can't be made to this work now, so file a new ask for it."
TOO_LATE = "Nothing was changed: this work is already merging or merged, so it is too late; file a new ask for the change."
# The comment `c` is an owner message that has no reply yet.
_OWED = "c.author_role = 'owner' AND c.kind = 'comment' AND c.reply_tries IS NOT NULL AND NOT EXISTS (SELECT 1 FROM issue_comments r WHERE r.reply_to = c.id)"


def list_comments(db: sqlite3.Connection, issue_id_or_ref: str) -> list[dict]:
    """Return all comments on `issue_id_or_ref`, oldest first."""
    issue = get_issue(db, issue_id_or_ref)
    held = _held(*load_graph(db), issue["id"])
    rows = db.execute(
        f"""SELECT id, issue_id, author_role, author, kind, body, notify_pm, pm_reviewed_at, created_at, reply_to, {_OWED}, change,
                   (SELECT p.key || '-' || i.number FROM issues i JOIN projects p ON i.project_id = p.id WHERE i.id = c.followup_id)
            FROM issue_comments c WHERE issue_id = ? ORDER BY created_at ASC, rowid ASC""",
        (issue["id"],),
    ).fetchall()
    return [
        {
            "id": cid, "issueId": iid, "authorRole": role, "author": author, "kind": kind, "body": body,
            "notifyPm": bool(notify), "pmReviewedAt": reviewed, "createdAt": created,
            "replyTo": reply_to, "replyOwed": bool(owed) and not held, "change": json.loads(change) if change else None, "followup": followup,
        }
        for cid, iid, role, author, kind, body, notify, reviewed, created, reply_to, owed, change, followup in rows
    ]


def insert_comment(
    tx: Context, ref: str, *, author_role: str, author: str, body: str, kind: str = "comment", notify_pm: bool = True,
    reply_to: str | None = None, change: dict | None = None, followup: dict | None = None,
) -> dict:
    """Store and emit one comment, its body scrubbed. The owner's plain comment is a message: it is owed one reply."""
    if author_role not in AUTHOR_ROLES:
        raise invalid_request("Invalid authorRole")
    if kind not in COMMENT_KINDS:
        raise invalid_request("Invalid comment kind")
    clean_body = scrub(sqlite_text(body)).strip() if isinstance(body, str) else ""
    if not 1 <= len(clean_body) <= MAX_COMMENT_CHARS:
        raise invalid_request(f"Expected comment body of 1 to {MAX_COMMENT_CHARS} characters")
    if "\0" in clean_body:  # SQLite's length() ends at it, so the table's own check would fail
        raise invalid_request("Expected comment body without a NUL character")
    clean_author = (author.strip() if isinstance(author, str) else "")[:64] or author_role
    issue = get_issue(tx.db, ref)
    comment_id = str(uuid4())
    now = iso_timestamp(tx.now())
    held = _held(*load_graph(tx.db), issue["id"])
    owed = (author_role, kind) == ("owner", "comment")
    tx.db.execute(
        """INSERT INTO issue_comments (id, issue_id, author_role, author, kind, body, notify_pm, created_at, reply_tries, reply_to, change, followup_id)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (comment_id, issue["id"], author_role, clean_author, kind, clean_body, 1 if notify_pm else 0, now, 0 if owed else None, reply_to,
         json.dumps(change) if change else None, followup["id"] if followup else None),
    )
    record = {
        "id": comment_id, "issueId": issue["id"], "identifier": issue["identifier"], "authorRole": author_role,
        "author": clean_author, "kind": kind, "body": clean_body, "notifyPm": notify_pm, "pmReviewedAt": None,
        "createdAt": now, "replyTo": reply_to, "replyOwed": owed and not held, "change": change, "followup": followup["identifier"] if followup else None,
    }
    emit(tx, ISSUES_TOPIC, issue["id"], "issue.commented", {"comment": record})
    return record


def add_comment(
    ctx: Context, ref: str, *, author_role: str, author: str, body: str, kind: str = "comment", notify_pm: bool = True,
) -> dict:
    return write(
        ctx,
        lambda tx: insert_comment(tx, ref, author_role=author_role, author=author, body=body, kind=kind, notify_pm=notify_pm),
    )


def _held(graph: WorkGraph, issues: Mapping[str, sqlite3.Row], issue_id: str) -> bool:
    """The issue or an ask it is part of is paused or stopped, even a part left `done` by the stop: its reply waits for a resume, or never
    comes."""
    canceled = any(issues[id_]["status"] == "canceled" for id_ in (issue_id, *graph.owners(issue_id)))
    return canceled or graph.paused_by(issue_id) is not None


def owed_message(db: sqlite3.Connection, project_keys: Collection[str]) -> dict | None:
    """The oldest message in these projects still owed a reply, with the tries already spent on it. A message on a paused ask, or
    on a part of one, waits for its resume; one on a canceled issue is never answered."""
    rows = db.execute(
        f"""SELECT c.id, c.issue_id, p.key || '-' || i.number, UPPER(p.key), c.body, c.reply_tries, c.pending_reply
            FROM issue_comments c JOIN issues i ON i.id = c.issue_id JOIN projects p ON p.id = i.project_id
            WHERE UPPER(p.key) IN (SELECT value FROM json_each(?)) AND {_OWED}
            ORDER BY c.created_at, c.rowid""",
        (json.dumps([key.upper() for key in project_keys]),),
    ).fetchall()
    if not rows:
        return None
    graph, issues = load_graph(db)
    row = next((row for row in rows if not _held(graph, issues, row[1])), None)
    return None if row is None else dict(zip(("id", "issueId", "identifier", "project", "body", "tries", "pendingReply"), row, strict=True))


def count_reply_try(ctx: Context, message_id: str, by: Literal[1, -1]) -> None:
    """Count a try at an owed message before its session starts, or give it back."""
    write(ctx, lambda tx: tx.db.execute(
        f"UPDATE issue_comments AS c SET reply_tries = MAX(0, reply_tries + ?) WHERE id = ? AND {_OWED}", (by, message_id)))


def _ask_and_parts(graph: WorkGraph, issue_id: str) -> dict[str, str]:
    """The ids of the ask itself and of everything under it, by identifier."""
    return {graph.label(id_): id_ for id_ in (issue_id, *graph.descendants(issue_id))}


def changeable(tx: Context, ref: str) -> dict[str, list[str]]:
    """What a change on this ask may name, the ask itself while it is not split, else its unmerged parts: each by identifier, with
    every ask that contains it, the outermost first."""
    graph, _ = load_graph(tx.db)
    found = _ask_and_parts(graph, get_issue(tx.db, ref)["id"])
    return {name: [graph.label(ask) for ask in reversed(graph.ancestors(id_))]
            for name, id_ in found.items() if redirectable(tx, issue := get_issue(tx.db, id_)) and not current_park(tx, issue)}


def owes_reply(db: sqlite3.Connection, issue_id: str, since: str) -> bool:
    """Whether an owner message sent after `since` on the issue, or on an ask that contains it, is still owed a reply; one held (see `_held`) is not."""
    graph, issues = load_graph(db)
    rows = db.execute(
        f"""SELECT DISTINCT c.issue_id FROM issue_comments c
            WHERE c.issue_id IN (SELECT value FROM json_each(?)) AND c.created_at > ? AND {_OWED}""",
        (json.dumps([issue_id, *graph.ancestors(issue_id)]), since),
    ).fetchall()
    return any(not _held(graph, issues, owed) for owed, in rows)


def refusal(tx: Context, issue_id: str, name: str) -> str:
    graph, _ = load_graph(tx.db)
    part = _ask_and_parts(graph, issue_id).get(name)
    if part and current_park(tx, get_issue(tx.db, part)):
        return "Nothing changed. Please answer the open question using its controls."
    return TOO_LATE if part and too_late(tx.db, part) else NOT_CHANGED


_OWNER_DECISION = """type IN ('job.answered', 'issue.updated') AND json_extract(payload, '$.actor') = 'owner'
                     AND (type = 'job.answered' OR EXISTS (
                         SELECT 1 FROM json_each(payload, '$.changes') WHERE value IN ('stage', 'title', 'description')))"""


def _current_direction(tx: Context, graph: WorkGraph, part: str) -> tuple[str | None, tuple[str, ...]]:
    """The current PM receipt, if any, and the words that would repeat the last direction. Its thread may no longer contain the part."""
    # Reopening a deleted project can reuse a label. Its old receipts predate this part's creation.
    row = tx.db.execute(
        f"""SELECT type, payload, key, seq FROM outbox WHERE key = ? AND (type = 'issue.created' OR ({_OWNER_DECISION}))
            UNION ALL
            SELECT type, payload, key, seq FROM outbox
            WHERE type = 'issue.commented' AND json_extract(payload, '$.comment.authorRole') = 'pm'
              AND json_extract(payload, '$.comment.change.appliedAt') IS NOT NULL
              AND json_extract(payload, '$.comment.change.part') = ?
            ORDER BY seq DESC LIMIT 1""",
        (part, graph.label(part)),
    ).fetchone()
    if not row or row[0] == "issue.created":
        return None, ()
    event, data, source = row[0], json.loads(row[1]), row[2]
    if event == "issue.commented":
        # Before version 36 the PM could paraphrase the owner's message. Neither text grants a new action.
        receipt = data["comment"]
        original = tx.db.execute(
            """SELECT json_extract(payload, '$.comment.body') FROM outbox
               WHERE key = ? AND type = 'issue.commented' AND json_extract(payload, '$.comment.authorRole') = 'owner'
                 AND json_extract(payload, '$.comment.id') = ?""",
            (source, receipt["replyTo"]),
        ).fetchone()
        direction = receipt["change"]["direction"]
        return receipt["id"], (direction, scrub(original[0]).strip(TRIM)) if original else (direction,)
    if event == "issue.updated" and set(data["changes"]) == {"stage", "status"} and data["issue"]["stage"] == "plan":
        # Direct owner redirects have always stored their direction on the released claim.
        claim = tx.db.execute(
            """SELECT json_extract(result, '$.redirect') FROM claims
               WHERE issue_id = ? AND state = 'released' AND kind = 'owner'
                 AND CASE WHEN json_valid(result) THEN json_type(result, '$.redirect') = 'text' END
               ORDER BY rowid DESC LIMIT 1""",
            (part,),
        ).fetchone()
        if claim:
            return None, (claim[0],)
    return None, ()


def reply_history(tx: Context, issue_id: str, message_id: str) -> list[dict]:
    comments = previous(tx, issue_id, message_id)
    graph, _ = load_graph(tx.db)
    parts = _ask_and_parts(graph, issue_id)
    current = {}
    for receipt, comment in comments:
        change = comment["change"]
        if change and change["appliedAt"]:
            part = parts.get(change["part"])
            if part and part not in current:
                current[part], _ = _current_direction(tx, graph, part)
            change["superseded"] = current.get(part) != receipt
    return [comment for _, comment in comments]


def _superseded(tx: Context, issue_id: str, message_id: str, part: str) -> bool:
    # Outbox order survives clock ties and a held reply. Direct redirects update the stage as owner,
    # while an earlier chat message settled after this one was posted is applied by the dispatcher.
    return tx.db.execute(
        f"""SELECT 1 FROM outbox
           WHERE key = ? AND seq > (SELECT seq FROM outbox WHERE key = ? AND type = 'issue.commented'
                                    AND json_extract(payload, '$.comment.id') = ?)
             AND {_OWNER_DECISION}
           LIMIT 1""",
        (part, issue_id, message_id),
    ).fetchone() is not None


def _applied(tx: Context, issue_id: str, message_id: str, name: str, body: str) -> tuple[dict | None, str]:
    """Only the message itself may redirect a part. A new park since the session started still belongs to the owner."""
    direction = scrub(body).strip(TRIM)
    graph, _ = load_graph(tx.db)
    part = _ask_and_parts(graph, issue_id).get(name)
    if not 1 <= len(direction) <= MAX_CHANGE_CHARS or part is None:
        return None, NOT_CHANGED
    if current_park(tx, get_issue(tx.db, part)):
        return None, refusal(tx, issue_id, name)
    if _superseded(tx, issue_id, message_id, part):
        return None, "I left this part unchanged because you gave a newer direction or answer."
    _, repeats = _current_direction(tx, graph, part)
    if direction in repeats:
        return None, "That was already the latest direction for this part. I made no further change."
    try:
        redirect(tx, part, None, direction)
    except DomainError:
        return None, refusal(tx, issue_id, name)
    return {"part": name, "direction": direction, "appliedAt": iso_timestamp(tx.now())}, ""


def reply_to_message(
    ctx: Context, message_id: str, body: str, *, author_role: str, part: str | None = None, answer_id: str | None = None,
    admitted: Callable[[], bool] | None = None,
) -> dict | None:
    """Write the message's one reply and make the change it carries (see `_applied`); None when it is already answered or gone, or its ask is
    held (paused, or stopped). Save a terminal system reply for a possible resume without posting it while held."""
    def mutate(tx: Context) -> dict | None:
        row = tx.db.execute(
            f"SELECT c.issue_id, c.body FROM issue_comments c WHERE c.id = ? AND {_OWED}", (message_id,),
        ).fetchone()
        if row is None:
            return None
        held = _held(*load_graph(tx.db), row[0])
        if author_role == "system":
            pending = scrub(sqlite_text(body)) if held else None
            tx.db.execute("UPDATE issue_comments SET pending_reply = ? WHERE id = ?", (pending, message_id))
        # The worker can stop admitting while the decision runs or this write waits for the lock.
        if held or ((part is not None or answer_id is not None) and admitted is not None and not admitted()):
            return None
        text, applied, followup = body, None, None
        if author_role == "pm" and answer_id is not None and part is None:
            followup, text = continue_answer(tx, get_issue(tx.db, row[0]), message_id, row[1], answer_id)
        elif author_role == "pm" and part is not None and answer_id is None:
            applied, note = _applied(tx, row[0], message_id, part, row[1])
            text = note or body
        return insert_comment(tx, row[0], author_role=author_role, author="lattice", body=text, notify_pm=False,
                              reply_to=message_id, change=applied, followup=followup)

    return write(ctx, mutate)


def backlog_due_for_pm(db: sqlite3.Connection, now: datetime, *, project_key: str | None = None, limit: int = 8) -> list[dict]:
    """Open backlog issues due for PM review, for a notified comment or their age; not those of a paused ask. A parked one is due only for a
    notice that is not the owner's, and shown without the owner's messages and the replies to them: its question stays the owner's."""
    now_iso = iso_timestamp(now)
    stale_cutoff = iso_timestamp(now - timedelta(hours=12))
    graph, rows = load_graph(db)
    candidates = [
        id_ for id_, row in rows.items()
        if row["status"] == "backlog" and graph.readiness(id_).state != "paused" and (project_key is None or row["project_key"].upper() == project_key.upper())
    ]
    if not candidates:
        return []
    histories = history_by_issue(db, candidates)
    due: list[dict] = []
    for issue_id in candidates:
        row = rows[issue_id]
        unreviewed, notices = db.execute(
            """SELECT COUNT(*), COUNT(*) FILTER (WHERE author_role <> 'owner') FROM issue_comments
               WHERE issue_id = ? AND notify_pm = 1 AND pm_reviewed_at IS NULL""",
            (issue_id,),
        ).fetchone()
        parked = parked_at(row, next(iter(histories.get(issue_id, ())), None))
        if parked and not notices:
            continue
        meta = db.execute(
            "SELECT title, description, priority, created_at, updated_at, review_after FROM issues WHERE id = ?",
            (issue_id,),
        ).fetchone()
        if meta is None:
            continue
        title, desc, priority, created_at, updated_at, review_after = meta
        is_audit = title.startswith("audit ")
        review_ready = (
            unreviewed > 0
            or (review_after is not None and review_after <= now_iso)
            or (review_after is None and (is_audit or created_at <= stale_cutoff))
        )
        if not review_ready:
            continue
        identifier = f"{row['project_key']}-{row['number']}"
        comments = list_comments(db, issue_id)
        if parked:
            comments = [c for c in comments if not c["replyTo"] and (c["authorRole"], c["kind"]) != ("owner", "comment")]
        due.append({
            "identifier": identifier,
            "title": title,
            "description": desc[:1500],
            "priority": priority,
            "createdAt": created_at,
            "updatedAt": updated_at,
            "unreviewedComments": unreviewed,
            "comments": [{"authorRole": c["authorRole"], "kind": c["kind"], "body": c["body"][:400]} for c in comments[-5:]],
        })
        if len(due) >= limit:
            break
    return due


def claim_backlog_for_pm(
    ctx: Context, *, project_key: str | None = None, limit: int = 8, backoff_hours: float = 6.0,
) -> list[dict]:
    """Atomically select due backlog items and stamp a retry backoff + comment review mark before launching PM."""
    def mutate(tx: Context) -> list[dict]:
        now = tx.now()
        due = backlog_due_for_pm(tx.db, now, project_key=project_key, limit=limit)
        if not due:
            return []
        now_iso = iso_timestamp(now)
        retry_after = iso_timestamp(now + timedelta(hours=backoff_hours))
        for item in due:
            issue = get_issue(tx.db, item["identifier"])
            tx.db.execute("UPDATE issues SET review_after = ? WHERE id = ?", (retry_after, issue["id"]))
            tx.db.execute(
                "UPDATE issue_comments SET pm_reviewed_at = ? WHERE issue_id = ? AND notify_pm = 1 AND pm_reviewed_at IS NULL",
                (now_iso, issue["id"]),
            )
        return due

    return write(ctx, mutate)


def _refuse_owner(tx: Context, issue: dict, action: str, author_role: str) -> None:
    """The owner's triage is done or refused, never reported as `stale`: nothing on a paused ask, and only what waits in the
    backlog is promoted or deferred."""
    if author_role != "owner":
        return
    graph, _ = load_graph(tx.db)
    if graph.readiness(issue["id"]).state == "paused":
        ask = graph.label(graph.paused_by(issue["id"]))  # ty: ignore[invalid-argument-type]
        raise conflict("issue_paused", f"{issue['identifier']} is paused, so nothing was done; resume {ask} on its page, then triage it again")
    if action not in ("promote", "defer"):
        return
    status = issue["status"]
    if current_park(tx, issue):
        status, instead = "parked", "use answer, redirect or dismiss"
    elif status == "backlog":
        return
    elif status in RESOLVED_STATUSES:
        instead = "use followup, or file a new ask"
    else:
        instead = "it is already in the queue: use redirect to change it, or triage --action close to cancel it"
    raise conflict("not_backlog", f"{issue['identifier']} is {status}, so there is nothing to {action}; {instead}")


def apply_triage(
    ctx: Context, ref: str, *, action: Literal["promote", "comment", "defer", "close"], reason: str,
    author: str = "pm", author_role: str = "pm", priority: int | None = None,
    resolution: str | None = None, defer_hours: float = 24.0, expected_updated_at: str | None = None,
) -> dict:
    """Apply a SWE-team triage action (`promote`, `comment`, `defer`, `close`) atomically with optimistic concurrency."""
    if action not in TRIAGE_ACTIONS:
        raise invalid_request(f"Invalid triage action: {action}")
    if resolution is not None and resolution not in RESOLUTIONS:
        raise invalid_request(f"Invalid resolution: {resolution}")

    def mutate(tx: Context) -> dict:
        issue = get_issue(tx.db, ref)
        _refuse_owner(tx, issue, action, author_role)
        stale = {"issue": issue, "action": "stale", "comment": None, "promoted": False}
        # Paused, itself or by an ancestor ask, possibly mid-grooming; or parked, whose question is the owner's: sent back without an answer it would ask again.
        if load_graph(tx.db)[0].readiness(issue["id"]).state == "paused" or action == "promote" and current_park(tx, issue):
            return stale
        if expected_updated_at is not None and (issue["status"] != "backlog" or issue["updatedAt"] != expected_updated_at):
            return stale
        now = tx.now()
        now_iso = iso_timestamp(now)
        next_review = iso_timestamp(now + timedelta(hours=defer_hours))
        kind = "closure" if action == "close" else "triage"
        if action == "promote":
            patch: dict = {"status": "todo"}
            if priority in (0, 1, 2, 3, 4):
                patch["priority"] = priority
            issue = update_issue_in_transaction(tx, issue["id"], patch)  # ty: ignore[invalid-argument-type]
            tx.db.execute("UPDATE issues SET review_after = NULL, resolution = NULL WHERE id = ?", (issue["id"],))
        elif action == "close":
            chosen = resolution or "stale"
            if issue["status"] not in RESOLVED_STATUSES:
                issue = update_issue_in_transaction(tx, issue["id"], {"status": "canceled"})
            tx.db.execute("UPDATE issues SET resolution = ?, review_after = NULL WHERE id = ?", (chosen, issue["id"]))
        else:
            tx.db.execute("UPDATE issues SET review_after = ? WHERE id = ?", (next_review, issue["id"]))
        tx.db.execute(
            "UPDATE issue_comments SET pm_reviewed_at = ? WHERE issue_id = ? AND notify_pm = 1 AND pm_reviewed_at IS NULL",
            (now_iso, issue["id"]),
        )
        comment = insert_comment(tx, issue["id"], author_role=author_role, author=author, body=reason, kind=kind, notify_pm=False)
        updated = get_issue(tx.db, issue["id"])
        return {"issue": updated, "action": action, "comment": comment, "promoted": action == "promote" and updated["status"] == "todo"}

    return write(ctx, mutate)


def notify_backlog_overlap_in_tx(
    tx: Context, project_key: str, changed_paths: Sequence[str], merge_label: str, *, merge_key: str | None = None,
) -> list[str]:
    """Post idempotent system comments (`notify_pm=1`) inside `tx` on open backlog issues citing files modified by a merge."""
    cleaned = [p.strip() for p in changed_paths if isinstance(p, str) and p.strip()]
    if not cleaned:
        return []
    author = (merge_key or "merge-watcher")[:64]
    rows = tx.db.execute(
        """SELECT i.id, p.key || '-' || i.number, i.description
           FROM issues i JOIN projects p ON p.id = i.project_id
           WHERE UPPER(p.key) = UPPER(?) AND i.status = 'backlog'""",
        (project_key,),
    ).fetchall()
    notified: list[str] = []
    for issue_id, identifier, desc in rows:
        matched = [path for path in cleaned if path in desc]
        if not matched:
            continue
        if merge_key and tx.db.execute(
            "SELECT 1 FROM issue_comments WHERE issue_id = ? AND author = ? LIMIT 1", (issue_id, author),
        ).fetchone():
            continue
        body = (
            f"Automated update: {merge_label} modified {', '.join(matched[:4])}. "
            "PM should verify whether this backlog item is now resolved, superseded, or ready to promote."
        )
        tx.db.execute("UPDATE issues SET review_after = NULL WHERE id = ?", (issue_id,))
        insert_comment(tx, issue_id, author_role="system", author=author, body=body, kind="comment", notify_pm=True)
        notified.append(identifier)
    return notified


def notify_backlog_overlap(
    ctx: Context, project_key: str, changed_paths: Sequence[str], merge_label: str, *, merge_key: str | None = None,
) -> list[str]:
    """Post automated system comments (`notify_pm=1`) on open backlog issues that cite files modified by a newly merged PR."""
    return write(ctx, lambda tx: notify_backlog_overlap_in_tx(tx, project_key, changed_paths, merge_label, merge_key=merge_key))
