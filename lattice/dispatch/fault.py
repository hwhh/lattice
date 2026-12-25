"""The one decision of whose fault a failed session is: the stage tick, the PM's decide session (through the tick) and the reply to an
owner's message all act on it. The CLI's own evidence decides, or, when it gave none, whether the provider answers the probe, if the host
runs one. A fault of the provider's, or one only the owner can put right, makes that ask wait (`wait`) and nothing else; one the provider
answers for is counted in the end, so a defect that fails every session ends its ask."""

from collections.abc import Iterator
from errno import EDQUOT, EIO, EMFILE, ENFILE, ENOSPC
from pathlib import Path
import sqlite3
from time import monotonic

from lattice.domain.scrub import one_line
from lattice.runner.service import ExecutorsCoolingDown
from lattice.worker.fault import SessionFault
from lattice.worker.wire import QueueBusy

from .worker import Hold, Worker, growing

ANSWERED_HOLDS = 20  # after this many failures of one ask whose provider answered the probe, the ask's next ones are counted
MACHINE_PAUSE = "infra-streak:machine"
_PASSING_ERRNO = (ENOSPC, EDQUOT, EMFILE, ENFILE, EIO)
_PASSING_SQLITE = (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_FULL, sqlite3.SQLITE_IOERR)


async def judged(worker: Worker, health: dict, state: Path, name: str, error: SessionFault) -> SessionFault:
    """The failure with its `whose` settled: the session's own, or what the probe (run directory `name`) met when it got no answer.
    `health` is what the caller's sessions found of each provider. One that other failures only keep cooling is tried by this ask at once,
    unless the probe gets no answer: each ask waits for its own."""
    if error.whose in ("usage", "work"):
        return error
    met = await worker.provider.asked(state, name, error.provider, error.difficulty) if worker.provider is not None else None
    if met is None and isinstance(error, ExecutorsCoolingDown):
        health[error.provider].cooldown_until, error.elsewhere = 0.0, True
        return error
    if met is None:
        error.answered = worker.provider is not None
        return error
    if error.whose != "unclear":
        return error
    if met.whose not in ("usage", "owner"):
        met.whose = "provider"
    met.elsewhere = error.elsewhere
    return met


def wait(worker: Worker, key: str, error: SessionFault) -> bool:
    """Make the issue or message `key` wait for the provider that failed it, longer each time; no other work waits. False when the
    provider has answered so often that the failure counts against it after all."""
    now = monotonic()
    hold = worker.held.setdefault(key, Hold(now))
    hold.provider, hold.owner, hold.why = error.provider or "the provider", error.whose == "owner", said(error)
    hold.before = now if error.elsewhere else now + growing(hold.tries)
    hold.tries += not error.elsewhere
    hold.answered += error.answered
    return not counted(worker, key)


def counted(worker: Worker, key: str) -> bool:
    return key in worker.held and worker.held[key].answered > ANSWERED_HOLDS


def said(error: SessionFault) -> str:
    """The failure in one line, cut well under the queue's 1000-character reason limit, the same for every run of one cause."""
    return one_line(str(error), 300)


def _causes(error: BaseException | None) -> Iterator[BaseException]:
    while error is not None:
        yield error
        error = error.__cause__


def machine_trouble(error: Exception) -> str | None:
    """What passing trouble of this machine an exception is (a full disk, too many open files, a busy database), or None."""
    for cause in _causes(error):
        passing = (isinstance(cause, QueueBusy) or isinstance(cause, OSError) and cause.errno in _PASSING_ERRNO
                   or isinstance(cause, sqlite3.Error) and (getattr(cause, "sqlite_errorcode", None) or 0) & 0xFF in _PASSING_SQLITE)
        if passing:
            return cause.strerror if isinstance(cause, OSError) and cause.strerror else one_line(str(cause), 300)
    return None
