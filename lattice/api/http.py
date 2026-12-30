"""Bounded JSON request bodies for the private API."""

import json

from fastapi import Request
from starlette.requests import ClientDisconnect

from ..state.attachments import MAX_BYTES, MAX_PER_ISSUE
from ..state.errors import DomainError, invalid_request

MAX_BODY_BYTES = 4 * 1024 * 1024
SUBMISSION_OWNER = "X-Lattice-Submission-Owner"
MAX_SUBMISSION_BYTES = MAX_BODY_BYTES + MAX_PER_ISSUE * 4 * ((MAX_BYTES + 2) // 3)


def _too_large(limit: int) -> DomainError:
    return DomainError(413, "too_large", f"Request body must be at most {limit} bytes")


def _reject_constant(token: str) -> None:
    raise ValueError("Invalid JSON constant")


async def read_json(request: Request, *, max_bytes: int = MAX_BODY_BYTES, allow_empty: bool = False) -> object:
    declared = request.headers.get("content-length", "")
    if declared.isascii() and declared.isdecimal():
        digits = declared.lstrip("0") or "0"
        if len(digits) > len(str(max_bytes)) or int(digits) > max_bytes:
            raise _too_large(max_bytes)

    body = bytearray()
    try:
        async for chunk in request.stream():
            if len(body) + len(chunk) > max_bytes:
                raise _too_large(max_bytes)
            body.extend(chunk)
    except ClientDisconnect:
        raise invalid_request("Request body could not be read") from None

    if allow_empty and not body:
        return {}
    try:
        # Match TextDecoder's BOM handling and replacement of malformed UTF-8.
        # JSON numbers have JS Number semantics, including very long integer literals.
        return json.loads(body.decode("utf-8-sig", errors="replace"), parse_int=float, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        raise invalid_request("Request body must be valid JSON") from None
