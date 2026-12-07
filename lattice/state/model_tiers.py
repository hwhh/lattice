"""The owner's Claude model and effort for each difficulty tier, which the worker reads whenever it launches a session."""

import os
from pathlib import Path
import re
import sqlite3
from urllib.parse import quote

from lattice.worker.difficulty import DIFFICULTIES

from .workflow import Context

# Families the CLI resolves to the newest model; a pinned id is `claude-` and lowercase id characters.
ALIASES = ("opus", "sonnet", "fable", "haiku")
MODELS = (*ALIASES, "claude-opus-5-5")
EFFORTS = ("low", "medium", "high", "xhigh", "max")
DEFAULTS = {
    "low": ("sonnet", "medium"), "medium": ("sonnet", "high"),
    "high": ("claude-opus-5-5", "high"), "xhigh": ("claude-opus-5-5", "xhigh"), "max": ("claude-opus-5-5", "max"),
}
FIVE_TIER_SCHEMA = 25
MAX_MODEL = 64
SCHEMA = 23  # the migration that adds the table
_PINNED = re.compile(r"claude-[a-z0-9]+(-[a-z0-9]+)*")
_FIX = "fix it in Settings > Models"

type Tiers = dict[str, tuple[str, str]]


class TierError(Exception):
    """A stored tier that no session may launch on; names the tier, never its value."""


def valid_model(model: object) -> bool:
    return isinstance(model, str) and (model in ALIASES or len(model) <= MAX_MODEL and _PINNED.fullmatch(model) is not None)


def is_top_model(model: object) -> bool:
    """Whether a model id is a pinned Claude Opus id (`claude-opus-` and any suffix)."""
    return isinstance(model, str) and model.startswith("claude-opus-")


def reports(routed: str, reported: object) -> bool:
    """Whether a session launched with `--model routed` may report `reported`: an alias resolves to the newest id of its
    family, so any id of that family; a pinned id must come back exactly."""
    if routed not in ALIASES:
        return reported == routed
    return isinstance(reported, str) and valid_model(reported) and reported.startswith(f"claude-{routed}-")


def _text(value: object) -> object:
    """A TEXT value read as bytes, decoded; None when it is not valid UTF-8, so one bad row never fails the read."""
    if not isinstance(value, bytes):
        return value
    try:
        return value.decode()
    except UnicodeDecodeError:
        return None


def _rows(db: sqlite3.Connection) -> dict[str, tuple[object, object]]:
    """The table's rows; a value that is not valid UTF-8 reads as None. A busy or locked database propagates unchanged (the API answers 503); any other failed read is a
    TierError that never carries sqlite's message, which can quote a stored value."""
    try:
        # Bytes, so the one bad row fails here alone; the connection's text_factory is shared with the API.
        query = db.execute("SELECT difficulty, CAST(model AS BLOB), CAST(effort AS BLOB) FROM model_tiers")
        return {tier: (_text(model), _text(effort)) for tier, model, effort in query}
    except sqlite3.OperationalError as error:
        if getattr(error, "sqlite_errorcode", 0) & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise
    if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'model_tiers'").fetchone() is None:
        raise TierError("model_tiers: the table is missing")
    raise TierError(f"model_tiers: the table is unreadable; {_FIX}")


def stored(db: sqlite3.Connection) -> dict[str, tuple[str, str] | None]:
    """Each tier's (model, effort) from `db`, or None for a missing tier or a value outside the grammar; the one place that
    rule lives. TierError for a table that is missing or unreadable."""
    rows = _rows(db)
    if db.execute("PRAGMA user_version").fetchone()[0] < FIVE_TIER_SCHEMA:
        rows.update({d: DEFAULTS[d] for d in ("xhigh", "max")})
    found: dict[str, tuple[str, str] | None] = {}
    for tier in DIFFICULTIES:
        model, effort = rows.get(tier, (None, None))
        found[tier] = (model, effort) if isinstance(model, str) and valid_model(model) and isinstance(effort, str) and effort in EFFORTS else None
    return found


def tiers(db: sqlite3.Connection) -> Tiers:
    """Every tier's (model, effort) from `db`, or TierError for a missing table, tier, or a value outside the grammar."""
    found: Tiers = {}
    for tier, value in stored(db).items():
        if value is None:
            raise TierError(f"model_tiers {tier}: {_FIX}")
        found[tier] = value
    return found


def claude_tiers(root: Path) -> Tiers:
    """The tiers a launch uses. Before migration 23 (no database file, or an older schema) they are the defaults, which the
    migration seeds. Read-only, so it never creates or migrates the database."""
    path = root / "db" / "lattice.sqlite"
    if not path.is_file():
        return dict(DEFAULTS)
    db = sqlite3.connect(f"file:{quote(os.fspath(path))}?mode=ro", uri=True, timeout=5)
    try:
        if db.execute("PRAGMA user_version").fetchone()[0] < SCHEMA:
            return dict(DEFAULTS)
        return tiers(db)
    finally:
        db.close()


def set_tier(tx: Context, difficulty: str, model: str, effort: str) -> None:
    """Store a tier inside the caller's writer transaction; an upsert, so a deleted row is restored."""
    tx.db.execute("INSERT INTO model_tiers (difficulty, model, effort) VALUES (?, ?, ?) "
                  "ON CONFLICT (difficulty) DO UPDATE SET model = excluded.model, effort = excluded.effort",
                  (difficulty, model, effort))
    if tx.db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'executor_tiers'").fetchone():
        tx.db.execute(
            """INSERT INTO executor_tiers (provider, difficulty, model, effort, enabled) VALUES ('claude', ?, ?, ?,
               (SELECT COALESCE(MIN(enabled), 1) FROM executor_tiers WHERE provider = 'claude'))
               ON CONFLICT (provider, difficulty) DO UPDATE SET model = excluded.model, effort = excluded.effort""",
            (difficulty, model, effort),
        )
