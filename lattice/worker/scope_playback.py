"""Read a recorded scope playback question back into the scope it shows. Playback questions were recorded while the scope
chose a model word and an effort, so the scope is read as a historical one."""

import re

from .scope import InvalidScopeOutput, Scope, parse_scope

PLAYBACK_LEAD = "Here is what I think you want."
_MORE = re.compile(r"\(and [1-9][0-9]* more\)")
_CONSTRAINTS = re.compile(
    r"Constraints held: planned as more than one PR before any build; each build runs (sonnet|opus)"
    r" at (low|medium|high) effort within ([1-9][0-9]*) turns, each verify (sonnet|opus)"
    r" at (low|medium|high) effort within ([1-9][0-9]*) turns\."
)


def _playback_body(value: str) -> str | None:
    start = PLAYBACK_LEAD + "\n"
    if value.startswith(start):
        return value
    rest = value.partition("\n")[2]
    return rest if rest.startswith(start) else None


def played_back(text: str) -> Scope | None:
    lines = text.split("\n")
    if len(lines) < 6 or lines[0] != PLAYBACK_LEAD or not lines[1].startswith("Goal: ") or lines[2] != "Done when:":
        return None
    try:
        out = lines.index("Out of scope:")
    except ValueError:
        return None
    choice = _CONSTRAINTS.fullmatch(lines[-1])
    if out < 3 or not lines[out - 1].startswith("In scope: ") or choice is None:
        return None
    done, excluded = lines[3:out - 1], lines[out + 1:-1]
    for items in (done, excluded):
        if items and _MORE.fullmatch(items[-1]):
            items.pop()
        if any(not item.startswith("- ") for item in items):
            return None
    try:
        return parse_scope({
            "goal": lines[1][6:], "done_when": [item[2:] for item in done], "scope": lines[out - 1][10:],
            "out_of_scope": [item[2:] for item in excluded], "plan": True,
            "build": {"model": choice[1], "effort": choice[2], "maxTurns": int(choice[3])},
            "verify": {"model": choice[4], "effort": choice[5], "maxTurns": int(choice[6])},
        }, historical=True)
    except InvalidScopeOutput:
        return None
