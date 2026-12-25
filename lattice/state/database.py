"""Open a Lattice database and apply its pending schema migrations."""

import os
from pathlib import Path
import sqlite3

from .migrations import MIGRATIONS, apply_migrations

# SQLite cannot bind PRAGMA values.
_STAMP_SCHEMA_VERSION = "PRAGMA user_version = 33"
if _STAMP_SCHEMA_VERSION != f"PRAGMA user_version = {len(MIGRATIONS)}":
    raise RuntimeError("SQLite schema version stamp must match the migration count")
# The files this process has opened at a version it supports.
_opened: set[str] = set()


def _schema_version(db: sqlite3.Connection, file: str) -> int:
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version < 0:
        raise ValueError(f"{file} has invalid schema version {version}")
    # Upgraded under a running worker (a deploy): migrations are expand-only, and refusing it here would lose the finished run's result.
    if version > len(MIGRATIONS) and file not in _opened:
        raise ValueError(f"{file} has schema version {version}; this build supports {len(MIGRATIONS)}")
    return version


def open_db(path: str | os.PathLike[str]) -> sqlite3.Connection:
    """Open the explicit path. The caller owns the returned connection."""
    file = os.fspath(path)
    if file != ":memory:":
        Path(file).resolve().parent.mkdir(parents=True, exist_ok=True)

    db = sqlite3.connect(file, autocommit=True, timeout=5)
    try:
        # WAL conversion changes the file even if migration never begins.
        _schema_version(db, file)
        db.execute("PRAGMA journal_mode = WAL")
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("BEGIN IMMEDIATE")
        version = _schema_version(db, file)
        if version < len(MIGRATIONS):
            # With autocommit=True, executescript keeps the explicit SQL transaction open.
            apply_migrations(db, version)
            db.execute(_STAMP_SCHEMA_VERSION)
        db.execute("COMMIT")
        _opened.add(file)
    except BaseException:
        try:
            if db.in_transaction:
                db.execute("ROLLBACK")
        finally:
            db.close()
        raise
    return db
