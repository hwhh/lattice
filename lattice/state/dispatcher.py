"""Read and persist the controller's state history under scoped machine authority."""

from datetime import datetime
import re
import sqlite3

from pydantic import ValidationError

from ..worker.dispatcher_models import CODE_PATTERN, DispatcherCurrent, DispatcherReport
from .errors import conflict
from .events import iso_timestamp
from .queue import DispatchConfig, QueueScope, _assert_scoped_live, _project_repos
from .workflow import Context, write


def dispatcher_report(db: sqlite3.Connection, *, agent: str | None = None) -> sqlite3.Row | None:
    cursor = db.cursor()
    cursor.row_factory = sqlite3.Row
    return cursor.execute(
        """SELECT * FROM dispatcher_status WHERE (? IS NULL OR agent = ?)
           ORDER BY seen_at DESC,id DESC LIMIT 1""", (agent, agent),
    ).fetchone()


def report_is_live(row: sqlite3.Row | None, now: datetime) -> bool:
    if row is None:
        return False
    try:
        seen = datetime.fromisoformat(row["seen_at"])
    except ValueError:
        return False
    return seen.tzinfo is not None and (now - seen).total_seconds() <= 2 * row["interval_seconds"]


def report_current(row: sqlite3.Row) -> dict | None:
    if row["current"] is None:
        return None
    try:
        return DispatcherCurrent.model_validate_json(row["current"]).model_dump()
    except ValidationError:
        return None


def report_state(row: sqlite3.Row) -> tuple[str, str | None]:
    state, reason = row["state"], row["reason"]
    if state == "idle" and reason == "stopped":
        return "stopped", None
    return state, reason if reason is not None and re.fullmatch(CODE_PATTERN, reason) else None


def dispatcher_status(ctx: Context, *, agent: str | None = None) -> dict:
    row = dispatcher_report(ctx.db, agent=agent)
    if row is None:
        return {"status": None, "liveness": "unknown"}
    state, reason = report_state(row)
    remaining = row["usage_remaining"]
    return {"liveness": "live" if report_is_live(row, ctx.now()) else "stale", "status": {
        "agent": row["agent"], "state": state, "reason": reason, "holdUntil": row["hold_until"],
        "usage": {"remainingPercent": remaining} if remaining is not None else None,
        "current": report_current(row), "intervalSeconds": row["interval_seconds"],
        "since": row["since"], "seenAt": row["seen_at"],
    }}


def _assert_current(tx: Context, config: DispatchConfig, scope: QueueScope, current: DispatcherCurrent) -> None:
    cursor = tx.db.cursor()
    cursor.row_factory = sqlite3.Row
    row = cursor.execute(
        """SELECT i.project_id, c.state, c.end_reason, c.lease_expires_at
           FROM claims c JOIN issues i ON i.id = c.issue_id
           WHERE c.id = ? AND c.issue_id = ? AND c.stage = ? AND c.agent = ?""",
        (current.claimId, current.issueId, current.stage, scope.agent),
    ).fetchone()
    if row is None or _project_repos(tx, config).get(row["project_id"]) != scope.repo:
        raise conflict("dispatcher_claim_unknown", "The report does not match an owned claim")
    _assert_scoped_live(tx, row)


def record_dispatcher_status(
    ctx: Context, config: DispatchConfig, scope: QueueScope, report: DispatcherReport,
) -> dict:
    def persist(tx: Context) -> None:
        if report.current is not None:
            _assert_current(tx, config, scope, report.current)
        now = tx.now()
        at = iso_timestamp(now)
        state, reason = ("idle", "stopped") if report.state == "stopped" else (report.state, report.reason)
        fields = (
            report.current.model_dump_json() if report.current is not None else None,
            report.usage.remainingPercent if report.usage is not None else None,
            report.holdUntil, report.push, report.intervalSeconds, at,
        )
        cursor = tx.db.cursor()
        cursor.row_factory = sqlite3.Row
        latest = cursor.execute(
            "SELECT id,state,reason,seen_at,interval_seconds FROM dispatcher_status WHERE agent=? ORDER BY id DESC LIMIT 1",
            (scope.agent,),
        ).fetchone()
        if report_is_live(latest, now) and (latest["state"], latest["reason"]) == (state, reason):
            cursor.execute(
                """UPDATE dispatcher_status SET current=?,usage_remaining=?,hold_until=?,push=?,
                          interval_seconds=?,seen_at=? WHERE id=?""", (*fields, latest["id"]),
            )
        else:
            cursor.execute(
                """INSERT INTO dispatcher_status(agent,state,reason,current,usage_remaining,hold_until,push,
                          interval_seconds,seen_at,since) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (scope.agent, state, reason, *fields, at),
            )

    write(ctx, persist)
    return dispatcher_status(ctx, agent=scope.agent)
