"""An issue's pictures: list, upload, read the bytes, delete."""

from collections.abc import Callable
from contextlib import closing
import sqlite3

from fastapi import APIRouter, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from ..auth.store import Account
from ..state.attachments import add_attachment, attachment_input, delete_attachment, list_attachments, read_attachment
from ..state.workflow import Context
from .http import read_json
from .issue_path import ISSUE_PATH, is_issue_action_path

_SUFFIX = "/attachments"
_BYTES_PATH = "/api/attachments/{attachment_id}"
_NO_STORE = {"Cache-Control": "no-store"}
_BYTES_HEADERS = {**_NO_STORE, "X-Content-Type-Options": "nosniff", "Content-Disposition": "inline"}


def create_attachments_router(
    session: Callable[[Request], Account], owner: Callable[[Request], Account], require_origin: Callable[[Request], None],
    mutate: Callable[..., Response], state_response: Callable[[Callable[[Context], dict]], Response],
    open_issue_db: Callable[[], sqlite3.Connection],
) -> APIRouter:
    router = APIRouter()

    def not_found() -> Response:
        return JSONResponse({"detail": "Not Found"}, status_code=404, headers=_NO_STORE)

    @router.get(ISSUE_PATH + "{ref:path}" + _SUFFIX)
    def listing(request: Request, ref: str) -> Response:
        if not is_issue_action_path(request.scope.get("raw_path") or b"", ref, _SUFFIX):
            return not_found()
        session(request)
        return state_response(lambda ctx: {"attachments": list_attachments(ctx, ref)})

    @router.post(ISSUE_PATH + "{ref:path}" + _SUFFIX)
    async def upload(request: Request, ref: str) -> Response:
        if not is_issue_action_path(request.scope.get("raw_path") or b"", ref, _SUFFIX):
            return not_found()
        require_origin(request)
        await run_in_threadpool(owner, request)
        fields = attachment_input(await read_json(request))
        return await run_in_threadpool(
            mutate, request, lambda ctx: {"attachment": add_attachment(ctx, ref, fields)}, status=201,
        )

    @router.get(_BYTES_PATH)
    def picture(request: Request, attachment_id: str) -> Response:
        session(request)
        with closing(open_issue_db()) as db:
            content_type, data = read_attachment(db, attachment_id)
        return Response(data, media_type=content_type, headers=_BYTES_HEADERS)

    @router.delete(_BYTES_PATH)
    def remove(request: Request, attachment_id: str) -> Response:
        require_origin(request)
        return mutate(request, lambda ctx: delete_attachment(ctx, attachment_id))

    return router
