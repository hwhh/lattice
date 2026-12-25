"""What every slot of one worker shares."""

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
import shlex
import sys
from typing import Any

from lattice.worker.agent_user import AgentUser

from .probe import ProviderProbe


@dataclass
class Worker:
    """The owner's root, the folder its runs are made in, the user its agent CLIs run as, and the journal that holds the worker-wide state (the infra streak, the pause and its request: slot 0's journal), the
    lock a streak decision holds from reading the streak to writing it, and whether slots may still claim: `admitting`
    is cleared when the loop records a stop or a failure, and by a usage settle once its release is accepted (under
    `settling`, which every claim also holds from its check to its receipt); only the loop sets it again, when a pause
    heals or the hold ends. `provider` is the probe that says whether the provider answers when a failed session's CLI did not say
    whose fault it was, when the host asks for one. `health` is what the stages' sessions found of each provider. The last four describe the
    time since the last success: the pauses that claims were held on, the seconds waited in pauses, whether the owner was told of
    them, and when the spent usage window opens again."""

    journal: Path
    root: Path
    runs: Path
    agent: AgentUser
    settling: asyncio.Lock = field(default_factory=asyncio.Lock)
    admitting: bool = True
    provider: ProviderProbe | None = None
    health: dict[str, Any] = field(default_factory=dict)
    holds: int = 0
    waited: float = 0.0
    told: bool = False
    hold_until: str | None = None


def command(root: Path, *words: str) -> str:
    """A `python -I -m lattice` command line for the owner to run against `root`, with the interpreter that runs this worker.
    `-I` keeps the owner's current directory off the import path: from a source checkout, `-m lattice` would otherwise load
    that checkout instead of the installed code, as the deployed worker's own launch avoids."""
    return " ".join([shlex.quote(sys.executable), "-I -m lattice --root", shlex.quote(str(root)), *map(shlex.quote, words)])
