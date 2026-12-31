"""Workspace read projection for browser and native accounts."""

from collections.abc import Callable, Mapping
from urllib.parse import parse_qsl

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from ..state.errors import invalid_request
from ..state.work import get_work
from ..state.workflow import Context
from .paths import _raw_path
from ..state.queue_inputs import REPO_NAME
from .queue_inputs import _MAX_QUERY_BYTES


def create_work_router(
    refresh_workspace: Callable[[Request], bool], read: Callable[[Callable[[Context], dict]], Response],
    *, default_repo: str, repos: Callable[[], Mapping[str, str]], capacities: Mapping[str, int],
) -> APIRouter:
    router = APIRouter()

    @router.get("/api/work")
    def work(request: Request) -> Response:
        if _raw_path(request, required=True) != b"/api/work":
            return JSONResponse({"detail": "Not Found"}, status_code=404, headers={"Cache-Control": "no-store"})
        refresh_leases = refresh_workspace(request)
        query = request.scope["query_string"]
        if len(query) > _MAX_QUERY_BYTES:
            raise invalid_request("Work query is too large")
        repo = dict(parse_qsl(query.decode("utf-8", "replace"), keep_blank_values=True)).get("repo")
        if repo is not None and not REPO_NAME.fullmatch(repo):
            message = f"Invalid string: must match pattern /^{REPO_NAME.pattern}$/"
            raise invalid_request(f"✖ {message}\n  → at repo", {"issues": [{"path": "repo", "message": message}]})
        return read(lambda ctx: get_work(
            ctx, repo, default_repo=default_repo, repos=repos(), capacities=capacities, refresh_leases=refresh_leases,
        ))

    return router
