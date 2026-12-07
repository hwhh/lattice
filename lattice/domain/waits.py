"""Partition an issue lifetime into active runs and attributed waiting."""

from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from datetime import UTC, datetime
import json

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_ISSUE = {"issue.created", "issue.updated"}
_READY = {"job.ready", "job.unready"}
_PAUSE = {"stage.paused", "stage.resumed"}
_STATE_EVENTS = _ISSUE | _PAUSE
_EVENTS = _STATE_EVENTS | _READY | {"job.released"}
_AGENT_STAGES = {"plan", "build", "verify", "answer"}
_STAGES = _AGENT_STAGES | {"merge"}


def milliseconds(value: object) -> int | None:
    if not isinstance(value, str):
        return None
    try:
        instant = datetime.fromisoformat(value)
        delta = (instant if instant.tzinfo else instant.replace(tzinfo=UTC)) - _EPOCH
        return (delta.days * 86400 + delta.seconds) * 1000 + delta.microseconds // 1000
    except (ValueError, OverflowError):
        return None


def _iso(value: int) -> str:
    return datetime.fromtimestamp(value / 1000, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class _Fact:
    at: int
    kind: str
    value: str | None
    park: bool


def _reject_json_constant(_value: str) -> None:
    raise ValueError("Invalid JSON constant in wait evidence")


def _facts(events: list[dict]) -> tuple[list[_Fact], int]:
    facts, skew = [], 0
    for row in sorted(events, key=lambda event: event["seq"]):
        kind = row["type"]
        if kind not in _EVENTS:
            continue
        at = milliseconds(row["createdAt"])
        if at is None:
            skew += 1
            continue
        try:
            payload = {} if kind in _READY else json.loads(row["payload"], parse_constant=_reject_json_constant)
        except (TypeError, ValueError, RecursionError):
            payload = None
        if not isinstance(payload, dict):
            skew += 1
            continue
        value = None
        if kind in _ISSUE and isinstance(issue := payload.get("issue"), dict):
            value = issue.get("status")
        elif kind in _PAUSE:
            value = payload.get("stage")
        if kind in _STATE_EVENTS and not isinstance(value, str):
            skew += 1
            continue
        if facts and at < facts[-1].at:
            skew += 1
            at = facts[-1].at
        facts.append(_Fact(at, kind, value, payload.get("park") is True))
    return facts, skew


def canceled_at(events: list[dict]) -> str | None:
    status = canceled = None
    facts, _ = _facts(events)
    for item in facts:
        if item.kind in _ISSUE:
            if item.value == "canceled" and status != "canceled":
                canceled = item.at
            status = item.value
    return _iso(canceled) if canceled is not None else None


@dataclass(slots=True)
class _Evidence:
    known: bool = False
    status: str | None = None
    parked: bool = False
    ready: bool = False
    paused: set[str] = field(default_factory=set)

    def apply(self, fact: _Fact) -> None:
        self.known = True
        if fact.kind in _ISSUE:
            self.status = fact.value
            if fact.value != "backlog":
                self.parked = False
        elif fact.kind == "job.released":
            self.parked |= fact.park
        elif fact.kind in _READY:
            self.ready = fact.kind == "job.ready"
        elif fact.kind == "stage.paused":
            self.paused.add(fact.value)  # ty: ignore[invalid-argument-type]
        else:
            self.paused.discard(fact.value)


@dataclass(frozen=True, slots=True)
class _Reign:
    start: int
    end: int
    seen: int
    state: str


def _reigns(statuses: list[dict], lifetime_end: int) -> tuple[list[_Reign], int]:
    rows, skew = [], 0
    for row in statuses:
        start, seen = milliseconds(row["since"]), milliseconds(row["seenAt"])
        interval = row["intervalSeconds"]
        if start is None or seen is None or type(interval) is not int:
            skew += 1
            continue
        rows.append(_Reign(start, seen + 2000 * interval, seen, row["state"]))
    rows.sort(key=lambda row: row.start)

    def reach(index: int, row: _Reign) -> int:
        following = rows[index + 1].start if index + 1 < len(rows) else None
        # A paused worker reports "paused" and exits: the pause lasts until the next report, not 2 intervals.
        if row.state == "paused":
            return following if following is not None else max(row.end, lifetime_end)
        return min(row.end, following) if following is not None else row.end

    return [_Reign(row.start, reach(index, row), row.seen, row.state) for index, row in enumerate(rows)], skew


@dataclass(slots=True)
class _Segment:
    start: int
    end: int
    first: dict
    last: dict


def run_interval(run: dict, now: int) -> tuple[int | None, int | None, bool]:
    start = milliseconds(run["claimedAt"])
    end = milliseconds(run["endedAt"]) if run["endedAt"] else now if run["state"] == "active" else None
    if start is None or end is None:
        return start, None, False
    return start, max(start, end), end < start


def _segments(runs: list[dict], start: int, end: int) -> tuple[list[_Segment], int]:
    spans, skew = [], 0
    for run in runs:
        began, ended, skewed = run_interval(run, end)
        if began is None or ended is None:
            skew += 1
            continue
        skew += skewed
        first, last = max(began, start), min(ended, end)
        if last >= first:
            spans.append(_Segment(first, last, run, run))
    spans.sort(key=lambda span: (span.start, span.end))
    merged = []
    for span in spans:
        if not merged or span.start > merged[-1].end:
            merged.append(span)
        elif span.end >= merged[-1].end:
            merged[-1].end, merged[-1].last = span.end, span.last
    return merged, skew


def _wait_class(evidence: _Evidence, reign: _Reign | None, next_stage: str | None, released_at: int | None) -> str:
    controller = reign.state if reign is not None else None
    if not evidence.known and not controller:
        return "unknown"
    if evidence.parked and evidence.status == "backlog":
        return "parked"
    if evidence.known and not evidence.ready:
        return "blocked"
    if controller == "paused" or next_stage in evidence.paused:
        return "paused"
    if (controller == "usage-hold" and next_stage in _AGENT_STAGES
            or released_at is not None and (reign is None or reign.seen < released_at)):
        return "usage-hold"
    return "queued"


def classify_waits(
    *, created_at: str, end_at: str, current_stage: str | None, runs: list[dict], events: list[dict],
    statuses: list[dict],
) -> dict:
    """Wait gaps and nonoverlapping active intervals account for the whole issue lifetime."""
    start, raw_end = milliseconds(created_at), milliseconds(end_at)
    if start is None or raw_end is None:
        return {"waits": [], "activeMs": 0, "skewed": 1}
    end = max(start, raw_end)
    facts, fact_skew = _facts(events)
    reigns, reign_skew = _reigns(statuses, end)
    segments, run_skew = _segments(runs, start, end)
    waits = []
    marks = sorted({fact.at for fact in facts} | {time for reign in reigns for time in (reign.start, reign.end)})
    reign_starts = [reign.start for reign in reigns]
    evidence, fact_index = _Evidence(), 0

    def gap(from_: int, to: int, previous: dict | None, stage: str | None) -> None:
        nonlocal fact_index
        if to <= from_:
            return
        released = from_ if previous is not None and previous.get("kind") == "usage" else None
        points = [from_, *marks[bisect_right(marks, from_):bisect_left(marks, to)], to]
        for left, right in zip(points, points[1:]):
            while fact_index < len(facts) and facts[fact_index].at <= left:
                evidence.apply(facts[fact_index])
                fact_index += 1
            index = bisect_right(reign_starts, left) - 1
            reign = reigns[index] if index >= 0 and left < reigns[index].end else None
            cls = _wait_class(evidence, reign, stage, released)
            left_iso, right_iso = _iso(left), _iso(right)
            if waits and waits[-1]["class"] == cls and waits[-1]["end"] == left_iso:
                waits[-1]["end"] = right_iso
                waits[-1]["ms"] += right - left
            else:
                waits.append({"class": cls, "start": left_iso, "end": right_iso, "ms": right - left,
                              "nextStage": stage if stage in _STAGES else None})

    cursor, previous = start, None
    for segment in segments:
        gap(cursor, segment.start, previous, segment.first["stage"])
        cursor, previous = segment.end, segment.last
    gap(cursor, end, previous, current_stage)
    return {"waits": waits, "activeMs": sum(segment.end - segment.start for segment in segments),
            "skewed": fact_skew + reign_skew + run_skew + (raw_end < start)}
