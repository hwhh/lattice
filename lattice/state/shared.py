"""What the parts of one ask have learned that no other part's ticket says: read from their stored runs each time a session starts, never
written or rewritten by an agent."""

from collections.abc import Iterator, Mapping
import json
from typing import Any

from lattice.domain.scrub import one_line

from .ownership import workflows
from .rows import get_issue, load_graph
from .workflow import Context

TEXT_CHARS = 500
# A checker that read another agent's reasons or findings would inherit its blind spots: it is told only what the ask's plans leave out.
_WORKING = ("left out", "decided", "went wrong", "noticed")
_KINDS = {"planner": _WORKING, "builder": _WORKING, "verifier": ("left out",), "pm": ("noticed",)}

# The newest plan of each part, its send-backs and its builds, since the owner last redirected the part or its ask.
_RUNS = """SELECT c.issue_id, c.stage, c.next_stage, c.result FROM claims c
WHERE c.issue_id IN (SELECT value FROM json_each(:parts)) AND c.state = 'completed' AND json_valid(c.result) AND c.stage IN ('plan', 'build', 'verify')
  AND NOT EXISTS (SELECT 1 FROM claims r WHERE r.issue_id IN (c.issue_id, :root) AND r.rowid > c.rowid
                  AND r.kind = 'owner' AND CASE WHEN json_valid(r.result) THEN json_type(r.result, '$.redirect') = 'text' END)
  AND NOT (c.stage = 'plan' AND EXISTS (SELECT 1 FROM claims n WHERE n.issue_id = c.issue_id AND n.rowid > c.rowid
                                        AND n.stage = 'plan' AND n.state = 'completed'))
ORDER BY c.rowid"""


def _dict(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, dict) else {}


def _dicts(value: object) -> list[Mapping[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _cited(evidence: object) -> list[dict[str, Any]]:
    """Where each item was seen, without what was seen there; an item that names no place is none."""
    files = [{"kind": "file", "path": item["path"], "line": item.get("line")} for item in _dicts(evidence)
             if isinstance(item.get("path"), str) and isinstance(item.get("line"), int | None)]
    commands = [{"kind": "command", "command": one_line(item["command"], TEXT_CHARS)} for item in _dicts(evidence) if isinstance(item.get("command"), str)]
    return [*files, *commands][:2]


def _said(stage: str, next_stage: str | None, result: Mapping[str, Any]) -> Iterator[tuple[str, str, list[dict[str, Any]]]]:
    """The (kind, text, evidence) one completed run leaves for the other parts."""
    if stage == "plan":
        for item in _dicts(result.get("decisions")):
            yield "decided", f"{item.get('question')} {item.get('answer')} Recommended: {item.get('recommendation')}", []  # an answer is often only "As recommended."
        for item in _dicts(_dict(result.get("request")).get("left_out")):
            yield "left out", f"“{one_line(str(item.get('quote')), TEXT_CHARS // 2)}”: {item.get('reason')}", []
        return
    output = _dict(result.get("output"))
    if stage == "build":
        for item in _dicts(output.get("discovered")):
            if cited := _cited(item.get("evidence")):  # without any it is a guess, which the build's own rules drop
                yield "noticed", f"{item.get('title')}. Done when: {item.get('done_when')}", cited
    elif next_stage == "build" and "integrate" not in result:
        for item in _dicts(output.get("findings")):  # its P2 notes too: one part's note has been the next part's defect
            yield "went wrong", str(item.get("claim")), _cited(item.get("lines"))


def shared(ctx: Context, ref: str, role: str) -> list[dict[str, Any]]:
    """What the role is told of the other parts of the issue's ask, oldest first. A canceled part, another project's and the issue's own are left out:
    its own runs reach it whole. The PM hears of the whole ask once, when its root is done, not when a repair of it is."""
    kinds = _KINDS.get(role, ())
    if not kinds:
        return []
    issue = get_issue(ctx.db, ref)
    graph, rows = load_graph(ctx.db)
    roots, groups = workflows(ctx.db, graph, rows)
    root = roots[issue["id"]]
    if role == "pm" and root != issue["id"]:
        return []
    parts = [part for part in (root, *groups.get(root, ())) if (part != issue["id"] or role == "pm") and rows[part]["status"] != "canceled"
             and rows[part]["project_id"] == issue["projectId"]]
    if not parts:
        return []
    told = []
    for part, stage, next_stage, stored in ctx.db.execute(_RUNS, {"parts": json.dumps(parts), "root": root}):
        told += [{"part": f"{graph.label(part)} {one_line(rows[part]['title'], 100)}", "kind": kind, "text": one_line(text, TEXT_CHARS), "evidence": cited}
                 for kind, text, cited in _said(stage, next_stage, _dict(json.loads(stored))) if kind in kinds]
    return told
