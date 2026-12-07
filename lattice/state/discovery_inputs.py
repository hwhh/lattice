"""Validate evidenced discovery reports."""

import math
from typing import cast

from .discovery import DiscoveryItem
from .result_json import MAX_RESULT_BYTES, result_size
from .input_text import TRIM
from .queue_inputs import request_fields, refuse, request_text

# U+2028 and U+2029 are refused too, as a JavaScript `.` pattern refuses those line terminators.
_PATH_REFUSED = frozenset(":\\\x7f  ") | {chr(code) for code in range(0x20)}


def _discovery_text(value: object, limit: int, path: str) -> str:
    text = request_text(value, limit, field=path)
    if not text.strip(TRIM):
        raise refuse(path)
    return text


def _path(value: object, path: str) -> str:
    text = _discovery_text(value, 512, path)
    if text.startswith("/") or {".", ".."} & set(text.split("/")) or _PATH_REFUSED & set(text):
        raise refuse(path)
    return text


def _evidence(value: object, path: str) -> dict:
    if isinstance(value, dict) and value.get("kind") == "command":
        fields = request_fields(value, ("kind", "command", "result"), (), path)
        return {"kind": "command", "command": _discovery_text(fields["command"], 1000, f"{path}.command"),
                "result": _discovery_text(fields["result"], 1000, f"{path}.result")}
    fields = request_fields(value, ("kind", "path", "line", "observation"), (), path)
    line = fields["line"]
    if fields["kind"] != "file":
        raise refuse(f"{path}.kind")
    if type(line) not in (int, float) or not 0 < line < math.inf or line % 1:
        raise refuse(f"{path}.line")
    return {"kind": "file", "path": _path(fields["path"], f"{path}.path"), "line": line,
            "observation": _discovery_text(fields["observation"], 1000, f"{path}.observation")}


def _item(value: object, path: str) -> DiscoveryItem:
    fields = request_fields(value, ("kind", "title", "done_when", "evidence"), (), path)
    evidence = fields["evidence"]
    if fields["kind"] not in ("blocker", "follow-up"):
        raise refuse(f"{path}.kind")
    if not isinstance(evidence, list) or len(evidence) > 4:
        raise refuse(f"{path}.evidence", "must hold at most four items")
    return cast(DiscoveryItem, {
        "kind": fields["kind"], "title": _discovery_text(fields["title"], 200, f"{path}.title"),
        "done_when": _discovery_text(fields["done_when"], 2000, f"{path}.done_when"),
        "evidence": [_evidence(item, f"{path}.evidence.{index}") for index, item in enumerate(evidence)],
    })


def discovery_items(value: object, *, followups_only: bool = False, path: str = "discovered") -> list[DiscoveryItem]:
    """At most one blocker and three follow-ups; a successful completion files follow-ups only."""
    if not isinstance(value, list) or len(value) > 4:
        raise refuse(path, "must hold at most four items")
    items = [_item(item, f"{path}.{index}") for index, item in enumerate(value)]
    blockers = sum(item["kind"] == "blocker" for item in items)
    if blockers > int(not followups_only) or len(items) - blockers > 3:
        raise refuse(path, "holds too many discoveries of one kind")
    if result_size(items) > MAX_RESULT_BYTES:
        raise refuse(path, f"must be at most {MAX_RESULT_BYTES} bytes as JSON")
    return items
