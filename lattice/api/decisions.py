"""Answered-question history for browser accounts."""

from collections.abc import Callable
from urllib.parse import parse_qsl

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from ..state.decisions import decision_summary, list_decisions
from ..state.errors import invalid_request
from ..state.workflow import Context
from .activity import _number
from .paths import _raw_path
from .queue_inputs import _MAX_QUERY_BYTES


def _decision_limit(query: bytes) -> int:
    if len(query) > _MAX_QUERY_BYTES:
        raise invalid_request("Decision query is too large")
    fields = dict(parse_qsl(query.decode("utf-8", "replace"), keep_blank_values=True))
    number = _number(fields["limit"]) if "limit" in fields else 50
    if number is None or not 1 <= number <= 200 or number % 1:
        raise invalid_request("Invalid decision query: limit", {"issues": [{"path": "limit", "message": "Expected an integer from 1 to 200"}]})
    return int(number)


def create_decisions_router(
    authorize: Callable[[Request], object], read: Callable[[Callable[[Context], dict]], Response],
) -> APIRouter:
    router = APIRouter()

    @router.get("/api/decisions")
    def decisions(request: Request) -> Response:
        if _raw_path(request, required=True) != b"/api/decisions":
            return JSONResponse({"detail": "Not Found"}, status_code=404, headers={"Cache-Control": "no-store"})
        authorize(request)
        limit = _decision_limit(request.scope["query_string"])
        return read(lambda ctx: list_decisions(ctx, limit) | {"summary": decision_summary(ctx)})

    return router
