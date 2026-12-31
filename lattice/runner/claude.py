"""Trusted Claude CLI oracle configuration and native stream decoding."""

from collections.abc import Iterable
from datetime import UTC, datetime
import json
import os
from math import isfinite
from pathlib import Path
import re
from time import time

from lattice.domain.scrub import scrub
from lattice.domain.summary import tidied

from lattice.state.model_tiers import reports
from lattice.state.telemetry import PROGRAMS, detail_allowed

from lattice.worker.fault import cli_error
from lattice.worker.oracle import (
    BLANK, ORACLE_TOOLS, Continuation, LineStream, OracleArtifact, OraclePermissionDenied, OracleProtocolError, OracleSessionFailed, OracleTurnLimit,
    OracleUsageLimit, ResearchReceipt, SessionUsage, UnsupportedOracleEvent,
)
from lattice.worker.routing import Route
from lattice.worker.telemetry_models import TRANSCRIPT_CHARS, TRANSCRIPT_ROWS, TRANSCRIPT_TEXT

from .policy import CLAUDE, Policy
from .receipts import Commands

PROVIDER = CLAUDE

_WEB = re.compile(r"https?://", re.IGNORECASE)
_PATH_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_RULE_METACHAR = re.compile(r"[?*\[\]{}()\\]")
SCHEMA_DRAFT = "http://json-schema.org/draft-07/schema#"


def absolute_path(path: Path) -> str:
    text = str(path)
    if path.anchor != "/" or not path.name or ".." in path.parts or _PATH_CONTROL.search(text):
        raise OracleProtocolError("Oracle paths must be absolute and unambiguous")
    return text


def compact_json(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def native_schema(schema: dict) -> dict:
    """The CLI's draft-07 native envelope around a result schema."""
    return {
        "$schema": SCHEMA_DRAFT, "type": "object", "additionalProperties": False, "required": ["output"],
        "properties": {"output": {**schema, "$schema": SCHEMA_DRAFT}},
    }


def _persistence(continuation: Continuation | None) -> tuple[str, ...]:
    if continuation is None:
        return ("--no-session-persistence",)
    if continuation.resume:
        return ("--resume", continuation.key, "--system-prompt-snapshot", "off")
    return ("--session-id", continuation.key)


def claude_argv(
    executable: Path, settings_path: Path, route: Route, *, tools: tuple[str, ...], max_turns: int, schema: dict,
    add_dirs: Iterable[Path] = (), continuation: Continuation | None = None,
) -> tuple[str, ...]:
    return (
        absolute_path(executable), "--print", "--output-format", "stream-json", "--verbose",
        "--model", route.model, "--effort", route.effort, "--max-turns", str(max_turns),
        "--permission-mode", "dontAsk", "--tools", ",".join(tools),
        "--safe-mode", "--setting-sources", "user", "--settings", absolute_path(settings_path),
        *_persistence(continuation), "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
        *(arg for directory in add_dirs for arg in ("--add-dir", absolute_path(directory))),
        "--json-schema", compact_json(native_schema(schema)).decode("utf-8"),  # a decide schema lists a session's own options
    )


def deny_rules(
    paths: Iterable[Path], files: Iterable[Path] = (), tools: tuple[str, ...] = ("Read", "Edit"),
) -> list[str]:
    """One rule per tool for each directory and file; a path that is also permission-pattern syntax is refused."""
    directories = dict.fromkeys(absolute_path(path) for path in paths)
    names = dict.fromkeys(absolute_path(path) for path in files)
    if any(_RULE_METACHAR.search(path) for path in (*directories, *names)):
        raise OracleProtocolError("Oracle deny path contains permission pattern syntax")
    return [*(f"{tool}(/{path}/**)" for path in directories for tool in tools),
            *(f"{tool}(/{path})" for path in names for tool in tools)]


def readonly_settings(tools: tuple[str, ...], policy: Policy) -> bytes:
    deny = deny_rules(policy.hidden_dirs, policy.hidden_files)
    return compact_json({
        "disableAllHooks": True,
        "permissions": {
            "defaultMode": "dontAsk",
            "blockReadsOutsideWorkingDirectories": True,
            "allow": tools,
            "deny": [*deny, "Bash", "Edit", "Write", *(tool for tool in ORACLE_TOOLS if tool not in tools)],
        },
    })


def write_settings(tools: tuple[str, ...]) -> bytes:
    """A session that can write runs as the agent user, whose files are all the OS lets it reach: every tool it was given, no hook."""
    return compact_json({"disableAllHooks": True, "permissions": {"defaultMode": "dontAsk", "allow": tools, "deny": ["WebFetch", "WebSearch"]}})


def as_object(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _integer(value: object, low: int, high: int) -> bool:
    return type(value) in (int, float) and low <= value <= high and value % 1 == 0  # ty: ignore[unsupported-operator]


def _count(value: object) -> int | None:
    return int(value) if _integer(value, 0, 2**53 - 1) else None  # ty: ignore[invalid-argument-type]


def _usage_limit(event: dict) -> OracleUsageLimit | None:
    if event.get("type") == "rate_limit_event":
        info = as_object(event.get("rate_limit_info"))
        if info.get("status") != "rejected":
            return None
        reset = info.get("resetsAt")
        try:
            if type(reset) in (int, float) and isfinite(reset):  # ty: ignore[invalid-argument-type]
                return OracleUsageLimit(float(reset))  # ty: ignore[invalid-argument-type]
        except OverflowError:
            pass  # An unrepresentable reset leaves the rejection intact.
        return OracleUsageLimit()
    if (event.get("type") == "result" and event.get("is_error") is True
            and (event.get("api_error_status") == 429 or event.get("terminal_reason") == "blocking_limit")):
        return OracleUsageLimit()
    return None


def _api_error(event: dict, text: str, synthetic: str | None, code: str | None) -> OracleProtocolError | None:
    """The API's own error, which the CLI ends a session with as a `success` that is an error, or in place of an answer as `synthetic`,
    the text of a message it wrote itself, with its `code` for the error. Any other text is the model's, whatever it says."""
    status = event.get("api_error_status")
    failed = event.get("is_error") is True and event.get("subtype") == "success"
    if not failed and (event.get("structured_output") is not None or not text or text != synthetic):
        if event.get("is_error") is True and type(status) is int:
            return OracleProtocolError(f"Oracle CLI reported API status {status}", whose=cli_error("", status))
        return None
    named = f" (status {status})" if type(status) is int and str(status) not in text else ""
    return OracleProtocolError((text or "Oracle CLI reported a failed result (success)") + named, whose=cli_error(text, status, code))


_SESSION_WINDOWS = {"five_hour": "five_hour", "seven_day": "weekly"}


def session_quota(event: dict) -> list[dict] | None:
    """The quota windows of a rate_limit_event's `unifiedWindows`, in the usage read's shape; None unless every listed
    window has a finite non-negative utilization (a fraction) and a reset time."""
    unified = as_object(event.get("rate_limit_info")).get("unifiedWindows")
    if not isinstance(unified, dict):
        return None
    windows = []
    for name, label in _SESSION_WINDOWS.items():
        if name not in unified:
            continue
        window = as_object(unified[name])
        used, reset = window.get("utilization"), window.get("resetsAt")
        if type(used) not in (int, float) or not _integer(reset, 1, 2**53 - 1):
            return None
        try:
            percent = float(used) * 100  # ty: ignore[invalid-argument-type]  # a huge integer overflows float, a huge float overflows the scaling
            resets_at = datetime.fromtimestamp(reset, UTC).isoformat()  # ty: ignore[invalid-argument-type]
        except (OverflowError, OSError, ValueError):
            return None
        if not isfinite(percent) or percent < 0:
            return None
        windows.append({"window": label, "usedPercent": round(percent, 6), "resetsAt": resets_at})
    return windows or None


class _Research:
    def __init__(self) -> None:
        self.receipts: dict[str, ResearchReceipt] = {}
        self._used: set[str] = set()
        self._results: set[str] = set()

    def calls(self, content: list) -> None:
        for item in content:
            tool = as_object(item)
            if tool.get("type") != "tool_use":
                continue
            name, identifier = tool.get("name"), tool.get("id")
            if not isinstance(identifier, str) or not identifier:
                continue
            prior = self.receipts.get(identifier)
            if prior is not None:
                self.receipts[identifier] = ResearchReceipt(identifier, prior.url, "unverified")
                self._results.add(identifier)
            if identifier in self._used:
                continue
            self._used.add(identifier)
            url = as_object(tool.get("input")).get("url")
            if name == "WebFetch" and isinstance(url, str) and _WEB.match(url.strip()):
                self.receipts[identifier] = ResearchReceipt(identifier, url, "unverified")

    def results(self, content: list, native: dict, date: str) -> None:
        blocks = [as_object(item) for item in content]
        for block in blocks:
            identifier = block.get("tool_use_id")
            if block.get("type") != "tool_result" or not isinstance(identifier, str):
                continue
            prior = self.receipts.get(identifier)
            if prior is None:
                continue
            self.receipts[identifier] = ResearchReceipt(identifier, prior.url, "unverified")
            if identifier in self._results:
                continue
            self._results.add(identifier)
            text = block.get("content")
            if len(blocks) != 1 or not isinstance(text, str):
                continue
            flag = block.get("is_error", False)
            if flag is True:
                self.receipts[identifier] = ResearchReceipt(identifier, prior.url, "transport-error")
                continue
            code = native.get("code")
            if flag is not False or native.get("url") != prior.url or not _integer(code, 100, 599):
                continue
            proven = (code == 200 and native.get("result") == text and _integer(native.get("bytes"), 0, 2**53 - 1)
                      and isinstance(native.get("codeText"), str))
            self.receipts[identifier] = ResearchReceipt(identifier, prior.url, int(code), date if proven else None)  # ty: ignore[invalid-argument-type]


# A tool name the transcript stores (`state.telemetry`'s pattern); a model can make up any other.
_TOOL_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
TRANSCRIPT_CUT = "The rest of this session was not kept."


def _inside(value: str, root: Path | None) -> str:
    """`value` (absolute, or relative to the root) as a root-relative path, or "" when it is not inside the root."""
    if root is None:
        return ""
    path = Path(os.path.normpath(root / value))
    return next((str(path.relative_to(base)) for base in (root, root.resolve()) if path.is_relative_to(base)), "")


def _detail(name: str, tool_input: object, root: Path | None) -> str:
    """The one-line detail of a tool call, from an allowlist: a repo-relative path (Read, Edit, Write, Grep's path), a glob, or
    a listed program name for Bash. Never the input's text, a search string or an output; nothing for what the allowlist refuses."""
    given = as_object(tool_input)
    if name == "Bash":
        command = given.get("command")
        words = command.split(None, 1) if isinstance(command, str) else []
        if not words:
            return ""
        program = words[0].rsplit("/", 1)[-1]
        return program if program in PROGRAMS else "other"
    key = {"Read": "file_path", "Edit": "file_path", "Write": "file_path", "Grep": "path", "Glob": "pattern"}.get(name)
    value = given.get(key)
    if key is None or not isinstance(value, str):
        return ""
    if key == "pattern":
        base = given.get("path")
        if base is not None and (not isinstance(base, str) or not _inside(base, root)):
            return ""
        detail = value
    else:
        detail = value if root is None else _inside(value, root)
    return detail if detail_allowed(name, detail) and scrub(detail) == detail else ""


class _Transcript:
    """What the agent said, the tools it called and each call's allowlisted detail, never a tool's input text or output."""

    def __init__(self, rows: list[dict], root: Path | None = None) -> None:
        self.rows = rows
        self._root = root
        self._chars = 0
        self._full = False

    def add(self, content: list) -> None:
        for item in content:
            block = as_object(item)
            kind, name, text = block.get("type"), block.get("name"), block.get("text")
            if kind == "tool_use" and isinstance(name, str) and _TOOL_NAME.fullmatch(name):
                self._keep({"kind": "assistant", "text": _detail(name, block.get("input"), self._root), "tool": name})
            elif kind == "text" and isinstance(text, str):
                text = scrub(_CONTROL.sub("", text.encode("utf-8", "replace").decode("utf-8")))
                if text.strip():
                    self._keep({"kind": "assistant", "text": text if len(text) <= TRANSCRIPT_TEXT else f"{text[:TRANSCRIPT_TEXT - 1]}…"})

    def _keep(self, row: dict) -> None:
        if self._full:
            return
        if len(self.rows) == TRANSCRIPT_ROWS or self._chars + len(row["text"]) > TRANSCRIPT_CHARS:
            self.rows.append({"kind": "truncated", "text": TRANSCRIPT_CUT})
            self._full = True
            return
        self.rows.append(row)
        self._chars += len(row["text"])


_REPORTED = {"Agent": "Task"}  # the name init lists a tool under, where it is not the one the CLI takes and calls it by


# How the CLI answers a call to a tool the session was not given. A tool that ran and failed is an error too, with other words.
_NO_SUCH_TOOL = "<tool_use_error>Error: No such tool available: "


def _unexpected(name: object) -> str:
    """The failure for a tool the session was not given. The name is the model's text, so only a plain one is shown."""
    shown = f" to {name}" if isinstance(name, str) and _TOOL_NAME.fullmatch(name) else ""
    return f"Oracle reported an unexpected tool call{shown}"


class OracleStream(LineStream):
    """Decode stdout for one fresh attempt; only a natural clean exit can yield an artifact."""

    _default_reported_permission: str | None = "dontAsk"

    def __init__(self, model: str, tools: tuple[str, ...] = ORACLE_TOOLS, root: Path | None = None, *, resumed: bool = False) -> None:
        super().__init__()
        self._commands = Commands()
        self._routed, self._resumed = model, resumed
        self._native_tools = frozenset((*tools, "StructuredOutput"))
        self._reported_tools = frozenset(_REPORTED.get(tool, tool) for tool in self._native_tools)
        self._background = False  # a helper or a command may outlive its turn and wake the session for another
        self._synthetic: str | None = None  # the last message's text, when the CLI wrote it and not the model
        self._code: str | None = None  # and the CLI's code for the error it tells
        self._session: str | None = None
        self._limit: OracleUsageLimit | None = None
        self._limit_session: str | None = None
        self.quota: list[dict] | None = None
        self.quota_at = 0.0
        self._before_work = True
        self._refusals_due: dict[str, str] = {}  # id: name of each call to a tool the session was not given
        self._research = _Research()
        self._transcript = _Transcript(self.rows, root)

    def finish(self, exit_code: int | None) -> OracleArtifact:
        if self._closed:
            raise OracleProtocolError("Oracle stream is already closed")
        self._closed = True
        if self._pending:
            self._line()
        clean_exit = type(exit_code) is int and exit_code == 0
        if self._limit is not None and (not clean_exit or self._output is None):
            raise self._limit
        if self.model is not None and type(exit_code) is int and exit_code > 0:
            raise OracleSessionFailed(f"Oracle CLI did not exit successfully (exit {exit_code})", whose="unclear")
        if not clean_exit:
            raise OracleProtocolError(f"Oracle CLI did not exit successfully (exit {exit_code})")
        if self.model is None:
            raise OracleProtocolError("Oracle CLI did not provide init")
        if self._output is None:
            raise OracleSessionFailed("Oracle CLI did not provide a structured result", whose="unclear")
        return OracleArtifact(self._output, tuple(self._research.receipts.values()), self.model, self._session, commands=self._commands.results())

    def _line(self) -> None:
        event = self._event()
        if event is BLANK:
            return
        if not isinstance(event, dict):
            raise OracleProtocolError("Unexpected oracle stream event")

        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "init":
            self._init(event)
            return
        if kind == "system" and self.model is None:
            # Newer CLIs emit UI notices (ui_invalidate) ahead of init; they are not work and carry nothing used.
            return
        if kind not in ("result", "rate_limit_event"):
            self._before_work = False
        session = self._session or self._limit_session
        if session is not None and event.get("session_id", session) != session:
            raise OracleProtocolError("Oracle stream changed session")
        if self._limit is None and (limit := _usage_limit(event)) is not None:
            observed_session = event.get("session_id")
            if "session_id" in event and (not isinstance(observed_session, str) or not observed_session):
                raise OracleProtocolError("Oracle usage report has an invalid session")
            self._limit, self._limit_session = limit, observed_session
        if self._limit is not None:
            self._limit.before_work = self._before_work
        if kind == "rate_limit_event":
            if windows := session_quota(event):
                self.quota, self.quota_at = windows, time()
            return
        if self.model is None:
            # The first provider call can hit its limit before the CLI reports init.
            if kind == "result" and event.get("is_error") is True and self._limit is not None:
                raise self._limit
            raise OracleProtocolError("Oracle event arrived before init")
        if kind == "result":
            try:
                self._result(event)
            except OraclePermissionDenied:
                raise
            except OracleProtocolError:
                if self._limit is not None:
                    raise self._limit from None
                raise
        elif kind in ("assistant", "user"):
            self._message(event, kind)
        elif kind == "tool_progress":
            self._require_tool(event.get("tool_name"))
        elif kind not in ("system", "tool_use_summary"):
            raise UnsupportedOracleEvent("Unsupported Claude stream event")
        elif str(event.get("subtype")).startswith("task_"):
            self._background = True

    def _init(self, event: dict) -> None:
        # Work left in the background (a helper, a command) wakes the session for another turn, each with its own init and
        # result in the one process: every init is held to the same terms, and the last result is the session's.
        model, tools = event.get("model"), event.get("tools")
        if not reports(self._routed, model):
            raise OracleProtocolError("Oracle init did not report the routed model")
        if (event.get("mcp_servers") != [] or event.get("permissionMode", self._default_reported_permission) != "dontAsk"
                or not isinstance(tools, list) or len(tools) != len(self._reported_tools)
                or any(not isinstance(tool, str) for tool in tools) or set(tools) != self._reported_tools):
            raise UnsupportedOracleEvent("Oracle init reported unexpected tools or permissions")
        session = event.get("session_id")
        if "session_id" in event and (not isinstance(session, str) or not session):
            raise OracleProtocolError("Oracle init reported an invalid session")
        known = self._session or self._limit_session
        if known is not None and session is not None and known != session:
            raise OracleProtocolError("Oracle stream changed session")
        self.model, self._session, self.terminal = model, session, False

    def _spent(self, event: dict, before: SessionUsage | None) -> list[int | None]:
        """Input, output, cache read and cache written tokens. `modelUsage` is the running total with the session's helpers in it, but a
        resumed conversation's also holds what its earlier processes spent, which is counted: then it is the sum of the turns' own `usage`, without helpers."""
        models = [as_object(value) for value in as_object(event.get("modelUsage")).values()]
        if models and not self._resumed:
            names = ("inputTokens", "outputTokens", "cacheReadInputTokens", "cacheCreationInputTokens")
            return [sum(_count(model.get(name)) or 0 for model in models) for name in names]
        tokens = as_object(event.get("usage"))
        now = [_count(tokens.get(name)) for name in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")]
        if before is None:
            return now
        earlier = (before.input_tokens, before.output_tokens, before.cache_read_tokens, before.cache_creation_tokens)
        return [value if past is None else past + (value or 0) for past, value in zip(earlier, now)]

    def _result(self, event: dict) -> None:
        # A result that then fails still spent what it reports.
        ok = event.get("subtype") == "success" and event.get("is_error", False) is False
        before = self.usage
        turns = _count(event.get("num_turns"))
        given, written, cache_read, cache_written = self._spent(event, before)
        self.usage = SessionUsage(
            self.model, given, written, cache_read, cache_written,  # ty: ignore[invalid-argument-type]
            turns if before is None or before.turns is None or turns is None else before.turns + turns, _count(event.get("duration_api_ms")), ok,
        )
        if event.get("terminal_reason") == "permission_denied":
            raise OraclePermissionDenied(PROVIDER)
        if event.get("subtype") == "error_max_turns":
            raise OracleTurnLimit("Oracle CLI stopped at its turn limit")
        text = event["result"] if isinstance(event.get("result"), str) else ""
        if event.get("subtype") == "error_max_structured_output_retries":
            raise OracleSessionFailed("Oracle CLI did not produce schema-valid output", said=text)
        if (failure := _api_error(event, text, self._synthetic, self._code)) is not None:
            raise failure
        # The list covers the entire turn. Infer a refusal only when nothing else explains its failure.
        denials = event.get("permission_denials")
        if (event.get("subtype") == "error_during_execution" and event.get("is_error") is True
                and event.get("terminal_reason") is None and self._limit is None
                and isinstance(denials, list) and any(as_object(item).get("tool_name") for item in denials)):
            raise OraclePermissionDenied(PROVIDER)
        if not ok:
            # The subtype is the CLI's own short kind of failure.
            subtype = event.get("subtype")
            kind = subtype if isinstance(subtype, str) else "no subtype"
            raise OracleProtocolError(f"Oracle CLI reported a failed result ({kind})")
        if self._refusals_due:
            raise OracleProtocolError(_unexpected(next(iter(self._refusals_due.values()))), whose="work")
        native = as_object(event.get("structured_output"))
        if not native and self._output is not None:
            return  # a later turn that only noted a finished background task: the result already given stands
        if native.keys() != {"output"} or not isinstance(native["output"], dict):
            raise OracleSessionFailed("Oracle CLI omitted the native structured result", said=text)
        try:
            output = compact_json(tidied(native["output"]))
        except (ValueError, RecursionError):
            raise OracleSessionFailed("Oracle CLI structured result was malformed or oversized") from None
        self._output, self.terminal = output, not self._background

    def _message(self, event: dict, kind: str) -> None:
        message = as_object(event.get("message"))
        self.terminal = False
        content = message.get("content")
        if kind == "assistant":
            own = message.get("model") == "<synthetic>"
            self.worked = self.worked or not own
            self._synthetic = "".join(str(as_object(item).get("text", "")) for item in content) if own and isinstance(content, list) else None
            self._code = event["error"] if own and isinstance(event.get("error"), str) else None
        if not isinstance(content, list):
            return
        for item in content:
            block = as_object(item)
            if kind == "assistant" and block.get("type") == "tool_use":
                self._tool_call(block)
            elif kind == "user" and block.get("type") == "tool_result":
                self._tool_answer(block)
        if message.get("role") != kind:
            return
        if event.get("parent_tool_use_id") is not None:
            # Nested tools are outside the oracle's allowlist and cannot mint receipts.
            return
        self._bash(content, kind, event)
        if kind == "assistant":
            self._transcript.add(content)
            self._research.calls(content)
        else:
            self._research.results(content, as_object(event.get("tool_use_result")), self._observed_at)

    def _bash(self, content: list, kind: str, event: dict) -> None:
        for item in content:
            block = as_object(item)
            if kind == "assistant" and block.get("type") == "tool_use" and block.get("name") == "Bash":
                call = as_object(block.get("input"))
                self._commands.start(block.get("id"), call.get("command"), eligible=call.get("run_in_background", False) is False)
            elif kind == "user" and block.get("type") == "tool_result":
                result = as_object(event.get("tool_use_result"))
                ok = (block.get("is_error") is False and result.get("interrupted") is False
                      and not result.get("backgroundTaskId") and not result.get("backgroundedByUser"))
                self._commands.end(block.get("tool_use_id"), ok)

    def _tool_call(self, block: dict) -> None:
        """A model can name a tool it was not given. The CLI runs nothing and tells it so, and the session goes on; only that
        answer clears the call (`_tool_answer`), so one the CLI ran, or left unanswered by the result, still fails the session."""
        name, identifier = block.get("name"), block.get("id")
        if name == "Agent" or as_object(block.get("input")).get("run_in_background") is True:
            self._background = True
        if isinstance(name, str) and name in self._native_tools:
            return
        if not isinstance(name, str) or not isinstance(identifier, str):
            raise OracleProtocolError(_unexpected(name), whose="work")
        self._refusals_due[identifier] = name

    def _tool_answer(self, block: dict) -> None:
        identifier, text = block.get("tool_use_id"), block.get("content")
        if not isinstance(identifier, str) or identifier not in self._refusals_due:
            return
        name = self._refusals_due.pop(identifier)
        if block.get("is_error") is not True or not isinstance(text, str) or not text.startswith(_NO_SUCH_TOOL):
            raise OracleProtocolError(_unexpected(name), whose="work")

    def _require_tool(self, name: object) -> None:
        if not isinstance(name, str) or name not in self._native_tools:
            raise OracleProtocolError(_unexpected(name), whose="work")
