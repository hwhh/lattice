"""Validation for the project create and update wire contract."""

import json
import re
from typing import Any, cast

from ..domain.planning import MAX_PLAN_DEPTH
from ..domain.timeline import DEFAULT_MAX_BLOCKS
from ..state.errors import invalid_request
from ..state.input_text import _SURROGATE, TRIM, key_name
from ..state.projects import ProjectInput, ProjectUpdate

_KEY = re.compile(r"[A-Za-z][A-Za-z0-9]{1,9}")
_COLOR = re.compile(r"#[0-9a-fA-F]{6}")


def validate_execution_settings(value: object) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("Expected an object")
    unexpected = set(value) - {"scopeMode", "maxBlocks", "maxDepth"}
    if unexpected:
        raise ValueError("Unexpected executionSettings fields")
    clean: dict[str, Any] = {}
    if "scopeMode" in value:
        if value["scopeMode"] not in ("auto", "fixed"):
            raise ValueError("scopeMode must be 'auto' or 'fixed'")
        clean["scopeMode"] = value["scopeMode"]
    if "maxBlocks" in value:
        mb = value["maxBlocks"]
        if type(mb) not in (int, float) or mb not in range(1, DEFAULT_MAX_BLOCKS + 1):
            raise ValueError(f"maxBlocks must be an integer from 1 to {DEFAULT_MAX_BLOCKS}")
        clean["maxBlocks"] = int(mb)
    if "maxDepth" in value:
        md = value["maxDepth"]
        if type(md) not in (int, float) or md not in range(1, MAX_PLAN_DEPTH + 1):
            raise ValueError(f"maxDepth must be an integer from 1 to {MAX_PLAN_DEPTH}")
        clean["maxDepth"] = int(md)
    return clean or None


def _project_text_error(path: str, text: str) -> tuple[str, str | None]:
    if path == "name":
        text = text.strip(TRIM)
        if not 1 <= len(text) <= 100:
            return text, "Name must contain 1 to 100 characters"
    elif path == "key" and not _KEY.fullmatch(text):
        return text, "Key must be 2-10 letters or digits, starting with a letter"
    elif path == "description" and len(text) > 10_000:
        return text, "Description must contain at most 10,000 characters"
    elif path == "color" and not _COLOR.fullmatch(text):
        return text, "Expected a six-digit hex color"
    return text, None


def _validate(value: object, *, creating: bool) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise invalid_request("Expected a project object", {"issues": [{"path": "", "message": "Expected an object"}]})

    fields = ("name", "key", "description", "color", "executionSettings") if creating else ("name", "description", "color", "executionSettings")
    required = {"name", "key"} if creating else set()
    issues = []
    clean: dict[str, Any] = {}
    for path in fields:
        if path not in value and path not in required:
            continue
        if path == "executionSettings":
            try:
                parsed = validate_execution_settings(value.get(path))
                clean[path] = json.dumps(parsed) if parsed is not None else None
            except ValueError as err:
                issues.append({"path": path, "message": str(err)})
            continue
        text = value.get(path)
        if not isinstance(text, str):
            issues.append({"path": path, "message": "Expected a string"})
            continue
        text, error = _project_text_error(path, text)
        if error is not None:
            issues.append({"path": path, "message": error})
        # JSON combines valid surrogate pairs. The reference SQLite binding replaces any remaining surrogates.
        clean[path] = _SURROGATE.sub("\ufffd", text)

    unexpected = [key_name(key) for key in value.keys() - fields]
    if unexpected:
        issues.append({"path": "", "message": "Unexpected project fields"})
    if issues:
        named = [issue["path"] for issue in issues if issue["path"]] + unexpected[:1]
        raise invalid_request(f"Invalid project fields: {', '.join(named)}", {"issues": issues})
    return clean


def project_create(value: object) -> ProjectInput:
    return cast(ProjectInput, _validate(value, creating=True))


def project_update(value: object) -> ProjectUpdate:
    return cast(ProjectUpdate, _validate(value, creating=False))
