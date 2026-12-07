"""Run history and trace for browser and native accounts."""

from collections.abc import Callable
import re

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from ..auth.store import Account
from ..state.issue_runs import list_runs
from ..state.trace import get_trace
from ..state.transcript import read_transcript
from ..state.workflow import Context
from .issue_path import ISSUE_PATH, is_issue_action_path

_RUNS_SUFFIX = "/runs"
_TRACE_SUFFIX = "/trace"
_CLAIM = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def create_issue_runs_router(
    refresh_workspace: Callable[[Request], bool], state_response: Callable[[Callable[[Context], dict]], Response],
    owner: Callable[[Request], Account],
) -> APIRouter:
    router = APIRouter()

    @router.get(ISSUE_PATH + "{ref:path}" + _RUNS_SUFFIX)
    def runs(request: Request, ref: str) -> Response:
        if not is_issue_action_path(request.scope.get("raw_path") or b"", ref, _RUNS_SUFFIX):
            return JSONResponse({"detail": "Not Found"}, status_code=404, headers={"Cache-Control": "no-store"})
        refresh_leases = refresh_workspace(request)
        return state_response(lambda ctx: {"runs": list_runs(ctx, ref, refresh_leases=refresh_leases, human=True)})

    @router.get(ISSUE_PATH + "{ref:path}" + _TRACE_SUFFIX)
    def trace(request: Request, ref: str) -> Response:
        if not is_issue_action_path(request.scope.get("raw_path") or b"", ref, _TRACE_SUFFIX):
            return JSONResponse({"detail": "Not Found"}, status_code=404, headers={"Cache-Control": "no-store"})
        refresh_leases = refresh_workspace(request)
        return state_response(lambda ctx: get_trace(ctx, ref, refresh_leases=refresh_leases))

    @router.get(ISSUE_PATH + "{ref:path}/runs/{claim}/transcript")
    def transcript(request: Request, ref: str, claim: str) -> Response:
        if not _CLAIM.fullmatch(claim) or not is_issue_action_path(
            request.scope.get("raw_path") or b"", ref, f"/runs/{claim}/transcript",
        ):
            return JSONResponse({"detail": "Not Found"}, status_code=404, headers={"Cache-Control": "no-store"})
        owner(request)
        return state_response(lambda ctx: read_transcript(ctx, ref, claim))

    return router
