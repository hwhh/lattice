"""Queue error types and the settlement-conflict mapping the in-process queue shares."""

from typing import Any


class WorkerQueueError(Exception):
    """A queue call failed."""


class Fenced(WorkerQueueError):
    """The claim is stale or unavailable."""


class Refused(WorkerQueueError):
    """Settlement was refused while the caller can still act on the claim."""

    def __init__(self, code: str, message: str = "queue settlement refused"):
        self.code = code
        super().__init__(message)


class HttpStatusError(WorkerQueueError):
    def __init__(self, status: int, message: str = ""):
        self.status = status
        super().__init__(f"queue HTTP status {status}" + (f": {message}" if message else ""))


class QueueTransportError(WorkerQueueError):
    pass


class QueueBusy(QueueTransportError):
    """The database stayed locked past its busy wait; the same call may succeed later."""


def conflict_error(payload: Any, refusable: bool) -> WorkerQueueError:
    error = payload.get("error") if isinstance(payload, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    if refusable and isinstance(code, str) and not code.startswith("claim_") and code != "discovery_claim_inactive":
        return Refused(code, str(error.get("message") or "queue settlement refused"))  # ty: ignore[missing-union-attribute]
    return Fenced("queue claim fenced")
