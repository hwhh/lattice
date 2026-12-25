"""The member router: build, verify and merge of a project run on the member the leaf is bound to, with that member's profile.
The binding is the member's origin in `leaf_assignments.github`, never its key, so renaming a key cannot redirect a leaf that
has a PR. An origin the project no longer delivers to (removed from the file, or its key pointed at another repo) parks the
leaf naming it, before any git or GitHub call. A one-member project sends an unbound leaf to its only member; in a project
of several, or of one that cannot deliver, an unbound leaf has no member to go to. A parent's verify and park probe go to the members its landed leaves
touched: one member's own stage, or, for several, one check over all of them."""

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast

from lattice.runner.askbranch import ask_branch, put_back
from lattice.runner.phase import cleanup_phase
from lattice.runner.rundir import is_folder, run_at, shown_origin
from lattice.state.assignments import Landed, LeafAssignment
from lattice.state.park import PUT_BACK, chose
from lattice.state.worker_history import owner_pairs
from lattice.worker.agent_user import AgentUser
from lattice.worker.queue_models import Stage as StageName

from .handoff import latest
from .outcome import Attempt, Closed, Outcome, Stage
from .results import BRANCH_GONE
from .verify import VerifyStage


async def _for_ask(stage: Any, attempt: Attempt) -> Any:
    """The member's stage, with the ask's own branch as the base of its folder, put back first when the owner chose that at a park that named
    it deleted."""
    branch = ask_branch(attempt.job)
    before = next((run for run in reversed(attempt.runs) if run["id"] != attempt.claim_id), {})
    if before.get("endReason") == BRANCH_GONE and any(chose(answer, PUT_BACK) for *_, answer in owner_pairs(before.get("result"))):
        await asyncio.to_thread(put_back, stage.root, stage.controller, stage.profile.origin, branch)
    return replace(stage, profile=replace(stage.profile, base_branch=branch))


def _undeliverable(why: str) -> Closed:
    return Closed("no member can deliver it", f"{why}, so Lattice stopped. Put it right in the project and try again, or ask for this in a repository the project delivers to.")


@dataclass(frozen=True)
class MemberRouter:
    stage: StageName
    members: Mapping[str, Stage]  # each deliverable member's origin to its own stage
    keys: Mapping[str, str]  # each member's origin to its key, which names its checkout in a parent's verify; read only when `many`
    many: bool  # the project has several members
    project: str  # its key, which the park probe matches the queue's issue identifiers against
    root: Path  # the worker's private root
    runs: Path  # the folder a run's directory lives in, whatever the members are now
    agent: AgentUser  # whose process groups a cleanup also kills

    @staticmethod
    def _gone(origin: str) -> Closed:
        """A leaf bound to an origin the project no longer delivers to is stopped, never run on a folder: a GitHub repository's work was
        built, checked and merged there, which a folder's branch is none of. What it merged stays merged and shows in its history."""
        if is_folder(origin):
            return _undeliverable(f"This leaf is bound to {shown_origin(origin)}, which is no longer a member this project delivers to")
        return Closed("no member can deliver it", f"Lattice did not run this change. It was set up for the GitHub repository {origin}, but this project now works from your folders "
                                                  "and reaches GitHub only when you press Publish. What it already merged there stays merged; to make the change again, ask for it again in the same folder.")

    def member(self, assignment: LeafAssignment | None) -> Stage | Closed:
        """The stage of the leaf's member, or the close that says why it has none."""
        if assignment is None:
            if self.many or not self.members:
                return _undeliverable("This leaf has no member repo bound, so no member's build, verify or merge can take it")
            return next(iter(self.members.values()))
        return self.members.get(assignment.github) or self._gone(assignment.github)

    def touched(self, landed: Sequence[Landed]) -> dict[str, Stage] | Closed:
        """The stage of each member a parent's landed leaves touched, by origin, or the close that names the leaf or origin that has
        none. A project of several never guesses a member: a landed leaf with none recorded closes, and so does a parent with no
        landed leaf. A project of one member verifies its parent on that member, with or without a record."""
        found = {}
        for leaf in landed:
            if leaf.origin is None and (self.many or not self.members):
                return _undeliverable(f"{leaf.leaf} landed, but no member repo can be recovered for it, so its parent cannot be verified")
            origin = leaf.origin or next(iter(self.members))
            if (member := self.members.get(origin)) is None:
                return self._gone(origin)
            found[origin] = member
        if found:
            return found
        if self.many or not self.members:
            return _undeliverable("No member has landed work for this parent, so no member can verify it")
        return dict(self.members)

    def check(self) -> None:
        for member in self.members.values():
            member.check()

    async def _parent(self, attempt: Attempt, plan: Mapping[str, Any]) -> Outcome:
        """A parent's verify on the members its landed leaves touched: one member's own stage, else one check over all of them."""
        found = self.touched(attempt.landed)
        if isinstance(found, Closed):
            return found
        if len(found) == 1:
            return await (await _for_ask(next(iter(found.values())), attempt)).run(attempt)
        stages = cast("Mapping[str, VerifyStage]", {self.keys[origin]: await _for_ask(stage, attempt) for origin, stage in found.items()})
        return await next(iter(stages.values())).live_members(attempt, plan, stages)

    async def run(self, attempt: Attempt) -> Outcome:
        if self.stage == "verify" and (plan := latest(attempt.runs, "plan", "close")) is not None:
            return await self._parent(attempt, plan)
        member = self.member(attempt.assignment)
        return member if isinstance(member, Closed) else await (await _for_ask(member, attempt)).run(attempt)

    async def cleanup(self, state, request_id: str) -> None:
        """Prove the journaled run's process group gone and remove its directory, as every member's stage does: by root, not by
        the members now in the file, so a project that no longer delivers still cleans up a run it left. A run that made no
        directory (merge) is harmless."""
        await cleanup_phase(run_at(self.root, self.runs, request_id), state, self.agent)
