"""Compose the private API with explicit data and authority configuration."""

from collections.abc import Callable, Iterable
from contextlib import closing
from datetime import UTC, datetime
import json
from pathlib import Path
import sqlite3
from time import time

from fastapi import FastAPI, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from ..auth.github import GitHubOAuth
from ..auth.routes import SESSION_COOKIE, create_auth_router, lookup_native_session, same_origin
from ..auth.store import Account, AuthStore
from ..state.comments import add_comment, list_comments
from ..state.dependencies import add_dependency, mark_duplicate, remove_dependency
from ..state.errors import DomainError, invalid_request
from ..state.issue_detail import get_issue_detail
from ..state.issues import delete_issue, update_issue
from ..state.park import answer_park, owner_answer_input
from ..state.pause import set_paused
from ..state.planner import reply_to_park, send_to_planner
from ..state.projects import get_project, list_projects, update_project
from ..state.publish import publish
from ..state.retry import retry_issues
from ..state.similar import similar_issues
from ..state.submissions import submit_issue
from ..state.try_again import try_again
from ..state.workflow import Context
from ..worker.project import Project
from .activity import (
    change_executor, change_tier, create_activity_router, executor_change, set_stage_paused, stage_pause, tier_change,
)
from .attachments import create_attachments_router
from .board import create_board_router
from .connections import create_connections_router
from .decisions import create_decisions_router
from .dispatcher import create_dispatcher_router
from .http import MAX_BODY_BYTES, MAX_SUBMISSION_BYTES, SUBMISSION_OWNER, read_json
from ..state.queue_inputs import STAGES
from .insights import create_insights_router
from .issue_inputs import issue_create, issue_link, issue_publish, issue_retry, issue_try_again, issue_update
from .issue_path import (
    ANSWERS_SUFFIX, COMMENTS_SUFFIX, DEPENDENCIES_SUFFIX, DUPLICATE_SUFFIX, ISSUE_PATH, ISSUE_RETRY_PATH, PUBLISH_SUFFIX, RETRY_SUFFIX,
    is_issue_action_path, is_issue_dependency_path, is_issue_reference, is_native_issue_write_path,
)
from .finder import browse, finder_input
from .issue_runs import create_issue_runs_router
from .local import LocalOwner
from .paths import (
    FOLDER_LIST_PATH, ISSUE_LIST_PATH, PROJECT_FOLDER_PATH, PROJECT_LIST_PATH, PROJECT_PATH, _raw_path, is_issue_list_path, is_project_list_path,
    is_project_reference,
)
from ..cli.folders import Folders, folder_input
from .project_inputs import project_create, project_update
from .ui import create_ui_router
from .work import create_work_router

_HEADERS = {"Cache-Control": "no-store"}


def _route_not_found() -> JSONResponse:
    return JSONResponse({"detail": "Not Found"}, status_code=404, headers=_HEADERS)


def create_app(
    store: AuthStore | LocalOwner,
    github: GitHubOAuth | None = None,
    *,
    open_issue_db: Callable[[], sqlite3.Connection],
    default_repo: str,
    projects: Iterable[Project] = (),
    clock: Callable[[], float] = time,
    ui_dir: Path | None = None,
    host_config: Path | None = None,
    app_return: str | None = None,
    repos_dir: Path | None = None,
) -> FastAPI:
    """Each authorized request owns and closes the connection returned by open_issue_db."""
    app = FastAPI(openapi_url=None, redirect_slashes=False)
    if isinstance(store, LocalOwner):
        app.include_router(store.router())
        origin = store.origin
    else:
        if github is None:
            raise ValueError("GitHub OAuth required")
        app.include_router(create_auth_router(store, github, clock=clock, app_return=app_return))
        origin = github.origin
    folders = Folders(repos_dir, host_config, {}, {})
    folders.remember(projects)
    repos = folders.repos
    capacities = dict.fromkeys(STAGES, 1)

    @app.exception_handler(DomainError)
    async def domain_error(request: Request, exc: DomainError) -> JSONResponse:
        error = {"code": exc.code, "message": str(exc), **(exc.details or {})}
        return JSONResponse({"error": error}, status_code=exc.status, headers=_HEADERS)

    def has_session_cookie(request: Request) -> bool:
        if isinstance(store, LocalOwner):
            return store.signed_in(request)
        # Cookie parsing drops a bare name. Even that malformed cookie selects browser authority.
        return any(field.partition("=")[0].strip() == SESSION_COOKIE
                   for header in request.headers.getlist("cookie") for field in header.split(";"))

    def session(request: Request, *, allow_native: bool = False) -> Account:
        now = int(clock())
        if isinstance(store, LocalOwner):
            account = store.lookup(request)
        elif allow_native and not has_session_cookie(request):
            account = lookup_native_session(request, store, now=now)
        else:
            account = store.lookup_session(request.cookies.get(SESSION_COOKIE), now=now)
        if account is None:
            raise DomainError(401, "unauthorized", "Sign-in required")
        return account

    def read_stages(request: Request) -> None:
        session(request)

    def refresh_workspace(request: Request) -> bool:
        session(request, allow_native=True)
        # Native polling observes committed state. Browser reads retain their existing reconciliation.
        return has_session_cookie(request)

    def require_origin(request: Request) -> None:
        if not same_origin(request, origin):
            raise DomainError(403, "forbidden", "Same-origin request required")

    def owner(request: Request, *, allow_native: bool = False) -> Account:
        account = session(request, allow_native=allow_native and not request.scope.get("query_string"))
        if account.role != "owner":
            raise DomainError(403, "forbidden", "Owner session required")
        return account

    def state_response(
        action: Callable[[Context], dict | None], *, account: Account | None = None, status: int = 200,
    ) -> Response:
        try:
            with closing(open_issue_db()) as db:
                def now() -> datetime:
                    return datetime.fromtimestamp(clock(), UTC)

                context = Context(db, now, "owner", account.actor_id) if account else Context(db, now)
                result = action(context)
        except sqlite3.OperationalError as exc:
            if getattr(exc, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY:
                raise
            return JSONResponse(
                {"error": {"code": "busy", "message": "The database is busy, retry shortly"}},
                status_code=503, headers={**_HEADERS, "Retry-After": "1"},
            )
        if result is None:
            return Response(status_code=204, headers=_HEADERS)
        # Legacy JSON accepts escaped lone surrogates in answer text.
        content = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        return Response(
            content.encode("utf-8", "backslashreplace"),
            status_code=status, media_type="application/json", headers=_HEADERS,
        )

    app.include_router(create_activity_router(session, read_stages, state_response, capacities))
    app.include_router(create_board_router(session, state_response))
    app.include_router(create_dispatcher_router(session, state_response))
    app.include_router(create_decisions_router(session, state_response))
    app.include_router(create_insights_router(session, state_response))
    app.include_router(create_work_router(refresh_workspace, state_response, default_repo=default_repo,
                                          repos=repos, capacities=capacities))
    app.include_router(create_issue_runs_router(refresh_workspace, state_response, owner))

    def mutate(
        request: Request, action: Callable[[Context], dict | None], *,
        status: int = 200, allow_native: bool = False,
    ) -> Response:
        # A session can expire or be revoked while the client streams the body.
        return state_response(action, account=owner(request, allow_native=allow_native), status=status)

    app.include_router(create_connections_router(owner, host_config, require_origin))
    app.include_router(create_attachments_router(session, owner, require_origin, mutate, state_response, open_issue_db))

    @app.patch("/api/stages")
    async def stages_patch(request: Request) -> Response:
        if _raw_path(request, required=True) != b"/api/stages":
            return _route_not_found()
        require_origin(request)
        await run_in_threadpool(owner, request, allow_native=True)
        stage, paused = stage_pause(await read_json(request))
        return await run_in_threadpool(
            mutate, request, lambda ctx: set_stage_paused(ctx, capacities, stage, paused), allow_native=True,
        )

    @app.patch("/api/models")
    async def models_patch(request: Request) -> Response:
        if _raw_path(request, required=True) != b"/api/models":
            return _route_not_found()
        require_origin(request)
        await run_in_threadpool(owner, request)
        change = tier_change(await read_json(request))
        return await run_in_threadpool(mutate, request, lambda ctx: change_tier(ctx, *change))

    @app.patch("/api/executors")
    async def executors_patch(request: Request) -> Response:
        if _raw_path(request, required=True) != b"/api/executors":
            return _route_not_found()
        require_origin(request)
        await run_in_threadpool(owner, request)
        change = executor_change(await read_json(request))
        return await run_in_threadpool(mutate, request, lambda ctx: change_executor(ctx, *change))

    @app.get(ISSUE_PATH + "{ref:path}" + COMMENTS_SUFFIX)
    def issue_comments_get(request: Request, ref: str) -> Response:
        if not is_issue_action_path(request.scope.get("raw_path") or b"", ref, COMMENTS_SUFFIX):
            return _route_not_found()
        session(request, allow_native=True)
        return state_response(lambda ctx: {"comments": list_comments(ctx.db, ref)})

    @app.get(ISSUE_PATH + "{ref:path}")
    def issue_detail(request: Request, ref: str) -> Response:
        if not is_issue_reference(request.scope.get("raw_path") or b"", ref):
            return _route_not_found()
        session(request)
        return state_response(lambda ctx: get_issue_detail(ctx, ref))

    @app.get(PROJECT_LIST_PATH)
    def project_list(request: Request) -> JSONResponse:
        if not is_project_list_path(request):
            return _route_not_found()
        owner_browser = session(request, allow_native=True).role == "owner" and has_session_cookie(request)
        with closing(open_issue_db()) as db:
            rows = list_projects(db)
        return JSONResponse(
            {"projects": [folders.shown(row, owner=owner_browser, default_repo=default_repo) for row in rows]},
            headers=_HEADERS,
        )

    @app.get(PROJECT_PATH + "{ref:path}")
    def project_detail(request: Request, ref: str) -> JSONResponse:
        if not is_project_reference(request, ref):
            return _route_not_found()
        session(request)
        with closing(open_issue_db()) as db:
            project = get_project(db, ref)
        return JSONResponse({"project": project}, headers=_HEADERS)

    @app.post(PROJECT_LIST_PATH)
    async def project_post(request: Request) -> Response:
        if not is_project_list_path(request):
            return _route_not_found()
        require_origin(request)
        await run_in_threadpool(owner, request)
        fields = project_create(await read_json(request))
        return await run_in_threadpool(mutate, request, lambda ctx: {"project": folders.create(ctx, fields)}, status=201)

    @app.post(PROJECT_FOLDER_PATH)
    async def project_folder_post(request: Request) -> Response:
        if _raw_path(request, required=True) != PROJECT_FOLDER_PATH.encode():
            return _route_not_found()
        require_origin(request)
        await run_in_threadpool(owner, request)
        path = folder_input(await read_json(request))
        return await run_in_threadpool(mutate, request, lambda ctx: folders.open(ctx, path))

    @app.post(FOLDER_LIST_PATH)
    async def folder_list_post(request: Request) -> JSONResponse:
        if _raw_path(request, required=True) != FOLDER_LIST_PATH.encode():
            return _route_not_found()
        require_origin(request)
        await run_in_threadpool(owner, request)
        path, after = finder_input(await read_json(request))

        def listing() -> dict:
            owner(request)  # again: the session can end while the client streams the body
            return browse(folders.root(), path, after)

        return JSONResponse(await run_in_threadpool(listing), headers=_HEADERS)

    @app.patch(PROJECT_PATH + "{ref:path}")
    async def project_patch(request: Request, ref: str) -> Response:
        if not is_project_reference(request, ref):
            return _route_not_found()
        require_origin(request)
        await run_in_threadpool(owner, request)
        fields = project_update(await read_json(request))
        return await run_in_threadpool(mutate, request, lambda ctx: {"project": update_project(ctx, ref, fields)})

    @app.delete(PROJECT_PATH + "{ref:path}")
    def project_delete(request: Request, ref: str) -> Response:
        if not is_project_reference(request, ref):
            return _route_not_found()
        require_origin(request)
        return mutate(request, lambda ctx: folders.remove(ctx, ref))

    @app.post(ISSUE_LIST_PATH)
    async def issue_post(request: Request) -> Response:
        if not is_issue_list_path(request):
            return _route_not_found()
        require_origin(request)
        expected = request.headers.getlist(SUBMISSION_OWNER)
        account = await run_in_threadpool(owner, request, allow_native=not expected)
        if expected and expected != [account.actor_id]:
            raise DomainError(403, "forbidden", "Sign in as the owner who sent this ask")
        body = await read_json(request, max_bytes=MAX_SUBMISSION_BYTES if expected else MAX_BODY_BYTES)
        fields, submission_id, pictures = await run_in_threadpool(issue_create, body, browser_submission=bool(expected))

        def create(ctx: Context) -> dict:
            issue = submit_issue(ctx, fields, submission_id, pictures)
            return {"issue": issue, "similar": similar_issues(ctx, issue["id"])}

        return await run_in_threadpool(mutate, request, create, status=201, allow_native=not expected)

    @app.post(ISSUE_RETRY_PATH)
    async def issue_retry_post(request: Request) -> Response:
        if request.scope.get("raw_path") != ISSUE_RETRY_PATH.encode():
            return _route_not_found()
        require_origin(request)
        await run_in_threadpool(owner, request, allow_native=True)
        items = issue_retry(await read_json(request))
        return await run_in_threadpool(mutate, request, lambda ctx: retry_issues(ctx, items), allow_native=True)

    @app.patch(ISSUE_PATH + "{ref:path}")
    async def issue_patch(request: Request, ref: str) -> Response:
        raw_path = _raw_path(request, required=True)
        if not is_issue_reference(raw_path, ref):
            return _route_not_found()
        require_origin(request)
        allow_native = raw_path != ISSUE_RETRY_PATH.encode() and is_native_issue_write_path(raw_path, ref)
        await run_in_threadpool(owner, request, allow_native=allow_native)
        fields = issue_update(await read_json(request), native=allow_native and not has_session_cookie(request))
        if "stage" in fields:
            return await run_in_threadpool(mutate, request, lambda ctx: {
                "issue": send_to_planner(ctx, ref, fields["parkClaimId"], fields["direction"]),  # ty: ignore[invalid-typed-dict-key]
            }, allow_native=allow_native)
        if "paused" in fields:
            return await run_in_threadpool(mutate, request, lambda ctx: {"issue": set_paused(ctx, ref, fields["paused"])})  # ty: ignore[invalid-argument-type]
        if "parkClaimId" in fields:
            return await run_in_threadpool(mutate, request, lambda ctx: {
                "issue": reply_to_park(ctx, ref, fields["parkClaimId"], fields.get("description")),  # ty: ignore[invalid-argument-type]
            }, allow_native=allow_native)
        return await run_in_threadpool(
            mutate, request, lambda ctx: {"issue": update_issue(ctx, ref, fields)}, allow_native=allow_native,
        )

    @app.post(ISSUE_PATH + "{ref:path}" + COMMENTS_SUFFIX)
    async def issue_comments_post(request: Request, ref: str) -> Response:
        if not is_issue_action_path(request.scope.get("raw_path") or b"", ref, COMMENTS_SUFFIX):
            return _route_not_found()
        require_origin(request)
        await run_in_threadpool(owner, request, allow_native=True)
        payload = await read_json(request)
        if not isinstance(payload, dict) or not isinstance(payload.get("body"), str):
            raise invalid_request("Invalid comment body: body", {"issues": [{"path": "body", "message": "Expected text"}]})
        unexpected = set(payload) - {"body", "notifyPm"}
        if unexpected:
            raise invalid_request(f"Invalid comment fields: {', '.join(sorted(unexpected))}")
        notify_pm = payload.get("notifyPm", True)
        if type(notify_pm) is not bool:
            raise invalid_request("Invalid comment field: notifyPm")
        return await run_in_threadpool(
            mutate, request,
            lambda ctx: {"comment": add_comment(ctx, ref, author_role="owner", author="owner", body=payload["body"], notify_pm=notify_pm)},
            status=201, allow_native=True,
        )

    @app.post(ISSUE_PATH + "{ref:path}" + DEPENDENCIES_SUFFIX)
    async def issue_dependency_post(request: Request, ref: str) -> Response:
        if not is_issue_action_path(request.scope.get("raw_path") or b"", ref, DEPENDENCIES_SUFFIX):
            return _route_not_found()
        require_origin(request)
        await run_in_threadpool(owner, request)
        depends_on = issue_link(await read_json(request), "dependsOn")
        return await run_in_threadpool(
            mutate, request, lambda ctx: {"dependency": add_dependency(ctx, ref, depends_on)}, status=201,
        )

    @app.delete(ISSUE_PATH + "{ref:path}" + DEPENDENCIES_SUFFIX + "/{depends_on:path}")
    def issue_dependency_delete(request: Request, ref: str, depends_on: str) -> Response:
        if not is_issue_dependency_path(request.scope.get("raw_path") or b"", ref, depends_on):
            return _route_not_found()
        require_origin(request)
        return mutate(request, lambda ctx: remove_dependency(ctx, ref, depends_on))

    @app.post(ISSUE_PATH + "{ref:path}" + DUPLICATE_SUFFIX)
    async def issue_duplicate(request: Request, ref: str) -> Response:
        if not is_issue_action_path(request.scope.get("raw_path") or b"", ref, DUPLICATE_SUFFIX):
            return _route_not_found()
        require_origin(request)
        await run_in_threadpool(owner, request)
        original = issue_link(await read_json(request), "duplicateOf", trim=True)
        return await run_in_threadpool(mutate, request, lambda ctx: {"issue": mark_duplicate(ctx, ref, original)})

    @app.post(ISSUE_PATH + "{ref:path}" + RETRY_SUFFIX)
    async def issue_try_again_post(request: Request, ref: str) -> Response:
        if not is_issue_action_path(request.scope.get("raw_path") or b"", ref, RETRY_SUFFIX):
            return _route_not_found()
        require_origin(request)
        await run_in_threadpool(owner, request)
        text = issue_try_again(await read_json(request))
        return await run_in_threadpool(mutate, request, lambda ctx: {"issue": try_again(ctx, ref, text)})

    @app.post(ISSUE_PATH + "{ref:path}" + PUBLISH_SUFFIX)
    async def issue_publish_post(request: Request, ref: str) -> Response:
        if not is_issue_action_path(request.scope.get("raw_path") or b"", ref, PUBLISH_SUFFIX):
            return _route_not_found()
        require_origin(request)
        await run_in_threadpool(owner, request)
        claim_id = issue_publish(await read_json(request, allow_empty=True))
        return await run_in_threadpool(mutate, request, lambda ctx: {"parts": publish(ctx, ref, claim_id)})

    @app.delete(ISSUE_PATH + "{ref:path}")
    def issue_delete(request: Request, ref: str) -> Response:
        if not is_issue_reference(request.scope.get("raw_path") or b"", ref):
            return _route_not_found()
        require_origin(request)
        return mutate(request, lambda ctx: delete_issue(ctx, ref))

    @app.post(ISSUE_PATH + "{ref:path}" + ANSWERS_SUFFIX)
    async def issue_answers(request: Request, ref: str) -> Response:
        raw_path = _raw_path(request, required=True)
        if not is_issue_action_path(raw_path, ref, ANSWERS_SUFFIX):
            return _route_not_found()
        require_origin(request)
        allow_native = is_native_issue_write_path(raw_path, ref, ANSWERS_SUFFIX)
        await run_in_threadpool(owner, request, allow_native=allow_native)
        claim_id, answers = owner_answer_input(await read_json(request))
        return await run_in_threadpool(
            mutate, request, lambda ctx: answer_park(ctx, ref, claim_id, answers), allow_native=allow_native,
        )

    if ui_dir is not None:
        def signed_in(request: Request) -> bool:
            if isinstance(store, LocalOwner):
                return store.signed_in(request)
            return store.lookup_session(request.cookies.get(SESSION_COOKIE), now=int(clock())) is not None

        app.include_router(create_ui_router(ui_dir, signed_in))
    return app
