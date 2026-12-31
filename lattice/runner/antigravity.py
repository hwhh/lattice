"""Google Antigravity CLI headless sessions. A tool-free session returns one schema-validated object; a read tool session
runs on the CLI's own `--sandbox` under the shared policy, a write one as the agent user without it."""

from functools import cache
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import secrets

from jsonschema import Draft202012Validator

from lattice.domain.scrub import one_line
from lattice.domain.summary import tidied
from lattice.worker.agent_user import GUARDIAN_ENV, AgentUser, agent_argv
from lattice.worker.fault import cli_error, permission_denied
from lattice.worker.oracle import (
    LineStream, NativeContinuation, OracleArtifact, OraclePermissionDenied, OracleProtocolError, OracleSessionFailed, OracleUsageLimit, SessionUsage, is_session_id,
)
from lattice.runner.claude import absolute_path, as_object, compact_json
from lattice.worker.provider_usage import ANTIGRAVITY_AUTH_ENV, ANTIGRAVITY_LOGIN, ANTIGRAVITY_PROFILE, CREDIT_SETTINGS
from lattice.worker.routing import Route

from .inrun import InRunError, make_dir, make_link, remove, write_file
from .policy import ANTIGRAVITY, ANTIGRAVITY_CONTINUATION, Policy, tool_session
from .rundir import Run
from .receipts import Commands

PROVIDER = ANTIGRAVITY
_AGENT = "lattice-read"
_TOOLS_AGENT = "lattice-tools"
# The only CLI build whose sandbox, tool names and event shapes the spike recorded.
PROVEN_VERSION = "1.5.20"
ANTIGRAVITY_VERSION = "Antigravity tool sessions need the CLI version the sandbox was proven on"
# Tool names as the agent file lists them (the init event's names; the step events call them read_file and write_file).
_FILE_TOOLS = ("view_file", "list_dir", "find_by_name", "grep_search")
_SHELL_TOOLS = ("run_command", "command_status", "send_command_input")
WRITE_TOOLS = ("write_to_file", "replace_file_content", "multi_replace_file_content")
HOST_TEMP = ("/tmp", "/private/tmp", "/var/tmp", "/private/var/tmp")
_FAILED_COMMAND = "Command failed to run:"
# With `--json-schema` the CLI takes the answer as this tool's arguments. Without it the CLI nudges the agent through extra
# turns, each running its tools again, and ends with their texts back to back and no `structured_output`.
_FINISH = "finish"
# Every tool name but `finish`, for the tool-free deny-all hook. The CLI matches with Go's RE2, which has no lookahead.
_NOT_FINISH = "^(?:[^f].*|f(?:[^i].*)?|fi(?:[^n].*)?|fin(?:[^i].*)?|fini(?:[^s].*)?|finis(?:[^h].*)?|finish.+)?$"
_STRICT_SETTINGS = {**json.loads(CREDIT_SETTINGS), "toolPermission": "strict", "agentMode": ""}
_TOOL_FREE_SETTINGS = {
    **_STRICT_SETTINGS, "allowNonWorkspaceAccess": False, "permissions": {"deny": [
        "read_file(*)", "write_file(*)", "command(*)", "mcp(*)", "read_url(*)", "execute_url(*)", "download_url(*)",
    ]},
}
_LIMIT = re.compile(
    r"\b(?:resource_exhausted|(?:http(?: status)?|status(?: code)?|code)[ :=]+429|429(?=\s*(?:$|too many requests))|quota (?:exceeded|exhausted)|"
    r"(?:exceeded|exhausted) (?:your |the )?(?:model |usage )?quota|rate limit exceeded)\b", re.I,
)


def _argv(run: Run, executable: Path | None, route: Route, settings: dict, agent: str, flags: tuple[str, ...]) -> tuple[str, ...]:
    if executable is None:
        raise OracleProtocolError("Antigravity requires antigravityBin")
    return (
        absolute_path(executable), "--settings", compact_json(settings).decode(), *flags, "--agent", agent,
        "--model", route.model, "--effort", route.effort, "--disable-slash-commands",
        "--input-format", "stream-json", "--output-format", "stream-json", "--json-schema", absolute_path(run.settings),
    )


def _resume(continuation: NativeContinuation | None) -> tuple[str, ...]:
    if continuation and (continuation.provider != PROVIDER or not is_session_id(continuation.scope_key)
                         or not is_session_id(continuation.key)):
        raise OracleProtocolError("Invalid Antigravity conversation binding")
    return ("--conversation", continuation.key) if continuation and continuation.resume else ()


def prepare_antigravity(
    run: Run, executable: Path | None, route: Route, schema: dict, continuation: NativeContinuation | None = None,
) -> tuple[bytes, tuple[str, ...]]:
    return compact_json(schema), _argv(run, executable, route, _STRICT_SETTINGS, _AGENT, _resume(continuation))


def prepare_tools(
    run: Run, executable: Path | None, route: Route, schema: dict, settings: dict, add_dirs: tuple[Path, ...],
    continuation: NativeContinuation | None = None, *, sandbox: bool,
) -> tuple[bytes, tuple[str, ...]]:
    """A tool session: each added folder and, for a read session, the CLI's own `--sandbox`; no seatbelt around it."""
    flags = (*(("--sandbox",) if sandbox else ()), *(arg for path in add_dirs for arg in ("--add-dir", absolute_path(path))))
    return compact_json(schema), _argv(run, executable, route, settings, _TOOLS_AGENT, (*flags, *_resume(continuation)))


@cache
def _version_output(executable: str, modified: int, agent: AgentUser) -> str:
    """What `agy --version` printed, stripped: the real CLI prints the bare version (`1.5.20`). A failed run prints nothing usable,
    and undecodable bytes never read as the proven version."""
    env = {"HOME": str(agent.home), "PATH": "/usr/bin:/bin", **ANTIGRAVITY_AUTH_ENV}
    try:
        done = subprocess.run(
            agent_argv(agent, (executable, "--version"), env), capture_output=True, timeout=15, env=GUARDIAN_ENV, cwd="/",
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout.decode(errors="replace").strip() if done.returncode == 0 else ""


def unproven(executable: Path | None, access: str, tools: tuple[str, ...], add_dirs: tuple[Path, ...], agent: AgentUser) -> str | None:
    """Why this binary may not serve the call: a tool session needs the proven version, a tool-free one any."""
    if executable is None or not tool_session(access, tools, add_dirs):
        return None
    try:
        modified = executable.stat().st_mtime_ns
    except OSError:
        return ANTIGRAVITY_VERSION
    return None if _version_output(str(executable), modified, agent) == PROVEN_VERSION else ANTIGRAVITY_VERSION


def agent_tools(access: str, tools: tuple[str, ...]) -> tuple[str, ...]:
    """What the agent file lists: file tools, the shell when the call grants Bash or a search, the editing tools at write, and
    `finish`, the tool `--json-schema` answers through. `search_web` never. The CLI accepts list_dir, find_by_name and
    grep_search but offers Gemini 4 models only view_file, so without the shell a search has no tool at all."""
    return (*_FILE_TOOLS, *(_SHELL_TOOLS if {"Bash", "Grep", "Glob"} & set(tools) else ()), *(WRITE_TOOLS if access != "read" else ()), _FINISH)


def _spellings(*paths: Path) -> list[str]:
    return list(dict.fromkeys(str(spelling) for path in paths for spelling in (path, path.resolve())))


def tool_settings(
    run: Run, policy: Policy, *, access: str, host_tmp: Path, hidden_dirs: list[Path], hidden_files: list[Path],
) -> dict:
    """The tool session's CLI settings: the mode and workspace boundary set explicitly, and a `write_file` allow for
    exactly what the policy lets it write. A read session runs on `--sandbox` with no `command` allow (it would let a
    command the sandbox refused re-run outside it). A write session has no `--sandbox`, so under this mode every command
    is refused as unsandboxed unless allowed: it allows them all, the agent user being its boundary."""
    read = access == "read"
    hidden = [*hidden_dirs, *hidden_files, run.path / "tmp"]
    no_write = [*hidden, *map(Path, HOST_TEMP), host_tmp, run.pictures, *((run.repo,) if read else ())]
    return {
        **json.loads(CREDIT_SETTINGS), "toolPermission": "proceed-in-sandbox", "agentMode": "", "allowNonWorkspaceAccess": False,
        "permissions": {
            "allow": [*(() if read else ("command(*)",)), *(f"write_file({path.resolve()})" for path in policy.write)],
            "deny": [
                *(f"read_file({spelling})" for spelling in _spellings(*hidden)),
                *(f"write_file({spelling})" for spelling in _spellings(*no_write)),
                "mcp(*)", "read_url(*)", "execute_url(*)", "download_url(*)",
            ],
        },
    }


def _tool_agent(tools: tuple[str, ...]) -> bytes:
    return (
        f"---\nname: {_TOOLS_AGENT}\ndescription: Lattice tool session\nmainAgent: true\nsubagent: false\n"
        f"tools: [{', '.join(tools)}]\nskills: []\nplugins: []\nmcpServers: []\n"
        + ('' if "run_command" in tools else 'commandExecutionPolicy: "off"\n')
        + "---\nComplete the supplied task within its permitted tools.\n"
    ).encode()


def _check_tool_home(home: Path, worker_home: Path) -> None:
    config = home / ".gemini/config"
    agents = config / "agents"
    login = worker_home / ANTIGRAVITY_PROFILE / ANTIGRAVITY_LOGIN
    link = home / ANTIGRAVITY_LOGIN
    extra_policy = (config.parent / "AGENTS.md", config.parent / "GEMINI.md", config.parent / "skills",
                    link.parent / "rules", link.parent / "skills", link.parent / "settings.json")
    try:
        if (not link.is_symlink() or link.readlink() != login or any(not p.is_dir(follow_symlinks=False) for p in (config.parent, config, agents, link.parent))
                or set(config.iterdir()) != {agents} or set(agents.iterdir()) != {agents / f"{_TOOLS_AGENT}.md"}
                or any(os.path.lexists(path) for path in extra_policy)):
            raise OracleProtocolError(ANTIGRAVITY_CONTINUATION)
    except OSError:
        raise OracleProtocolError(ANTIGRAVITY_CONTINUATION) from None


def restore_tool_policy(base: Path, home: Path, tools: tuple[str, ...]) -> None:
    """agy can generate plugin, MCP and project config. Retain its native state, restore the policy we launched."""
    config = home / ".gemini/config"
    settings = home / ".gemini/antigravity-cli/settings.json"
    if any(not p.is_dir(follow_symlinks=False) for p in (home, config.parent, config, settings.parent)):
        raise OracleProtocolError(ANTIGRAVITY_CONTINUATION)
    try:
        remove(base, config)
        remove(base, settings)
        write_file(base, config / "agents" / f"{_TOOLS_AGENT}.md", _tool_agent(tools))
    except InRunError:  # a link above the policy: nothing outside the run is touched
        raise OracleProtocolError(ANTIGRAVITY_CONTINUATION) from None


def tool_authority(run: Run, argv: tuple[str, ...], env: dict[str, str], access: str, tools: tuple[str, ...],
                   add_dirs: tuple[Path, ...], continuation: NativeContinuation) -> str:
    """Bind the actual first launch. A7 showed agy keeps its old grants even if the resumed CLI asks for fewer."""
    roots = (Path(env["HOME"]), Path(env["TMPDIR"]), run.repo, *add_dirs)
    identities = []
    try:
        for path in roots:
            resolved = path.resolve(strict=True)
            root = resolved.stat()
            if not stat.S_ISDIR(root.st_mode):
                raise OracleProtocolError(ANTIGRAVITY_CONTINUATION)
            identities.append((str(path), str(resolved), root.st_dev, root.st_ino))
        binary = Path(argv[0]).stat()
    except OSError:
        raise OracleProtocolError(ANTIGRAVITY_CONTINUATION) from None
    # A turn may choose another model, effort and output schema without changing its authority.
    policy_argv = []
    args = iter(argv)
    for arg in args:
        if arg in ("--conversation", "--model", "--effort", "--json-schema"):
            next(args)
        else:
            policy_argv.append(arg)
    launch = [PROVEN_VERSION, policy_argv, str(Path(argv[0]).resolve()), binary.st_dev, binary.st_ino, binary.st_mtime_ns,
              _tool_agent(agent_tools(access, tools)).decode(), identities, env]
    digest = sha256(compact_json(launch)).hexdigest()
    if continuation.resume and continuation.tool_authority != digest:
        raise OracleProtocolError(ANTIGRAVITY_CONTINUATION)
    return digest


def _home_directory(base: Path, continuation: NativeContinuation | None) -> Path:
    tmp = base / "tmp"
    if continuation is None:
        home = tmp / f"agy-{secrets.token_hex(8)}"
        make_dir(base, home)
        return home
    if not is_session_id(continuation.scope_key) or tmp.is_symlink():
        raise OracleProtocolError("Invalid Antigravity conversation home")
    home = tmp / f"agy-{continuation.scope_key}"
    if continuation.resume:
        if not home.is_dir(follow_symlinks=False) or not (home / "work").is_dir(follow_symlinks=False):
            raise OracleProtocolError("Antigravity conversation home is unavailable")
        return home
    if os.path.lexists(home):
        raise OracleProtocolError("Antigravity conversation home already exists")
    make_dir(base, home)
    return home


def session_home(
    base: Path, worker_home: Path, continuation: NativeContinuation | None = None, tools: tuple[str, ...] | None = None,
) -> Path:
    """Ordinary calls start fresh, with no plugins, MCP servers or user settings inherited. A tracked conversation
    keeps its private CLI state until run cleanup. A tool-free session (`tools` None) gets a
    deny-all hook and deny-all settings; a tool session the agent listing exactly `tools`, its rules on `--settings`."""
    home = _home_directory(base, continuation)
    agents = home / ".gemini/config/agents"
    settings = home / ".gemini/antigravity-cli/settings.json"
    policy_files = {agents / f"{_TOOLS_AGENT}.md": _tool_agent(tools)} if tools is not None else {
        agents / f"{_AGENT}.md": (
            f"---\nname: {_AGENT}\ndescription: Lattice read-only session\nmainAgent: true\nsubagent: false\n"
            f"tools: [{_FINISH}]\nskills: []\nplugins: []\nmcpServers: []\n"
            'commandExecutionPolicy: "off"\n---\nComplete the supplied task within its permitted tools.\n'
        ).encode(),
        agents.parent / "hooks.json": compact_json({"lattice": {"enabled": True, "PreToolUse": [{
            "matcher": _NOT_FINISH, "hooks": [{"type": "command", "command": """/usr/bin/printf '%s\\n' '{"decision":"deny"}'""", "timeout": 5}],
        }]}}),
        settings: compact_json(_TOOL_FREE_SETTINGS),
    }
    if continuation and continuation.resume:
        if tools is not None:
            _check_tool_home(home, worker_home)
        for path, content in policy_files.items():
            if not path.is_file() or path.resolve() != home.resolve() / path.relative_to(home):
                raise OracleProtocolError("Antigravity conversation policy file is unavailable")
            if path != settings and path.read_bytes() != content:
                raise OracleProtocolError("Antigravity conversation policy changed")
        # agy rewrites settings.json and omits false-valued options. Reinstate the complete policy on every turn.
        if tools is None:
            write_file(base, settings, compact_json(_TOOL_FREE_SETTINGS))
        return home

    make_dir(base, home / "work")
    make_dir(base, agents)
    make_dir(base, settings.parent)
    # The CLI owns its credential format. Only its dedicated login is shared across conversations; the link is made
    # blind, since the worker cannot read the agent user's home, and dangles until the agent has logged in.
    make_link(base, home / ANTIGRAVITY_LOGIN, worker_home / ANTIGRAVITY_PROFILE / ANTIGRAVITY_LOGIN)
    for path, content in policy_files.items():
        write_file(base, path, content)
    return home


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
        agent, mode = (_TOOLS_AGENT, "proceed-in-sandbox") if self._tools else (_AGENT, "strict")
        if (data.get("agent") != agent or data.get("model") != self._model
                or data.get("permission_mode") != mode or data.get("json_schema") != self._schema
                or not isinstance(tools, list) or not all(isinstance(tool, str) for tool in tools)):
            raise OracleProtocolError("Antigravity did not confirm the requested model, schema and tool policy")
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
            raise OracleProtocolError("Antigravity could not start a command in its sandbox")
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
