"""The branch a folder with no delivery settings gets an ask's change on: the only ref Lattice writes there. What Lattice put on it is recorded
in the controller's own clone, so a branch the owner made or moved is told apart and left as it is."""

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from lattice.worker.queue_models import Job

from .rundir import (
    _CHECKED_OUT, PushResult, _clones_locked, _fetch, _git, _location, _protected, _tip, branch_tip, checked_out, folder_failures, in_history, push_branch,
    refresh_clone,
)
from .session import Controller

_DELIVERED = "refs/lattice-delivered/"  # in the controller's clone, by branch: where Lattice last left it
_INTENDED = "refs/lattice-intended/"  # what it was about to push there: a kill after the push leaves only this
# The folder's own git receives the push, as the owner: it runs none of the folder's hooks and repacks nothing. A leased push is a forced
# one, so this git is what still refuses to drop a commit.
RECEIVE = ("git -c core.hooksPath=/dev/null -c receive.denyCurrentBranch=refuse -c receive.denyNonFastForwards=true "
           "-c receive.autogc=false receive-pack")


@dataclass(frozen=True, slots=True)
class AskBranch:
    """How the branch stands: at `tip` in the folder, left at `ours` by Lattice; each "" for none."""

    state: Literal["holds", "behind", "foreign", "checked-out", "moved"]
    tip: str
    ours: str


def ask_branch(job: Job) -> str:
    """The branch of the whole ask: every part of a split one builds on it. The id's start keeps it apart from a branch of another queue."""
    root = job.ancestors[0] if job.ancestors else job.issue
    return f"lattice/{root.identifier.lower()}-{root.id[:4]}"


def ask_base(root: Path, controller: Controller, folder: str, branch: str) -> tuple[Path, str]:
    """The folder's clone and the commit the ask's work stands on: its branch, or before there is one what the folder has checked out."""
    clone = refresh_clone(root, controller, folder, checked_out=True)
    with folder_failures(folder):
        return clone, branch_tip(controller, clone, branch) or _tip(controller, clone, _CHECKED_OUT)


def holding(root: Path, controller: Controller, folder: str, branch: str) -> AskBranch:
    """Whether the folder's branch still holds what Lattice delivered to it."""
    clone = refresh_clone(root, controller, folder)
    tip, ours = branch_tip(controller, clone, branch), _tip(controller, clone, _DELIVERED + branch)
    held = bool(tip and ours) and in_history(clone, controller, tip, ours)
    return AskBranch("holds" if held else "foreign", tip, ours)


def deliver(root: Path, controller: Controller, folder: str, branch: str, head: str) -> AskBranch:
    """Move the folder's `branch` to the verified `head`, only forward and only from where Lattice left it. One lock holds from the read to
    the record, so two parts of one ask never overwrite each other's."""
    url, clone = _location(root, folder)

    def record(kind: str, commit: str) -> None:
        _git(controller, clone, "update-ref", kind + branch, commit, git_dir=clone)

    with _clones_locked(clone.parent), folder_failures(folder):
        _protected(controller, folder)
        _fetch(controller, url, clone)
        tip, intended = branch_tip(controller, clone, branch), _tip(controller, clone, _INTENDED + branch)
        if tip and intended and in_history(clone, controller, tip, intended):  # that push landed, whether or not its worker lived to record it
            record(_DELIVERED, intended)
        ours = _tip(controller, clone, _DELIVERED + branch)
        if tip and in_history(clone, controller, tip, head):
            return AskBranch("holds", tip, ours)
        if tip != ours:
            return AskBranch("foreign", tip, ours)
        if tip and not in_history(clone, controller, head, tip):
            return AskBranch("behind", tip, ours)
        if checked_out(controller, clone, folder, branch):
            return AskBranch("checked-out", tip, ours)
        record(_INTENDED, head)
        if push_branch(controller, clone, branch, head, tip, receive=RECEIVE) is PushResult.STALE:
            return AskBranch("moved", tip, ours)
        record(_DELIVERED, head)
        return AskBranch("holds", head, head)
