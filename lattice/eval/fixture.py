"""A fixture repo's GitHub copy: put back to its tag before an eval run, and say what is not as the tag left it."""

from pathlib import Path
from typing import NamedTuple

from lattice.runner.github import close_pull_request, open_pull_requests
from lattice.runner.rundir import RunDirError, base_head, force_branch, prune_branches, tag_head
from lattice.runner.session import Controller
from lattice.worker.profile import RepoProfile

TAG = "eval-base"


class NotFixture(Exception):
    """The profile is not marked `evalFixture`, so its repo must never be moved."""


class FixtureCheck(NamedTuple):
    commit: str | None
    dirty: list[str]


def check_clean(root: Path, controller: Controller, profile: RepoProfile) -> FixtureCheck:
    """The verified fixture commit when clean, or the problems when it is not as its tag left it."""
    try:
        clone, tag = tag_head(root, controller, profile.github, TAG)
        head = base_head(clone, controller, profile.base_branch)
    except RunDirError as error:
        return FixtureCheck(None, [f"cannot compare {profile.github} {profile.base_branch} with the tag {TAG}: {error}"])
    dirty = [f"{profile.base_branch} is at {head}, not at the tag {TAG} ({tag})"] if head != tag else []
    dirty += [f"pull request #{number} is open" for number in open_pull_requests(controller, profile.github)]
    return FixtureCheck(None if dirty else head, dirty)


def reset(root: Path, controller: Controller, profile: RepoProfile) -> FixtureCheck:
    """Force the base branch back to the tag, close open PRs, and prune leftover feature branches. Only a fixture is moved."""
    if not profile.eval_fixture:
        raise NotFixture(f"profile {profile.name} is not marked evalFixture: refusing to move its branch")
    clone, tag = tag_head(root, controller, profile.github, TAG)
    force_branch(controller, clone, profile.base_branch, tag)
    for number in open_pull_requests(controller, profile.github):
        close_pull_request(controller, profile.github, number)
    prune_branches(controller, clone, profile.branch_prefix, profile.base_branch)
    return check_clean(root, controller, profile)
