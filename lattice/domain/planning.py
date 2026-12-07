"""Planning depth shared by owner admission and published child validation."""

from collections.abc import Iterable
from itertools import takewhile

MAX_PLAN_DEPTH = 5


def plan_depth(nearest_first: Iterable[str | None]) -> int:
    return 1 + sum(1 for _ in takewhile(lambda stage: stage == "close", nearest_first))


def is_plannable(nearest_first: Iterable[str | None], *, has_children: bool) -> bool:
    return not has_children and plan_depth(nearest_first) <= MAX_PLAN_DEPTH
