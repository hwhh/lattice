"""Serve the UI's static export on the API's origin, to signed-in browsers only."""

from collections.abc import Callable
from pathlib import Path
import re

from fastapi import APIRouter, Request, Response
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse

_HEADERS = {"Cache-Control": "no-store"}
# The export has one page per dynamic route, named "_"; any reference or key is served from it.
_PLACEHOLDER = re.compile(r"^(issues|projects)/[^/.]+")


def create_ui_router(ui_dir: Path, signed_in: Callable[[Request], bool]) -> APIRouter:
    """Register after every API route: this catches all other GET paths."""
    root = ui_dir.resolve()
    router = APIRouter()

    def regular_file(name: str) -> Path | None:
        try:
            file = (root / name).resolve()
        except ValueError:  # an encoded NUL byte
            return None
        return file if file.is_relative_to(root) and file.is_file() else None

    # HEAD too: the UI's router probes a page with HEAD before it prefetches it.
    @router.api_route("/{path:path}", methods=["GET", "HEAD"])
    def ui(request: Request, path: str) -> Response:
        if path.partition("/")[0] in ("api", "auth"):
            return JSONResponse({"detail": "Not Found"}, status_code=404, headers=_HEADERS)
        if not signed_in(request):
            return RedirectResponse("/auth/login", status_code=303, headers=_HEADERS)
        page = _PLACEHOLDER.sub(r"\1/_", path)
        file = regular_file(page or "index.html") or regular_file(page + ".html")
        if file is not None:
            return FileResponse(file)
        not_found = regular_file("404.html")
        if not_found is None:
            return JSONResponse({"detail": "Not Found"}, status_code=404, headers=_HEADERS)
        return FileResponse(not_found, status_code=404)

    return router
