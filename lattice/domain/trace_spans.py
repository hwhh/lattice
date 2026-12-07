"""Project persisted telemetry into the issue trace's timings and token totals."""

from collections import defaultdict
from collections.abc import Iterable, Sequence
from typing import Literal, NotRequired, TypedDict

from pydantic import ValidationError

from ..worker.telemetry_models import SessionAttrs
from .waits import run_interval

type SpanKind = Literal["run", "phase", "session", "gate", "tool"]
type SpanStatus = Literal["open", "ok", "error", "interrupted"]
type Completeness = Literal["live", "absent", "partial", "complete"]
_TOKEN_NAMES = ("input", "output", "cacheRead", "cacheCreation")


class RunState(TypedDict):
    state: str


class RunTiming(RunState):
    claimedAt: str
    endedAt: str | None


class SpanRow(TypedDict):
    id: str
    parentId: str | None
    kind: SpanKind
    name: str
    program: str | None
    startMs: int
    endMs: int | None
    status: SpanStatus
    inputTokens: int | None
    outputTokens: int | None
    cacheReadTokens: int | None
    cacheCreationTokens: int | None
    attrs: str | bytes | None
    costUsd: NotRequired[float | None]  # a session's, priced from its stored counts (a count shown as 0 may be unknown)


class Tokens(TypedDict):
    input: int
    output: int
    cacheRead: int
    cacheCreation: int


class ToolTime(TypedDict):
    label: str
    ms: int
    count: int


class SessionTime(TypedDict):
    byTool: list[ToolTime]
    thinkingMs: int | None
    anomaly: str | None


class SpanNode(TypedDict):
    id: str
    kind: SpanKind
    name: str
    program: str | None
    startMs: int
    endMs: int | None
    status: SpanStatus
    clamped: bool
    tokens: NotRequired[Tokens | None]
    costUsd: NotRequired[float | None]
    attrs: NotRequired[dict[str, str | int]]
    time: NotRequired[SessionTime]
    children: list[SpanNode]


def _attrs(raw: str | bytes | None) -> dict[str, str | int]:
    if raw is None:
        return {}
    try:
        return SessionAttrs.model_validate_json(raw).model_dump(exclude_unset=True)
    except ValidationError:
        return {}


def completeness(run: RunState, spans: Sequence[SpanRow]) -> Completeness:
    if run["state"] == "active":
        return "live"
    if not spans:
        return "absent"
    if not any(row["kind"] == "run" for row in spans):
        return "partial"
    if any(row["status"] in ("open", "interrupted") or
           (row["kind"] == "session" and _attrs(row["attrs"]).get("toolsDropped", 0) > 0) for row in spans):  # ty: ignore[unsupported-operator]
        return "partial"
    return "complete"


def _tokens_of(row: SpanRow) -> Tokens | None:
    values = (row["inputTokens"], row["outputTokens"], row["cacheReadTokens"], row["cacheCreationTokens"])
    if any(type(value) is not int or value < 0 for value in values):
        return None
    return dict(zip(_TOKEN_NAMES, values, strict=True))  # ty: ignore[invalid-explicit-return]


def _node(row: SpanRow, run_end: int | None) -> SpanNode:
    start, end, status = row["startMs"], row["endMs"], row["status"]
    end = None if status == "open" else start if end is None else end
    clamped = False
    if run_end is not None:
        if start > run_end:
            start, clamped = run_end, True
        if end is None:
            end, status = run_end, "interrupted"
        elif end > run_end:
            end, clamped = run_end, True
    result: SpanNode = {
        "id": row["id"], "kind": row["kind"], "name": row["name"], "program": row["program"],
        "startMs": start, "endMs": end, "status": status, "clamped": clamped, "children": [],
    }
    if row["kind"] == "session":
        result["tokens"] = _tokens_of(row)
        result["attrs"] = _attrs(row["attrs"])
        result["costUsd"] = row.get("costUsd")
    return result


def build_span_tree(run: RunTiming, spans: Sequence[SpanRow], now: int) -> SpanNode | None:
    """Nest reachable spans under the first run root, clipping to its measured end."""
    root = next((row for row in spans if row["kind"] == "run"), None)
    if root is None:
        return None
    start, end, _ = run_interval(run, now)  # ty: ignore[invalid-argument-type]
    claim_end = end - start if run["state"] != "active" and end is not None and start is not None else None
    run_end = claim_end if root["status"] == "open" or root["endMs"] is None else root["endMs"]
    by_parent = defaultdict(list)
    for row in spans:
        if row["kind"] != "run" and row["parentId"] is not None:
            by_parent[row["parentId"]].append(row)

    result = _node(root, run_end)
    seen = {result["id"]}
    pending = [result]
    while pending:
        parent = pending.pop()
        children = parent["children"]
        for row in sorted(by_parent.get(parent["id"], ()), key=lambda row: (row["startMs"], row["id"])):
            # A primary key prevents duplicates in SQLite. Keep corrupt input finite too.
            if row["id"] not in seen:
                seen.add(row["id"])
                children.append(_node(row, run_end))
        if parent["kind"] == "session":
            parent["time"] = session_time(parent)
        pending.extend(reversed(children))
    return result


def sessions_of(tree: SpanNode) -> list[SpanNode]:
    sessions = []
    pending = [tree]
    while pending:
        node = pending.pop()
        if node["kind"] == "session":
            sessions.append(node)
        else:
            pending.extend(reversed(node["children"]))
    return sessions


def _sum_tokens(sessions: Sequence[SpanNode]) -> Tokens | None:
    if not sessions:
        return None
    totals = dict.fromkeys(_TOKEN_NAMES, 0)
    for session in sessions:
        tokens = session.get("tokens")
        if tokens is None:
            return None
        for name in _TOKEN_NAMES:
            totals[name] += tokens[name]
    return totals  # ty: ignore[invalid-explicit-return]


def run_tokens(tree: SpanNode | None) -> Tokens | None:
    """Sum measured sessions, leaving any missing counter unknown."""
    return _sum_tokens(sessions_of(tree)) if tree else None


def run_cost(tree: SpanNode | None) -> float | None:
    """Sum priced sessions, leaving any unpriced one unknown."""
    sessions = sessions_of(tree) if tree else []
    costs = [session.get("costUsd") for session in sessions]
    return round(sum(costs), 6) if costs and None not in costs else None  # ty: ignore[no-matching-overload]


def _union_ms(intervals: Iterable[tuple[int, int]]) -> int:
    covered = 0
    reach = None
    for start, end in sorted(intervals, key=lambda interval: interval[0]):
        boundary = start if reach is None else max(start, reach)
        covered += max(0, end - boundary)
        reach = end if reach is None else max(reach, end)
    return covered


def session_time(session: SpanNode) -> SessionTime:
    start, end = session["startMs"], session["endMs"]
    total = end - start if end is not None else 0

    def clip(offset: int) -> int:
        return min(max(offset, start), end) if end is not None else offset

    tools = [child for child in session["children"] if child["kind"] == "tool"]
    intervals = defaultdict(list)
    for tool in tools:
        tool_start, tool_end = tool["startMs"], tool["endMs"]
        label = tool["program"] if tool["program"] is not None else tool["name"]
        intervals[label].append((clip(tool_start), clip(tool_start if tool_end is None else tool_end)))
    by_tool = [{"label": label, "ms": _union_ms(items), "count": len(items)} for label, items in intervals.items()]
    by_tool.sort(key=lambda item: (-item["ms"], item["label"].casefold(), item["label"].swapcase()))  # ty: ignore[missing-union-attribute]
    attrs = session.get("attrs", {})
    unmeasured = (attrs.get("toolsDropped", 0) > 0 or end is None  # ty: ignore[unsupported-operator]
                  or session["status"] in ("open", "interrupted")
                  or any(tool["status"] in ("open", "interrupted") for tool in tools))
    return {
        "byTool": by_tool,  # ty: ignore[invalid-argument-type]
        "thinkingMs": None if unmeasured else total - _union_ms(item for items in intervals.values() for item in items),
        "anomaly": next((item["label"] for item in by_tool if total > 0 and item["ms"] * 2 > total), None),  # ty: ignore[invalid-argument-type]
    }  # ty: ignore[invalid-explicit-return]
