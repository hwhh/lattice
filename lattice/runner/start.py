"""Where a change on a folder starts: the repository's default branch, freshly fetched, never the side branch the owner has checked out.

For a change: the ask's own branch once the folder has it, else the start pinned for the ask, else the start resolved now and pinned. The pin is
one ref in the controller's clone, a commit whose message is the record and whose parent is the start, so it is made whole or not at all and
every part of a split ask reads the same one. A question has no branch to pin, so it resolves each time. Nothing here writes to the folder or
runs anything it names: its hooks and filters are off, and git is told to take no optional lock, so not even the index is refreshed."""

import json
from pathlib import Path
import re
from typing import NamedTuple

from lattice.domain.scrub import cut

from .rundir import (
    _BRANCH, _CHECKED_OUT, _clones_locked, _git, _tip, GitLoginError, RunDirError, branch_tip, folder_failures, in_history, is_capture,
    refresh_clone,
)
from .session import Controller

_PINNED = "refs/lattice/start/"  # in the controller's clone, by the ask's branch
_REMOTE = "refs/lattice/remote/"  # GitHub's default branch as the last start fetched it
_SEEN = "refs/lattice/folder-origin/"  # what the folder last fetched of it
_GITHUB = re.compile(r"(?:https://(?:[^/@\s]+@)?github\.com/|git@github\.com:|ssh://git@github\.com/)([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?")
_FETCH_MS = 20_000
_SIGNED_OUT = re.compile(r"could not read Username|Authentication failed|error: 40[13]")  # git's words when GitHub asks for a login Lattice has not got
_SAID_CHARS = 900  # the queue takes 1,000


class Base(NamedTuple):
    clone: Path
    head: str
    said: str = ""  # what the thread is told of the start; "" where there is nothing to tell


def _said(pin: dict) -> str:
    line = f"Started from {pin['branch']} at {pin['commit'][:7]}, {pin['source']}."
    if pin["unpushed"]:
        line += f" Included: {pin['unpushed']} commit{'s' * (pin['unpushed'] > 1)} not pushed yet."
    if pin["warning"]:
        line += f" {pin['warning']}."
    left = pin["leftOut"]
    if left:
        line += f" Left out: {', '.join(left[:-1])}{' and ' * (len(left) > 1)}{left[-1]}."
    return cut(line, _SAID_CHARS)


def _read(controller: Controller, clone: Path, branch: str) -> dict | None:
    ref = _PINNED + branch
    if not _tip(controller, clone, ref):
        return None
    return json.loads(_git(controller, clone, "log", "-1", "--format=%B", ref, git_dir=clone))


def _write(controller: Controller, clone: Path, branch: str, pin: dict) -> None:
    """Create-only: a ref that is there already holds the pin every part reads."""
    note = _git(controller, clone, "commit-tree", "-p", pin["commit"], "-m", json.dumps(pin), f"{pin['commit']}^{{tree}}", git_dir=clone,
                config=("user.name=Lattice", "user.email=lattice@localhost"))
    _git(controller, clone, "update-ref", _PINNED + branch, note, "", git_dir=clone)


def _count(controller: Controller, clone: Path, excluded: str, included: str) -> int:
    return int(_git(controller, clone, "rev-list", "--count", f"{excluded}..{included}", git_dir=clone))


def _dirty(controller: Controller, clone: Path, folder: Path) -> bool:
    """Whether the folder holds a change the commit lacks, a new file included. The folder's clean filters are named by its config, so each is
    set empty. A folder too big to read in the time the fetch has is told nothing of: the note is left out, not the ask."""
    git_dir = folder / ".git"
    listed = _git(controller, clone.parent, "config", "--list", "--name-only", "-z", git_dir=git_dir, strip=False).split("\0")
    filters = [f"{name}=" for name in listed if name.startswith("filter.") and name.rpartition(".")[2] in ("clean", "smudge", "process")]
    try:
        return bool(_git(controller, clone.parent, "status", "--porcelain", "--ignore-submodules=all", git_dir=git_dir, work_tree=folder, config=filters,
                         env={"GIT_OPTIONAL_LOCKS": "0"}, deadline_ms=_FETCH_MS))
    except RunDirError:
        return False


def _left_out(controller: Controller, clone: Path, folder: Path, branch: str) -> list[str]:
    """What the folder holds that the start does not: another checked-out branch, and uncommitted changes."""
    left = []
    if (checked := _git(controller, clone.parent, "rev-parse", "--abbrev-ref", "HEAD", git_dir=folder / ".git")) != branch:
        left.append("your checked-out commit" if checked == "HEAD" else f"your checked-out branch {checked}")
    if _dirty(controller, clone, folder):
        left.append("uncommitted changes")
    return left


def _pin(branch: str, commit: str, source: str, left: list[str], unpushed: int = 0, warning: str = "") -> dict:
    return {"branch": branch, "commit": commit, "source": source, "leftOut": left, "unpushed": unpushed, "warning": warning}


def _seen(controller: Controller, clone: Path, folder: Path, branch: str) -> str:
    """The commit the folder last fetched for `branch` from its remote, brought into the clone; "" when it never did."""
    ref = f"refs/remotes/origin/{branch}"
    if not _git(controller, clone.parent, "for-each-ref", "--format=%(objectname)", ref, git_dir=folder / ".git"):
        return ""
    _git(controller, clone, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "origin", f"+{ref}:{_SEEN}{branch}", git_dir=clone)
    return _tip(controller, clone, _SEEN + branch)


def _named(controller: Controller, clone: Path, folder: Path) -> str:
    """The folder's default branch where GitHub cannot say: where its origin/HEAD points, else `main` or `master`."""
    head = _git(controller, clone.parent, "for-each-ref", "--format=%(symref:short)", "refs/remotes/origin/HEAD", git_dir=folder / ".git")
    named = head.removeprefix("origin/")
    return next((name for name in (named, "main", "master") if name and branch_tip(controller, clone, name)), "")


def _github_head(controller: Controller, clone: Path, url: str) -> str:
    """GitHub's default branch, fetched as `refs/lattice/remote/<it>`."""
    told = _git(controller, clone, "ls-remote", "--symref", url, "HEAD", git_dir=clone, deadline_ms=_FETCH_MS)
    branch = next((line.removeprefix("ref: refs/heads/").partition("\t")[0] for line in told.splitlines() if line.startswith("ref: refs/heads/")), "")
    if not _BRANCH.fullmatch(branch):
        raise RunDirError("GitHub named no default branch")
    _git(controller, clone, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", url, f"+refs/heads/{branch}:{_REMOTE}{branch}", git_dir=clone,
         deadline_ms=_FETCH_MS)
    return branch


def _from_github(controller: Controller, clone: Path, folder: Path, branch: str) -> dict:
    """The folder's copy of `branch` when it holds all of GitHub's, else GitHub's, which a diverged copy leaves commits out of. A shallow
    folder's history says nothing of what it holds, so only a copy that is GitHub's tip exactly is taken."""
    remote, local = _tip(controller, clone, _REMOTE + branch), branch_tip(controller, clone, branch)
    left = _left_out(controller, clone, folder, branch)
    if local == remote:
        return _pin(branch, local, "from your folder, which has all of GitHub's", left)
    if not local or _git(controller, clone, "rev-parse", "--is-shallow-repository", git_dir=clone) == "true":
        return _pin(branch, remote, "fetched from GitHub", left)
    ahead = _count(controller, clone, remote, local)
    if in_history(clone, controller, local, remote):
        return _pin(branch, local, "from your folder, which has all of GitHub's", left, unpushed=ahead)
    return _pin(branch, remote, "fetched from GitHub", [*left, f"{ahead} commit{'s' * (ahead > 1)} on your {branch} that GitHub does not have"])


def _offline(controller: Controller, clone: Path, folder: Path, branch: str, warning: str) -> dict | None:
    """The newer of the folder's copy of `branch` and what it last fetched from GitHub; a diverged pair is the fetched one."""
    local, seen = branch_tip(controller, clone, branch), _seen(controller, clone, folder, branch)
    commit = local if local and (not seen or in_history(clone, controller, local, seen)) else seen
    if not commit:
        return None
    return _pin(branch, commit, "from what your Mac already had", _left_out(controller, clone, folder, branch), warning=warning)


def _resolve(controller: Controller, clone: Path, folder: str) -> dict | None:
    """Where a folder's work starts by the rule; None for a folder with no remote or no default branch, which starts as it is checked out."""
    place = Path(folder)
    url = _git(controller, clone.parent, "config", "--default", "", "--get", "remote.origin.url", git_dir=place / ".git", strip=False).removesuffix("\n")
    if not url:
        return None
    github = _GITHUB.fullmatch(url)
    if github is None:
        branch = _named(controller, clone, place)
        if not branch:
            return None
        return _pin(branch, branch_tip(controller, clone, branch), "from your folder, which is not on GitHub: nothing was fetched",
                    _left_out(controller, clone, place, branch))
    try:
        branch = _github_head(controller, clone, f"https://github.com/{github[1]}.git")
    except RunDirError as error:  # GitHub does not answer, or will not take Lattice's login: the work goes on from what the Mac has
        branch = _named(controller, clone, place)
        signed_out = isinstance(error, GitLoginError) or _SIGNED_OUT.search(str(error)) is not None
        warning = "Lattice could not sign in to GitHub" if signed_out else "GitHub could not be reached"
        return _offline(controller, clone, place, branch, warning) if branch else None
    return _from_github(controller, clone, place, branch)


def start_base(root: Path, controller: Controller, folder: str, branch: str | None) -> Base:
    """The folder's clone and the commit a change on it starts from; `branch` is the ask's, None for a question."""
    clone = refresh_clone(root, controller, folder, checked_out=True)
    with folder_failures(folder, clone.parent), _clones_locked(clone.parent):
        checked = Base(clone, _tip(controller, clone, _CHECKED_OUT))
        if is_capture(clone):
            return checked
        if branch and (tip := branch_tip(controller, clone, branch)):
            pin = _read(controller, clone, branch)
            return Base(clone, tip, "" if pin is None else _said(pin))
        if branch and (pin := _read(controller, clone, branch)):
            return Base(clone, pin["commit"], _said(pin))
        if (pin := _resolve(controller, clone, folder)) is None:
            return checked
        if branch:
            _write(controller, clone, branch, pin)
        return Base(clone, pin["commit"], _said(pin))
