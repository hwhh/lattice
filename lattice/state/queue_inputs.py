"""Strict request validation for the machine queue wire contract."""

import re

from .errors import DomainError, invalid_request
from .input_text import _SURROGATE, TRIM, key_name

STAGES = ("plan", "build", "verify", "merge", "answer")
REPO_NAME = re.compile(r"[a-z][a-z0-9-]{0,31}")


def _at(path: str, name: object) -> str:
    return f"{path}.{name}" if path else str(name)


def refuse(path: str, problem: str = "", *, label: str = "queue request") -> DomainError:
    """Name the offending field as a dotted path, never its value."""
    return invalid_request(f"Invalid {label} field: {path}" + (f" {problem}" if problem else ""))


def request_fields(
    value: object, required: tuple[str, ...], optional: tuple[str, ...], path: str = "", *, label: str = "queue request",
) -> dict:
    if not isinstance(value, dict):
        if not path:
            raise invalid_request(f"Invalid {label}: expected an object")
        raise refuse(path, "must be an object", label=label)
    for name in required:
        if name not in value:
            raise refuse(_at(path, name), "is required", label=label)
    for name in value.keys() - (*required, *optional):
        raise refuse(_at(path, key_name(name)), "is unknown", label=label)
    return value.copy()


def request_text(value: object, limit: int | None = None, *, trim: bool = False, empty: bool = False, field: str) -> str:
    if isinstance(value, str):
        clean = value.strip(TRIM) if trim else value
        if (clean or empty) and (limit is None or len(clean) <= limit) and not _SURROGATE.search(clean):
            return clean
    raise refuse(field)


def _lease(fields: dict) -> None:
    if "leaseSeconds" not in fields:
        return
    value = fields["leaseSeconds"]
    if type(value) not in (int, float) or not 30 <= value <= 86_400 or value % 1 != 0:
        raise refuse("leaseSeconds")
    fields["leaseSeconds"] = int(value)


def claim_input(value: object) -> dict:
    fields = request_fields(value, ("stage", "agent"), ("projectId", "leaseSeconds", "requestId", "repo"))
    if fields["stage"] not in STAGES:
        raise refuse("stage")
    fields["agent"] = request_text(fields["agent"], 100, trim=True, field="agent")
    if "projectId" in fields:
        request_text(fields["projectId"], field="projectId")
    if "requestId" in fields:
        request_text(fields["requestId"], 200, field="requestId")
    if "repo" in fields and not REPO_NAME.fullmatch(request_text(fields["repo"], field="repo")):
        raise refuse("repo")
    _lease(fields)
    return fields


def heartbeat_input(value: object) -> dict:
    fields = request_fields(value, ("token",), ("leaseSeconds",))
    request_text(fields["token"], field="token")
    _lease(fields)
    return fields
