"""The time ledger and vitals for browser accounts."""

from collections.abc import Callable
from urllib.parse import parse_qsl

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from ..state.errors import invalid_request
from ..state.insights import WINDOWS, get_insights
from ..state.workflow import Context
from .paths import _raw_path
from .queue_inputs import _MAX_QUERY_BYTES


def _window(query: bytes) -> str:
    if len(query) > _MAX_QUERY_BYTES:
        raise invalid_request("Insights query is too large")
    window = dict(parse_qsl(query.decode("utf-8", "replace"), keep_blank_values=True)).get("window", "7d")
    if window not in WINDOWS:
        message = f"Invalid option: expected one of {', '.join(WINDOWS)}"
        raise invalid_request(f"Invalid insights query: window\n  → {message}", {"issues": [{"path": "window", "message": message}]})
    return window


def create_insights_router(
    authorize: Callable[[Request], object], read: Callable[[Callable[[Context], dict]], Response],
) -> APIRouter:
    router = APIRouter()

    @router.get("/api/insights")
    def insights(request: Request) -> Response:
        if _raw_path(request, required=True) != b"/api/insights":
            return JSONResponse({"detail": "Not Found"}, status_code=404, headers={"Cache-Control": "no-store"})
        authorize(request)
        window = _window(request.scope["query_string"])
        return read(lambda ctx: get_insights(ctx, window))

    return router
