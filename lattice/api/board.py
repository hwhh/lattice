"""The browser-only project board read endpoint."""

from collections.abc import Callable

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from ..state.board import get_board
from ..state.workflow import Context
from .paths import PROJECT_PATH, _raw_path, is_reference

_SUFFIX = "/board"
_PREFIX = PROJECT_PATH.encode()
_RAW_SUFFIX = _SUFFIX.encode()


def create_board_router(
    authorize: Callable[[Request], object], read: Callable[[Callable[[Context], dict]], Response],
) -> APIRouter:
    router = APIRouter()

    @router.get(PROJECT_PATH + "{ref:path}" + _SUFFIX)
    def board(request: Request, ref: str) -> Response:
        raw = _raw_path(request, required=True)
        if not raw.endswith(_RAW_SUFFIX) or not is_reference(raw[:-len(_RAW_SUFFIX)], _PREFIX, ref):
            return JSONResponse({"detail": "Not Found"}, status_code=404, headers={"Cache-Control": "no-store"})
        authorize(request)
        return read(lambda ctx: get_board(ctx, ref))

    return router
