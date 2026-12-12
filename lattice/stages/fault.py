"""Every stage of a project whose folders give it no member: its asks park with the reason, and a run it left is still cleaned up."""

from dataclasses import dataclass
from pathlib import Path

from lattice.runner.phase import cleanup_phase
from lattice.runner.rundir import run_at, without_paths
from lattice.worker.agent_user import AgentUser
from lattice.worker.queue_models import Stage as StageName

from .outcome import Attempt, Outcome
from .results import owner_park


@dataclass(frozen=True)
class FaultStage:
    stage: StageName
    fault: str
    folders: tuple[str, ...]  # the project's, which the fault names by path
    root: Path
    runs: Path
    agent: AgentUser

    def check(self) -> None:
        """Nothing to refuse: the fault is reported by each ask."""

    async def run(self, attempt: Attempt) -> Outcome:
        return owner_park("blocked", f"{without_paths(self.fault, self.folders)}. Put that right and restart the worker, then answer.")

    async def cleanup(self, state: Path, request_id: str) -> None:
        await cleanup_phase(run_at(self.root, self.runs, request_id), state, self.agent)
