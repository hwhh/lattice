"""Where a change on a folder starts: the repository's default branch, freshly fetched, never the side branch the owner has checked out. Only a
folder with no remote, or no default branch to be found, starts from the commit it has checked out as the ask starts.

For a change: the ask's own branch once the folder has it, else the start pinned for the ask, else the start resolved now and pinned. The pin is
one ref in the controller's clone, a commit whose message is the record and whose parent is the start, so it is made whole or not at all and
every part of a split ask reads the same one. A question reads and makes the pin of the ask's branch as a change does, so its answer reads the commit
its thread names. Nothing here writes to the folder or runs anything it names: its hooks and filters are off, and git is told to take no optional
lock, so not even the index is refreshed."""

import json
from pathlib import Path
import re
from typing import NamedTuple

from lattice.domain.scrub import one_line
from lattice.worker.agent_user import with_git_config

from .rundir import (
    _CHECKED_OUT, _clones_locked, _git, _tip, GitLoginError, RunDirError, branch_tip, folder_failures, in_history, is_capture,
    refresh_clone,
)
from .session import Controller, controller_env

LISTED = 5  # the unpushed commits a pin names, and the card lists
_PINNED = "refs/lattice/start/"  # in the controller's clone, by the ask's branch
_REMOTE = "refs/lattice/remote/"  # GitHub's default branch as the last start fetched it
_SEEN = "refs/lattice/folder-origin/"  # what the folder last fetched of it
_GITHUB = re.compile(r"(?:https://(?:[^/@\s]+@)?github\.com/|git@github\.com:|ssh://git@github\.com/)([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?")
_FETCH_MS = 20_000
_SIGNED_OUT = re.compile(r"could not read Username|Authentication failed|error: 40[13]")  # git's words when GitHub asks for a login Lattice has not got


class Base(NamedTuple):
    clone: Path
    head: str
    said: str = ""  # what the thread is told of the start; "" where there is nothing to tell
    commits: tuple[str, ...] = ()  # the subjects of the owner's own unpushed commits the start includes, the newest first, at most LISTED
    unpushed: int | None = 0  # how many such commits there are; None where it cannot be told (GitHub did not answer and the folder never fetched from it)


def _said(pin: dict) -> str:
    line = f"Started from {pin['branch']} at {pin['commit'][:7]}, {pin['source']}."
    if pin["unpushed"] is None:
        line += " May include commits of yours that are not pushed yet: this folder never fetched from GitHub, so they cannot be counted."
    elif pin["unpushed"]:
        line += f" Included: {pin['unpushed']} commit{'s' * (pin['unpushed'] > 1)} not pushed yet."
    if pin["warning"]:
        line += f" {pin['warning']}."
    left = pin["leftOut"]
    if left:
        line += f" Left out: {', '.join(left[:-1])}{' and ' * (len(left) > 1)}{left[-1]}."
    return line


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


def _filters_off(controller: Controller, clone: Path, git_dir: Path) -> dict[str, str]:
    """The environment that turns every filter the folder's config names off. `config --list` reads every source `status` will (the includes,
    `config.worktree`), and with `-z` a name keeps whatever characters it has. Each setting travels as an env key and value: `-c name=value`
    splits at the first `=`, so a filter named `a=b` would stay on."""
    listed = _git(controller, clone.parent, "config", "--list", "--name-only", "-z", git_dir=git_dir, strip=False).split("\0")
    entries = []
    for section in sorted({key.rpartition(".")[0] for key in listed if key.startswith("filter.") and key.count(".") > 1}):
        if "\n" in section:
            raise RunDirError("a filter's name has a line break, which no setting can name")
        entries += [(f"{section}.clean", ""), (f"{section}.smudge", ""), (f"{section}.process", ""), (f"{section}.required", "false")]
    return with_git_config(controller_env(controller, login=False), entries)


def _dirty(controller: Controller, clone: Path, folder: Path) -> bool | None:
    """Whether the folder holds a change the commit lacks, a new file included; None where that cannot be told. A folder too big to read in the
    time the fetch has, or one whose filters cannot all be turned off, is told nothing of: the note says so, and the ask goes on."""
    git_dir = folder / ".git"
    try:
        env = {**_filters_off(controller, clone, git_dir), "GIT_OPTIONAL_LOCKS": "0"}
        return bool(_git(controller, clone.parent, "status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=all", git_dir=git_dir, work_tree=folder, env=env,
                         deadline_ms=_FETCH_MS))
    except RunDirError:
        return None


def _left_out(controller: Controller, clone: Path, folder: Path, branch: str) -> tuple[list[str], str]:
    """What the folder holds that the start does not: another checked-out branch, and uncommitted changes; and a warning where those could not be told."""
    left = []
    if (checked := _git(controller, clone.parent, "rev-parse", "--abbrev-ref", "HEAD", git_dir=folder / ".git")) != branch:
        left.append("your checked-out commit" if checked == "HEAD" else f"your checked-out branch {checked}")
    dirty = _dirty(controller, clone, folder)
    if dirty:
        left.append("uncommitted changes")
    return left, "Lattice could not check for uncommitted changes" if dirty is None else ""


def _pin(branch: str, commit: str, source: str, left: list[str], unpushed: int | None = 0, warning: str = "", commits: list[str] | None = None) -> dict:
    return {"branch": branch, "commit": commit, "source": source, "leftOut": left, "unpushed": unpushed, "warning": warning, "commits": commits or []}


def _subjects(controller: Controller, clone: Path, excluded: str, included: str) -> list[str]:
    """The first lines of the newest commits in `included` and not in `excluded`, as many as the card on the ask page lists."""
    listed = _git(controller, clone, "log", f"--max-count={LISTED}", "--format=%s", f"{excluded}..{included}", git_dir=clone)
    return [one_line(subject, 100) for subject in listed.splitlines() if subject.strip()]


def _based(clone: Path, pin: dict) -> Base:
    return Base(clone, pin["commit"], _said(pin), tuple(pin.get("commits", ())), pin["unpushed"])


def _own(controller: Controller, clone: Path, branch: str) -> str:
    """The commit of the folder's own `branch`, "" when it has none. The owner named it, so any name git takes will do: it is only ever read, as `refs/heads/<it>`."""
    return _tip(controller, clone, f"refs/heads/{branch}")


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
    return next((name for name in (named, "main", "master") if name and _own(controller, clone, name)), "")


def _github_head(controller: Controller, clone: Path, url: str) -> str:
    """GitHub's default branch, fetched as `refs/lattice/remote/<it>`."""
    told = _git(controller, clone, "ls-remote", "--symref", url, "HEAD", git_dir=clone, deadline_ms=_FETCH_MS, login=True)
    branch = next((line.removeprefix("ref: refs/heads/").partition("\t")[0] for line in told.splitlines() if line.startswith("ref: refs/heads/")), "")
    if not branch:
        raise RunDirError("GitHub named no default branch")
    _git(controller, clone, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", url, f"+refs/heads/{branch}:{_REMOTE}{branch}", git_dir=clone,
         deadline_ms=_FETCH_MS, login=True)
    return branch


def _from_github(controller: Controller, clone: Path, folder: Path, branch: str) -> dict:
    """The folder's copy of `branch` when it holds all of GitHub's, else GitHub's, which a diverged copy leaves commits out of. A shallow
    folder's history says nothing of what it holds, so only a copy that is GitHub's tip exactly is taken."""
    remote, local = _tip(controller, clone, _REMOTE + branch), _own(controller, clone, branch)
    left, warning = _left_out(controller, clone, folder, branch)
    if local == remote:
        return _pin(branch, local, "from your folder, which has all of GitHub's", left, warning=warning)
    if not local or _git(controller, clone, "rev-parse", "--is-shallow-repository", git_dir=clone) == "true":
        return _pin(branch, remote, "fetched from GitHub", left, warning=warning)
    ahead = _count(controller, clone, remote, local)
    if in_history(clone, controller, local, remote):
        return _pin(branch, local, "from your folder, which has all of GitHub's", left, unpushed=ahead, warning=warning, commits=_subjects(controller, clone, remote, local))
    if ahead:
        left = [*left, f"{ahead} commit{'s' * (ahead > 1)} on your {branch} that GitHub does not have"]
    return _pin(branch, remote, "fetched from GitHub", left, warning=warning)


def _offline(controller: Controller, clone: Path, folder: Path, branch: str, warning: str) -> dict | None:
    """The newer of the folder's copy of `branch` and what it last fetched from GitHub; a diverged pair is the fetched one. Its unpushed commits are those
    past what the folder last fetched; a folder that never fetched has no way to tell."""
    local, seen = _own(controller, clone, branch), _seen(controller, clone, folder, branch)
    commit = local if local and (not seen or in_history(clone, controller, local, seen)) else seen
    if not commit:
        return None
    left, unchecked = _left_out(controller, clone, folder, branch)
    ahead, subjects = (None, []) if not seen else (_count(controller, clone, seen, commit), _subjects(controller, clone, seen, commit))
    return _pin(branch, commit, "from what your Mac already had", left, unpushed=ahead, warning=". ".join(filter(None, (warning, unchecked))), commits=subjects)


def _origin_url(controller: Controller, clone: Path, folder: Path) -> str:
    return _git(controller, clone.parent, "config", "--default", "", "--get", "remote.origin.url", git_dir=folder / ".git", strip=False).removesuffix("\n")


def folder_github(controller: Controller, clone: Path, folder: str) -> str | None:
    """The `owner/name` the folder's origin names on GitHub; None for a folder with no origin or one on another host."""
    found = _GITHUB.fullmatch(_origin_url(controller, clone, Path(folder)))
    return None if found is None else found[1]


def _resolve(controller: Controller, clone: Path, folder: str) -> dict | None:
    """Where a folder's work starts by the rule; None for a folder with no remote or no default branch."""
    if not controller.github_enabled:
        return None
    place = Path(folder)
    url = _origin_url(controller, clone, place)
    if not url:
        return None
    github = _GITHUB.fullmatch(url)
    if github is None:
        branch = _named(controller, clone, place)
        if not branch:
            return None
        left, warning = _left_out(controller, clone, place, branch)
        return _pin(branch, _own(controller, clone, branch), "from your folder, which is not on GitHub: nothing was fetched", left, warning=warning)
    try:
        branch = _github_head(controller, clone, f"https://github.com/{github[1]}.git")
    except RunDirError as error:  # GitHub does not answer, or will not take Lattice's login: the work goes on from what the Mac has
        branch = _named(controller, clone, place)
        signed_out = isinstance(error, GitLoginError) or _SIGNED_OUT.search(str(error)) is not None
        warning = "Lattice could not sign in to GitHub" if signed_out else "GitHub could not be reached"
        return _offline(controller, clone, place, branch, warning) if branch else None
    return _from_github(controller, clone, place, branch)


def _as_checked_out(controller: Controller, clone: Path, folder: Path) -> dict:
    """The commit the folder has checked out, which the refresh just brought into the clone."""
    name = _git(controller, clone.parent, "rev-parse", "--abbrev-ref", "HEAD", git_dir=folder / ".git")
    left, warning = _left_out(controller, clone, folder, name)
    return _pin("a detached commit" if name == "HEAD" else name, _tip(controller, clone, _CHECKED_OUT), "as your folder has it checked out", left, warning=warning)


def start_base(root: Path, controller: Controller, folder: str, branch: str | None) -> Base:
    """The folder's clone and the commit a change on it starts from; `branch` is the ask's, None for a question."""
    clone = refresh_clone(root, controller, folder, checked_out=True)
    with folder_failures(folder, clone.parent), _clones_locked(clone.parent):
        if is_capture(clone):
            return Base(clone, _tip(controller, clone, _CHECKED_OUT))
        if branch and (tip := branch_tip(controller, clone, branch)):
            pin = _read(controller, clone, branch)
            return Base(clone, tip) if pin is None else _based(clone, pin)._replace(head=tip)
        if branch and (pin := _read(controller, clone, branch)):
            return _based(clone, pin)
        pin = _resolve(controller, clone, folder) or _as_checked_out(controller, clone, Path(folder))
        if branch:
            _write(controller, clone, branch, pin)
        return _based(clone, pin)
