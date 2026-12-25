"""Durable worker state.

The caller owns serialization and supplies the canonical journal path.
"""

from errno import ENOENT, EIO, errorcode
import json
import os
from pathlib import Path
import re
import stat
from tempfile import mkstemp
from typing import Literal, NotRequired, TypedDict, cast, get_args
from uuid import uuid4

from lattice.worker.queue_models import Stage


class RunRecord(TypedDict):
    requestId: str
    stage: NotRequired[Stage]
    repo: NotRequired[str]
    issueId: NotRequired[str]
    identifier: NotRequired[str]
    claimId: NotRequired[str]
    token: NotRequired[str]
    unlaunched: NotRequired[Literal[True]]
    mergeArmed: NotRequired[Literal[True]]
    crashed: NotRequired[Literal[True]]  # this run's own error ended the worker, which a stopped worker or Mac leaves unsaid


class Journal(TypedDict):
    infraStreak: int
    paused: NotRequired[bool]
    pauseReason: NotRequired[str]
    run: NotRequired[RunRecord]


class JournalReadError(ValueError):
    """The journal path could not be read as worker state."""


type Recovery = Literal["infra", "main", "manual"]
type JournalPath = str | os.PathLike[str]

_MAX_BYTES = 2 * 1024 * 1024
_MAX_SAFE_INTEGER = (1 << 53) - 1
REQUEST_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,69}")
_SLOT_PREFIX = re.compile(r"s([1-3])-")
_STAGES = get_args(Stage.__value__)
_CLAIM_KEYS = {"issueId", "claimId", "token"}
_RUN_KEYS = _CLAIM_KEYS | {"requestId", "stage", "repo", "identifier", "unlaunched", "mergeArmed", "crashed"}
_RECOVERY: dict[str, Recovery] = {"infra-streak": "infra", "main-red": "main", "main-unproven": "main"}
_RANK = {"infra": 0, "main": 1, "manual": 2}
# A reason outside _RECOVERY is manual: nothing clears it but `resume`, so the owner's pause needs no entry of its own.
OWNER_PAUSE = "owner"


def new_request_id(slot: int, marker: str = "") -> str:
    """Slot n >= 1 names its runs `s<n>-<hex>`, so a sweep can tell whose directory it is looking at; slot 0 keeps the bare hex.
    A `marker` goes before the hex (`audit-<hex>`, `s<n>-audit-<hex>`), for a run that is not a claim's."""
    name = f"{marker}-{uuid4().hex}" if marker else uuid4().hex
    return f"s{slot}-{name}" if slot else name


def request_slot(request_id: str) -> int:
    """The slot that owns a run directory: n for `s<n>-*`, which its consultations extend; 0 for any other name."""
    prefix = _SLOT_PREFIX.match(request_id)
    return int(prefix[1]) if prefix else 0


def _valid_run(run: object) -> bool:
    if not isinstance(run, dict) or run.keys() - _RUN_KEYS:
        return False
    request_id = run.get("requestId")
    if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
        return False
    if "stage" in run and run["stage"] not in _STAGES:
        return False
    if run.keys() <= {"requestId", "stage", "repo"}:
        return True
    return (
        "stage" in run
        and all(isinstance(run.get(key), str) and run[key] for key in _CLAIM_KEYS)
        and ("identifier" not in run or isinstance(run["identifier"], str))
        and all(key not in run or run[key] is True for key in ("unlaunched", "mergeArmed", "crashed"))
    )


def _valid_journal(value: object) -> bool:
    if not isinstance(value, dict) or value.keys() - {"infraStreak", "paused", "pauseReason", "run"}:
        return False
    streak = value.get("infraStreak")
    return (
        isinstance(streak, float) and 0 <= streak <= _MAX_SAFE_INTEGER and streak.is_integer()
        and ("paused" not in value or isinstance(value["paused"], bool))
        and ("pauseReason" not in value or isinstance(value["pauseReason"], str))
        and ("run" not in value or _valid_run(value["run"]))
    )


def _invalid_constant(_: str) -> None:
    raise ValueError("invalid JSON constant")


def read_journal(path: JournalPath) -> Journal:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        if error.errno == ENOENT:
            return {"infraStreak": 0}
        raise JournalReadError(f"journal {path} is unreadable ({errorcode.get(error.errno, 'unknown')})") from None

    malformed = f"journal {path} is malformed"
    try:
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size >= _MAX_BYTES:
                raise JournalReadError(malformed)
            data = bytearray()
            while len(data) < _MAX_BYTES:
                chunk = os.read(fd, _MAX_BYTES - len(data))
                if not chunk:
                    break
                data.extend(chunk)
        finally:
            os.close(fd)
    except OSError as error:
        raise JournalReadError(f"journal {path} is unreadable ({errorcode.get(error.errno, 'unknown')})") from None
    value = _decode(data)
    if value is None:
        raise JournalReadError(malformed)
    return value


def _decode(data: bytes | bytearray) -> Journal | None:
    if len(data) >= _MAX_BYTES:
        return None
    try:
        # JSON.parse uses binary64 for both integral and fractional syntax.
        value = json.loads(data.decode("utf-8", errors="replace"), parse_int=float, parse_constant=_invalid_constant)
    except (ValueError, RecursionError):
        return None
    if not _valid_journal(value):
        return None
    value["infraStreak"] = int(value["infraStreak"])
    return cast(Journal, value)


def _encode(value: object) -> bytes:
    # Escape lone UTF-16 surrogates like JSON.stringify while keeping ordinary UTF-8 compact.
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8", "backslashreplace")


def _write_durable(path: JournalPath, value: object) -> None:
    path = Path(path)
    data = _encode(value)
    fd, temp = mkstemp(dir=path.parent, prefix=f"{path.name}.", suffix=".tmp")
    try:
        try:
            remaining = memoryview(data)
            while remaining:
                written = os.write(fd, remaining)
                if not written:
                    raise OSError(EIO, "journal write made no progress")
                remaining = remaining[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise

    dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def recovery_for(reason: str | None) -> Recovery:
    return _RECOVERY.get((reason or "").partition(":")[0], "manual")


def sticky_reason(current: str | None, next_reason: str | None) -> str | None:
    if next_reason is None or _RANK[recovery_for(next_reason)] < _RANK[recovery_for(current)]:
        return current
    return next_reason


def write_journal(path: JournalPath, next_state: Journal) -> None:
    """Refuse a corrupt journal or one it could not read back, and carry forward any pause on disk."""
    current = read_journal(path)
    if current.get("paused"):
        next_state = next_state.copy()
        next_state["paused"] = True
        reason = sticky_reason(current.get("pauseReason"), next_state.get("pauseReason"))
        if reason is None:
            next_state.pop("pauseReason", None)
        else:
            next_state["pauseReason"] = reason
    if _decode(_encode(next_state)) is None:
        raise ValueError(f"journal {path} write refused: the next state is malformed")
    _write_durable(path, next_state)


def update(path: JournalPath, **changes: object) -> None:
    """Set the named keys on the journal as it is now on disk, or remove those given None, with no await between the read
    and the write: the one way production code changes a journal, so a write never carries another key's stale value."""
    journal = dict(read_journal(path))
    for key, value in changes.items():
        if value is None:
            journal.pop(key, None)
        else:
            journal[key] = value
    write_journal(path, cast(Journal, journal))


def clear_pause(path: JournalPath) -> None:
    """Raw reset, including any run. The caller guards owner resume."""
    _write_durable(path, {"infraStreak": 0})


def resume_if(path: JournalPath, reason: str | None) -> bool:
    """Clear a matching pause with no run, keeping the streak."""
    current = read_journal(path)
    if not current.get("paused") or "run" in current or current.get("pauseReason") != reason:
        return False
    _write_durable(path, {"infraStreak": current["infraStreak"]})
    return True


def pause_request(path: JournalPath) -> Path:
    """The file the owner leaves beside the journal to ask a running worker to stop between runs."""
    return Path(path).with_name("pause-request")


def pause_on_file(path: JournalPath) -> str | None:
    """Why a session the loop starts between ticks may not start: `owner pause` while the owner's request waits or after a
    slot took it, `worker paused` for any other pause on the journal; None when the worker is not pausing."""
    if pause_request(path).exists():  # the tick takes the request and stops the worker; no session starts first
        return "owner pause"
    journal = read_journal(path)
    if not journal.get("paused"):
        return None
    return "owner pause" if journal.get("pauseReason") == OWNER_PAUSE else "worker paused"


def take_pause_request(path: JournalPath) -> bool:
    """Write the owner pause a request asked for, then remove the request, so a crash between the two repeats it; a pause already on disk that only `resume` clears stays."""
    request = pause_request(path)
    if not request.exists():
        return False
    journal = read_journal(path)
    if not journal.get("paused") or recovery_for(journal.get("pauseReason")) != "manual":
        update(path, paused=True, pauseReason=OWNER_PAUSE)
    request.unlink(missing_ok=True)
    return True
