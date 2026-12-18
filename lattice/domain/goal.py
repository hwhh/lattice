"""The owner's North Star as scope pinned it: one rule for every reader."""

from typing import Any


def pinned_goal(goal: Any) -> dict | None:
    """The goal when it names a file, the commit it was read at and whether it was there, else None."""
    if (isinstance(goal, dict) and isinstance(goal.get("path"), str) and isinstance(goal.get("commit"), str)
            and isinstance(goal.get("available"), bool)):
        return goal
    return None
