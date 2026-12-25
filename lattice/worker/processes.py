"""Deadline-bound execution of trusted POSIX worker helpers."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import os
import selectors
import signal
import subprocess
from time import monotonic, sleep


class ProcessError(RuntimeError):
    """A helper could not run to a reliable result."""


class ProcessSpawnError(ProcessError):
    """The helper never started."""


class ProcessOwnershipError(ProcessError):
    """The worker lacks exclusive authority to wait for or signal the helper."""


class ProcessCleanupError(ProcessError):
    """The helper's child or output pipes outlived the cleanup budget."""


@dataclass(frozen=True)
class RunResult:
    status: int | None
    stdout: str
    stderr: str
    timed_out: bool


def _drain(selector: selectors.BaseSelector, deadline: float, output: tuple[bytearray, ...], cap: int) -> None:
    while selector.get_map():
        remaining = deadline - monotonic()
        if remaining <= 0:
            return
        for key, _ in selector.select(remaining):
            # Read one byte past the cap at most, so captured memory stays bounded by it.
            room = cap - sum(map(len, output))
            chunk = os.read(key.fd, min(65536, room + 1))
            if len(chunk) > room:
                raise ProcessError(f"helper output exceeded its cap of {cap} bytes")
            if chunk:
                key.data.extend(chunk)
            else:
                selector.unregister(key.fd)


def _reap(pid: int) -> int | None:
    waited, status = os.waitpid(pid, os.WNOHANG)
    return os.waitstatus_to_exitcode(status) if waited else None


def _wait_until(pid: int, deadline: float) -> int | None:
    while monotonic() < deadline:
        code = _reap(pid)
        if code is not None:
            return code
        remaining = deadline - monotonic()
        if remaining > 0:
            sleep(min(remaining, 0.01))
    return None


def _kill_owned_group(pid: int) -> None:
    # The unreaped leader pins the group ID. The probe refuses observed ECHILD,
    # but exclusive wait ownership must also hold between the probe and signal.
    os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
    try:
        os.killpg(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass  # The owned group has already exited.


def _ownership_lost(child: subprocess.Popen[bytes]) -> ProcessOwnershipError:
    # Disable CPython's destructor polling after observed ECHILD.
    child._child_created = False  # ty: ignore[missing-attribute]
    return ProcessOwnershipError("helper child wait ownership was lost")


def _record_failure(first: BaseException | None, failure: ProcessError) -> BaseException:
    if first is None:
        return failure
    first.add_note(str(failure))
    return first


def _result(code: int, stdout: bytearray, stderr: bytearray, timed_out: bool) -> RunResult:
    return RunResult(
        status=code if code >= 0 else None,
        stdout=stdout.decode("utf-8", errors="replace"),
        stderr=stderr.decode("utf-8", errors="replace"),
        timed_out=timed_out,
    )


def run_bounded(
    argv: Sequence[str],
    *,
    cwd: str | os.PathLike[str],
    env: Mapping[str, str],
    deadline_ms: int,
    max_output_bytes: int,
    also_kill: Callable[[int], None] | None = None,
    pass_fds: Sequence[int] = (),
) -> RunResult:
    """Run a helper in a new session and capture stdout, stderr and exit status.

    Output past max_output_bytes, stdout and stderr together, kills the group
    and fails the run; it is never returned. SIGCHLD must stay at SIG_DFL and
    this call must own all waits for its direct child. Tools must keep their
    work inside the new process group. `also_kill` gets the group ID after the
    owner's own kill, for processes of another user that this one cannot signal.
    The helper inherits `pass_fds`.
    """
    if signal.getsignal(signal.SIGCHLD) != signal.SIG_DFL:
        raise ProcessOwnershipError("helper execution requires default SIGCHLD")
    if type(max_output_bytes) is not int or max_output_bytes < 0:
        raise ProcessError("invalid helper output cap")

    deadline = monotonic() + deadline_ms / 1000
    stdout, stderr = bytearray(), bytearray()
    failure: BaseException | None = None
    code = None
    cleanup_deadline = None
    stop_attempted = False
    with selectors.DefaultSelector() as selector:
        try:
            child = subprocess.Popen(
                argv,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
                pass_fds=pass_fds,
            )
        except OSError as error:
            raise ProcessSpawnError(f"helper spawn failed (errno {error.errno})") from error
        except (ValueError, IndexError):
            raise ProcessError("invalid helper spawn arguments") from None

        try:
            for attempt in range(2):
                try:
                    if attempt == 0:
                        try:
                            selector.register(child.stdout, selectors.EVENT_READ, stdout)  # ty: ignore[invalid-argument-type]
                            selector.register(child.stderr, selectors.EVENT_READ, stderr)  # ty: ignore[invalid-argument-type]
                            _drain(selector, deadline, (stdout, stderr), max_output_bytes)
                            if not selector.get_map():
                                code = _wait_until(child.pid, deadline)
                        except ChildProcessError:
                            raise _ownership_lost(child) from None
                        except OSError as error:
                            failure = ProcessError(f"helper output or wait failed (errno {error.errno})")
                        except BaseException as error:
                            if isinstance(error, KeyboardInterrupt):
                                raise
                            failure = error
                        if code is not None:
                            child.returncode = code
                            return _result(code, stdout, stderr, timed_out=False)

                    if cleanup_deadline is None:
                        cleanup_deadline = monotonic() + 1
                    drain_output = failure is None
                    if not stop_attempted:
                        try:
                            try:
                                _kill_owned_group(child.pid)
                            except PermissionError:
                                if also_kill is None:
                                    raise
                                # the group holds another user's processes, which only `also_kill` can signal
                            if also_kill is not None:
                                also_kill(child.pid)
                        except ChildProcessError:
                            raise _record_failure(failure, _ownership_lost(child)) from None
                        except OSError as error:
                            failure = _record_failure(
                                failure, ProcessError(f"helper group teardown failed (errno {error.errno})")
                            )
                        stop_attempted = True

                    if drain_output:
                        try:
                            _drain(selector, cleanup_deadline, (stdout, stderr), max_output_bytes)
                            if selector.get_map():
                                failure = _record_failure(
                                    failure, ProcessCleanupError("helper output pipes did not close during cleanup")
                                )
                        except ProcessError as error:
                            failure = _record_failure(failure, error)
                        except OSError as error:
                            failure = _record_failure(
                                failure, ProcessError(f"helper output cleanup failed (errno {error.errno})")
                            )

                    child.stdout.close()  # ty: ignore[missing-union-attribute]
                    child.stderr.close()  # ty: ignore[missing-union-attribute]
                    try:
                        code = _wait_until(child.pid, cleanup_deadline)
                        if code is None:
                            code = _reap(child.pid)
                    except ChildProcessError:
                        raise _record_failure(failure, _ownership_lost(child)) from None
                    except OSError as error:
                        raise _record_failure(
                            failure, ProcessCleanupError(f"helper child reap failed (errno {error.errno})")
                        ) from None
                    if code is None:
                        raise _record_failure(
                            failure, ProcessCleanupError("helper child did not exit during cleanup")
                        )
                    child.returncode = code
                    break
                except KeyboardInterrupt as error:
                    if attempt == 1 or code is not None or not child._child_created:  # ty: ignore[missing-attribute]
                        raise
                    # Finish any unsent stop and reuse the original drain/reap budget.
                    if isinstance(failure, ProcessError):
                        error.add_note(str(failure))
                    failure = error
            if failure is not None:
                raise failure
            return _result(code, stdout, stderr, timed_out=True)  # ty: ignore[invalid-argument-type]
        finally:
            child.stdout.close()  # ty: ignore[missing-union-attribute]
            child.stderr.close()  # ty: ignore[missing-union-attribute]
            # On unsuccessful cleanup of an owned child, CPython can still
            # collect this child's status through Popen zombie housekeeping.
            del child
