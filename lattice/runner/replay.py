"""Carry just one local delivery onto main, including any fixes merged with its predecessors."""

from pathlib import Path

from .rundir import RunDirError, _clones_locked, _git
from .session import Controller


def replay(controller: Controller, clone: Path, previous: str, source: str, main: str, branch: str, title: str) -> str | None:
    """Use the previous local delivery as the common ancestor: a squash on main has lost that ancestry. Never commit a conflicted tree."""
    with _clones_locked(clone.parent):
        try:
            tree = _git(controller, clone, "merge-tree", "--write-tree", f"--merge-base={previous}", main, source, git_dir=clone)
        except RunDirError:
            return None
        head = _git(controller, clone, "commit-tree", tree, "-p", main, "-m", title, git_dir=clone,
                    config=("user.name=Lattice", "user.email=lattice@localhost"))
        _git(controller, clone, "update-ref", f"refs/lattice/{branch}", head, git_dir=clone)
        return head
