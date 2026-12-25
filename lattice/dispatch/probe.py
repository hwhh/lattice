"""The provider probe (host.json `providerProbe`, off by default; removal recipe in docs/modules.md): one short tool-less session on the
provider and difficulty that failed, which shows whether that provider answers. It is asked when a failed session's CLI did not say whose
fault it was, and before a pause a provider caused is cleared. Its own tokens are recorded on no session list, so the issue and its ask are
not charged for them."""

import asyncio
from dataclasses import dataclass
from pathlib import Path

from lattice.runner.phase import SessionRunner, cleanup_phase
from lattice.runner.rundir import empty_run
from lattice.runner.service import AgentCall, AgentService, NoConfiguredExecutor
from lattice.worker.fault import SessionFault
from lattice.worker.oracle_process import OracleCleanupError

MAX_TURNS = 3
DEADLINE_MS = 60 * 1000
PROMPT = 'lattice-provider-probe: answer with {"ok": true} and nothing else.'
SCHEMA = {"type": "object", "additionalProperties": False, "required": ["ok"], "properties": {"ok": {"type": "boolean"}}}


class ProviderDown(Exception):
    """The provider did not answer the probe."""


@dataclass(frozen=True, slots=True)
class ProviderProbe:
    root: Path
    runner: SessionRunner

    async def asked(self, state: Path, name: str, provider: str | None, difficulty: str | None) -> SessionFault | None:
        """What the probe session met in run directory `name` (removed afterwards), or None when the provider answered or is no longer
        one a session may use; a cleanup that cannot be proven is raised. It asks a provider that is cooling down too."""
        run = await asyncio.to_thread(empty_run, self.root, self.runner.controller.runs, name)
        call = AgentCall(
            issue_id="provider-probe", role="decide", difficulty=difficulty or "low", access="read", run=run,
            prompt=PROMPT, schema=SCHEMA, max_turns=MAX_TURNS, deadline_ms=DEADLINE_MS, required_provider=provider,
        )
        try:
            await AgentService(self.runner, {}).execute(call, state, [])
            return None
        except NoConfiguredExecutor:
            return None
        except OracleCleanupError:
            raise
        except SessionFault as error:
            if error.whose == "owner" and error.provider is not None:
                AgentService(self.runner).note_failure(error.provider, error)
            return error
        finally:
            await cleanup_phase(run, state, self.runner.controller.agent)
