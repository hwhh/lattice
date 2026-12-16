"""The publish part of a finished ask, no model: push the ask's branch to GitHub, open its pull request, wait for the checks without holding the
merge slot, and squash-merge the commit the owner's press approved, and no other. It never writes to the owner's folder, never forces a push and
never pushes to a default branch (the branch is the ask's own, `lattice/...`). Where the plain path meets what a later chunk handles (red checks,
a branch that moved, a closed pull request), it parks with a plain reason and merges nothing."""

import asyncio
from dataclasses import dataclass
from pathlib import Path
import re

from lattice.runner.askbranch import holding
from lattice.runner.github import (
    GithubError, PullRequest, branch_pulls, check_runs, create_pull, default_branch, has_workflows, merge, pull_request,
)
from lattice.runner.rundir import RunDirError, clone_path, push_to_github
from lattice.runner.session import Controller
from lattice.runner.start import folder_github
from lattice.stages.outcome import Attempt, Done, Outcome, Park, Retry
from lattice.stages.results import owner_park, question
from lattice.worker.profile import RepoProfile

CHECKS = "publish-checks"  # the code of the passive wait: its cause clears by itself, and the worker's probe requeues the part when it has
_WAIT = re.compile(rf"parked:{CHECKS}:(?P<github>[^@]+)@(?P<head>[0-9a-f]{{40}})")
_GREEN = ("success", "neutral", "skipped")


@dataclass(frozen=True, slots=True)
class Opened:
    github: str
    number: int


def _landed(pr: PullRequest, number: int, head: str, branch: str) -> Done | None:
    """Done when the pull request is merged at the approved commit."""
    if pr.state != "MERGED" or pr.headRefOid != head or pr.mergeCommit is None:
        return None
    return Done(f"merged@{pr.mergeCommit.oid}", {"head": head, "merge": pr.mergeCommit.oid, "pr": number, "branch": branch})


def _stopped(why: str) -> Park:
    return owner_park("blocked", f"{why} Lattice merged nothing. Sort that out, then answer.")


@dataclass(frozen=True)
class Publish:
    root: Path
    controller: Controller
    profile: RepoProfile  # the folder, with the ask's branch as its base

    async def run(self, attempt: Attempt) -> Outcome:
        issue = attempt.job.issue
        if issue.publishFor is None or issue.publishHead is None:
            return Retry("the issue is no publish part")
        head, branch = issue.publishHead, self.profile.base_branch
        try:
            found = await asyncio.to_thread(self._opened, issue.title, issue.publishFor.identifier, head, branch)
            if not isinstance(found, Opened):
                return found
            await attempt.land()
            return await asyncio.to_thread(self._merge, found, head, branch)
        except GithubError as error:
            return Retry(f"GitHub call failed: {error}")

    def _opened(self, title: str, ask: str, head: str, branch: str) -> Opened | Outcome:
        """Push the approved commit and find or open its pull request; what stops the part here, or the pull request that waits for its checks."""
        folder, name = self.profile.origin, Path(self.profile.origin).name
        if holding(self.root, self.controller, folder, branch, [head]).state != "holds":
            return _stopped(f"The branch {branch} in {name} no longer holds {head[:7]}, the commit that was approved.")
        clone = clone_path(self.root, folder)
        if (github := folder_github(self.controller, clone, folder)) is None:
            return Done(f"kept@{head}", {"head": head, "branch": branch, "kept": f"{name} has no GitHub remote, so the change stays on its branch {branch}"})
        try:
            push_to_github(self.controller, clone, github, branch, head)
        except RunDirError as error:
            if "rejected" in str(error):
                return _stopped(f"GitHub already has a branch {branch} that holds other commits.")
            return Retry(f"GitHub call failed: {error}")
        base = default_branch(self.controller, github)
        pulls = branch_pulls(self.controller, github, branch)
        if pulls and all(pull.base != base for pull in pulls):
            return _stopped(f"The open pull request for {branch} targets {pulls[0].base}, not {base}.")
        number = next((pull.number for pull in pulls if pull.base == base), None)
        if number is None:
            number = create_pull(self.controller, github, base, branch, title, f"Published by Lattice from the finished ask {ask}. It merges only commit {head}.")
        pr = pull_request(self.controller, github, number)
        if (done := _landed(pr, number, head, branch)) is not None:
            return done
        if (pr.state, pr.baseRefName) != ("OPEN", base) or pr.headRefOid != head:
            return _stopped(f"Pull request {number} is {pr.state.lower()} at {pr.headRefOid[:7]} against {pr.baseRefName}, not open at {head[:7]} against {base}.")
        return self._waiting(github, number, head) or Opened(github, number)

    def _waiting(self, github: str, number: int, head: str) -> Park | None:
        """The park while a repo's checks run (no workflow file, no checks to wait for), or when one failed; None when they all passed."""
        if not has_workflows(self.controller, github, head):
            return None
        runs = check_runs(self.controller, github, head)
        if not runs or any(run.status != "completed" for run in runs):
            return Park(CHECKS, f"parked:{CHECKS}:{github}@{head}", question(f"Waiting for the checks on pull request {number}, which clears by itself."))
        if failed := [run.name for run in runs if run.conclusion not in _GREEN]:
            return _stopped(f"The checks on pull request {number} failed ({', '.join(failed)}), and Lattice does not fix them yet.")
        return None

    def _merge(self, opened: Opened, head: str, branch: str) -> Outcome:
        merge(self.controller, opened.github, opened.number, head)
        return _landed(pull_request(self.controller, opened.github, opened.number), opened.number, head, branch) or Retry("the merge call did not merge the pull request")


async def cleared(controller: Controller, reason: str) -> bool:
    """Whether the checks a publish part waits on have all finished, whatever they found: the next claim judges them."""
    found = _WAIT.fullmatch(reason)
    if found is None:
        return False
    runs = await asyncio.to_thread(check_runs, controller, found["github"], found["head"])
    return bool(runs) and all(run.status == "completed" for run in runs)
