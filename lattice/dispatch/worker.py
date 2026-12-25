"""What every slot of one worker shares."""

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
import shlex
import sys
from typing import Any

from lattice.worker.agent_user import AgentUser

from .probe import ProviderProbe

# Nothing to do now: no work, or the provider's window is spent (the queue does not hold the issue, so claiming
# again at once would only hit the limit again). After a retry the cause may be a blip. A pause, an ask that waits for a provider and a
# reply that does wait `paused`, twice as long each time it has not helped, `longest` at most; once an ask has waited `told` the owner hears.
WAIT_SECONDS = {"idle": 5, "usage": 300, "retry": 5, "paused": 10, "longest": 300, "told": 1800}


def growing(tries: int) -> float:
    """How long to wait after `tries` waits that did not help."""
    return min(WAIT_SECONDS["paused"] * 2 ** min(tries, 20), WAIT_SECONDS["longest"])


@dataclass
class Hold:
    """What an issue, or an owner's message, waits for: a provider, since when, and until when it is not tried again."""

    since: float
    before: float = 0.0
    provider: str = ""
    owner: bool = False  # only the owner can end it
    why: str = ""
    tries: int = 0
    answered: int = 0  # its failures after which the provider answered the probe


@dataclass
class Worker:
    """The owner's root, the folder its runs are made in, the user its agent CLIs run as, and the journal that holds the worker-wide state (the infra streak, the pause and its request: slot 0's journal), the
    lock a streak decision holds from reading the streak to writing it, and whether slots may still claim: `admitting`
    is cleared when the loop records a stop or a failure, and by a usage settle once its release is accepted (under
    `settling`, which every claim also holds from its check to its receipt); only the loop sets it again, when a pause
    heals or the hold ends. `provider` is the probe that says whether the provider answers when a failed session's CLI did not say
    whose fault it was, when the host asks for one. `health` is what the stages' sessions found of each provider, `held` what
    waits for one, by issue or message id. The last two describe the time since the last success: the pauses for this machine's trouble,
    and when the spent usage window opens again."""

    journal: Path
    root: Path
    runs: Path
    agent: AgentUser
    settling: asyncio.Lock = field(default_factory=asyncio.Lock)
    admitting: bool = True
    provider: ProviderProbe | None = None
    health: dict[str, Any] = field(default_factory=dict)
    held: dict[str, Hold] = field(default_factory=dict)
    pauses: int = 0
    hold_until: str | None = None


def command(root: Path, *words: str) -> str:
    """A `python -I -m lattice` command line for the owner to run against `root`, with the interpreter that runs this worker.
    `-I` keeps the owner's current directory off the import path: from a source checkout, `-m lattice` would otherwise load
    that checkout instead of the installed code, as the deployed worker's own launch avoids."""
    return " ".join([shlex.quote(sys.executable), "-I -m lattice --root", shlex.quote(str(root)), *map(shlex.quote, words)])
