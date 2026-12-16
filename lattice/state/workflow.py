"""The frozen write transaction and its lease and readiness reconciliation."""

from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
import sqlite3
from typing import Literal

from lattice.domain.graph import CloseChild, WorkGraph, close_verdict

from .dropped import dropped_dependents, noted
from .events import ISSUES_TOPIC, QUEUE_TOPIC, emit, iso_timestamp
from .ownership import OWNED
from .rows import get_issue, load_graph
from .wake import last_wake

type Actor = Literal["owner", "dispatcher", "system", "oracle"]
type ClaimEnd = Literal["completed", "released", "expired", "revoked"]


@dataclass(frozen=True, slots=True)
class Context:
    db: sqlite3.Connection
    now: Callable[[], datetime]
    actor: Actor | None = None
    actor_account_id: str | None = None


# A lease counts only time since the Mac last woke: a claim made before the last wake expires no sooner than its own lease after
# it. Every such claim, not only one alive when the Mac slept, since a dark wake with no write can come between two sleeps.
KEPT_EXPIRY = """max(lease_expires_at, CASE WHEN claimed_at < :wake
                     THEN strftime('%Y-%m-%dT%H:%M:%fZ', :wake, '+' || lease_seconds || ' seconds') ELSE '' END)"""


def wake_param(now: datetime) -> dict[str, str | None]:
    """The `:wake` of KEPT_EXPIRY: None (nothing kept) without a wake, or with one after the clock."""
    wake = last_wake()
    return {"wake": iso_timestamp(wake) if wake is not None and wake <= now else None}


@contextmanager  # ty: ignore[deprecated]
def writer_transaction(ctx: Context) -> Iterator[Context]:
    """Hold the writer lock and one frozen clock until the caller finishes, with each lease kept through the last sleep."""
    ctx.db.execute("BEGIN IMMEDIATE")
    try:
        frozen = ctx.now()
        ctx.db.execute(f"UPDATE claims SET lease_expires_at = {KEPT_EXPIRY} WHERE state = 'active' AND claimed_at < :wake",
                       wake_param(frozen))
        yield replace(ctx, now=lambda: frozen)
        ctx.db.execute("COMMIT")
    except BaseException:
        if ctx.db.in_transaction:
            ctx.db.execute("ROLLBACK")
        raise


def reconcile_expiry(tx: Context) -> None:
    """Reconcile expiry and readiness inside the caller's writer transaction."""
    sweep_expired_claims(tx)
    _reconcile(tx)


def write[T](ctx: Context, mutation: Callable[[Context], T]) -> T:
    """Acquire the writer lock before reading the clock or invoking the mutation."""
    with writer_transaction(ctx) as tx:
        result = mutation(tx)
        reconcile_expiry(tx)
        return result


def refresh(ctx: Context) -> None:
    write(ctx, lambda _: None)


def emit_issue_updated(tx: Context, issue_id: str, changes: list[str]) -> None:
    emit(tx, ISSUES_TOPIC, issue_id, "issue.updated", {"issue": get_issue(tx.db, issue_id), "changes": changes})


def emit_dependency(tx: Context, kind: str, issue: dict, blocker: dict) -> None:
    emit(tx, ISSUES_TOPIC, issue["id"], kind, {
        "issueId": issue["id"],
        "identifier": issue["identifier"],
        "dependsOnId": blocker["id"],
        "dependsOnIdentifier": blocker["identifier"],
    })


def delete_dependency(tx: Context, issue: dict, blocker: dict) -> None:
    if tx.db.execute("DELETE FROM dependencies WHERE issue_id = ? AND depends_on_id = ?", (issue["id"], blocker["id"])).rowcount:
        emit_dependency(tx, "dependency.removed", issue, blocker)


def replan_dependents(tx: Context, graph: WorkGraph, canceled: list[str]) -> list[str]:
    """Send the open dependents of the published issues in `canceled` back to plan, todo, without their edges to them and with
    a note; or, when one cannot go back, change nothing and say why."""
    dropped = dropped_dependents(tx.db, graph, canceled)
    if dropped.stuck:
        return dropped.stuck
    for dependent_id, issues in dropped.replans.items():
        dependent = get_issue(tx.db, dependent_id)
        revoke_claim(tx, dependent_id, "A dependency was cancelled")
        for issue in issues:
            delete_dependency(tx, dependent, issue)
        tx.db.execute(
            "UPDATE issues SET stage = 'plan', status = 'todo', description = ?, updated_at = ? WHERE id = ?",
            (noted(dependent["description"], issues), iso_timestamp(tx.now()), dependent_id),
        )
        emit_issue_updated(tx, dependent_id, ["stage", "status", "description"])
    return []


def return_to_todo(tx: Context, issue_id: str, previous: Literal["in_progress", "backlog"] = "in_progress") -> bool:
    changed = tx.db.execute(
        "UPDATE issues SET status = 'todo', updated_at = ? WHERE id = ? AND status = ?",
        (iso_timestamp(tx.now()), issue_id, previous),
    ).rowcount
    if changed > 0:
        emit_issue_updated(tx, issue_id, ["status"])
    return changed > 0


def ask_tree(db: sqlite3.Connection, issue_id: str) -> list[str]:
    """The issue and everything filed under it: its sub-issues, the repair of a failed live check of any of them, and theirs."""
    return [id_ for (id_,) in db.execute(
        f"""WITH RECURSIVE {OWNED}, tree(id) AS (
               SELECT ? UNION SELECT owned.id FROM owned JOIN tree ON owned.parent_id = tree.id)
           SELECT id FROM tree""", (issue_id,))]


def has_pending_publication(db: sqlite3.Connection, issue_id: str) -> bool:
    # Shared SQLite files can contain unresolved checkpoints from an earlier runtime.
    return db.execute(
        """SELECT 1 FROM claims WHERE issue_id = ? AND kind IS NULL AND state <> 'completed'
           AND ((stage = 'merge' AND code = 'merge-intent-v1')
                OR (stage = 'build' AND code = 'build-publication-v1')) LIMIT 1""",
        (issue_id,),
    ).fetchone() is not None


def sweep_expired_claims(caller: Context) -> None:
    tx = replace(caller, actor="system", actor_account_id=None)
    expired = tx.db.execute(
        "SELECT id, issue_id, agent FROM claims WHERE state = 'active' AND lease_expires_at <= ?",
        (iso_timestamp(tx.now()),),
    ).fetchall()
    for claim_id, issue_id, agent in expired:
        end_claim(tx, claim_id, "expired", "Lease expired without a heartbeat")
        if has_pending_publication(tx.db, issue_id):
            changed = tx.db.execute(
                "UPDATE issues SET status = 'backlog', updated_at = ? WHERE id = ? AND status = 'in_progress'",
                (iso_timestamp(tx.now()), issue_id),
            ).rowcount
            if changed:
                emit_issue_updated(tx, issue_id, ["status"])
        else:
            return_to_todo(tx, issue_id)
        issue = get_issue(tx.db, issue_id)
        emit(tx, QUEUE_TOPIC, issue_id, "job.lease_expired", {
            "issueId": issue_id, "identifier": issue["identifier"], "agent": agent,
        })


def claim_stamp(tx: Context, issue_id: str) -> str:
    """The time to stamp a new claim of the issue with: now, or a millisecond after its latest claim when the clock has stepped back,
    so that history ordered by `claimed_at` is in insertion order. A run that begins and ends while the clock is behind shows no
    duration: accepted, since order decides what merges and duration is display."""
    now = iso_timestamp(tx.now())
    latest, = tx.db.execute("SELECT max(claimed_at) FROM claims WHERE issue_id = ?", (issue_id,)).fetchone()
    if latest is None or now >= latest:
        return now
    return iso_timestamp(datetime.fromisoformat(latest) + timedelta(milliseconds=1))


def end_claim(tx: Context, claim_id: str, state: ClaimEnd, reason: str) -> None:
    tx.db.execute(
        "UPDATE claims SET state = ?, end_reason = ?, ended_at = ? WHERE id = ? AND state = 'active'",
        (state, reason, iso_timestamp(tx.now()), claim_id),
    )
    close_open_spans(tx, claim_id)


def close_open_spans(tx: Context, claim_id: str) -> None:
    claim = tx.db.execute("SELECT claimed_at, ended_at FROM claims WHERE id = ?", (claim_id,)).fetchone()
    if claim is None or not claim[1]:
        return
    # Parse each endpoint at millisecond precision, as Date.parse does.
    started, ended = (datetime.fromisoformat(iso_timestamp(datetime.fromisoformat(value))) for value in claim)
    elapsed = ended - started
    elapsed_ms = elapsed.days * 86_400_000 + elapsed.seconds * 1_000 + elapsed.microseconds // 1_000
    tx.db.execute(
        """UPDATE run_spans SET status = 'interrupted',
                  end_ms = CASE WHEN start_ms IS NULL THEN NULL ELSE MAX(start_ms, MIN(86400000, ?)) END
           WHERE claim_id = ? AND status = 'open'""",
        (elapsed_ms, claim_id),
    )


def revoke_claim(tx: Context, issue_id: str, reason: str) -> None:
    claim = tx.db.execute(
        "SELECT id, agent FROM claims WHERE issue_id = ? AND state = 'active'", (issue_id,),
    ).fetchone()
    if claim is None:
        return
    claim_id, agent = claim
    end_claim(tx, claim_id, "revoked", reason)
    issue = get_issue(tx.db, issue_id)
    emit(tx, QUEUE_TOPIC, issue_id, "job.revoked", {
        "issueId": issue_id, "identifier": issue["identifier"], "agent": agent, "reason": reason,
    })


def retire_from_queue(tx: Context, issue_ids: Iterable[str]) -> None:
    """Emit queue departures before the caller deletes the issues."""
    for issue_id in issue_ids:
        revoke_claim(tx, issue_id, "Issue deleted")
        issue = get_issue(tx.db, issue_id)
        ready, = tx.db.execute("SELECT ready_at FROM issues WHERE id = ?", (issue_id,)).fetchone()
        if ready:
            emit(tx, QUEUE_TOPIC, issue_id, "job.unready", _ready_payload(
                issue_id, issue["identifier"], issue["projectId"], issue["title"], issue["priority"],
            ))


def _ready_payload(issue_id: str, identifier: str, project_id: str, title: str, priority: int) -> dict:
    return {"issueId": issue_id, "identifier": identifier, "projectId": project_id, "title": title, "priority": priority}


def _reconcile(caller: Context) -> None:
    tx = replace(caller, actor="system", actor_account_id=None)
    now = iso_timestamp(tx.now())
    graph, issues = load_graph(tx.db)
    for issue_id, issue in issues.items():
        if not issue["claimed_by"]:
            continue
        if issue["status"] != "in_progress":
            revoke_claim(tx, issue_id, f'Status changed to {issue["status"]}')
        elif (readiness := graph.readiness(issue_id)).state == "paused" or not graph.is_unblocked(issue_id):
            reasons = readiness.reasons
            revoke_claim(tx, issue_id, "; ".join(reason for reason in reasons if not reason.startswith("Claimed by")))
            return_to_todo(tx, issue_id)

    _close_resolved_parents(tx, now)
    graph, issues = load_graph(tx.db)
    for issue_id, issue in issues.items():
        ready = graph.readiness(issue_id).state == "ready"
        if ready == (issue["ready_at"] is not None):
            continue
        tx.db.execute("UPDATE issues SET ready_at = ? WHERE id = ?", (now if ready else None, issue_id))
        emit(tx, QUEUE_TOPIC, issue_id, "job.ready" if ready else "job.unready", _ready_payload(
            issue_id, graph.label(issue_id), issue["project_id"], issue["title"], issue["priority"],
        ))


def closing_verdict(graph: WorkGraph, issues: dict[str, sqlite3.Row], issue_id: str) -> Literal["done", "canceled"] | None:
    """How an unclaimed todo parent at stage close closes now, or None when it does not."""
    issue = issues[issue_id]
    if issue["stage"] != "close" or issue["status"] != "todo" or issue["claimed_by"]:
        return None
    return close_verdict([CloseChild(issues[child]["status"], graph.is_resolved(child)) for child in graph.children(issue_id)])


def _close_resolved_parents(tx: Context, now: str) -> None:
    while True:
        graph, issues = load_graph(tx.db)
        changed = False
        for issue_id in issues:
            verdict = closing_verdict(graph, issues, issue_id)
            if verdict is None or (verdict == "canceled" and replan_dependents(tx, graph, [issue_id])):
                continue  # a cancel a dependent cannot follow leaves the parent open, and its dependents waiting
            if verdict == "done":
                tx.db.execute("UPDATE issues SET stage = 'verify', updated_at = ? WHERE id = ?", (now, issue_id))
                emit_issue_updated(tx, issue_id, ["stage"])
            else:
                tx.db.execute(
                    "UPDATE issues SET status = ?, completed_at = NULL, updated_at = ? WHERE id = ?",
                    (verdict, now, issue_id),
                )
                emit_issue_updated(tx, issue_id, ["status"])
            changed = True
        if not changed:
            return
