"""Native Google Antigravity CLI sessions and schema-constrained results."""

from hashlib import sha256
from pathlib import Path
import re
import stat

from jsonschema import Draft202012Validator

from lattice.domain.scrub import one_line
from lattice.domain.summary import tidied
from lattice.worker.fault import cli_error, permission_denied
from lattice.worker.oracle import (
    LineStream, NativeContinuation, OracleArtifact, OraclePermissionDenied, OracleProtocolError, OracleSessionFailed, OracleUsageLimit, SessionUsage, is_session_id,
)
from lattice.runner.claude import absolute_path, as_object, compact_json
from lattice.worker.routing import Route

from .policy import ANTIGRAVITY
from .rundir import Run
from .receipts import Commands

PROVIDER = ANTIGRAVITY
_FAILED_COMMAND = "Command failed to run:"
_LIMIT = re.compile(
    r"\b(?:resource_exhausted|(?:http(?: status)?|status(?: code)?|code)[ :=]+429|429(?=\s*(?:$|too many requests))|quota (?:exceeded|exhausted)|"
    r"(?:exceeded|exhausted) (?:your |the )?(?:model |usage )?quota|rate limit exceeded)\b", re.I,
)


def antigravity_argv(
    executable: Path | None, route: Route, run: Run, add_dirs: tuple[Path, ...], continuation: NativeContinuation | None,
) -> tuple[str, ...]:
    if executable is None:
        raise OracleProtocolError("No Antigravity binary is configured")
    if continuation and not is_session_id(continuation.key):
        raise OracleProtocolError("Invalid Antigravity conversation binding")
    return (
        absolute_path(executable), "--model", route.model, "--effort", route.effort,
        *(("--conversation", continuation.key) if continuation and continuation.resume else ()),
        *(arg for directory in add_dirs for arg in ("--add-dir", absolute_path(directory))),
        "--input-format", "stream-json", "--output-format", "stream-json", "--json-schema", absolute_path(run.settings),
    )


def tool_authority(run: Run, executable: Path, env: dict[str, str], add_dirs: tuple[Path, ...]) -> str:
    """A resumed CLI keeps its original workspace grants. Bind the launch roots without recording the user's environment."""
    identities = []
    try:
        for path in (Path(env["HOME"]), run.repo, *add_dirs):
            resolved = path.resolve(strict=True)
            root = resolved.stat()
            if not stat.S_ISDIR(root.st_mode):
                raise OracleProtocolError("Invalid Antigravity conversation directory")
            identities.append((str(path), str(resolved), root.st_dev, root.st_ino))
        binary = executable.stat()
    except OSError:
        raise OracleProtocolError("Antigravity conversation workspace is unavailable") from None
    launch = [str(executable.resolve()), binary.st_dev, binary.st_ino, binary.st_mtime_ns, identities, env["PATH"]]
    return sha256(compact_json(launch)).hexdigest()


def _count(value: object) -> int | None:
    return value if type(value) is int and 0 <= value < 2**53 else None


def _failed_tool(info: dict) -> bool:
    error = info.get("error")
    if isinstance(error, dict):
        error = error.get("message") or error.get("type")
    return isinstance(error, str) and bool(error.strip()) and not info.get("output")


class AntigravityStream(LineStream):
    def __init__(self, model: str, schema: dict, continuation: NativeContinuation | None = None, *, tools: bool = False, prefix: str = "") -> None:
        super().__init__()
        self._commands = Commands()
        self._model = model
        self._continuation = continuation
        self._native_id: str | None = None
        self._schema = schema
        self._tools = tools
        self._prefix = prefix
        self._active_tools: set[int] = set()
        self._ready = False
        self._ended = False

    def finish(self, exit_code: int | None) -> OracleArtifact:
        if self._closed:
            raise OracleProtocolError("Oracle stream is already closed")
        self._closed = True
        if self._pending:
            self._line()
        if self._ready and not self._active_tools and type(exit_code) is int and exit_code > 0:
            raise OracleSessionFailed("Antigravity did not complete with structured output", whose="unclear")
        if type(exit_code) is not int or exit_code != 0 or not self._ready:
            raise OracleProtocolError("Antigravity did not complete with structured output")
        if self._active_tools:
            raise OracleProtocolError("Antigravity did not confirm all tool attempts were denied")
        if self._output is None:
            raise OracleSessionFailed("Antigravity did not provide a structured result", whose="unclear")
        return OracleArtifact(self._output, (), self._model, self._native_id, commands=self._commands.results())

    def _line(self) -> None:
        event = self._event()
        if not isinstance(event, dict) or self._ended:
            raise OracleProtocolError("Unexpected Antigravity event order")
        kind = event.get("event")
        if kind == "init" and not self._ready:
            if self._continuation:
                session = event.get("conversation_id")
                if not is_session_id(session) or self._continuation.resume and session != self._continuation.key:
                    raise OracleProtocolError("Antigravity did not confirm the requested conversation")
                self._native_id = session
            self._init(as_object(event.get("init")))
        elif kind == "step_update" and self._ready:
            self._step(as_object(event.get("step_update")))
        elif kind == "result":
            self._result(as_object(event.get("result")))
        else:
            raise OracleProtocolError("Unexpected Antigravity stream event")

    def _init(self, data: dict) -> None:
        tools = data.get("tools")
        if (data.get("model") != self._model or data.get("json_schema") != self._schema
                or not isinstance(tools, list) or not all(isinstance(tool, str) for tool in tools)):
            raise OracleProtocolError("Antigravity did not confirm the requested model and schema")
        self._ready = True
        self.model = self._model

    def _step(self, step: dict) -> None:
        self.worked = True
        if not isinstance(step.get("step_type"), str) or step.get("subagent_info"):
            raise OracleProtocolError("Unexpected Antigravity step")
        if step["step_type"] != "tool":
            if step.get("tool_name") or step.get("tool_info"):
                raise OracleProtocolError("Antigravity tool reported as a non-tool step")
            return
        index, state = step.get("step_index"), step.get("state")
        if type(index) is not int:
            raise OracleProtocolError("Malformed Antigravity tool step")
        if self._tools:
            self._tool_step(step)
        elif state == "ACTIVE":
            self._active_tools.add(index)
        elif state == "ERROR" and _failed_tool(as_object(step.get("tool_info"))):
            self._active_tools.discard(index)
        else:
            raise OracleProtocolError("Antigravity executed a tool in a tool-free session")

    def _tool_step(self, step: dict) -> None:
        """A tool session runs its tools. A command that never started leaves its target unchanged and the step DONE, so
        the session would end SUCCESS with nothing done (spike A4): that is a failure."""
        if step.get("tool_name") != "run_command":
            return
        info = as_object(step.get("tool_info"))
        output = info.get("output")
        if isinstance(output, str) and output.startswith(_FAILED_COMMAND):
            raise OracleProtocolError("Antigravity could not start a command")
        command = as_object(info.get("parameters")).get("CommandLine")
        command = command if isinstance(command, str) else ""
        in_checkout = command.startswith(self._prefix)
        command = command.removeprefix(self._prefix)
        identifier = str(step["step_index"])
        if step.get("state") == "ACTIVE":
            self._commands.start(identifier, command, eligible=in_checkout)
        else:
            ok = (in_checkout and step.get("state") == "DONE" and not info.get("error") and isinstance(output, str)
                  and output.split("\n", 1)[0] == "Command exited with code 0.")
            self._commands.end(identifier, ok, command)

    def _failure(self, error: str) -> None:
        if permission_denied(error):
            raise OraclePermissionDenied(PROVIDER)
        if _LIMIT.search(error):
            limit = OracleUsageLimit()
            limit.before_work = not self._ready  # no init, so nothing ran: a write may fail over
            raise limit
        if (whose := cli_error(error)) != "unclear":
            raise OracleProtocolError(one_line(f"Antigravity: {error}", 300), whose=whose)

    def _result(self, result: dict) -> None:
        self._ended = True
        status, error = result.get("status"), result.get("error")
        if status == "ERROR" and isinstance(error, str):
            self._failure(error)
        if not self._ready or status != "SUCCESS" or error or result.get("json_schema") != self._schema:
            raise OracleProtocolError("Antigravity did not complete the schema-constrained request")
        if self._continuation and result.get("conversation_id") != self._native_id:
            raise OracleProtocolError("Antigravity result belongs to a different conversation")
        if self._active_tools:
            raise OracleProtocolError("Antigravity did not confirm all tool attempts were denied")
        if "structured_output" not in result:
            raise OracleSessionFailed("Antigravity did not answer through the finish tool")
        output = result["structured_output"]
        validator = Draft202012Validator(self._schema)
        if not isinstance(output, dict) or not validator.is_valid(output):
            raise OracleSessionFailed("Antigravity output did not match the requested schema")
        cleaned = tidied(output)
        if cleaned != output and not validator.is_valid(cleaned):
            raise OracleSessionFailed("Antigravity cleaned output did not match the requested schema")
        try:
            self._output = compact_json(cleaned)
        except (ValueError, RecursionError):  # a lone surrogate escape cannot be written as UTF-8
            raise OracleSessionFailed("Antigravity output cannot be written as JSON") from None
        usage = as_object(result.get("usage"))
        self.usage = SessionUsage(
            self._model, _count(usage.get("input_tokens")), _count(usage.get("output_tokens")),
            _count(usage.get("cache_read_tokens")), None, _count(result.get("num_turns")), None, True,
        )
        self.terminal = True
