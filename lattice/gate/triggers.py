"""Which GitHub workflows should register for a push to the merged branch."""

from collections.abc import Callable
from pathlib import PurePosixPath
import re

import yaml

# Match literal names, * and **. For other GitHub glob syntax, err on waiting.
_PATTERN = re.compile(r"!?[\w./* -]+")


def _matches(path: str, patterns: list[str]) -> bool:
    matched = False
    for pattern in patterns:
        if PurePosixPath(path).full_match(pattern.removeprefix("!")):
            matched = not pattern.startswith("!")
    return matched


def on_push(text: str, base: str, files: Callable[[], list[str]]) -> bool:
    """Does the workflow declare pushes to this branch? Unknown triggers must not excuse a missing run."""
    try:
        workflow = yaml.load(text, Loader=yaml.BaseLoader)  # keep the key `on` a string
    except (yaml.YAMLError, RecursionError):
        return True
    events = workflow.get("on") if isinstance(workflow, dict) else None
    if isinstance(events, str):
        return events == "push"
    if isinstance(events, list):
        return "push" in events
    if not isinstance(events, dict) or "push" not in events:
        return not events
    push = events["push"]
    if not isinstance(push, dict):
        return True
    return _push_filters(push, base, files)


def _push_filters(push: dict, base: str, files: Callable[[], list[str]]) -> bool:
    if ("tags" in push or "tags-ignore" in push) and "branches" not in push and "branches-ignore" not in push:
        return False
    for key in ("branches", "branches-ignore", "paths", "paths-ignore"):
        if key not in push:
            continue
        patterns = push[key]
        if not isinstance(patterns, list) or not patterns or not all(isinstance(item, str) and _PATTERN.fullmatch(item) for item in patterns):
            return True
        # GitHub lets embedded ** cross slashes while pathlib only does so for a whole segment.
        patterns = [re.sub(r"(^!?|/)\*\*(?=\.)", r"\1**/*", pattern) for pattern in patterns]
        if any("**" in part and part != "**" for pattern in patterns for part in pattern.removeprefix("!").split("/")):
            return True
        values = [base] if key.startswith("branches") else files()
        if not any(_matches(value, patterns) != key.endswith("-ignore") for value in values):
            return False
    return True
