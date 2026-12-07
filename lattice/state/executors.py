"""Executor tier configuration and live quota cache across Claude, Codex, Antigravity, and Ollama."""

import fcntl
import json
from math import isfinite
import os
from pathlib import Path
import re
import sqlite3
import tempfile
from time import time
from urllib.parse import quote

from lattice.worker.difficulty import DIFFICULTIES

from . import model_tiers
from .migrate_tiers import stored_executor_rows, v24_rows
from .model_tiers import EFFORTS, FIVE_TIER_SCHEMA, TierError
from .workflow import Context

PROVIDERS = ("claude", "codex", "antigravity", "ollama")
FAMILIES = {"claude": "anthropic", "codex": "openai", "antigravity": "google", "ollama": "local"}
CODEX_MODELS = ("gpt-6.1-terra", "gpt-6.2-sol", "gpt-6.2-astra", "gpt-6.1-sol", "gpt-6-astra", "o3", "o4-mini")
OLLAMA_MODELS = ("qwen3-coder-next", "qwen3-coder:30b", "qwen3.8:27b", "deepseek-r1:32b")
EXECUTOR_DEFAULTS: dict[str, dict[str, tuple[str, str]]] = {
    "claude": model_tiers.DEFAULTS,
    "codex": {
        "low": ("gpt-6.1-terra", "medium"), "medium": ("gpt-6.2-sol", "high"),
        "high": ("gpt-6.2-astra", "high"), "xhigh": ("gpt-6.2-astra", "xhigh"), "max": ("gpt-6.2-astra", "max"),
    },
    "antigravity": {
        "low": ("gemini-4-neon-low", "low"), "medium": ("gemini-4-neon-medium", "medium"),
        "high": ("gemini-4-neon-high", "high"), "xhigh": ("gemini-4-neon-high", "high"), "max": ("gemini-4-neon-xhigh", "xhigh"),
    },
    "ollama": {
        "low": ("qwen3-coder-next", "medium"), "medium": ("qwen3-coder-next", "high"),
        "high": ("qwen3-coder-next", "high"), "xhigh": ("qwen3-coder-next", "xhigh"), "max": ("qwen3-coder-next", "max"),
    },
}
ANTIGRAVITY_MODELS = tuple(dict.fromkeys(model for model, _ in EXECUTOR_DEFAULTS["antigravity"].values()))
# Before v25 the worker translated the migration's Google aliases to native variants at read time.
_V24_GOOGLE = {
    ("low", "gemini-flash", "medium"): ("gemini-3.8-flash-medium", "medium"),
    ("medium", "gemini-pro", "high"): ("gemini-4-argon-high", "high"),
    ("high", "gemini-pro", "xhigh"): ("gemini-4-neon-xhigh", "xhigh"),
}
EXECUTOR_SCHEMA = 24
MAX_MODEL = 64
_CODEX_RE = re.compile(r"(?:gpt|o[1-9]|codex)-[a-z0-9.]+(-[a-z0-9.]+)*")
_AGY_RE = re.compile(r"(?:gemini|agy)-[a-z0-9.]+(-[a-z0-9.]+)*")
_OLLAMA_RE = re.compile(r"(?:qwen|deepseek|gemma|mistral|devstral|glm|gpt-oss)[a-z0-9._-]*(?::[a-zA-Z0-9._-]+)?")


def valid_executor_model(provider: str, model: object) -> bool:
    if not isinstance(model, str) or not 1 <= len(model) <= MAX_MODEL:
        return False
    if provider == "claude":
        return model_tiers.valid_model(model)
    if provider == "codex":
        return model in CODEX_MODELS or _CODEX_RE.fullmatch(model) is not None
    if provider == "antigravity":
        return model in ANTIGRAVITY_MODELS or _AGY_RE.fullmatch(model) is not None
    if provider == "ollama":
        return model in OLLAMA_MODELS or _OLLAMA_RE.fullmatch(model) is not None
    return False


def model_family(model: str) -> str | None:
    for provider in PROVIDERS:
        if valid_executor_model(provider, model):
            return provider
    return None


DEFAULT_ENABLED = {"claude": True, "codex": True, "antigravity": False, "ollama": False}


def _default_state() -> dict[str, tuple[bool, dict[str, tuple[str, str]]]]:
    return {provider: (DEFAULT_ENABLED[provider], dict(tiers)) for provider, tiers in EXECUTOR_DEFAULTS.items()}


def executor_state(db: sqlite3.Connection, version: int) -> dict[str, tuple[bool, model_tiers.Tiers]]:
    state = _default_state()
    legacy = version < FIVE_TIER_SCHEMA
    if legacy:
        state["codex"][1].update(medium=("gpt-6.1-sol", "high"), high=("gpt-6-astra", "high"))
        state["antigravity"][1].update({d: pair for (d, _, _), pair in _V24_GOOGLE.items()})

    if version < EXECUTOR_SCHEMA:
        return state

    entries = v24_rows(db) if legacy else stored_executor_rows(db, DIFFICULTIES, DEFAULT_ENABLED, valid_executor_model, EFFORTS)
    for provider, (enabled, rows) in entries.items():
        if legacy and provider == "antigravity":
            rows = {d: _V24_GOOGLE.get((d, *pair), pair) for d, pair in rows.items()}
        state[provider] = (enabled, state[provider][1] | rows)
    return state


def list_executors(db: sqlite3.Connection) -> list[dict]:
    """Both Settings views read Claude's authoritative, repairable rows."""
    state = executor_state(db, db.execute("PRAGMA user_version").fetchone()[0])
    claude = model_tiers.stored(db)
    catalog = {"claude": model_tiers.MODELS, "codex": CODEX_MODELS, "antigravity": ANTIGRAVITY_MODELS, "ollama": OLLAMA_MODELS}
    result = []
    for provider, (enabled, table) in state.items():
        rows = claude if provider == "claude" else table
        result.append({
            "provider": provider, "family": FAMILIES[provider], "enabled": enabled, "models": list(catalog[provider]),
            "tiers": [{"difficulty": d, "model": pair and pair[0], "effort": pair and pair[1]} for d, pair in rows.items()],
        })
    return result


def read_executor_tiers(root: Path) -> dict[str, tuple[bool, dict[str, tuple[str, str]]]]:
    """Read-only lookup of `(enabled, {difficulty: (model, effort)})` per provider."""
    path = root / "db" / "lattice.sqlite"
    if not path.is_file():
        return _default_state()
    db = sqlite3.connect(f"file:{quote(os.fspath(path))}?mode=ro", uri=True, timeout=5)
    try:
        db.execute("BEGIN")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        state = executor_state(db, version)
        if version >= model_tiers.SCHEMA:
            state["claude"] = (state["claude"][0], model_tiers.tiers(db))
        return state
    except sqlite3.Error as error:
        if getattr(error, "sqlite_errorcode", 0) & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            raise
        raise TierError("executor_tiers: unreadable") from None
    finally:
        db.close()


def set_executor_tier(
    tx: Context, provider: str, difficulty: str | None, model: str | None, effort: str | None, enabled: bool | None,
) -> None:
    """Update a provider's difficulty tier and/or enabled flag; keep `model_tiers` synced when `provider == 'claude'`."""
    if enabled is not None:
        tx.db.execute("UPDATE executor_tiers SET enabled = ? WHERE provider = ?", (1 if enabled else 0, provider))
    if difficulty is not None and model is not None and effort is not None:
        if provider == "claude":
            model_tiers.set_tier(tx, difficulty, model, effort)
            return
        cur_enabled = tx.db.execute(
            "SELECT COALESCE(MIN(enabled), ?) FROM executor_tiers WHERE provider = ?",
            (DEFAULT_ENABLED[provider], provider),
        ).fetchone()[0]
        tx.db.execute(
            """INSERT INTO executor_tiers (provider, difficulty, model, effort, enabled) VALUES (?, ?, ?, ?, ?)
               ON CONFLICT (provider, difficulty) DO UPDATE SET model = excluded.model, effort = excluded.effort""",
            (provider, difficulty, model, effort, cur_enabled),
        )


def write_quota_cache(root: Path, cards: list[dict], observed_at: float | None = None) -> None:
    """Persist fresh connection-probe quota windows so the worker router can score headroom without spawning CLIs per tick."""
    state_dir = root / "state"
    if not state_dir.is_dir():
        return
    stamp = time() if observed_at is None else observed_at
    payload = {"observedAt": stamp, "providers": {}}
    for card in cards:
        provider, state = card.get("provider"), card.get("state")
        if provider not in PROVIDERS:
            continue
        payload["providers"][provider] = {"state": state, "windows": card.get("windows", [])}
    target = state_dir / "quotas.json"
    tmp = state_dir / "quotas.json.tmp"
    try:
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        tmp.chmod(0o600)
        os.replace(tmp, target)
    except OSError:
        pass


SESSION_QUOTA = "claude-session-quota.json"


def write_session_quota(root: Path, windows: list[dict], observed_at: float) -> None:
    """Keep the newest quota windows a Claude session reported, for a login whose usage read is unavailable. Slots run
    at once, so the compare and replace hold a lock: a stored reading observed at or after `observed_at` stays."""
    target = root / "state" / SESSION_QUOTA
    tmp = None
    try:
        with open(os.open(target.with_name(target.name + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)) as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if _session_quota_at(target) >= observed_at:
                return
            descriptor, tmp = tempfile.mkstemp(dir=target.parent, prefix=target.name + ".", suffix=".tmp")  # mode 0600
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump({"windows": windows, "observedAt": observed_at}, handle)
            os.replace(tmp, target)
    except OSError:
        if tmp is not None:
            Path(tmp).unlink(missing_ok=True)


def _session_quota_at(target: Path) -> float:
    try:
        stored = json.loads(target.read_text(encoding="utf-8"))["observedAt"]
        stored = float(stored) if type(stored) in (int, float) else 0.0
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        return 0.0
    return stored if isfinite(stored) else 0.0


def read_session_quota(root: Path) -> list:
    """The windows `write_session_quota` kept, or none when there are none readable; each window is checked by its reader."""
    try:
        data = json.loads((root / "state" / SESSION_QUOTA).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    windows = data.get("windows") if isinstance(data, dict) else None
    return windows if isinstance(windows, list) else []


def drop_session_quota(root: Path) -> None:
    """Forget the kept reading, so a new login never inherits the old account's quota."""
    (root / "state" / SESSION_QUOTA).unlink(missing_ok=True)


def read_quota_cache(root: Path) -> tuple[float, dict[str, dict]] | None:
    """Return `(observed_at, providers_map)` when `<root>/state/quotas.json` exists and is well-formed."""
    target = root / "state" / "quotas.json"
    if not target.is_file():
        return None
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        observed = float(data["observedAt"])
        providers = data["providers"]
        if not isinstance(providers, dict):
            return None
        return observed, providers
    except (OSError, ValueError, KeyError, TypeError):
        return None
