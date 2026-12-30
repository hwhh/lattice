"""SQLite storage for private GitHub accounts and their credentials."""

from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from hashlib import sha256
import os
from pathlib import Path
import re
import secrets
import sqlite3

# Keep these values aligned with the schema PRAGMAs below.
_APPLICATION_ID = int.from_bytes(b"LAUT")
_SCHEMA_VERSION = 2
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
_MEMBER_ID = re.compile(r"[1-9][0-9]{0,18}")

_SCHEMA = (
    """
    CREATE TABLE accounts (
        id INTEGER PRIMARY KEY,
        github_id INTEGER NOT NULL UNIQUE CHECK (github_id > 0),
        role TEXT NOT NULL CHECK (role IN ('owner', 'member')),
        enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1))
    ) STRICT
    """,
    """
    CREATE TABLE login_attempts (
        state_hash BLOB PRIMARY KEY,
        browser_hash BLOB NOT NULL,
        verifier TEXT NOT NULL,
        expires_at INTEGER NOT NULL,
        native_challenge TEXT,
        app_state TEXT,
        CHECK ((native_challenge IS NULL) = (app_state IS NULL))
    ) STRICT
    """,
    """
    CREATE TABLE sessions (
        credential_hash BLOB PRIMARY KEY,
        account_id INTEGER NOT NULL REFERENCES accounts (id) ON DELETE CASCADE,
        purpose TEXT NOT NULL CHECK (purpose IN ('browser', 'native')),
        expires_at INTEGER NOT NULL
    ) STRICT
    """,
    """
    CREATE TABLE native_grants (
        grant_hash BLOB PRIMARY KEY,
        account_id INTEGER NOT NULL REFERENCES accounts (id) ON DELETE CASCADE,
        challenge TEXT NOT NULL,
        expires_at INTEGER NOT NULL
    ) STRICT
    """,
    "CREATE INDEX login_attempts_by_expiry ON login_attempts (expires_at)",
    "CREATE INDEX sessions_by_expiry ON sessions (expires_at)",
    "CREATE INDEX native_grants_by_expiry ON native_grants (expires_at)",
    "PRAGMA application_id = 0x4c415554",
    "PRAGMA user_version = 2",
)


class AuthStoreRejected(RuntimeError):
    """The supplied path does not contain a compatible auth database."""


class OwnerSessionRequired(PermissionError):
    """The request did not present a current owner credential."""


class InvalidMemberID(ValueError):
    """A membership target is not a canonical GitHub ID."""


@dataclass(frozen=True)
class Account:
    id: int
    role: str
    github_id: int | None

    @property
    def actor_id(self) -> str:
        """Stable across auth database replacement, unlike the local account row number."""
        return f"github:{self.github_id}" if self.github_id is not None else f"local:{self.id}"


@dataclass(frozen=True)
class Membership:
    id: int
    github_id: int
    enabled: bool


@dataclass(frozen=True)
class LoginAttempt:
    state: str = field(repr=False)
    browser_binding: str = field(repr=False)
    verifier: str = field(repr=False)


@dataclass(frozen=True)
class BoundAttempt:
    verifier: str = field(repr=False)
    native_challenge: str | None
    app_state: str | None = field(repr=False)


def _valid_github_id(github_id: int) -> bool:
    return type(github_id) is int and 0 < github_id < 2**63


def _member_github_id(value: str) -> int:
    if _MEMBER_ID.fullmatch(value):
        github_id = int(value)
        if _valid_github_id(github_id):
            return github_id
    raise InvalidMemberID("expected a canonical GitHub ID")


def _digest(token: str) -> bytes:
    return sha256(token.encode("ascii")).digest()


def _presented_digest(token: str | None) -> bytes | None:
    if isinstance(token, str) and len(token) == 43 and _TOKEN.fullmatch(token):
        return _digest(token)
    return None


def _expires_at(now: int, ttl: int) -> int:
    if type(now) is not int or type(ttl) is not int or now < 0 or ttl <= 0 or now + ttl >= 2**63:
        raise ValueError("invalid auth clock or lifetime")
    return now + ttl


def _lookup_session(
    db: sqlite3.Connection, credential_hash: bytes, *, now: int, purpose: str = "browser",
) -> Account | None:
    account = db.execute(
        """
        SELECT accounts.id, accounts.role, accounts.github_id
        FROM sessions JOIN accounts ON accounts.id = sessions.account_id
        WHERE sessions.credential_hash = ? AND sessions.expires_at > ?
          AND sessions.purpose = ? AND accounts.enabled = 1
        """,
        (credential_hash, now, purpose),
    ).fetchone()
    return Account(*account) if account else None


class AuthStore:
    """Bind to an explicit SQLite file, with epoch seconds supplied by the caller."""

    def __init__(self, path: Path):
        self._path = path.resolve()

    @contextmanager  # ty: ignore[deprecated]
    def _connect(self, *, allow_empty: bool = False) -> Iterator[sqlite3.Connection]:
        # Opening a foreign DB through SQLite could recover a journal or create WAL sidecars.
        with self._path.open("rb") as file:
            header = file.read(72)
        marked = header.startswith(b"SQLite format 3\x00") and header[68:72] == b"LAUT"
        if not marked and not (allow_empty and not header):
            raise AuthStoreRejected("expected a Lattice auth database")
        # SQLite stores user_version at offset 60. Refuse old sandboxes before opening them read-write.
        if marked and int.from_bytes(header[60:64]) != _SCHEMA_VERSION:
            raise AuthStoreRejected("expected a compatible Lattice auth schema")

        db = sqlite3.connect(self._path.as_uri() + "?mode=rw", uri=True, isolation_level="IMMEDIATE")
        with closing(db), db:
            db.execute("PRAGMA foreign_keys = ON")
            if allow_empty:
                # Validate again after taking the lock, in case another provisioner won.
                db.execute("BEGIN IMMEDIATE")
            application_id = db.execute("PRAGMA application_id").fetchone()[0]
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if (application_id, version) != (_APPLICATION_ID, _SCHEMA_VERSION):
                empty = allow_empty and (application_id, version) == (0, 0) and (
                    db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone() is None
                )
                if not empty:
                    raise AuthStoreRejected("expected a compatible Lattice auth schema")
            yield db

    def check_ready(self) -> None:
        """Require a compatible auth database with an enabled owner."""
        with self._connect() as db:
            db.execute("SELECT state_hash, browser_hash, verifier, expires_at, native_challenge, app_state "
                       "FROM login_attempts LIMIT 0")
            db.execute("SELECT credential_hash, account_id, expires_at, purpose FROM sessions LIMIT 0")
            db.execute("SELECT grant_hash, account_id, challenge, expires_at FROM native_grants LIMIT 0")
            owner = db.execute(
                "SELECT id, github_id FROM accounts WHERE role = 'owner' AND enabled = 1 LIMIT 1",
            ).fetchone()
            if owner is None:
                raise AuthStoreRejected("expected an enabled owner")

    def bootstrap_owner(self, github_id: int) -> Account | None:
        """Provision the first owner into a new file. Return None if already provisioned."""
        if not _valid_github_id(github_id):
            raise ValueError("expected a positive numeric GitHub ID")
        try:
            fd = os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)

        with self._connect(allow_empty=True) as db:
            if db.execute("PRAGMA application_id").fetchone()[0] == _APPLICATION_ID:
                return None

            for statement in _SCHEMA:
                db.execute(statement)
            owner = db.execute(
                "INSERT INTO accounts (github_id, role) VALUES (?, 'owner') RETURNING id, role, github_id",
                (github_id,),
            ).fetchone()
            return Account(*owner)

    def create_attempt(
        self, *, now: int, ttl: int, native_challenge: str | None = None, app_state: str | None = None,
    ) -> LoginAttempt:
        expires_at = _expires_at(now, ttl)
        state = secrets.token_urlsafe(32)
        browser_binding = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(32)
        with self._connect() as db:
            db.execute("DELETE FROM login_attempts WHERE expires_at <= ?", (now,))
            db.execute(
                "INSERT INTO login_attempts VALUES (?, ?, ?, ?, ?, ?)",
                (_digest(state), _digest(browser_binding), verifier, expires_at, native_challenge, app_state),
            )
        return LoginAttempt(state, browser_binding, verifier)

    def consume_attempt(self, state: str | None, browser_binding: str | None, *, now: int) -> str | None:
        attempt = self.consume_bound_attempt(state, browser_binding, now=now)
        return attempt.verifier if attempt else None

    def consume_bound_attempt(
        self, state: str | None, browser_binding: str | None, *, now: int,
    ) -> BoundAttempt | None:
        state_hash = _presented_digest(state)
        browser_hash = _presented_digest(browser_binding)
        if state_hash is None or browser_hash is None:
            return None

        with self._connect() as db:
            attempt = db.execute(
                """
                DELETE FROM login_attempts
                WHERE state_hash = ? AND browser_hash = ? AND expires_at > ?
                RETURNING verifier, native_challenge, app_state
                """,
                (state_hash, browser_hash, now),
            ).fetchone()
        return BoundAttempt(*attempt) if attempt else None

    def create_session(self, github_id: int, *, now: int, ttl: int) -> str | None:
        if not _valid_github_id(github_id):
            return None

        expires_at = _expires_at(now, ttl)
        credential = secrets.token_urlsafe(32)
        with self._connect() as db:
            session = db.execute(
                """
                INSERT INTO sessions (credential_hash, account_id, purpose, expires_at)
                SELECT ?, id, 'browser', ? FROM accounts WHERE github_id = ? AND enabled = 1
                RETURNING account_id
                """,
                (_digest(credential), expires_at, github_id),
            ).fetchone()
            if session:
                db.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
        return credential if session else None

    def create_native_grant(self, github_id: int, challenge: str, *, now: int, ttl: int) -> str | None:
        if not _valid_github_id(github_id):
            return None

        expires_at = _expires_at(now, ttl)
        grant = secrets.token_urlsafe(32)
        with self._connect() as db:
            db.execute("DELETE FROM native_grants WHERE expires_at <= ?", (now,))
            row = db.execute(
                """
                INSERT INTO native_grants (grant_hash, account_id, challenge, expires_at)
                SELECT ?, id, ?, ? FROM accounts WHERE github_id = ? AND enabled = 1
                RETURNING account_id
                """,
                (_digest(grant), challenge, expires_at, github_id),
            ).fetchone()
        return grant if row else None

    def redeem_native_grant(
        self, grant: str, challenge: str, *, clock: Callable[[], float], ttl: int,
    ) -> tuple[str, Account] | None:
        grant_hash = _presented_digest(grant)
        if grant_hash is None:
            return None

        with self._connect() as db:
            # The grant can expire while SQLite waits for the writer lock.
            db.execute("BEGIN IMMEDIATE")
            now = int(clock())
            expires_at = _expires_at(now, ttl)
            row = db.execute(
                """
                DELETE FROM native_grants
                WHERE grant_hash = ? AND challenge = ? AND expires_at > ?
                  AND account_id IN (SELECT id FROM accounts WHERE enabled = 1)
                RETURNING account_id
                """,
                (grant_hash, challenge, now),
            ).fetchone()
            if row is None:
                return None

            credential = secrets.token_urlsafe(32)
            db.execute(
                "INSERT INTO sessions (credential_hash, account_id, purpose, expires_at) VALUES (?, ?, 'native', ?)",
                (_digest(credential), row[0], expires_at),
            )
            account = db.execute("SELECT id, role, github_id FROM accounts WHERE id = ?", row).fetchone()
            db.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
        return credential, Account(*account)

    def lookup_session(self, credential: str | None, *, now: int, purpose: str = "browser") -> Account | None:
        credential_hash = _presented_digest(credential)
        if credential_hash is None:
            return None

        with self._connect() as db:
            return _lookup_session(db, credential_hash, now=now, purpose=purpose)

    def revoke_session(self, credential: str | None) -> None:
        credential_hash = _presented_digest(credential)
        if credential_hash is not None:
            with self._connect() as db:
                db.execute("DELETE FROM sessions WHERE credential_hash = ? AND purpose = 'browser'", (credential_hash,))

    def revoke_native_session(self, credential: str | None, *, now: int) -> bool:
        credential_hash = _presented_digest(credential)
        if credential_hash is None:
            return False
        with self._connect() as db:
            row = db.execute(
                """
                DELETE FROM sessions
                WHERE credential_hash = ? AND purpose = 'native' AND expires_at > ?
                  AND account_id IN (SELECT id FROM accounts WHERE enabled = 1)
                RETURNING account_id
                """,
                (credential_hash, now),
            ).fetchone()
        return row is not None

    @contextmanager  # ty: ignore[deprecated]
    def _owner_connection(
        self, credential: str | None, *, clock: Callable[[], float], write: bool = False,
    ) -> Iterator[sqlite3.Connection]:
        credential_hash = _presented_digest(credential)
        if credential_hash is None:
            raise OwnerSessionRequired
        with self._connect() as db:
            # Authorization and membership access share a transaction. Writers lock before reading the session.
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            account = _lookup_session(db, credential_hash, now=int(clock()))
            if account is None or account.role != "owner":
                raise OwnerSessionRequired
            yield db

    def list_members(self, credential: str | None, *, clock: Callable[[], float]) -> list[Membership]:
        with self._owner_connection(credential, clock=clock) as db:
            members = db.execute(
                "SELECT id, github_id, enabled FROM accounts WHERE role = 'member' ORDER BY id",
            )
            return [Membership(id, github_id, bool(enabled)) for id, github_id, enabled in members]

    def admit_member(
        self, credential: str | None, github_id: str, *, clock: Callable[[], float],
    ) -> Membership | None:
        with self._owner_connection(credential, clock=clock, write=True) as db:
            member = db.execute(
                """
                INSERT INTO accounts (github_id, role) VALUES (?, 'member')
                ON CONFLICT(github_id) DO NOTHING
                RETURNING id, github_id, enabled
                """,
                (_member_github_id(github_id),),
            ).fetchone()
            return Membership(member[0], member[1], bool(member[2])) if member else None

    def disable_member(self, credential: str | None, github_id: str, *, clock: Callable[[], float]) -> bool:
        with self._owner_connection(credential, clock=clock, write=True) as db:
            member = db.execute(
                """
                UPDATE accounts SET enabled = 0 WHERE github_id = ? AND role = 'member'
                RETURNING id
                """,
                (_member_github_id(github_id),),
            ).fetchone()
            if member is None:
                return False
            db.execute("DELETE FROM sessions WHERE account_id = ?", member)
            db.execute("DELETE FROM native_grants WHERE account_id = ?", member)
            return True
