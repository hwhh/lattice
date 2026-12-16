"""The delivery of a folder with no delivery settings: no model and no gate, the verify session being the check. The controller moves the ask's own
branch there to the verified head, and nothing else in the folder."""

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from lattice.runner.askbranch import deliver
from lattice.runner.phase import cleanup_phase
from lattice.runner.rundir import run_at
from lattice.runner.session import Controller
from lattice.stages.handoff import latest
from lattice.stages.outcome import Attempt, Done, Outcome, Retry
from lattice.stages.results import branch_park, on_branch, owner_park
from lattice.worker.profile import RepoProfile

from .local import rework
from .publish import CHECKS, Publish, cleared


@dataclass(frozen=True)
class BranchMergeStage:
    root: Path
    controller: Controller
    profile: RepoProfile
    stage = "merge"

    def check(self) -> None:
        """Nothing to refuse at the start: the folder is read as each ask reaches it, and one that cannot be read parks that ask."""

    async def cleanup(self, state: Path, request_id: str) -> None:
        await cleanup_phase(run_at(self.root, self.controller.runs, request_id), state, self.controller.agent)

    async def cleared(self, code: str, runs: Sequence[Mapping[str, Any]], reason: str, stage: str, asked: str = "") -> bool:
        """Whether the checks a publish part waits on have finished: no other park of this stage clears by itself."""
        return code == CHECKS and await cleared(self.controller, reason)

    async def run(self, attempt: Attempt) -> Outcome:
        if attempt.job.issue.publishFor is not None:
            return await Publish(self.root, self.controller, self.profile).run(attempt)
        verified = latest(attempt.runs, "verify", "merge")
        if verified is None:
            return Retry("the issue has no verified run")
        head, profile = verified["head"], self.profile
        await attempt.land()
        found = await asyncio.to_thread(deliver, self.root, self.controller, profile.origin, profile.base_branch, head)
        if found.state == "holds":
            return attempt.after_merge(Done(f"merged@{head}", {"head": head, "merge": head, **on_branch(profile)}))
        if found.state == "behind":
            return rework(profile, head, found.tip)
        if found.state == "foreign":
            return branch_park(profile, found)
        if found.state == "checked-out":
            return owner_park("blocked", f"{Path(profile.origin).name} has {profile.base_branch} checked out, so Lattice will not move it. "
                              "Check out another branch there, then answer.")
        return Retry(f"{profile.base_branch} moved as Lattice delivered to it")
