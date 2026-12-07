"""Controller-owned bindings from a call's logical conversation key to a provider-native session."""

from collections.abc import Generator
from contextlib import contextmanager
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from lattice.worker.journal import REQUEST_ID, _write_durable
from lattice.worker.oracle import NativeContinuation, OracleProtocolError, is_session_id
from lattice.worker.routing import PROVIDERS

if TYPE_CHECKING:
    from .service import AgentCall


def directory(root: Path, runs: Path, run: Path) -> Path:
    if run.parent != runs or not REQUEST_ID.fullmatch(run.name):
        raise OracleProtocolError("Conversation requires a controller run")
    return root / "state" / "conversations" / run.name


def _record(root: Path, runs: Path, run: Path, key: str) -> Path:
    digest = sha256(key.encode("utf-8", "surrogatepass")).hexdigest()
    return directory(root, runs, run) / digest


def bind_builder(root: Path, runs: Path, run: Path, issue: str, key: str, *, resume: bool) -> None:
    """The builder alone can authorize a cross-clone Claude session, from this issue's checked build claims."""
    path = _record(root, runs, run, key)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _write_durable(path, {"builder": issue, "native": key, "resume": resume})


def scope(call: AgentCall) -> dict:
    try:
        run = call.run.path.stat()
    except OSError:
        raise OracleProtocolError("Agent run directory is unavailable") from None
    return {"run": [run.st_dev, run.st_ino], "issue": call.issue_id, "role": call.role, "writer": call.writer, "access": call.access, "tools": sorted(call.tools),
            "dirs": sorted(str(p.resolve()) for p in call.add_dirs),
            "repo": str(call.run.repo.resolve()), "empty": call.run.empty}


@contextmanager
def exclusive(run: Path) -> Generator[None]:
    """One active call owns the run's CLI settings and process record, including stateless calls."""
    try:
        fd = os.open(run, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        raise OracleProtocolError("Agent run directory is unavailable") from None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise OracleProtocolError("Another conversation turn is running") from None
        yield
    finally:
        os.close(fd)


def resolve(root: Path, runs: Path, call: AgentCall, scope: dict | None) -> NativeContinuation | None:
    request = call.continuation
    assert request is not None
    path = _record(root, runs, call.run.path, request.key)
    try:
        record = json.loads(path.read_bytes())
    except FileNotFoundError:
        if not request.resume:
            return None
        raise OracleProtocolError("Unknown conversation") from None
    except (OSError, ValueError):
        raise OracleProtocolError("Unreadable conversation binding") from None
    if not isinstance(record, dict):
        raise OracleProtocolError("Invalid conversation binding")
    if "builder" in record:
        if (record["builder"] != call.issue_id or call.role != "build" or call.access != "write"
                or request.key != record.get("native") or request.resume is not record.get("resume")):
            raise OracleProtocolError("Conversation does not match the authorized build")
        return NativeContinuation(request.key, request.resume, "claude")
    if not request.resume:
        raise OracleProtocolError("Conversation already started")
    if record.get("scope") != scope:
        raise OracleProtocolError("Conversation belongs to a different issue or scope")
    provider, native, home = record.get("provider"), record.get("native"), record.get("home")
    if provider not in PROVIDERS or not is_session_id(native) or not is_session_id(home):
        raise OracleProtocolError("Invalid conversation binding")
    return NativeContinuation(native, True, provider, home, record.get("toolAuthority"))


def fresh(provider: str) -> NativeContinuation:
    key = str(uuid4())
    return NativeContinuation(key, False, provider, key)


def completed(root: Path, runs: Path, call: AgentCall, scope: dict | None, native: NativeContinuation | None,
              observed: str | None, tool_authority: str | None) -> None:
    if native is None:
        return
    if not is_session_id(observed) or ((native.resume or native.provider == "claude") and observed != native.key):
        error = OracleProtocolError("Executor did not confirm the native conversation")
        error.provider = native.provider
        raise error
    if not native.resume and native.scope_key is not None:
        assert call.continuation is not None
        record = {"provider": native.provider, "native": observed, "home": native.scope_key, "scope": scope}
        if tool_authority is not None:
            record["toolAuthority"] = tool_authority
        path = _record(root, runs, call.run.path, call.continuation.key)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _write_durable(path, record)
