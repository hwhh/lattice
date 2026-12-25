"""Owned POSIX transport for a trusted native worker executable."""

import asyncio
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from ctypes import CDLL, Structure, byref, c_char, c_int32, c_uint32, c_uint64, sizeof
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re
import select
import signal
import stat
import struct
import subprocess
import sys
from time import monotonic
from typing import Protocol

from lattice.worker.oracle import OracleArtifact
from .fault import SessionFault
from .agent_user import GUARDIAN_ENV, AgentUser, agent_argv, kill_agent_group
from .journal import REQUEST_ID, _write_durable
from .oracle import _distinct_keys
from .processes import ProcessError, _kill_owned_group, _reap, run_bounded

_MAX_INPUT_BYTES = 1024 * 1024
_CHUNK = 65536
_CLEANUP_SECONDS = 4
_QUIET_SECONDS = 300
_EXIT_SECONDS = 5
_SILENT_SECONDS = 60 * 60
_PS_ENV = {"PATH": "/usr/bin:/bin", "LC_ALL": "C", "TZ": "UTC"}
_PS_OUTPUT_BYTES = 1024 * 1024
_STATUS = struct.Struct("!ci")


class OracleProcessError(SessionFault, RuntimeError):
    """The owned native process could not produce a usable result."""


class OracleDeadlineError(OracleProcessError):
    """The process ran out of its call's time."""


class OracleExecutableStartError(OracleProcessError):
    """The guardian confirmed that the provider executable never started."""

    whose = "owner"


class OracleCleanupError(OracleProcessError):
    """Process cleanup is unproven and settlement must remain pending."""


@dataclass(frozen=True, slots=True)
class _Identity:
    pid: int
    uid: int
    start: str


class _DarwinBSDInfo(Structure):
    # sys/proc_info.h: struct proc_bsdinfo, using MAXCOMLEN=16.
    _fields_ = [
        ("flags_status_xstatus", c_uint32 * 3), ("pid", c_uint32), ("ppid", c_uint32), ("uid", c_uint32),
        ("gid_ruid_rgid_svuid_svgid_reserved", c_uint32 * 6), ("names", c_char * 48),
        ("nfiles", c_uint32), ("pgid", c_uint32), ("pjobc_tdev_tpgid_nice", c_int32 * 4),
        ("start_seconds", c_uint64), ("start_microseconds", c_uint64),
    ]


def _process_identity(pid: int) -> _Identity | None:
    if os.getpgid(pid) != pid or os.getsid(pid) != pid:
        return None
    if sys.platform == "darwin":
        info = _DarwinBSDInfo()
        proc_pidinfo = CDLL("/usr/lib/libproc.dylib").proc_pidinfo
        if proc_pidinfo(pid, 3, c_uint64(0), byref(info), sizeof(info)) != sizeof(info):
            return None
        if info.pid != pid or info.pgid != pid or not info.start_seconds:
            return None
        return _Identity(pid, info.uid, f"darwin:{info.start_seconds}:{info.start_microseconds}")
    if sys.platform == "linux":
        path = Path(f"/proc/{pid}")
        tail = (path / "stat").read_text().rsplit(")", 1)[-1].split()
        # Linux stat fields 5, 6 and 22 are pgrp, session and start ticks.
        if len(tail) < 20 or tail[2:4] != [str(pid), str(pid)] or not tail[19].isdecimal():
            return None
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        return _Identity(pid, path.stat().st_uid, f"linux:{boot}:{tail[19]}")
    return None


def _record_path(state_dir: Path, request_id: str) -> Path:
    if not REQUEST_ID.fullmatch(request_id):
        raise OracleCleanupError("Invalid native process request ID")
    try:
        info = state_dir.lstat()
        if (not state_dir.is_absolute() or state_dir.resolve(strict=True) != state_dir
                or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077):
            raise OracleCleanupError("Native process state must be canonical and owner-private")
    except OSError:
        raise OracleCleanupError("Native process state is unavailable") from None
    return state_dir / f"oracle-process-{request_id}.json"


def _read_record(path: Path) -> _Identity | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError:
        raise OracleCleanupError("Native process identity is unreadable") from None
    try:
        with os.fdopen(fd, "rb", closefd=False) as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1 or info.st_mode & 0o077:
                raise OracleCleanupError("Native process identity is not owner-private")
            data = file.read(1025)
        if len(data) > 1024:
            raise ValueError
        record = json.loads(data, object_pairs_hook=_distinct_keys)
        if not isinstance(record, dict) or record.keys() != {"pid", "uid", "start"}:
            raise ValueError
        pid, uid, start = record["pid"], record["uid"], record["start"]
        if (type(pid) is not int or not 1 < pid < 2**31 or pid in (os.getpid(), os.getpgrp())
                or type(uid) is not int or uid != os.geteuid() or not isinstance(start, str)
                or not re.fullmatch(r"(?:darwin:[0-9]+:[0-9]+|linux:[a-f0-9-]{36}:[0-9]+)", start)):
            raise ValueError
        return _Identity(pid, uid, start)
    except (OSError, ValueError, RecursionError):
        raise OracleCleanupError("Native process identity is malformed") from None
    finally:
        os.close(fd)


def _forget(path: Path) -> None:
    path.unlink()
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


async def _group_alive(pid: int) -> bool:
    """Whether any process of the group still runs. The caller holds the cleanup timeout, the one limit on the answer."""
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # Orphaned zombies can linger in a group on Linux. They execute no code.
    try:
        rows = await asyncio.to_thread(
            run_bounded, ("/bin/ps", "-ax", "-o", "pgid=,stat="), cwd="/", env=_PS_ENV,
            deadline_ms=_CLEANUP_SECONDS * 1000, max_output_bytes=_PS_OUTPUT_BYTES,
        )
    except ProcessError as error:
        raise OracleCleanupError(f"Native process group could not be inspected: {error}") from None
    if rows.status != 0 or rows.timed_out:
        raise OracleCleanupError(f"Native process group could not be inspected: ps ended with status {rows.status}")
    for line in rows.stdout.splitlines():
        match = re.fullmatch(r"\s*([0-9]+)\s+(\S+)\s*", line)
        if not match:
            raise OracleCleanupError("Native process group evidence is malformed")
        if int(match[1]) == pid and not match[2].startswith("Z"):
            return True
    return False


async def _recover(path: Path, record: _Identity, agent: AgentUser | None) -> None:
    killed = False
    while await _group_alive(record.pid):
        try:
            current = _process_identity(record.pid)
        except (ProcessLookupError, FileNotFoundError):
            current = None
        if current is not None and current != record:
            if await _group_alive(record.pid):
                raise OracleCleanupError("Native process group has a different leader")
            break
        if agent is not None and not killed:  # the owner cannot signal the agent user's processes; a group ID stays allocated while any member lives
            await asyncio.to_thread(kill_agent_group, agent, record.pid)
            killed = True
        # The group was sent SIGKILL by its guardian, or by the worker that holds the unreaped guardian
        # (_finish). Either can prove the group is the one it started; recovery cannot, so it only waits
        # for the members to disappear, and a group that outlives the cleanup deadline stays recorded.
        await asyncio.sleep(0.025)
    if _read_record(path) != record:
        raise OracleCleanupError("Native process identity changed during cleanup")
    _forget(path)


async def cleanup_oracle_process(state_dir: Path, request_id: str, agent: AgentUser | None = None) -> None:
    """Prove the old guardian's group gone before clearing its durable identity."""
    path = _record_path(state_dir, request_id)
    record = _read_record(path)
    if record is None:
        return
    try:
        async with asyncio.timeout(_CLEANUP_SECONDS):
            await _recover(path, record, agent)
    except (OSError, TimeoutError):
        raise OracleCleanupError("Native process cleanup remains unproven") from None


async def _wait_fd(fd: int, *, write: bool = False) -> None:
    loop = asyncio.get_running_loop()
    ready = loop.create_future()

    def wake() -> None:
        if not ready.done():
            ready.set_result(None)

    add, remove = (loop.add_writer, loop.remove_writer) if write else (loop.add_reader, loop.remove_reader)
    add(fd, wake)
    try:
        await ready
    finally:
        remove(fd)


async def _read(fd: int, size: int) -> bytes:
    while True:
        try:
            chunk = os.read(fd, size)
        except BlockingIOError:
            await _wait_fd(fd)
        else:
            # A pipe kept continuously readable must not starve its timeout or cancellation.
            await asyncio.sleep(0)
            return chunk


class OracleProcessSession:
    """A single stdout reader and stdin writer, with no caller-owned process handle."""

    def __init__(self, stdin, stdout, status: int) -> None:
        self._stdin, self._stdout, self._status = stdin, stdout, status
        self._input = 0
        self._exit: int | None = None

    async def write(self, data: bytes) -> None:
        self._input += len(data)
        if self._input > _MAX_INPUT_BYTES or self._stdin.closed:
            raise OracleProcessError("Native process stdin is closed or exceeds the byte limit")
        fd = self._stdin.fileno()
        view = memoryview(data)
        while view:
            try:
                view = view[os.write(fd, view):]
            except BlockingIOError:
                await _wait_fd(fd, write=True)
            except BrokenPipeError:
                raise OracleProcessError("Native process closed stdin") from None

    def close_stdin(self) -> None:
        self._stdin.close()

    async def read_chunk(self) -> bytes:
        return await _read(self._stdout.fileno(), _CHUNK)

    async def exit_code(self) -> int:
        if self._exit is None:
            data = bytearray()
            while len(data) < _STATUS.size:
                chunk = await _read(self._status, _STATUS.size - len(data))
                if not chunk:
                    raise OracleProcessError("Native process did not report a natural exit")
                data.extend(chunk)
            marker, code = _STATUS.unpack(data)
            if marker != b"X":
                raise OracleProcessError("Native process exit status was malformed")
            self._exit = code
        return self._exit


async def _discard_stderr(fd: int) -> None:
    while await _read(fd, _CHUNK):
        pass


async def _reap_child(child: subprocess.Popen[bytes]) -> None:
    while (code := _reap(child.pid)) is None:
        await asyncio.sleep(0.01)
    child.returncode = code


async def _finish(child: subprocess.Popen[bytes], path: Path, record: _Identity | None, agent: AgentUser | None) -> None:
    try:
        async with asyncio.timeout(_CLEANUP_SECONDS):
            # Until it is reaped, the guardian pins its group ID, so this ends only the group this worker
            # started: its agent too when the guardian was killed mid-run.
            try:
                _kill_owned_group(child.pid)
            except PermissionError:
                pass  # macOS refuses a group of zombies; _recover still proves every member gone.
            if agent is not None:
                await asyncio.to_thread(kill_agent_group, agent, child.pid)
            await _reap_child(child)
            if record is not None:
                await _recover(path, record, agent)
    except (OSError, TimeoutError):
        raise OracleCleanupError("Native process cleanup remains unproven") from None


async def _shield_cleanup(task: asyncio.Task[None]) -> None:
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    task.result()
    if cancelled:
        raise asyncio.CancelledError


@asynccontextmanager  # ty: ignore[deprecated]
async def supervised_process(
    state_dir: Path, request_id: str, *, argv: Sequence[str], cwd: Path,
    env: Mapping[str, str], deadline_ms: int, agent: AgentUser | None = None,
) -> AsyncIterator[OracleProcessSession]:
    """Hold the slot lock and supply a trusted command whose descendants stay in its group. Given an `agent`, the command runs
    as that user with exactly `env` (the guardian, which stays this user, gets none of it), and a kill reaches its group too."""
    path = _record_path(state_dir, request_id)
    if _read_record(path) is not None:
        raise OracleCleanupError("A native process identity already needs recovery")
    if (sys.platform not in ("darwin", "linux") or signal.getsignal(signal.SIGCHLD) != signal.SIG_DFL
            or not argv or not Path(argv[0]).is_absolute() or type(deadline_ms) is not int or deadline_ms < 1):
        raise OracleProcessError("Invalid native process launch conditions")

    if agent is not None:
        if not os.access(argv[0], os.X_OK):  # `sudo` and `env` always start, so a missing CLI would show only as exit 127
            raise OracleExecutableStartError("Native executable failed to start")
        argv, env = agent_argv(agent, argv, dict(env)), GUARDIAN_ENV
    control_read, control_write = os.pipe()
    try:
        status_read, status_write = os.pipe()
    except OSError as error:
        os.close(control_read)
        os.close(control_write)
        raise OracleProcessError("Native process status pipe could not be opened") from error
    child = None
    stderr = None
    record = None
    try:
        async with asyncio.timeout(deadline_ms / 1000):
            child = subprocess.Popen(
                (sys.executable, "-I", "-B", "-m", "lattice.worker.oracle_process",
                 str(control_read), str(status_write), *argv),
                cwd=cwd, env=env, start_new_session=True, pass_fds=(control_read, status_write),
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
            )
            os.close(control_read)
            control_read = -1
            os.close(status_write)
            status_write = -1
            for fd in (status_read, child.stdin.fileno(), child.stdout.fileno(), child.stderr.fileno()):  # ty: ignore[missing-union-attribute]
                os.set_blocking(fd, False)
            stderr = asyncio.create_task(_discard_stderr(child.stderr.fileno()))  # ty: ignore[missing-union-attribute]
            if await _read(status_read, 1) != b"R":
                raise OracleProcessError("Native process guardian did not reach its launch barrier")
            try:
                identity = _process_identity(child.pid)
            except OSError:
                raise OracleCleanupError("Native process guardian identity could not be established") from None
            if identity is None or identity.uid != os.geteuid():
                raise OracleCleanupError("Native process guardian identity could not be established")
            # No child can launch until this owner-private record has been written and fsynced.
            try:
                _write_durable(path, asdict(identity))
            except OSError:
                raise OracleCleanupError("Native process identity durability is unproven") from None
            record = identity
            os.write(control_write, b"G")
            launch_status = await _read(status_read, 1)
            if launch_status == b"F":
                raise OracleExecutableStartError("Native executable failed to start")
            if launch_status != b"L":
                raise OracleProcessError("Native process guardian did not confirm executable launch")
            yield OracleProcessSession(child.stdin, child.stdout, status_read)
    except TimeoutError:
        raise OracleDeadlineError("Native process exceeded its deadline") from None
    except OSError as error:
        raise OracleProcessError("Native process launch or transport failed") from error
    finally:
        # Closing the sole controller-side writer wakes the guardian, even on abrupt controller exit.
        os.close(control_write)
        try:
            if child is not None:
                await _shield_cleanup(asyncio.create_task(_finish(child, path, record, agent)))
        finally:
            try:
                if stderr is not None:
                    stderr.cancel()
                    await asyncio.gather(stderr, return_exceptions=True)
            finally:
                if child is not None:
                    for pipe in (child.stdin, child.stdout, child.stderr):
                        pipe.close()  # ty: ignore[missing-union-attribute]
                for fd in (control_read, status_read, status_write):
                    if fd >= 0:
                        os.close(fd)


class ProcessStream(Protocol):
    last_event: float | None
    terminal: bool
    answered: bool
    worked: bool

    def cut(self) -> None: ...

    def feed(self, chunk: bytes, *, observed_at: datetime) -> None: ...

    def finish(self, exit_code: int | None) -> OracleArtifact: ...


async def _converse(child: OracleProcessSession, prompt: str, stream: ProcessStream) -> OracleArtifact:
    """Send the prompt and read the stream to its result."""
    started = monotonic()
    loop = asyncio.get_running_loop()

    def check_quiet() -> None:
        nonlocal warning
        quiet = monotonic() - (stream.last_event or started)
        if quiet < _QUIET_SECONDS:
            warning = loop.call_later(_QUIET_SECONDS - quiet, check_quiet)
            return
        print(f"warning: no provider event for {int(quiet)} seconds. Session still running.", file=sys.stderr, flush=True)

    warning = loop.call_later(_QUIET_SECONDS, check_quiet)
    try:
        await child.write(prompt.encode("utf-8"))
        child.close_stdin()
        # Bound both draining stdout and waiting for a natural exit, from the last event: blank output is none. A Claude result
        # may precede another turn.
        async with asyncio.timeout(_SILENT_SECONDS) as guard:
            while chunk := await child.read_chunk():
                stream.feed(chunk, observed_at=datetime.now(UTC))
                guard.reschedule((stream.last_event or started) + (_EXIT_SECONDS if stream.terminal else _SILENT_SECONDS))
            code = await child.exit_code()
        return stream.finish(code)
    except TimeoutError:
        if stream.answered:  # its result is whole: only the exit is missing, and the group is ended here
            stream.cut()
            return stream.finish(0)
        raise OracleProcessError(f"The CLI gave no event for {_SILENT_SECONDS // 60} minutes", whose="unclear" if stream.worked else "provider") from None
    finally:
        warning.cancel()


async def run_readonly_process(
    state_dir: Path, request_id: str, *, argv: Sequence[str], cwd: Path,
    env: Mapping[str, str], prompt: str, deadline_ms: int, stream: ProcessStream, agent: AgentUser | None = None,
) -> OracleArtifact:
    """Feed the same owned transport to a phase's strict parser."""
    try:
        async with supervised_process(state_dir, request_id, argv=argv, cwd=cwd, env=env, deadline_ms=deadline_ms, agent=agent) as child:
            return await _converse(child, prompt, stream)
    except OracleDeadlineError as error:
        if not stream.worked:
            error.whose = "provider"  # all its time went by with no word from the model
        raise


def _guardian(control: int, status: int, argv: Sequence[str]) -> None:
    group = os.getpid()
    if not 1 < group or os.getpgrp() != group or os.getsid(0) != group:
        return
    try:
        os.write(status, b"R")
        if os.read(control, 1) != b"G":
            return
        try:
            child = subprocess.Popen(argv, close_fds=True)
        except OSError as error:
            # Only an OS refusal naming the executable proves it never started.
            if error.filename == argv[0]:
                os.write(status, b"F")
            return
        os.write(status, b"L")
        for fd in (0, 1, 2):
            os.close(fd)
        while (code := child.poll()) is None:
            if select.select([control], [], [], 0.025)[0]:
                return
        os.write(status, _STATUS.pack(b"X", code))
    finally:
        # The running guardian is the exact recorded leader; its own PID cannot be recycled here.
        if os.getpid() == os.getpgrp() == os.getsid(0) == group:
            os.killpg(group, signal.SIGKILL)


if __name__ == "__main__":
    _guardian(int(sys.argv[1]), int(sys.argv[2]), sys.argv[3:])
