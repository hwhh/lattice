"""The one decision of whose fault a failed session is: the stage tick, the PM's decide session (through the tick) and the reply to an
owner's message all act on it. The CLI's own evidence decides; only when it gave none is the provider probe asked, if the host runs one,
and a failure the provider still answers for is counted, so a defect that fails every session ends its ask."""

from collections.abc import Iterator
from errno import EDQUOT, EIO, EMFILE, ENFILE, ENOSPC
from pathlib import Path
import sqlite3

from lattice.domain.scrub import one_line
from lattice.worker.fault import SessionFault
from lattice.worker.wire import QueueBusy

from .probe import ProviderProbe

PROVIDER_PAUSE = "infra-streak:provider"
MACHINE_PAUSE = "infra-streak:machine"
_PASSING_ERRNO = (ENOSPC, EDQUOT, EMFILE, ENFILE, EIO)
_PASSING_SQLITE = (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_FULL, sqlite3.SQLITE_IOERR)


async def judged(probe: ProviderProbe | None, state: Path, name: str, error: SessionFault) -> SessionFault:
    """The failure with its `whose` settled: the session's own, or what the probe (run directory `name`) met when it got no answer."""
    if error.whose != "unclear" or probe is None:
        return error
    met = await probe.asked(state, name, error.provider, error.difficulty)
    if met is None:
        return error
    if met.whose not in ("usage", "owner"):
        met.whose = "provider"
    met.elsewhere = error.elsewhere
    return met


def said(error: SessionFault) -> str:
    """The failure in one line, cut well under the queue's 1000-character reason limit, the same for every run of one cause."""
    return one_line(str(error), 300)


def provider_pause(error: SessionFault) -> str:
    """The pause that names what to probe: the provider and difficulty that failed, then why."""
    if error.provider is None:
        return f"{PROVIDER_PAUSE}: {said(error)}"
    return f"{PROVIDER_PAUSE} {error.provider} {error.difficulty or 'low'}: {said(error)}"


def paused_on(reason: str) -> tuple[str | None, str | None]:
    """The provider and difficulty a provider pause names; neither for one written before it named them."""
    words = reason.partition(": ")[0].split()[1:]
    return (words[0], words[1]) if len(words) == 2 else (None, None)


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
