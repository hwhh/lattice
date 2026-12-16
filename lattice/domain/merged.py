"""What counts as a merge: the one test every reader of a merge run uses."""

from collections.abc import Mapping


def is_merge(stage: str, state: str, result: object) -> bool:
    """A merge run that landed the change: it completed and its result holds the merge commit under `merge`. Where it went next
    does not matter: a merge that goes on to verify is a merge, but one that only updated the branch holds no merge commit."""
    return (stage, state) == ("merge", "completed") and isinstance(result, Mapping) and bool(result.get("merge"))


# The code a merge claim carries from just before its merge call until it settles: the change may have landed, so no message changes it now.
LANDING = "landing"
