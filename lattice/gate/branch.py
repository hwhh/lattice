"""The delivery of a folder with no delivery settings: no model and no gate, the verify session being the check. The controller moves the ask's own
branch there to the verified head, and nothing else in the folder."""

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from lattice.runner.askbranch import deliver
from lattice.runner.phase import cleanup_phase
from lattice.runner.rundir import disk_full, run_at
from lattice.runner.session import Controller
from lattice.stages.design import ENGINE
from lattice.stages.evidence import current
from lattice.stages.handoff import latest, to_verify
from lattice.stages.outcome import Advance, Attempt, Done, Outcome, Retry
from lattice.stages.results import on_branch
from lattice.state.park import DISK_FULL
from lattice.worker.profile import RepoProfile

from .rework import unmoved
from .publish import CHECKS, Publish, cleared


@dataclass(frozen=True)
class BranchMergeStage:
    root: Path
    controller: Controller
    profile: RepoProfile
    design_required: bool = True
    stage = "merge"

    def check(self) -> None:
        """Nothing to refuse at the start: the folder is read as each ask reaches it, and one that cannot be read parks that ask."""

    async def cleanup(self, state: Path, request_id: str) -> None:
        await cleanup_phase(run_at(self.root, self.controller.runs, request_id), state, self.controller.agent)

    async def cleared(self, code: str, runs: Sequence[Mapping[str, Any]], reason: str, stage: str, asked: str = "") -> bool:
        """Whether the checks a publish part waits on have finished, or the folder's disk has space again: no other park of this stage clears by itself."""
        if code == DISK_FULL:
            return not await asyncio.to_thread(disk_full, self.profile.origin)
        return code == CHECKS and await cleared(self.controller, reason)

    async def run(self, attempt: Attempt) -> Outcome:
        issue = attempt.job.issue
        verified = latest(attempt.runs, "verify", "merge")
        publish = Publish(self.root, self.controller, self.profile) if issue.publishFor is not None else None
        if publish and verified is None:
            if issue.publishResume and self.design_required and issue.publishResumeEngine != ENGINE:
                if not issue.publishResumeBase:
                    return Retry("the resumed repair has no verification base")
                return Advance("verify", f"fresh proof required@{issue.publishResume}", {"head": issue.publishResume, "base": issue.publishResumeBase})
            return await publish.run(attempt)
        build = to_verify(attempt.runs)
        _, _, scope = attempt.leaf_work()
        if not build or not scope or not {"head", "base"} <= build.keys():
            return Retry("the issue has no scope or build run")
        head, base, profile = build["head"], build["base"], self.profile
        if verified is None or not current(verified, attempt, scope, head, base, design_required=self.design_required):
            return Advance("verify", f"fresh proof required@{head}", {"head": head, "base": base})
        if publish:
            return await publish.run(attempt)
        await attempt.land()
        found = await asyncio.to_thread(deliver, self.root, self.controller, profile.origin, profile.base_branch, head)
        if found.state == "behind":  # another part landed while this one was checked: the verify stage takes it in, then checks the two together
            return Advance("verify", f"moved@{head}", {"head": head, "base": found.tip})
        if (stopped := unmoved(profile, found, head)) is not None:
            return stopped
        return attempt.after_merge(Done(f"merged@{head}", {"head": head, "merge": head, **on_branch(profile)}))
