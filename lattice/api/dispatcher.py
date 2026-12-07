"""Dispatcher status, which needs a signed-in browser session."""

from collections.abc import Callable

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from ..state.dispatcher import dispatcher_status
from ..state.workflow import Context
from .paths import _raw_path

_PATH = "/api/dispatcher"
_HEADERS = {"Cache-Control": "no-store"}
type ReadState = Callable[[Callable[[Context], dict]], Response]


def _wrong_path(request: Request) -> bool:
    return _raw_path(request, required=True) != _PATH.encode()


def _missing() -> JSONResponse:
    return JSONResponse({"detail": "Not Found"}, status_code=404, headers=_HEADERS)


def create_dispatcher_router(authorize: Callable[[Request], object], read: ReadState) -> APIRouter:
    router = APIRouter()

    @router.get(_PATH)
    def status(request: Request) -> Response:
        if _wrong_path(request):
            return _missing()
        authorize(request)
        return read(dispatcher_status)

    return router
