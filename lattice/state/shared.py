"""What the parts of one ask have learned that no other part's ticket says: read from their stored runs each time a session starts, never
written or rewritten by an agent."""

from collections.abc import Iterator, Mapping
import json
import sqlite3
from typing import Any

from lattice.domain.scrub import one_line

from .ownership import workflows
from .park import TRY_AGAIN, chose
from .rows import get_issue, load_graph
from .worker_history import INTENT_PARK, ask_digest, intent_choice, owner_pairs, redirect_of
from .workflow import Context

TEXT_CHARS = 500
WORDS_CHARS = 1000  # of what the owner said, or a plan chose
SETTLED = ("owner said", "left out", "decided")
# A checker that read another agent's reasons or findings would inherit its blind spots: it is told only the owner's words and what the ask's plans leave out.
_WORKING = (*SETTLED, "went wrong", "noticed")
_KINDS = {"planner": _WORKING, "builder": _WORKING, "verifier": ("owner said", "left out"), "pm": ("noticed",)}

SHARED_CLAIMS = """c.issue_id IN (SELECT value FROM json_each(:parts)) AND json_valid(c.result)
  AND NOT EXISTS (SELECT 1 FROM claims r WHERE r.issue_id IN (c.issue_id, :root) AND r.rowid > c.rowid
                  AND r.kind = 'owner' AND CASE WHEN json_valid(r.result) THEN json_type(r.result, '$.redirect') = 'text' END)"""

# What the owner said on each part, its newest plan, its send-backs and its builds, since the owner last redirected the part or its ask.
_RUNS = f"""SELECT c.issue_id, c.stage, c.next_stage, c.state, c.kind, c.end_reason, c.result FROM claims c
WHERE {SHARED_CLAIMS}
  AND (c.state = 'completed' AND c.stage IN ('plan', 'build', 'verify') OR c.state = 'released' AND c.kind = 'owner')
  AND NOT (c.state = 'completed' AND c.stage = 'plan' AND EXISTS (SELECT 1 FROM claims n WHERE n.issue_id = c.issue_id AND n.rowid > c.rowid
                                        AND n.stage = 'plan' AND n.state = 'completed'))
ORDER BY c.rowid"""


def shared_result(db: sqlite3.Connection, part: str, reason: str | None, stored: str) -> Mapping[str, Any]:
    """Routing choices stay local. Share redirects and free-text constraints on the current ask."""
    record = _dict(json.loads(stored))
    if not reason or not reason.startswith(INTENT_PARK + ":") or "redirect" in record:
        return record
    pairs = owner_pairs(record)
    if not pairs or intent_choice(pairs[0][2]):
        return {}
    issue = get_issue(db, part)
    digest = ask_digest(issue["title"], issue["description"])
    return record if reason.startswith(f"{INTENT_PARK}:{digest}:") else {}


def _dict(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, dict) else {}


def _dicts(value: object) -> list[Mapping[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _short(text: object, limit: int) -> str:
    """The text on one line, with a mark where it was cut: a choice can turn on its last words."""
    line = one_line(str(text), limit + 1)
    return line if len(line) <= limit else f"{line[:limit - 1].rstrip()}…"


def _owner_said(run: Mapping[str, Any], asked: bool) -> Iterator[str]:
    """The owner's direction or their answers, with what was `asked`; one that only sends a stopped part back says nothing."""
    if (direction := redirect_of(run)) is not None:
        yield _short(direction, WORDS_CHARS)
        return
    try:
        pairs = owner_pairs(run["result"])
    except (LookupError, TypeError, AttributeError):  # a record of an older shape
        return
    for _, question, answer in pairs:
        if not chose(answer, TRY_AGAIN):
            yield _short(answer, WORDS_CHARS) + (f" (asked: {_short(question, TEXT_CHARS // 2)})" if asked else "")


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
            question, answer = _short(item.get("question"), TEXT_CHARS // 2), _short(item.get("answer"), WORDS_CHARS)
            yield "decided", f"{question} {answer} Recommended: {_short(item.get('recommendation'), WORDS_CHARS)}", []  # an answer is often only "As recommended."
        for item in _dicts(_dict(result.get("request")).get("left_out")):
            yield "left out", f"“{_short(item.get('quote'), TEXT_CHARS // 2)}”: {_short(item.get('reason'), TEXT_CHARS)}", []
        return
    output = _dict(result.get("output"))
    if stage == "build":
        for item in _dicts(output.get("discovered")):
            if cited := _cited(item.get("evidence")):  # without any it is a guess, which the build's own rules drop
                yield "noticed", _short(f"{item.get('title')}. Done when: {item.get('done_when')}", TEXT_CHARS), cited
    elif next_stage == "build" and "integrate" not in result:
        for item in _dicts(output.get("findings")):  # its P2 notes too: one part's note has been the next part's defect
            yield "went wrong", _short(item.get("claim"), TEXT_CHARS), _cited(item.get("lines"))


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
    asked = role != "verifier"  # a question can hold the reasons or findings of the agent that asked it
    for part, stage, next_stage, state, kind, reason, stored in ctx.db.execute(_RUNS, {"parts": json.dumps(parts), "root": root}):
        result = shared_result(ctx.db, part, reason, stored)
        said = ([("owner said", text, []) for text in _owner_said({"state": state, "kind": kind, "result": result}, asked)] if state == "released"
                else _said(stage, next_stage, result))
        told += [{"part": f"{graph.label(part)} {one_line(rows[part]['title'], 100)}", "kind": what, "text": text, "evidence": cited}
                 for what, text, cited in said if what in kinds]
    return told
