"""Raw path handling for the private APIs."""

import re
from urllib.parse import unquote_to_bytes

from fastapi import Request

ISSUE_LIST_PATH = "/api/issues"
_RAW_ISSUE_LIST_PATH = ISSUE_LIST_PATH.encode()
PROJECT_LIST_PATH = "/api/projects"
PROJECT_PATH = PROJECT_LIST_PATH + "/"
PROJECT_FOLDER_PATH = PROJECT_PATH + "folders"
FOLDER_LIST_PATH = "/api/folders"
_RAW_PROJECT_LIST_PATH = PROJECT_LIST_PATH.encode()
_RAW_PROJECT_PATH = PROJECT_PATH.encode()
_BAD_PERCENT = re.compile(rb"%(?![0-9A-Fa-f]{2})")
_MAX_REFERENCE = 256


def _raw_path(request: Request, *, required: bool = False) -> bytes:
    # ASGI decodes the path before routing. Only the reference may contain encoded separators.
    return request.scope.get("raw_path") or (b"" if required else request.scope["path"].encode())


def is_reference(raw_path: bytes, prefix: bytes, ref: str) -> bool:
    if not 0 < len(ref) <= _MAX_REFERENCE or not raw_path.startswith(prefix):
        return False
    raw_ref = raw_path[len(prefix):]
    if len(raw_ref) > 12 * _MAX_REFERENCE or _BAD_PERCENT.search(raw_ref):
        return False
    try:
        decoded = unquote_to_bytes(raw_ref).decode("utf-8")
    except UnicodeDecodeError:
        return False
    return decoded == ref and ref.isprintable() and ref not in (".", "..") and "/" not in ref and "\\" not in ref


def is_issue_list_path(request: Request) -> bool:
    return _raw_path(request, required=True) == _RAW_ISSUE_LIST_PATH


def is_project_list_path(request: Request) -> bool:
    return _raw_path(request) == _RAW_PROJECT_LIST_PATH


def is_project_reference(request: Request, ref: str) -> bool:
    raw_path = _raw_path(request)
    return bool(ref) and raw_path.startswith(_RAW_PROJECT_PATH) and b"/" not in raw_path[len(_RAW_PROJECT_PATH):]

