"""Strict request validation for machine completions."""

import re
from typing import cast

from ..domain.summary import tidied_result
from .result_json import MAX_RESULT_BYTES, result_size as _result_size
from .settlement import StageCompleteRequest
from .discovery_inputs import discovery_items
from .queue_inputs import STAGES, request_fields, refuse, request_text

_CHILD_KEY = re.compile(r"[a-z0-9][a-z0-9-]{0,99}")
# The one limit a mixed ask's change text and its filed description share: the description holds the change text, a
# short header and an answer's stored result, which is at most MAX_RESULT_BYTES.
MAX_CHANGE_TEXT = 20_000
MAX_ASSUMPTION = 1_000  # of the reading a scope took of a vague ask, which settlement posts on the ask
MAX_START = 1_000  # of the line saying where a folder's work starts from, which it posts too
MAX_DESCRIPTION = 100_000  # of a published child, which may quote a whole ask
MAX_CHANGE_DESCRIPTION = MAX_CHANGE_TEXT + MAX_RESULT_BYTES + 1_000


def _child_key(value: object, path: str) -> str:
    if not isinstance(value, str) or not _CHILD_KEY.fullmatch(value):
        raise refuse(path)
    return value


def _publication(fields: dict) -> None:
    children, edges = fields["children"], fields["edges"]
    if not isinstance(children, list) or not 1 <= len(children) <= 7:
        raise refuse("children", "must hold one to seven children")
    if not isinstance(edges, list):
        raise refuse("edges", "must be a list")

    keys = set()
    clean_children = []
    for index, value in enumerate(children):
        path = f"children.{index}"
        child = request_fields(value, ("key", "title", "description", "stage"), (), path)
        key = _child_key(child["key"], f"{path}.key")
        if key in keys:
            raise refuse(f"{path}.key", "must be unique")
        keys.add(key)
        child["title"] = request_text(child["title"], 500, trim=True, field=f"{path}.title")
        if not isinstance(child["description"], str) or len(child["description"]) > MAX_DESCRIPTION:
            raise refuse(f"{path}.description")
        if child["stage"] not in ("build", "plan"):
            raise refuse(f"{path}.stage")
        clean_children.append(child)

    pairs = set()
    for index, value in enumerate(edges):
        path = f"edges.{index}"
        edge = request_fields(value, ("issue", "dependsOn"), (), path)
        pair = (_child_key(edge["issue"], f"{path}.issue"), _child_key(edge["dependsOn"], f"{path}.dependsOn"))
        if pair[0] == pair[1] or not keys.issuperset(pair) or pair in pairs:
            raise refuse(path, "is not a valid dependency")
        pairs.add(pair)
    fields["children"] = clean_children


def _change(fields: dict) -> None:
    if "change" not in fields:
        return
    if fields["outcome"] != "done":
        raise refuse("change", "requires outcome done")
    change = request_fields(fields["change"], ("title", "description"), (), "change")
    change["title"] = request_text(change["title"], 500, trim=True, field="change.title")
    change["description"] = request_text(change["description"], MAX_CHANGE_DESCRIPTION, field="change.description")
    fields["change"] = change


def _assumption(fields: dict) -> None:
    if "assumption" not in fields:
        return
    if fields["outcome"] != "advanced":
        raise refuse("assumption", "requires outcome advanced")
    fields["assumption"] = request_text(fields["assumption"], MAX_ASSUMPTION, trim=True, field="assumption")


def _start(fields: dict) -> None:
    if "start" not in fields:
        return
    if fields["outcome"] != "advanced":
        raise refuse("start", "requires outcome advanced")
    fields["start"] = request_text(fields["start"], MAX_START, trim=True, field="start")


def completion_input(value: object) -> StageCompleteRequest:
    """Validate a completion decoded by read_json, before state access."""
    fields = request_fields(value, ("token", "outcome", "reason", "result"), ("nextStage", "children", "edges", "discovered", "change", "assumption", "start"))
    request_text(fields["token"], field="token")
    fields["reason"] = request_text(fields["reason"], 1000, trim=True, field="reason")
    outcome = fields["outcome"]
    if outcome not in ("advanced", "done"):
        raise refuse("outcome")
    if outcome == "advanced" and fields.get("nextStage") not in (*STAGES, "close"):
        raise refuse("nextStage", "must be a stage or close when outcome is advanced")
    if outcome == "done" and "nextStage" in fields:
        raise refuse("nextStage", "must be absent when outcome is done")
    publishes = fields.get("nextStage") == "close"
    for name in ("children", "edges"):
        if publishes != (name in fields):
            raise refuse(name, "is required with nextStage close and refused otherwise")
    if publishes:
        _publication(fields)
    if "discovered" in fields:
        if outcome != "advanced" or fields["nextStage"] not in ("verify", "merge", "build"):
            raise refuse("discovered", "requires build or verify advancement")
        fields["discovered"] = discovery_items(fields["discovered"], followups_only=True)
    _change(fields)
    _assumption(fields)
    _start(fields)
    fields["result"] = tidied_result(fields["result"])
    if _result_size(fields["result"]) > MAX_RESULT_BYTES:
        raise refuse("result", f"must be at most {MAX_RESULT_BYTES} bytes")
    return cast(StageCompleteRequest, fields)
