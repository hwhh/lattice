"""Structured state errors shared with the transport boundary."""

from typing import Any


class DomainError(Exception):
    def __init__(self, status: int, code: str, message: str, details: dict[str, Any] | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.details = details


def not_found(what: str) -> DomainError:
    return DomainError(404, "not_found", f"{what} not found")


def invalid_request(message: str, details: dict[str, Any] | None = None) -> DomainError:
    return DomainError(400, "invalid_request", message, details)


def invalid_field(label: str, path: str, problem: str = "") -> DomainError:
    """Name the offending field as a dotted path, never its value."""
    return invalid_request(f"Invalid {label} field: {path}" + (f" {problem}" if problem else ""))


def conflict(code: str, message: str, details: dict[str, Any] | None = None) -> DomainError:
    return DomainError(409, code, message, details)
