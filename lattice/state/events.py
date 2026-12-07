"""Write and read the ordered Lattice outbox."""

from datetime import UTC, datetime
import json
import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .workflow import Context

ISSUES_TOPIC = "lattice.issues"
QUEUE_TOPIC = "lattice.queue"


def sqlite_text(value: str) -> str:
    # Lone surrogates become U+FFFD, the text Node's raw SQLite binding stores for them.
    return value.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


def escape_json_surrogates(payload: str) -> str:
    # JSON.stringify keeps scalar text and escapes only unpaired UTF-16 code units.
    def escape(match: re.Match[str]) -> str:
        units = match[0].encode("utf-16-le", "surrogatepass").decode("utf-16-le", "surrogatepass")
        return units.encode("utf-8", "backslashreplace").decode("utf-8")

    return re.sub(r"[\ud800-\udfff]+", escape, payload)


def iso_timestamp(value: datetime) -> str:
    if value.utcoffset() is None:
        raise ValueError("The workflow clock must be timezone-aware")
    return value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def emit(ctx: Context, topic: str, key: str, event_type: str, data: dict) -> None:
    data = {**data, "actor": ctx.actor if ctx.actor is not None else "system"}
    data.pop("actorAccountId", None)
    if ctx.actor == "owner" and ctx.actor_account_id is not None:
        data["actorAccountId"] = ctx.actor_account_id
    payload = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    ctx.db.execute(
        "INSERT INTO outbox (topic, key, type, payload, created_at) VALUES (?, ?, ?, ?, ?)",
        (topic, key, event_type, escape_json_surrogates(payload), iso_timestamp(ctx.now())),
    )


def _event_rows(ctx: Context, after: int, limit: int, topic: str | None, *, max_payload_bytes: int | None = None):
    if topic:
        return ctx.db.execute(
            """SELECT seq, topic, key, type, created_at,
                      CASE WHEN length(CAST(payload AS BLOB)) > ? THEN NULL ELSE payload END
               FROM outbox WHERE seq > ? AND topic = ? ORDER BY seq LIMIT ?""",
            (max_payload_bytes, after, topic, limit),
        )
    return ctx.db.execute(
        """SELECT seq, topic, key, type, created_at,
                  CASE WHEN length(CAST(payload AS BLOB)) > ? THEN NULL ELSE payload END
           FROM outbox WHERE seq > ? ORDER BY seq LIMIT ?""",
        (max_payload_bytes, after, limit),
    )
