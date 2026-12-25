"""Merges the controller makes itself, with git alone: no session, no work tree, and never a conflicted tree."""

from pathlib import Path

from .rundir import _NAMES_BYTES, MergeConflict, _clones_locked, _git
from .session import Controller

_MERGE = ("merge-tree", "--write-tree", "--name-only", "--no-messages")  # only the names of what conflicts
_AUTHOR = ("user.name=Lattice", "user.email=lattice@localhost")


def join(controller: Controller, clone: Path, head: str, delivery: str, accepted: str) -> str | None:
    """A part's built `head` with the ask's newer `delivery` merged in, kept as the part's `accepted` work; None when they conflict."""
    with _clones_locked(clone.parent):
        try:
            tree = _git(controller, clone, *_MERGE, head, delivery, git_dir=clone, max_bytes=_NAMES_BYTES)
        except MergeConflict:
            return None
        joined = _git(controller, clone, "commit-tree", tree, "-p", head, "-p", delivery, "-m", "Merge the newer delivery of the ask", git_dir=clone, config=_AUTHOR)
        _git(controller, clone, "update-ref", f"refs/lattice/{accepted}", joined, git_dir=clone)
        return joined


def replay(controller: Controller, clone: Path, previous: str, source: str, main: str, branch: str, title: str) -> str | None:
    """Carry just one local delivery onto main, including any fixes merged with its predecessors. Use the previous local delivery as the common ancestor: a squash on main has lost that ancestry. Never commit a conflicted tree."""
    with _clones_locked(clone.parent):
        try:
            tree = _git(controller, clone, *_MERGE, f"--merge-base={previous}", main, source, git_dir=clone, max_bytes=_NAMES_BYTES)
        except MergeConflict:
            return None
        head = _git(controller, clone, "commit-tree", tree, "-p", main, "-m", title, git_dir=clone, config=_AUTHOR)
        _git(controller, clone, "update-ref", f"refs/lattice/{branch}", head, git_dir=clone)
        return head
