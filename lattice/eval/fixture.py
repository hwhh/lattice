"""A fixture is a git folder Lattice owns for the eval, marked `evalFixture`, with the tag `eval-base` on its starting commit and no remote.
An ask ends in it as a branch `lattice/<ask>-<id>`, which Lattice recorded in its own clone when it delivered it. A reset deletes exactly those
branches and nothing else; a folder with anything it did not make is refused and left as it is."""

from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

from lattice.runner.askbranch import delivered, hooks_off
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
    asks: list[tuple[str, str]]  # the ask branches Lattice made with their tips, which a reset deletes


def _git_in(root: Path, controller: Controller, profile: RepoProfile) -> Callable[..., str]:
    """Controller git on the fixture with every hook its own config names turned off: `core.hooksPath` does not stop those."""
    folder = profile.origin
    env = hooks_off(controller, root, folder)
    return lambda *args: _git(controller, root, *args, git_dir=Path(folder) / ".git", env=env)


def _branches(root: Path, controller: Controller, profile: RepoProfile, git: Callable[..., str], base: str, tag: str) -> tuple[list[str], list[tuple[str, str]]]:
    """The problems with the folder's branches, and the ask branches (with their tips) that are what Lattice delivered there."""
    clone = clone_path(root, profile.origin)
    problems, asks = [], []
    for line in git("for-each-ref", "--format=%(refname:short) %(objectname) %(symref) %(worktreepath)", "refs/heads").splitlines():
        branch, _, rest = line.partition(" ")
        head, _, rest = rest.partition(" ")
        target, _, work_tree = rest.partition(" ")
        if target:
            problems.append(f"branch {branch} is a symbolic ref")
        elif branch == base and head != tag:
            problems.append(f"{base} is at {head[:7]}, not at the tag {TAG} ({tag[:7]}): a commit Lattice did not make")
        elif branch != base and branch.startswith(_ASKS) and clone.is_dir() and delivered(controller, clone, branch) == head:
            asks.append((branch, head))
            if work_tree:
                problems.append(f"branch {branch} is checked out in a work tree")
        elif branch != base:
            problems.append(f"branch {branch} was not made by Lattice")
    return problems, asks


def _inspect(root: Path, controller: Controller, profile: RepoProfile) -> _Found:
    """What the folder holds against what Lattice left in it. Reads only: no ref, file or index is written. A git failure is raised as it is, so
    the refusal names it."""
    if not profile.eval_fixture:
        raise NotFixture(f"profile {profile.name} is not marked evalFixture: refusing to move its folder")
    folder, name = Path(profile.origin), profile.name
    if not (folder / ".git").is_dir():
        return _Found(None, [f"{name} is not a git folder"], [])
    git = _git_in(root, controller, profile)
    if git("rev-parse", "--abbrev-ref", "HEAD") == "HEAD":
        return _Found(None, [f"{name} has no branch checked out"], [])
    base, ref = git("symbolic-ref", "--short", "HEAD"), f"refs/tags/{TAG}"
    if not (named := git("for-each-ref", f"--format=%(if:equals={ref})%(refname)%(then)%(objectname)%(end)", ref)):
        return _Found(None, [f"{name} has no tag {TAG}"], [])
    tag = git("rev-parse", "--verify", f"{named}^{{commit}}")
    clone = clone_path(root, profile.origin)
    clone.parent.mkdir(mode=0o700, exist_ok=True)
    problems, asks = _branches(root, controller, profile, git, base, tag)
    problems += [f"{name} has the remote {remote}, which a start would fetch from" for remote in git("remote").split()]
    if _dirty(controller, clone, folder) is not False:
        problems.append(f"{name} has uncommitted or untracked changes, or they cannot be read")
    return _Found(tag, problems, asks)


def check_clean(root: Path, controller: Controller, profile: RepoProfile) -> FixtureCheck:
    """The tag's commit when the folder is as the tag left it, or what is not."""
    found = _inspect(root, controller, profile)
    left = [f"ask branch {branch} is left over: run eval reset" for branch, _ in found.asks]
    return FixtureCheck(found.commit if not found.problems and not left else None, found.problems + left)


def reset(root: Path, controller: Controller, profile: RepoProfile) -> FixtureCheck:
    """Delete the ask branches Lattice made, each only at the commit that was inspected. A folder with anything else out of place, or a branch
    checked out in a work tree, is refused before any is deleted, and nothing in it is changed."""
    found = _inspect(root, controller, profile)
    if found.problems:
        return FixtureCheck(None, found.problems)
    git = _git_in(root, controller, profile)
    for branch, head in found.asks:
        git("update-ref", "--no-deref", "-d", f"refs/heads/{branch}", head)
    return check_clean(root, controller, profile)


def result_branch(root: Path, controller: Controller, profile: RepoProfile) -> tuple[str, bool]:
    """The branch an ask's result is read on, and whether it is an ask's own: the one `lattice/*` branch, else the folder's own."""
    found = _inspect(root, controller, profile)
    if found.problems:
        raise RunDirError(found.problems[0])
    if len(found.asks) > 1:
        raise RunDirError(f"{profile.name} holds {len(found.asks)} ask branches, so the result is not one ask's")
    if found.asks:
        return found.asks[0][0], True
    return _git_in(root, controller, profile)("symbolic-ref", "--short", "HEAD"), False
