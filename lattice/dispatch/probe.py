"""The provider probe (host.json `providerProbe`, off by default; removal recipe in docs/modules.md): when a
session process fails, one short tool-less session asks whether the provider answers. No answer means the provider is down
and the claim is held with no strike; a refusal for the usage limit is the usage hold; any other answer leaves the failure as
it was. The probe's own tokens are recorded on no session list, so the issue and its ask are not charged for them. Its result describes only the session it routed."""

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from lattice.runner.phase import SessionRunner, cleanup_phase
from lattice.runner.rundir import empty_run
from lattice.runner.service import AgentCall, AgentService
from lattice.stages.outcome import Attempt, Outcome, Retry, Usage
from lattice.worker.oracle import OracleProtocolError, OracleUsageLimit
from lattice.worker.oracle_process import OracleCleanupError, OracleProcessError

PROVIDER_PAUSE = "infra-streak:provider"
MAX_TURNS = 3
DEADLINE_MS = 60 * 1000
PROMPT = 'lattice-provider-probe: answer with {"ok": true} and nothing else.'
SCHEMA = {"type": "object", "additionalProperties": False, "required": ["ok"], "properties": {"ok": {"type": "boolean"}}}


class ProviderDown(Exception):
    """The provider did not answer the probe."""


@dataclass(frozen=True, slots=True)
class Held(Usage):
    """The provider is down: released as a usage hold (no strike), and the worker pauses on the provider until it answers."""


@dataclass(frozen=True, slots=True)
class ProviderProbe:
    root: Path
    runner: SessionRunner

    async def asked(self, state: Path, name: str, required_provider: str | None = None) -> Literal["answered", "usage", "down"]:
        """Run the probe session in run directory `name` (removed afterwards); a cleanup that cannot be proven is raised."""
        run = await asyncio.to_thread(empty_run, self.root, self.runner.controller.runs, name)
        call = AgentCall(
            issue_id="provider-probe", role="decide", difficulty="low", access="read", run=run,
            prompt=PROMPT, schema=SCHEMA, max_turns=MAX_TURNS, deadline_ms=DEADLINE_MS, required_provider=required_provider,
        )
        try:
            await AgentService(self.runner).execute(call, state, [])
            return "answered"
        except OracleCleanupError:
            raise
        except OracleUsageLimit:
            return "usage"
        except (OracleProtocolError, OracleProcessError):
            return "down"
        finally:
            await cleanup_phase(run, state, self.runner.controller.agent)

    async def require(self, state: Path, name: str) -> None:
        """Raise ProviderDown unless the provider answers the probe (a usage limit is an answer)."""
        if await self.asked(state, name) == "down":
            raise ProviderDown("the provider did not answer the probe")


async def whose(provider: ProviderProbe | None, attempt: Attempt, failed: Retry, failed_provider: str | None) -> Outcome:
    """What a failed session process was: `failed` with no probe or when the probe answers; with one, the usage hold when
    the provider reports its limit, the provider's hold when it does not answer."""
    if provider is None:
        return failed
    answer = await provider.asked(attempt.state, f"{attempt.request_id}-p", failed_provider)
    if answer == "usage":
        return Usage()
    if answer == "down":
        return Held()
    return failed
