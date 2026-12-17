"""A fixture is a git folder Lattice owns for the eval, marked `evalFixture`, with the tag `eval-base` on its starting commit and no remote.
An ask ends in it as a branch `lattice/<ask>-<id>`, which Lattice recorded in its own clone when it delivered it. A reset deletes exactly those
branches and nothing else; a folder with anything it did not make is refused and left as it is."""

from pathlib import Path
from typing import NamedTuple

from lattice.runner.askbranch import delivered
from lattice.runner.rundir import RunDirError, _git, clone_path
from lattice.runner.session import Controller
from lattice.runner.start import _dirty
from lattice.worker.profile import RepoProfile

TAG = "eval-base"
_ASKS = "lattice/"


class NotFixture(Exception):
    """The profile is not marked `evalFixture`, so its folder must never be moved."""


class FixtureCheck(NamedTuple):
    commit: str | None
    dirty: list[str]


class _Found(NamedTuple):
    commit: str | None  # the tag's commit, when it can be read
    problems: list[str]  # what no reset may touch
    asks: list[str]  # the ask branches Lattice made, which a reset deletes


def _branches(root: Path, controller: Controller, profile: RepoProfile, base: str, tag: str) -> tuple[list[str], list[str]]:
    """The problems with the folder's branches, and the ask branches whose tip is what Lattice delivered there."""
    clone = clone_path(root, profile.origin)
    git_dir = Path(profile.origin) / ".git"
    problems, asks = [], []
    for line in _git(controller, root, "for-each-ref", "--format=%(refname:short) %(objectname)", "refs/heads", git_dir=git_dir).splitlines():
        branch, _, head = line.partition(" ")
        if branch == base and head != tag:
            problems.append(f"{base} is at {head[:7]}, not at the tag {TAG} ({tag[:7]}): a commit Lattice did not make")
        elif branch != base and branch.startswith(_ASKS) and clone.is_dir() and delivered(controller, clone, branch) == head:
            asks.append(branch)
        elif branch != base:
            problems.append(f"branch {branch} was not made by Lattice")
    return problems, asks


def _inspect(root: Path, controller: Controller, profile: RepoProfile) -> _Found:
    """What the folder holds against what Lattice left in it. Reads only: no ref, file or index is written."""
    if not profile.eval_fixture:
        raise NotFixture(f"profile {profile.name} is not marked evalFixture: refusing to move its folder")
    folder, name = Path(profile.origin), profile.name
    git_dir = folder / ".git"
    if not git_dir.is_dir():
        return _Found(None, [f"{name} is not a git folder"], [])

    def git(*args: str) -> str:
        return _git(controller, root, *args, git_dir=git_dir)

    try:
        base = git("symbolic-ref", "--short", "HEAD")
    except RunDirError:
        return _Found(None, [f"{name} has no branch checked out"], [])
    try:
        tag = git("rev-parse", "--verify", "--quiet", f"refs/tags/{TAG}^{{commit}}")
    except RunDirError:
        return _Found(None, [f"{name} has no tag {TAG}"], [])
    clone = clone_path(root, profile.origin)
    clone.parent.mkdir(mode=0o700, exist_ok=True)
    problems, asks = _branches(root, controller, profile, base, tag)
    problems += [f"{name} has the remote {remote}, which a start would fetch from" for remote in git("remote").split()]
    if _dirty(controller, clone, folder) is not False:
        problems.append(f"{name} has uncommitted or untracked changes, or they cannot be read")
    return _Found(tag, problems, asks)


def check_clean(root: Path, controller: Controller, profile: RepoProfile) -> FixtureCheck:
    """The tag's commit when the folder is as the tag left it, or what is not."""
    found = _inspect(root, controller, profile)
    left = [f"ask branch {branch} is left over: run eval reset" for branch in found.asks]
    return FixtureCheck(found.commit if not found.problems and not left else None, found.problems + left)


def reset(root: Path, controller: Controller, profile: RepoProfile) -> FixtureCheck:
    """Delete the ask branches Lattice made. A folder with anything else out of place is refused, and nothing in it is changed."""
    found = _inspect(root, controller, profile)
    if found.problems:
        return FixtureCheck(None, found.problems)
    if found.asks:
        _git(controller, root, "branch", "-D", *found.asks, git_dir=Path(profile.origin) / ".git")
    return check_clean(root, controller, profile)


def result_branch(root: Path, controller: Controller, profile: RepoProfile) -> tuple[str, bool]:
    """The branch an ask's result is read on, and whether it is an ask's own: the one `lattice/*` branch, else the folder's own."""
    git_dir = Path(profile.origin) / ".git"
    names = _git(controller, root, "for-each-ref", "--format=%(refname:short)", f"refs/heads/{_ASKS}", git_dir=git_dir).split()
    if len(names) > 1:
        raise RunDirError(f"{profile.name} holds {len(names)} ask branches, so the result is not one ask's")
    return (names[0], True) if names else (_git(controller, root, "symbolic-ref", "--short", "HEAD", git_dir=git_dir), False)
