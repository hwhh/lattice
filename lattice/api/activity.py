"""Browser-only outbox and dispatch-stage read projections."""

from collections.abc import Callable, Mapping
import json
from math import isfinite
from urllib.parse import parse_qsl

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from ..state.errors import invalid_request
from ..state.events import ISSUES_TOPIC, QUEUE_TOPIC, _event_rows, emit
from ..state.workflow import Context, refresh, write
from ..worker.difficulty import DIFFICULTIES
from .paths import _raw_path
from ..state.input_text import TRIM
from ..state.executors import PROVIDERS as EXECUTOR_PROVIDERS, list_executors, set_executor_tier, valid_executor_model
from ..state.model_tiers import MODELS, EFFORTS, set_tier, stored, valid_model
from ..state.queue_inputs import STAGES, refuse, request_fields as _request_fields
from .queue_inputs import _DECIMAL, _MAX_QUERY_BYTES, _RADICES

_MAX_SAFE_INTEGER = 2**53 - 1
# Legacy issue descriptions can carry 50,000 UTF-16 units, including escaped text.
_MAX_EVENT_PAYLOAD = 384 * 1024
_ISSUE = (
    "id", "projectId", "parentId", "number", "identifier", "title", "description", "status", "priority",
    "assignee", "estimateDays", "startDate", "dueDate", "executionSettings", "completedAt", "createdAt", "updatedAt",
    "stage", "origin", "discoveryDepth", "filedBy",
)
_PROJECT = ("id", "key", "name", "description", "color", "executionSettings", "createdAt", "updatedAt")
_JOB = ("issueId", "identifier", "agent")
_READY = ("issueId", "identifier", "projectId", "title", "priority")
_DEPENDENCY = ("issueId", "identifier", "dependsOnId", "dependsOnIdentifier")
_EVENT_FIELDS = {
    ISSUES_TOPIC: {
        "issue.created": (), "issue.updated": (), "issue.deleted": ("issueId", "identifier"),
        "issue.discovered_dropped": ("issueId", "claimId", "reason"),
        "project.created": (), "project.updated": (), "project.deleted": ("projectId", "key"),
        "dependency.added": _DEPENDENCY, "dependency.removed": _DEPENDENCY,
    },
    QUEUE_TOPIC: {
        "job.ready": _READY, "job.unready": _READY, "job.lease_expired": _JOB,
        "job.claimed": (*_JOB, "claimId", "leaseExpiresAt", "stage"),
        "job.completed": (*_JOB, "outcome", "stage", "nextStage"),
        "job.released": (*_JOB, "reason", "park", "claimId", "questions"),
        "job.revoked": (*_JOB, "reason"), "job.answered": ("issueId", "identifier", "claimId"),
        "stage.paused": ("stage",), "stage.resumed": ("stage",),
    },
}


def _number(raw: str) -> int | float | None:
    value = raw.strip(TRIM)
    if not value:
        return 0
    if _DECIMAL.fullmatch(value):
        return float(value)
    for pattern, radix in _RADICES:
        if pattern.fullmatch(value):
            return int(value, radix)
    return None


def _event_query(query: bytes) -> tuple[int, int, str | None]:
    if len(query) > _MAX_QUERY_BYTES:
        raise invalid_request("Event query is too large")
    # URLSearchParams plus Object.fromEntries ignores unknown names and uses the last value.
    fields = dict(parse_qsl(query.decode("utf-8", "replace"), keep_blank_values=True))
    issues = []
    numbers = []
    for field, default, low, high in (("after", 0, 0, _MAX_SAFE_INTEGER), ("limit", 100, 1, 1000)):
        number = _number(fields[field]) if field in fields else default
        if number is None or not low <= number <= high or number % 1:
            issues.append({"path": field, "message": f"Expected an integer from {low} to {high}"})
        else:
            numbers.append(int(number))
    topic = fields.get("topic")
    if topic is not None and topic not in _EVENT_FIELDS:
        issues.append({"path": "topic", "message": "Expected lattice.issues or lattice.queue"})
    if issues:
        raise invalid_request(f"Invalid event query: {', '.join(issue['path'] for issue in issues)}", {"issues": issues})
    return numbers[0], numbers[1], topic


def _fields(value: dict, names: tuple[str, ...]) -> dict:
    result = {}
    for name in names:
        if name not in value:
            continue
        item = value[name]
        if item is None or type(item) in (str, int, bool) or type(item) is float and isfinite(item):
            result[name] = item
    return result


def _event_data(topic: str, kind: str, raw: str | None) -> dict:
    names = _EVENT_FIELDS.get(topic, {}).get(kind)
    if names is None or raw is None:
        return {}
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return {}
    if not isinstance(value, dict):
        return {}
    # Outbox history can predate the current safe payload shapes. Keep row metadata and
    # known fields, but never forward opaque objects, credentials, or account identifiers.
    result = _fields(value, names)
    if value.get("actor") in ("owner", "dispatcher", "system", "oracle"):
        result["actor"] = value["actor"]
    if kind in ("issue.created", "issue.updated") and isinstance(issue := value.get("issue"), dict):
        result["issue"] = details = _fields(issue, _ISSUE)
        if isinstance(claim := issue.get("claim"), dict):
            details["claim"] = _fields(claim, ("id", "agent", "claimedAt", "leaseExpiresAt"))
        elif "claim" in issue and claim is None:
            details["claim"] = None
        if isinstance(discovery := issue.get("discovery"), dict):
            details["discovery"] = _fields(discovery, ("sourceIssueId", "sourceIdentifier", "kind"))
    if kind in ("project.created", "project.updated") and isinstance(project := value.get("project"), dict):
        result["project"] = _fields(project, _PROJECT)
    for event_kind, name, item_type in (("issue.updated", "changes", str), ("issue.discovered_dropped", "ordinals", int)):
        if kind == event_kind and isinstance(items := value.get(name), list):
            result[name] = [item for item in items if type(item) is item_type]
    return result


def _events(ctx: Context, after: int, limit: int, topic: str | None) -> dict:
    # Legacy polling expires lapsed leases before listing the resulting events.
    refresh(ctx)
    events = [
        {"seq": seq, "topic": topic, "key": key, "type": kind, "occurredAt": time,
         "data": _event_data(topic, kind, payload)}
        for seq, topic, key, kind, time, payload in _event_rows(ctx, after, limit, topic, max_payload_bytes=_MAX_EVENT_PAYLOAD)
    ]
    return {"events": events, "nextAfter": events[-1]["seq"] if events else after}


def _stages(ctx: Context, capacities: Mapping[str, int]) -> dict:
    paused = dict(ctx.db.execute("SELECT name, paused FROM stages"))
    return {"stages": [
        {"stage": stage, "paused": bool(paused.get(stage, False)), "capacity": capacities[stage]}
        for stage in STAGES
    ]}


def stage_pause(value: object) -> tuple[str | None, bool]:
    _request_fields(value, ("paused",), ("stage",), label="stage pause")
    if type(value["paused"]) is not bool:  # ty: ignore[not-subscriptable]
        raise refuse("paused", "must be a boolean", label="stage pause")
    if "stage" in value and value["stage"] not in STAGES:  # ty: ignore[not-subscriptable, unsupported-operator]
        raise refuse("stage", label="stage pause")
    return value.get("stage"), value["paused"]  # ty: ignore[missing-attribute, not-subscriptable]


def set_stage_paused(ctx: Context, capacities: Mapping[str, int], stage: str | None, paused: bool) -> dict:
    def apply(tx: Context) -> dict:
        for name in (stage,) if stage is not None else STAGES:
            changed = tx.db.execute("UPDATE stages SET paused = ? WHERE name = ? AND paused != ?",
                                    (paused, name, paused)).rowcount
            if changed:
                emit(tx, QUEUE_TOPIC, name, "stage.paused" if paused else "stage.resumed", {"stage": name})
        return _stages(tx, capacities)

    return write(ctx, apply)


def _models(ctx: Context) -> dict:
    return {
        "tiers": [{"difficulty": tier, "model": value and value[0], "effort": value and value[1]} for tier, value in stored(ctx.db).items()],
        "aliases": list(MODELS), "efforts": list(EFFORTS),
    }


def tier_change(value: object) -> tuple[str, str, str]:
    _request_fields(value, ("difficulty", "model", "effort"), (), label="model tier")
    difficulty, model, effort = value["difficulty"], value["model"], value["effort"]  # ty: ignore[not-subscriptable]
    if difficulty not in DIFFICULTIES:
        raise refuse("difficulty", label="model tier")
    if not valid_model(model):
        raise refuse("model", label="model tier")
    if effort not in EFFORTS:
        raise refuse("effort", label="model tier")
    return difficulty, model, effort


def change_tier(ctx: Context, difficulty: str, model: str, effort: str) -> dict:
    def apply(tx: Context) -> dict:
        set_tier(tx, difficulty, model, effort)
        return _models(tx)

    return write(ctx, apply)


def _executors(ctx: Context) -> dict:
    return {"executors": list_executors(ctx.db), "efforts": list(EFFORTS)}


def executor_change(value: object) -> tuple[str, str | None, str | None, str | None, bool | None]:
    _request_fields(value, ("provider",), ("difficulty", "model", "effort", "enabled"), label="executor tier")
    assert isinstance(value, dict)
    provider = value["provider"]
    if provider not in EXECUTOR_PROVIDERS:
        raise refuse("provider", label="executor tier")
    enabled = value.get("enabled")
    if enabled is not None and type(enabled) is not bool:
        raise refuse("enabled", "must be a boolean", label="executor tier")
    has_tier = any(key in value for key in ("difficulty", "model", "effort"))
    if not has_tier and enabled is None:
        raise refuse("enabled", label="executor tier")
    difficulty = model = effort = None
    if has_tier:
        for required in ("difficulty", "model", "effort"):
            if required not in value:
                raise refuse(required, label="executor tier")
        difficulty, model, effort = value["difficulty"], value["model"], value["effort"]
        if difficulty not in DIFFICULTIES:
            raise refuse("difficulty", label="executor tier")
        if not valid_executor_model(provider, model):
            raise refuse("model", label="executor tier")
        if effort not in EFFORTS:
            raise refuse("effort", label="executor tier")
    return provider, difficulty, model, effort, enabled


def change_executor(
    ctx: Context, provider: str, difficulty: str | None, model: str | None, effort: str | None, enabled: bool | None,
) -> dict:
    def apply(tx: Context) -> dict:
        set_executor_tier(tx, provider, difficulty, model, effort, enabled)
        return _executors(tx)

    return write(ctx, apply)


def create_activity_router(
    authorize: Callable[[Request], object], authorize_stages: Callable[[Request], object],
    read: Callable[[Callable[[Context], dict]], Response], capacities: Mapping[str, int],
) -> APIRouter:
    router = APIRouter()

    @router.get("/api/events")
    def events(request: Request) -> Response:
        if _raw_path(request, required=True) != b"/api/events":
            return JSONResponse({"detail": "Not Found"}, status_code=404, headers={"Cache-Control": "no-store"})
        authorize(request)
        after, limit, topic = _event_query(request.scope["query_string"])
        return read(lambda ctx: _events(ctx, after, limit, topic))

    @router.get("/api/stages")
    def stages(request: Request) -> Response:
        if _raw_path(request, required=True) != b"/api/stages":
            return JSONResponse({"detail": "Not Found"}, status_code=404, headers={"Cache-Control": "no-store"})
        authorize_stages(request)
        return read(lambda ctx: _stages(ctx, capacities))

    @router.get("/api/models")
    def models(request: Request) -> Response:
        if _raw_path(request, required=True) != b"/api/models":
            return JSONResponse({"detail": "Not Found"}, status_code=404, headers={"Cache-Control": "no-store"})
        authorize_stages(request)
        return read(_models)

    @router.get("/api/executors")
    def executors(request: Request) -> Response:
        if _raw_path(request, required=True) != b"/api/executors":
            return JSONResponse({"detail": "Not Found"}, status_code=404, headers={"Cache-Control": "no-store"})
        authorize_stages(request)
        return read(_executors)

    return router
