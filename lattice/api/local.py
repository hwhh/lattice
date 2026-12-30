"""Single-owner browser access on loopback. The private launch file admits one tab at a time."""

from collections.abc import Generator
from contextlib import ExitStack, contextmanager
import fcntl
from hashlib import sha256
import os
import socket
from pathlib import Path
from secrets import compare_digest, token_urlsafe
from tempfile import NamedTemporaryFile

from fastapi import APIRouter, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse

from ..auth.routes import same_origin
from ..auth.store import Account
from .private_file import PrivateFileError, read_private_file, require_private_file

_MARKER = "<!doctype html><!-- Lattice local launch -->"
_HEADERS = {"Cache-Control": "no-store", "X-Frame-Options": "DENY"}


class LocalOwner:
    def __init__(self, launch: Path, issues: Path, port: int):
        self.launch = launch
        self.authority = "127.0.0.1" if port == 80 else f"127.0.0.1:{port}"
        self.origin = "http://" + self.authority
        self.cookie = f"lattice-local-{port}"
        # Pending submissions need a stable per-root owner and a browser-safe integer ID.
        self.account = Account(int(sha256(bytes(issues)).hexdigest()[:13], 16), "owner", None)
        self.session: tuple[str, str] | None = None
        self.grant: bytes

    @contextmanager
    def publish(self, port: int) -> Generator[socket.socket]:
        self._check_parent()
        with ExitStack() as stack:
            try:
                listener = stack.enter_context(socket.create_server(("127.0.0.1", port)))
            except OSError:
                raise PrivateFileError("--port is unavailable on loopback") from None
            # Rotation replaces the HTML inode. Lock a stable sibling across rotations.
            lock_path = self.launch.with_name(f".{self.launch.name}.lock")
            try:
                lock = os.open(lock_path, os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
                stack.callback(os.close, lock)
                require_private_file(os.fstat(lock), "--local-launch lock")
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise PrivateFileError("--local-launch could not be locked") from None
            self.grant = self._rotate()
            yield listener

    def _check_parent(self) -> None:
        try:
            parent = self.launch.parent.stat()
        except OSError:
            raise PrivateFileError("--local-launch directory unavailable") from None
        if not self.launch.is_absolute() or parent.st_uid != os.geteuid() or parent.st_mode & 0o077:
            raise PrivateFileError("--local-launch needs an absolute path inside an owner-private directory")

    def _rotate(self) -> bytes:
        key = token_urlsafe()
        try:
            self._check_parent()
            if self.launch.exists(follow_symlinks=False):
                previous = read_private_file(self.launch, "--local-launch", len(_MARKER))
                if not previous.startswith(_MARKER.encode()):
                    raise PrivateFileError("--local-launch would overwrite an unrelated file")
            with NamedTemporaryFile(dir=self.launch.parent, mode="w", delete_on_close=False) as file:
                file.write(f"""{_MARKER}
<title>Open Lattice</title>
<form action="{self.origin}/auth/local" method="post">
<input type="hidden" name="key" value="{key}">
<button>Open Lattice</button>
</form><script>document.forms[0].submit()</script>""")
                file.close()
                os.replace(file.name, self.launch)
        except OSError:
            raise PrivateFileError("--local-launch could not be written") from None
        return f"key={key}".encode()

    def signed_in(self, request: Request) -> bool:
        session = self.session
        return session is not None and compare_digest(request.cookies.get(self.cookie, "").encode(), session[0].encode())

    def lookup(self, request: Request) -> Account | None:
        # Cookies cross ports. Require the other half from this origin's browser storage on every data request.
        session = self.session
        if session and self.signed_in(request) and request.headers.getlist("x-lattice-local") == [session[1]]:
            return self.account
        return None

    def router(self) -> APIRouter:
        router = APIRouter()

        @router.post("/auth/local")
        async def redeem(request: Request) -> Response:
            # A file: form sends Origin: null. Only the secret in its POST body grants access.
            if not same_origin(request, "null") or request.headers.get("content-length") != str(len(self.grant)):
                return Response(status_code=403)
            # Read first, then compare and rotate without yielding to a second redemption.
            body = await request.body()
            if not compare_digest(body, self.grant):
                return Response(status_code=403)
            self.grant = self._rotate()
            cookie, proof = self.session = token_urlsafe(), token_urlsafe()
            response = HTMLResponse(
                f"""<!doctype html><script>sessionStorage.setItem("lattice-local","{proof}");location.replace("/")</script>""",
                headers=_HEADERS,
            )
            response.set_cookie(self.cookie, cookie, httponly=True, samesite="strict")
            return response

        @router.get("/auth/login")
        def login() -> Response:
            return Response("Open your private Lattice launch file to sign in.", media_type="text/plain", headers=_HEADERS)

        @router.get("/auth/session")
        def session(request: Request) -> Response:
            account = self.lookup(request)
            if not account:
                return JSONResponse({"detail": "Sign-in required"}, status_code=401, headers=_HEADERS)
            return JSONResponse({"id": account.id, "role": account.role, "ownerId": account.actor_id, "local": True}, headers=_HEADERS)

        @router.post("/auth/logout")
        async def logout(request: Request) -> Response:
            if not same_origin(request, self.origin) or not self.lookup(request):
                return Response(status_code=403)
            self.session = None
            response = Response(status_code=204, headers=_HEADERS)
            response.delete_cookie(self.cookie)
            return response

        return router
