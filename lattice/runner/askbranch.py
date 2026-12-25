"""The branch a folder with no delivery settings gets an ask's change on: the only ref Lattice writes there. What Lattice put on it is recorded
in the controller's own clone, so a branch the owner made or moved is told apart and left as it is."""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from lattice.worker.queue_models import Job

from .rundir import (
    PushRefused, PushResult, RunDirError, _clones_locked, _fetch, _git, _location, _protected, _tip, branch_tip, checked_out, disk_full, folder_failures, has_commit, in_history, push_branch,
    refresh_clone,
)
from .session import Controller, config_env

_DELIVERED = "refs/lattice-delivered/"  # in the controller's clone, by branch: where Lattice last left it
_INTENDED = "refs/lattice-intended/"  # what it was about to push there: a kill after the push leaves only this
# The folder's own git receives the push, as the owner: it runs no command the folder names and repacks nothing. A leased push is a forced
# one, so this git is what still refuses to drop a commit.
_RECEIVE = ("git -c core.hooksPath=/dev/null -c core.alternateRefsCommand=true -c receive.denyCurrentBranch=refuse -c receive.denyNonFastForwards=true "
            "-c receive.autogc=false receive-pack")


@dataclass(frozen=True, slots=True)
class AskBranch:
    """How the branch stands: at `tip` in the folder, left at `ours` by Lattice; each "" for none."""

    state: Literal["holds", "behind", "foreign", "checked-out", "moved", "lost", "disk-full"]
    tip: str
    ours: str


def branch_name(identifier: str, issue_id: str) -> str:
    """The id's start keeps the branch apart from a branch of another queue."""
    return f"lattice/{identifier.lower()}-{issue_id[:4]}"


def namesake(controller: Controller, clone: Path) -> bool:
    """Whether the folder has a branch `lattice`: git then takes no `lattice/<ask>` beside it."""
    return bool(_tip(controller, clone, "refs/heads/lattice"))


def ask_branch(job: Job) -> str:
    """The branch of the whole ask: every part of a split one builds on it, and so does a prerequisite a part found missing, and so does the repair of its failed live check, and so does its publish part."""
    root = job.issue.publishFor or job.issue.prerequisiteOf or (job.ancestors[0] if job.ancestors else job.issue)
    return branch_name(root.identifier, root.id)


def holding(root: Path, controller: Controller, folder: str, branch: str, landed: Sequence[str]) -> AskBranch:
    """Whether the folder's branch still holds `landed`, the heads the ask's merges recorded: they outlive a clone that was deleted."""
    clone = refresh_clone(root, controller, folder)
    tip = branch_tip(controller, clone, branch)
    lost = [head for head in landed if not tip or not in_history(clone, controller, tip, head)]
    return AskBranch("foreign" if lost or not tip else "holds", tip, _tip(controller, clone, _DELIVERED + branch) or "".join(lost[-1:]))


def delivered(controller: Controller, clone: Path, branch: str) -> str:
    """The commit Lattice last left `branch` at in the folder, "" when it never delivered one there."""
    return _tip(controller, clone, _DELIVERED + branch)


def accept(root: Path, controller: Controller, folder: str, branch: str, head: str) -> None:
    """Lattice left the branch at `head`, whoever committed it: its live check passed there, so what is delivered next stands on it.
    Another part may have landed while that check ran: a record that holds `head` already stays."""
    _, clone = _location(root, folder)
    with _clones_locked(clone.parent):
        for kind in (_INTENDED, _DELIVERED):  # the first is read as a push to settle, which would set the second back
            left = _tip(controller, clone, kind + branch)
            if not left or not in_history(clone, controller, left, head):
                _git(controller, clone, "update-ref", kind + branch, head, git_dir=clone)


def hooks_off(controller: Controller, cwd: Path, folder: str) -> dict[str, str]:
    """The environment that turns off every hook the folder's own git config names, which `core.hooksPath` does not."""
    listed = _git(controller, cwd, "config", "--list", "--name-only", "-z", git_dir=Path(folder) / ".git", strip=False).split("\0")
    hooks = dict.fromkeys(name.removeprefix("hook.").rpartition(".")[0] for name in listed if name.startswith("hook.") and name.count(".") > 1)
    if any("\ufffd" in hook for hook in hooks):
        raise RunDirError("its git config names a hook in letters that are not UTF-8, which Lattice cannot turn off: rename or remove that hook")
    return config_env([(f"hook.{hook}.enabled", "false") for hook in hooks])


def receiving(controller: Controller, clone: Path, folder: str) -> tuple[str, dict[str, str]]:
    """The command that receives a push in the folder, and its whole environment: nothing of the controller's. Git also runs hooks a config
    names, which no one setting stops, so each is disabled. Its name is the folder's text, so it goes as a value the shell never reads:
    git hands a local receiver every variable but the count. A name that is not UTF-8 is not read whole, so nothing is delivered beside one.
    The home is empty, for a path in the folder's config that starts there."""
    hooks = hooks_off(controller, clone, folder)
    return f"GIT_CONFIG_COUNT={hooks['GIT_CONFIG_COUNT']} {_RECEIVE}", {"PATH": "/usr/bin:/bin", "HOME": "/var/empty", "GIT_NO_LAZY_FETCH": "1", **hooks}


def _push(controller: Controller, clone: Path, folder: str, branch: str, head: str, tip: str) -> Literal["moved", "disk-full"] | None:
    """Push `head` to the folder's `branch`, which was at `tip`: what stopped it, None when nothing did."""
    try:
        pushed = push_branch(controller, clone, branch, head, tip, receive=receiving(controller, clone, folder))
    except PushRefused:
        if disk_full(folder):  # git does not always say that this is why
            return "disk-full"
        raise
    return "moved" if pushed is PushResult.STALE else None


def put_back(root: Path, controller: Controller, folder: str, branch: str) -> None:
    """Make the folder's `branch` again where Lattice left it, from the controller's clone, which still has the commits when the folder's git has dropped
    them. Only where there is none: the push is leased on that."""
    url, clone = _location(root, folder)
    with _clones_locked(clone.parent), folder_failures(folder, clone.parent):
        _protected(controller, folder)
        _fetch(controller, url, clone)
        ours = _tip(controller, clone, _DELIVERED + branch)
        if ours and not branch_tip(controller, clone, branch):
            push_branch(controller, clone, branch, ours, "", receive=receiving(controller, clone, folder))


def deliver(root: Path, controller: Controller, folder: str, branch: str, head: str) -> AskBranch:
    """Move the folder's `branch` to the verified `head`, only forward and only from where Lattice left it. One lock holds from the read to
    the record, so two parts of one ask never overwrite each other's."""
    url, clone = _location(root, folder)

    def record(kind: str, commit: str) -> None:
        _git(controller, clone, "update-ref", kind + branch, commit, git_dir=clone)

    with _clones_locked(clone.parent), folder_failures(folder, clone.parent):
        _protected(controller, folder)
        _fetch(controller, url, clone)
        tip, intended = branch_tip(controller, clone, branch), _tip(controller, clone, _INTENDED + branch)
        if tip and intended and in_history(clone, controller, tip, intended):  # that push landed, whether or not its worker lived to record it
            record(_DELIVERED, intended)
        ours = _tip(controller, clone, _DELIVERED + branch)
        if tip and in_history(clone, controller, tip, head):
            return AskBranch("holds", tip, ours)
        if not has_commit(clone, controller, head):  # only this clone held it, and it was made again
            return AskBranch("lost", tip, ours)
        if tip != ours:
            return AskBranch("foreign", tip, ours)
        if tip and not in_history(clone, controller, head, tip):
            return AskBranch("behind", tip, ours)
        if checked_out(controller, clone, folder, branch):
            return AskBranch("checked-out", tip, ours)
        record(_INTENDED, head)
        if stopped := _push(controller, clone, folder, branch, head, tip):
            return AskBranch(stopped, tip, ours)
        record(_DELIVERED, head)
        return AskBranch("holds", head, head)
