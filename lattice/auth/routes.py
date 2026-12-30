"""Private browser and native auth routes backed by the SQLite auth store."""

from base64 import urlsafe_b64encode
from collections.abc import Callable
from hashlib import sha256
import re
from time import time
from urllib.parse import urlencode

from fastapi import APIRouter, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, RedirectResponse

from ..api.http import read_json
from .github import CALLBACK_PATH, GitHubCallbackRejected, GitHubOAuth, GitHubUnavailable
from .store import Account, AuthStore, InvalidMemberID, Membership, OwnerSessionRequired

BINDING_COOKIE = "__Host-lattice-login"
SESSION_COOKIE = "__Host-lattice-session"
_ATTEMPT_TTL = 600
_GRANT_TTL = 120
_SESSION_TTL = 7 * 24 * 60 * 60
_NATIVE_VALUE = re.compile(r"[A-Za-z0-9_-]{43}")
_APP_VERIFIER = re.compile(r"[A-Za-z0-9._~-]{43,128}")
_NATIVE_AUTH = re.compile(r"Bearer +([A-Za-z0-9_-]{43})", re.IGNORECASE | re.ASCII)
_CODE = re.compile(r"[\x21-\x7e]{1,1024}")
_COOKIE = {"secure": True, "httponly": True, "samesite": "lax", "path": "/"}
_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


def _error(status: int, detail: str) -> JSONResponse:
    return JSONResponse({"detail": detail}, status_code=status, headers=_HEADERS)


def same_origin(request: Request, origin: str) -> bool:
    return request.headers.getlist("origin") == [origin]


def _owner_required() -> JSONResponse:
    return _error(403, "Owner session required")


def _member_json(member: Membership) -> dict[str, int | str | bool]:
    return {"id": member.id, "github_id": str(member.github_id), "enabled": member.enabled}


def _native_credential(request: Request) -> str | None:
    values = request.headers.getlist("authorization")
    match = _NATIVE_AUTH.fullmatch(values[0]) if len(values) == 1 else None
    return match[1] if match else None


def lookup_native_session(request: Request, store: AuthStore, *, now: int) -> Account | None:
    return store.lookup_session(_native_credential(request), now=now, purpose="native")


def create_auth_router(
    store: AuthStore, github: GitHubOAuth, *, clock: Callable[[], float] = time, app_return: str | None = None,
) -> APIRouter:
    """Mount at the app root and omit callback query strings from access logs. Without `app_return`, native sign-in is refused."""
    router = APIRouter()

    def begin(*, challenge: str | None = None, app_state: str | None = None) -> Response:
        attempt = store.create_attempt(now=int(clock()), ttl=_ATTEMPT_TTL, native_challenge=challenge,
                                       app_state=app_state)
        target = github.authorize(attempt.state, attempt.verifier, native=challenge is not None)
        response = RedirectResponse(target, status_code=302, headers=_HEADERS)
        response.set_cookie(BINDING_COOKIE, attempt.browser_binding, max_age=_ATTEMPT_TTL, **_COOKIE)  # ty: ignore[invalid-argument-type]
        return response

    @router.get("/auth/login")
    def login() -> Response:
        return begin()

    @router.get("/auth/native/login")
    def native_login(request: Request) -> Response:
        if app_return is None:
            return _error(404, "Native sign-in is not configured")
        raw_query = request.scope["query_string"]
        if len(raw_query) > 512 or raw_query.count(b"&") != 1:
            return _error(400, "Invalid native login")
        query = request.query_params
        if set(query) != {"code_challenge", "state"}:
            return _error(400, "Invalid native login")
        challenge, app_state = query["code_challenge"], query["state"]
        if not _NATIVE_VALUE.fullmatch(challenge) or not _NATIVE_VALUE.fullmatch(app_state):
            return _error(400, "Invalid native login")
        return begin(challenge=challenge, app_state=app_state)

    @router.get(CALLBACK_PATH)
    def callback(request: Request) -> Response:
        if len(request.scope["query_string"]) > 4096:
            return _error(400, "Invalid GitHub callback")
        query = request.query_params
        states = query.getlist("state")
        if len(states) != 1:
            return _error(400, "Invalid GitHub callback")
        state = states[0]
        attempt = store.consume_bound_attempt(state, request.cookies.get(BINDING_COOKIE), now=int(clock()))
        if attempt is None:
            return _error(400, "Invalid GitHub callback")

        codes = query.getlist("code")
        if "error" in query or len(codes) != 1 or _CODE.fullmatch(codes[0]) is None:
            return _error(400, "Invalid GitHub callback")
        try:
            github_id = github.identify(code=codes[0], state=state, verifier=attempt.verifier)
        except GitHubCallbackRejected:
            return _error(400, "Invalid GitHub callback")
        except GitHubUnavailable:
            return _error(502, "GitHub sign-in unavailable")

        if attempt.native_challenge is not None:
            if app_return is None:
                return _error(404, "Native sign-in is not configured")
            grant = store.create_native_grant(github_id, attempt.native_challenge, now=int(clock()), ttl=_GRANT_TTL)
            if grant is None:
                return _error(403, "GitHub account is not admitted")
            query = urlencode({"grant": grant, "state": attempt.app_state})
            response = RedirectResponse(f"{app_return}?{query}", status_code=303, headers=_HEADERS)
            response.delete_cookie(BINDING_COOKIE, **_COOKIE)  # ty: ignore[invalid-argument-type]
            return response

        credential = store.create_session(github_id, now=int(clock()), ttl=_SESSION_TTL)
        if credential is None:
            return _error(403, "GitHub account is not admitted")
        store.revoke_session(request.cookies.get(SESSION_COOKIE))

        response = RedirectResponse("/", status_code=303, headers=_HEADERS)
        response.delete_cookie(BINDING_COOKIE, **_COOKIE)  # ty: ignore[invalid-argument-type]
        response.set_cookie(SESSION_COOKIE, credential, max_age=_SESSION_TTL, **_COOKIE)  # ty: ignore[invalid-argument-type]
        return response

    @router.post("/auth/native/exchange")
    async def native_exchange(request: Request) -> Response:
        body = await read_json(request)
        if not isinstance(body, dict) or body.keys() != {"grant", "code_verifier"}:
            return _error(400, "Invalid native exchange")
        grant, verifier = body["grant"], body["code_verifier"]
        if not isinstance(grant, str) or not _NATIVE_VALUE.fullmatch(grant):
            return _error(400, "Invalid native exchange")
        if not isinstance(verifier, str) or not _APP_VERIFIER.fullmatch(verifier):
            return _error(400, "Invalid native exchange")
        challenge = urlsafe_b64encode(sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")
        result = await run_in_threadpool(store.redeem_native_grant, grant, challenge, clock=clock, ttl=_SESSION_TTL)
        if result is None:
            return _error(401, "Native exchange refused")
        credential, account = result
        return JSONResponse({"credential": credential, "id": account.id, "role": account.role}, headers=_HEADERS)

    @router.get("/auth/native/session")
    def native_session(request: Request) -> Response:
        account = lookup_native_session(request, store, now=int(clock()))
        if account is None:
            return _error(401, "Sign-in required")
        return JSONResponse({"id": account.id, "role": account.role}, headers=_HEADERS)

    @router.post("/auth/native/logout")
    def native_logout(request: Request) -> Response:
        if not store.revoke_native_session(_native_credential(request), now=int(clock())):
            return _error(401, "Sign-in required")
        return Response(status_code=204, headers=_HEADERS)

    @router.get("/auth/session")
    def session(request: Request) -> Response:
        account = store.lookup_session(request.cookies.get(SESSION_COOKIE), now=int(clock()))
        if account is None:
            return _error(401, "Sign-in required")
        fields = {"id": account.id, "role": account.role}
        if account.role == "owner":
            fields["ownerId"] = account.actor_id
        return JSONResponse(fields, headers=_HEADERS)

    @router.post("/auth/logout")
    def logout(request: Request) -> Response:
        if not same_origin(request, github.origin):
            return _error(403, "Same-origin request required")
        store.revoke_session(request.cookies.get(SESSION_COOKIE))
        response = Response(status_code=204, headers=_HEADERS)
        response.delete_cookie(SESSION_COOKIE, **_COOKIE)  # ty: ignore[invalid-argument-type]
        return response

    @router.get("/auth/members")
    def members(request: Request) -> Response:
        try:
            members = store.list_members(request.cookies.get(SESSION_COOKIE), clock=clock)
        except OwnerSessionRequired:
            return _owner_required()
        return JSONResponse([_member_json(member) for member in members], headers=_HEADERS)

    @router.post("/auth/members/{github_id}")
    def admit(request: Request, github_id: str) -> Response:
        if not same_origin(request, github.origin):
            return _owner_required()
        try:
            member = store.admit_member(request.cookies.get(SESSION_COOKIE), github_id, clock=clock)
        except OwnerSessionRequired:
            return _owner_required()
        except InvalidMemberID:
            return _error(400, "Invalid GitHub ID")
        if member is None:
            return _error(409, "GitHub account already exists")
        return JSONResponse(_member_json(member), status_code=201, headers=_HEADERS)

    @router.delete("/auth/members/{github_id}")
    def disable(request: Request, github_id: str) -> Response:
        if not same_origin(request, github.origin):
            return _owner_required()
        try:
            disabled = store.disable_member(request.cookies.get(SESSION_COOKIE), github_id, clock=clock)
        except OwnerSessionRequired:
            return _owner_required()
        except InvalidMemberID:
            return _error(400, "Invalid GitHub ID")
        if not disabled:
            return _error(404, "GitHub member not found")
        return Response(status_code=204, headers=_HEADERS)

    return router
