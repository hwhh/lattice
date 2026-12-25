"""What the PM's summary says of a parent's goal and of each child's criteria and verified outcome, and of the work builders noticed, read from the
queue's own records: the goal and done_when a published plan or a scope holds, and the last completed verify run's
evidence rows and plain-words summary. Every text is one printable line of at most TEXT_CHARS, every list at most ITEMS long, so no
description or result can make the prompt large. A field that cannot be read is null or empty; none is ever an error."""

from collections.abc import Mapping, Sequence
from typing import Any

from lattice.cli.printable import printable_line

TEXT_CHARS, ITEMS = 300, 8


def _text(value: object) -> str | None:
    return printable_line(value, TEXT_CHARS) if isinstance(value, str) else None


def _items(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [line for item in value[:ITEMS] if (line := _text(item)) is not None]


def goal(source: Mapping[str, Any] | None) -> dict[str, Any]:
    """The goal and done_when of `source`, a stored plan or a scope's wire form, each read as it is found: a goal that is
    not text is null, a done_when that is not a list of text is empty, as is everything when there is no source."""
    source = source or {}
    return {"goal": _text(source.get("goal")), "done_when": _items(source.get("done_when"))}


def _rows(evidence: object) -> list[dict[str, str | None]]:
    if not isinstance(evidence, list):
        return []
    rows = [item for item in evidence if isinstance(item, dict)]
    return [{"criterion": _text(row.get("criterion")), "result": _text(row.get("result"))} for row in rows[:ITEMS]]


def noticed(entries: Sequence[Mapping[str, Any]]) -> list[str]:
    """The work the ask's builders found beside their own."""
    return _items([f"{entry['part']}: {entry['text']}" for entry in entries])


def outcome(runs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """The evidence rows and the summary of the last completed verify run, empty and null when there is none."""
    verify = next((run for run in reversed(runs) if run["stage"] == "verify" and run["state"] == "completed"
                   and run.get("nextStage") != "verify"), None)
    result = verify["result"] if verify is not None else None
    if not isinstance(result, dict):
        return {"evidence": [], "summary": None}
    output = result.get("output")
    output = output if isinstance(output, dict) else {}
    return {"evidence": _rows(output.get("evidence")), "summary": _text(output.get("summary", result.get("summary")))}
