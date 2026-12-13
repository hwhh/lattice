"""What no session may read, known on disk by what it is, so that another name or a link does not hide it."""

from collections.abc import Iterable
import os
from pathlib import Path


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def identities(paths: Iterable[Path]) -> set[tuple[int, int]]:
    """What each path is on disk, which another name or a link to it shares."""
    found = set()
    for path in paths:
        try:
            found.add(_identity(path.stat()))
        except (FileNotFoundError, NotADirectoryError):  # not on this Mac; any other failure leaves it unprotected, so it is raised
            continue
    return found


def within(path: Path, protected: set[tuple[int, int]]) -> bool:
    """Whether the place `path` leads to, links followed, is one of `protected` or inside one."""
    place = path.resolve()
    return any(_identity(step.stat()) in protected for step in (place, *place.parents))
