"""Recognize one bounded reference after the literal issue collection path."""

import re

from .paths import ISSUE_LIST_PATH, is_reference

ISSUE_PATH = ISSUE_LIST_PATH + "/"
ISSUE_RETRY_PATH = ISSUE_PATH + "retry"
ANSWERS_SUFFIX = "/answers"
COMMENTS_SUFFIX = "/comments"
CHANGE_SUFFIX = "/change"
DEPENDENCIES_SUFFIX = "/dependencies"
DUPLICATE_SUFFIX = "/duplicate"
_RAW_PREFIX = ISSUE_PATH.encode()
_NATIVE_REFERENCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,99}")


def is_issue_reference(raw_path: bytes, ref: str) -> bool:
    return is_reference(raw_path, _RAW_PREFIX, ref)


def is_issue_action_path(raw_path: bytes, ref: str, action: str) -> bool:
    suffix = action.encode()
    return raw_path.endswith(suffix) and is_issue_reference(raw_path[:-len(suffix)], ref)


def is_issue_dependency_path(raw_path: bytes, ref: str, depends_on: str) -> bool:
    first, separator, second = raw_path.partition((DEPENDENCIES_SUFFIX + "/").encode())
    return bool(separator and is_issue_reference(first, ref) and is_issue_reference(_RAW_PREFIX + second, depends_on))


def is_comment_change_path(raw_path: bytes, ref: str, comment_id: str) -> bool:
    first, separator, second = raw_path.partition((COMMENTS_SUFFIX + "/").encode())
    return bool(separator and is_issue_reference(first, ref) and is_issue_action_path(_RAW_PREFIX + second, comment_id, CHANGE_SUFFIX))


def is_native_issue_write_path(raw_path: bytes, ref: str, suffix: str = "") -> bool:
    return bool(_NATIVE_REFERENCE.fullmatch(ref)) and raw_path == (ISSUE_PATH + ref + suffix).encode()
