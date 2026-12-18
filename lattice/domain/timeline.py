"""Pure scope-policy parsing, wave scheduling, and timeline projection for planned asks."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
import json
from typing import Any, Literal

from .planning import MAX_PLAN_DEPTH

type ScopeMode = Literal["auto", "fixed"]
DEFAULT_MAX_BLOCKS = 7
DEFAULT_MAX_DEPTH = 3
SIZE_MINUTES = {"S": 12, "M": 25, "L": 45, "XL": 90}
SIZING_KEYS = frozenset({"scopeMode", "maxBlocks", "maxDepth"})


@dataclass(frozen=True, slots=True)
class ScopePolicy:
    mode: ScopeMode = "auto"
    max_blocks: int = DEFAULT_MAX_BLOCKS
    max_depth: int = DEFAULT_MAX_DEPTH
    # What a plan made again after a failed build must also hold; never owner settings, so not in `as_dict`.
    min_blocks: int = 1
    carry: tuple[str, ...] = ()  # done-when checks its `done_when` carries verbatim

    def as_dict(self) -> dict[str, Any]:
        return {"scopeMode": self.mode, "maxBlocks": self.max_blocks, "maxDepth": self.max_depth}


@dataclass(frozen=True, slots=True)
class ChunkSchedule:
    chunk_id: str
    wave: int
    estimated_minutes: int
    estimate_days: float
    start_date: str
    due_date: str


@dataclass(frozen=True, slots=True)
class PlanTimeline:
    scale: Literal["single", "multi", "large", "epic"]
    total_blocks: int
    waves: tuple[tuple[str, ...], ...]
    estimated_minutes: int
    estimate_days: float
    start_date: str
    due_date: str
    chunks: dict[str, ChunkSchedule]

    def as_dict(self) -> dict[str, Any]:
        return {
            "scale": self.scale,
            "totalBlocks": self.total_blocks,
            "waves": [list(wave) for wave in self.waves],
            "estimatedMinutes": self.estimated_minutes,
            "estimateDays": self.estimate_days,
            "startDate": self.start_date,
            "dueDate": self.due_date,
        }


def parse_execution_settings(raw: str | Mapping[str, Any] | None) -> ScopePolicy | None:
    if raw is None or raw == "":
        return None
    data = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(data, Mapping) or not data.keys() & SIZING_KEYS:  # a row with no sizing key (only a forced skill) sizes nothing
        return None
    mode = data.get("scopeMode", "auto")
    if mode not in ("auto", "fixed"):
        mode = "auto"
    max_blocks = data.get("maxBlocks", DEFAULT_MAX_BLOCKS)
    if type(max_blocks) is not int or not 1 <= max_blocks <= DEFAULT_MAX_BLOCKS:
        max_blocks = DEFAULT_MAX_BLOCKS
    max_depth = data.get("maxDepth", DEFAULT_MAX_DEPTH)
    if type(max_depth) is not int or not 1 <= max_depth <= MAX_PLAN_DEPTH:
        max_depth = DEFAULT_MAX_DEPTH
    return ScopePolicy(mode=mode, max_blocks=max_blocks, max_depth=max_depth)


def resolve_policy(issue_settings: str | Mapping[str, Any] | None, project_settings: str | Mapping[str, Any] | None) -> ScopePolicy:
    return parse_execution_settings(issue_settings) or parse_execution_settings(project_settings) or ScopePolicy()


def _chunk_minutes(chunk: Mapping[str, Any]) -> int:
    size = chunk.get("size")
    base = SIZE_MINUTES.get(size, 25) if isinstance(size, str) else 25
    loc = chunk.get("est_loc")
    if isinstance(loc, int | float) and loc > 0:
        base = max(base, min(180, round(float(loc) * 0.08)))
    return base * 2 if chunk.get("split") else base


def _deps_of(chunk: Mapping[str, Any]) -> list[str]:
    raw = chunk.get("depends")
    if not isinstance(raw, list | tuple):
        return []
    return [str(d) for d in raw if isinstance(d, str)]


def _compute_waves(chunks: Sequence[Mapping[str, Any]]) -> list[list[str]]:
    known = {str(c["id"]): _deps_of(c) for c in chunks if "id" in c}
    remaining = dict(known)
    placed: set[str] = set()
    waves: list[list[str]] = []
    while remaining:
        ready = [cid for cid, deps in remaining.items() if all(d in placed or d not in known for d in deps)]
        if not ready:
            ready = list(remaining)
        waves.append(ready)
        for cid in ready:
            placed.add(cid)
            remaining.pop(cid, None)
    return waves


def _scale_of(chunks: Sequence[Mapping[str, Any]]) -> Literal["single", "multi", "large", "epic"]:
    if any(c.get("split") for c in chunks):
        return "epic"
    count = len(chunks)
    if count <= 1:
        return "single"
    return "multi" if count <= 4 else "large"


def assess_plan_timeline(
    chunks: Sequence[Any], *, today: date, slots: int = 2,
) -> PlanTimeline:
    """Compute wave order, critical-path minutes, and ISO calendar bounds from a plan's chunks."""
    valid = [c for c in chunks if isinstance(c, Mapping) and isinstance(c.get("id"), str)]
    if not valid:
        iso = today.isoformat()
        return PlanTimeline("single", 1, (), 20, 0.1, iso, iso, {})
    by_id = {str(c["id"]): c for c in valid}
    waves = _compute_waves(valid)
    parallel = max(1, slots)
    elapsed = 0
    per_chunk: dict[str, ChunkSchedule] = {}
    for index, wave in enumerate(waves, 1):
        durations = sorted((_chunk_minutes(by_id[cid]) for cid in wave), reverse=True)
        lanes = [0] * parallel
        for mins in durations:
            soonest = min(range(parallel), key=lanes.__getitem__)
            lanes[soonest] += mins
        wave_start_days = elapsed // 480
        wave_mins = max(lanes) if lanes else 0
        for cid in wave:
            c_mins = _chunk_minutes(by_id[cid])
            c_days = round(max(0.1, c_mins / 480.0), 2)
            s_day = today + timedelta(days=wave_start_days)
            e_day = today + timedelta(days=(elapsed + c_mins) // 480)
            per_chunk[cid] = ChunkSchedule(cid, index, c_mins, c_days, s_day.isoformat(), e_day.isoformat())
        elapsed += wave_mins
    total_days = round(max(0.1, elapsed / 480.0), 2)
    due = today + timedelta(days=elapsed // 480)
    return PlanTimeline(
        scale=_scale_of(valid),
        total_blocks=len(valid),
        waves=tuple(tuple(w) for w in waves),
        estimated_minutes=elapsed,
        estimate_days=total_days,
        start_date=today.isoformat(),
        due_date=due.isoformat(),
        chunks=per_chunk,
    )
