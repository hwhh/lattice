"""Migration 25 and its immutable v24 reader. Historical model grammar must stay independent of the live catalogs."""

from collections.abc import Callable
import re
import sqlite3


_V24_MODELS = {
    "claude": re.compile(r"opus|sonnet|fable|haiku|claude-[a-z0-9]+(-[a-z0-9]+)*"),
    "codex": re.compile(r"o3|(?:gpt|o[1-9]|codex)-[a-z0-9.]+(-[a-z0-9.]+)*"),
    "antigravity": re.compile(r"(?:gemini|agy)-[a-z0-9.]+(-[a-z0-9.]+)*"),
}


def stored_executor_rows(
    db: sqlite3.Connection, levels: tuple[str, ...], default_enabled: dict[str, bool],
    valid_model: Callable[[str, str], bool], efforts: tuple[str, ...],
) -> dict[str, tuple[bool, dict[str, tuple[str, str]]]]:
    flags = {p: dict.fromkeys(levels, on) for p, on in default_enabled.items()}
    tables: dict[str, dict[str, tuple[str, str]]] = {p: {} for p in flags}
    for provider, diff, model, effort, enabled in db.execute(
        "SELECT provider, difficulty, CAST(model AS BLOB), CAST(effort AS BLOB), enabled FROM executor_tiers "
        "WHERE typeof(model) = 'text' AND typeof(effort) = 'text'"
    ):
        if provider not in flags or diff not in flags[provider]:
            continue
        model, effort = model.decode(errors="replace"), effort.decode(errors="replace")
        if valid_model(provider, model) and effort in efforts:
            flags[provider][diff] = bool(enabled)
            tables[provider][diff] = (model, effort)
    return {p: (all(levels_on.values()), tables[p]) for p, levels_on in flags.items()}


def v24_rows(db: sqlite3.Connection) -> dict[str, tuple[bool, dict[str, tuple[str, str]]]]:
    return stored_executor_rows(
        db, ("low", "medium", "high"), {"claude": True, "codex": True, "antigravity": False},
        lambda p, m: 1 <= len(m) <= 64 and _V24_MODELS[p].fullmatch(m) is not None,
        ("low", "medium", "high", "xhigh", "max"),
    )


def migrate_five_tiers(db: sqlite3.Connection) -> None:
    enabled = [(on, provider) for provider, (on, _) in v24_rows(db).items()]
    db.executescript("""
  ALTER TABLE model_tiers RENAME TO model_tiers_v24;
  CREATE TABLE model_tiers (
    difficulty TEXT PRIMARY KEY CHECK (difficulty IN ('low', 'medium', 'high', 'xhigh', 'max')),
    model TEXT NOT NULL CHECK (length(model) BETWEEN 1 AND 64),
    effort TEXT NOT NULL CHECK (length(effort) BETWEEN 1 AND 16)
  );
  INSERT INTO model_tiers SELECT * FROM model_tiers_v24;
  UPDATE model_tiers SET model = 'claude-opus-5-5' WHERE (difficulty, model, effort) = ('high', 'opus', 'high');
  INSERT INTO model_tiers VALUES ('xhigh', 'claude-opus-5-5', 'xhigh'), ('max', 'claude-opus-5-5', 'max');
  DROP TABLE model_tiers_v24;

  ALTER TABLE executor_tiers RENAME TO executor_tiers_v24;
  CREATE TABLE executor_tiers (
    provider TEXT NOT NULL CHECK (provider IN ('claude', 'codex', 'antigravity')),
    difficulty TEXT NOT NULL CHECK (difficulty IN ('low', 'medium', 'high', 'xhigh', 'max')),
    model TEXT NOT NULL CHECK (length(model) BETWEEN 1 AND 64),
    effort TEXT NOT NULL CHECK (length(effort) BETWEEN 1 AND 16),
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    PRIMARY KEY (provider, difficulty)
  ) WITHOUT ROWID;
  INSERT INTO executor_tiers SELECT * FROM executor_tiers_v24;
  UPDATE executor_tiers SET model = 'claude-opus-5-5'
    WHERE (provider, difficulty, model, effort) = ('claude', 'high', 'opus', 'high');
  UPDATE executor_tiers SET model = 'gpt-6.2-sol'
    WHERE (provider, difficulty, model, effort) = ('codex', 'medium', 'gpt-6.1-sol', 'high');
  UPDATE executor_tiers SET model = 'gpt-6.2-astra'
    WHERE (provider, difficulty, model, effort) = ('codex', 'high', 'gpt-6-astra', 'high');
  UPDATE executor_tiers SET model = 'gemini-3.8-flash-medium'
    WHERE (provider, difficulty, model, effort) = ('antigravity', 'low', 'gemini-flash', 'medium');
  UPDATE executor_tiers SET model = 'gemini-4-argon-medium', effort = 'medium'
    WHERE provider = 'antigravity' AND difficulty = 'medium' AND effort = 'high'
      AND model IN ('gemini-pro', 'gemini-4-argon-high');
  UPDATE executor_tiers SET model = 'gemini-4-argon-high', effort = 'high'
    WHERE provider = 'antigravity' AND difficulty = 'high' AND effort = 'xhigh'
      AND model IN ('gemini-pro', 'gemini-4-neon-xhigh');
  DROP TABLE executor_tiers_v24;
  """)
    db.executemany("""
  WITH defaults(provider, difficulty, model, effort) AS (
    SELECT 'claude', difficulty, model, effort FROM model_tiers UNION ALL VALUES
    ('codex', 'low', 'gpt-6.1-terra', 'medium'),
    ('codex', 'medium', 'gpt-6.2-sol', 'high'),
    ('codex', 'high', 'gpt-6.2-astra', 'high'),
    ('codex', 'xhigh', 'gpt-6.2-astra', 'xhigh'),
    ('codex', 'max', 'gpt-6.2-astra', 'max'),
    ('antigravity', 'low', 'gemini-3.8-flash-medium', 'medium'),
    ('antigravity', 'medium', 'gemini-4-argon-medium', 'medium'),
    ('antigravity', 'high', 'gemini-4-argon-high', 'high'),
    ('antigravity', 'xhigh', 'gemini-4-neon-high', 'high'),
    ('antigravity', 'max', 'gemini-4-neon-xhigh', 'xhigh')
  )
  INSERT INTO executor_tiers
    SELECT d.*, ? FROM defaults d WHERE provider = ?
    ON CONFLICT (provider, difficulty) DO NOTHING
  """, enabled)
