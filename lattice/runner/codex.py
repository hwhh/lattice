"""The Codex CLI as a session provider: its argv and event stream."""

import json
import os
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import best_match

from lattice.domain.scrub import scrub
from lattice.domain.summary import tidied
from lattice.worker.oracle import (
    BLANK, InvalidOracleOutput, LineStream, NativeContinuation, OracleArtifact, OraclePermissionDenied, OracleProtocolError, OracleSessionFailed,
    OracleUsageLimit, SessionUsage, UnsupportedOracleEvent,
)
from lattice.runner.claude import absolute_path, as_object, compact_json
from lattice.worker.fault import cli_error, permission_denied
from lattice.worker.routing import Route

from .policy import CODEX
from .rundir import Run
from .receipts import Commands, codex_command

_COMBINERS = ("oneOf", "anyOf", "allOf")
_NULL = {"type": "null"}
PROVIDER = CODEX
USAGE_LIMIT = "hit your usage limit"
_ERROR_CHARS = 300
_ITEM_EVENTS = ("item.started", "item.updated", "item.completed")
_EVENTS = ("thread.started", "turn.started", "error", *_ITEM_EVENTS, "turn.failed", "turn.completed")
_ITEMS = frozenset((
    "agent_message", "reasoning", "command_execution", "file_change", "tool_call", "mcp_tool_call", "collab_tool_call", "web_search", "todo_list", "error",
))


def _bounded_error(message: str) -> str:
    """Single-line, scrubbed, bounded error message from an external CLI event."""
    cleaned = "".join(ch if ch.isprintable() else " " for ch in scrub(message))
    line = " ".join(cleaned.split())
    return line if len(line) <= _ERROR_CHARS else f"{line[: _ERROR_CHARS - 1]}…"


def codex_argv(
    executable: Path, route: Route, run: Run, work_dirs: tuple[Path, ...], continuation: NativeContinuation | None = None,
) -> tuple[str, ...]:
    mode = ("--ephemeral",) if continuation is None else ()
    session = ()
    if continuation is not None and continuation.resume:
        mode, session = ("resume",), ("--", continuation.key)
    # An empty decision or multi-repo checkout has no Git root. --add-dir belongs to exec, before resume.
    container = () if os.path.lexists(run.repo / ".git") else ("--skip-git-repo-check",)
    return (
        absolute_path(executable), "exec",
        *(arg for directory in work_dirs for arg in ("--add-dir", absolute_path(directory))),
        *mode, *container, "--json", "-m", route.model, "-c", f"model_reasoning_effort={json.dumps(route.effort)}",
        "--output-schema", absolute_path(run.settings), *session, "-",
    )


def _kind(values: list) -> str:
    kinds = {"boolean" if type(v) is bool else "integer" if type(v) is int else "number" if type(v) is float
             else "string" if type(v) is str else "" for v in values}
    if len(kinds) != 1 or "" in kinds:
        raise OracleProtocolError(f"Codex needs one type for the values {values}")
    return kinds.pop()


def _nullable(schema: dict) -> dict:
    if "null" in schema.get("type", ()) or _NULL in schema.get("anyOf", ()):
        return schema
    return {**schema, "anyOf": [*schema["anyOf"], _NULL]} if "anyOf" in schema else {"anyOf": [schema, _NULL]}


def _union(schemas: list[dict]) -> dict:
    """One schema that admits every one of `schemas`: equal ones collapse, enums of one name join, the rest are an anyOf."""
    distinct = [s for i, s in enumerate(schemas) if s not in schemas[:i]]
    if len(distinct) == 1:
        return distinct[0]
    if all("enum" in s and set(s) <= {"type", "enum", "description"} for s in distinct):
        values = list(dict.fromkeys(v for s in distinct for v in s["enum"]))
        return {**distinct[0], "type": _kind(values), "enum": values}
    return {"anyOf": [b for s in distinct for b in s.get("anyOf", [s])]}


def _object(schema: dict) -> dict:
    """Own properties win over a combiner's branches, which only narrow them; a property only the branches name is the
    union of theirs. A property is required when the object's own `required` lists it or every branch requires it, otherwise
    it may be null."""
    own = {k: v for k, v in schema.items() if k not in _COMBINERS}
    branches = [b for key in _COMBINERS for sub in schema.get(key, ()) for b in _branches(sub)]
    if own.get("type", "object") != "object" or any(b.get("type") != "object" for b in branches):
        raise OracleProtocolError("Codex needs an object schema, or branches that are")
    if "type" not in own and not branches:
        raise OracleProtocolError("Codex needs an object schema")
    properties = {}
    for name in dict.fromkeys((*own.get("properties", ()), *(n for b in branches for n in b.get("properties", ())))):
        found = ([own["properties"][name]] if name in own.get("properties", {})
                 else [b["properties"][name] for b in branches if name in b.get("properties", {})])
        merged = _union([_strict(s) for s in found])
        needed = name in own.get("required", ()) or (branches and all(name in b.get("required", ()) for b in branches))
        properties[name] = merged if needed else _nullable(merged)
    described = {"description": schema["description"]} if "description" in schema else {}
    return {"type": "object", **described, "properties": properties, "required": list(properties),
            "additionalProperties": False}


def _branches(schema: dict) -> list[dict]:
    """The combiner-free schemas a schema is made of."""
    if not any(key in schema for key in _COMBINERS):
        return [schema]
    own = {k: v for k, v in schema.items() if k not in _COMBINERS}
    return [*([own] if "properties" in own else []),
            *(b for key in _COMBINERS for sub in schema.get(key, ()) for b in _branches(sub))]


def _strict(schema: dict, top: bool = False) -> dict:
    if top or schema.get("type") == "object" or "properties" in schema:
        return _object(schema)
    if "anyOf" in schema or "oneOf" in schema:
        return {"anyOf": [_strict(b) for b in (*schema.get("anyOf", ()), *schema.get("oneOf", ()))]}
    if "allOf" in schema:
        raise OracleProtocolError("Codex cannot take an allOf outside an object")
    values = [schema["const"]] if "const" in schema else schema.get("enum")
    described = {"description": schema["description"]} if "description" in schema else {}
    if "type" in schema:
        kind = schema["type"]
    elif values:
        kind = _kind(values)
    elif set(schema) == {"description"}:
        kind = "string"  # a value that only says what it is: text
    else:
        raise OracleProtocolError(f"Codex needs a type for {sorted(schema)}")
    out = {"type": kind, **described, **({"enum": values} if values else {})}
    if kind == "array":
        # An array schema without `items` (`maxItems: 0`, or only `contains`) takes text.
        out["items"] = _strict(schema["items"]) if "items" in schema else {"type": "string"}
    return out


def strict_schema(schema: dict) -> dict:
    """The transport copy Codex's `--output-schema` accepts (an object at the root, every property required, no extra
    keys, an optional one nullable, no keyword outside an allowlist). Constraints it drops (conditional rules, bounds) are
    not enforced by Codex: `CodexStream` checks every answer against the original schema, as Claude's CLI does."""
    return _strict(schema, top=True)


def nullable_keys(schema: object) -> frozenset[str]:
    """The properties the original schema itself lets be null: a `null` there is an answer, elsewhere it means absent."""
    if isinstance(schema, list):
        return frozenset(k for item in schema for k in nullable_keys(item))
    if not isinstance(schema, dict):
        return frozenset()
    own = {name for name, sub in schema.get("properties", {}).items()
           if isinstance(sub, dict) and "null" in sub.get("type", ())}
    return frozenset(own | {k for value in schema.values() for k in nullable_keys(value)})


def _pruned(value: Any, keep: frozenset[str]) -> Any:
    if isinstance(value, list):
        return [_pruned(item, keep) for item in value]
    if not isinstance(value, dict):
        return value
    return {k: _pruned(v, keep) for k, v in value.items() if v is not None or k in keep}


def _count(value: object) -> int | None:
    """A count telemetry accepts: an integer from 0 to 2**53 - 1."""
    return value if type(value) is int and 0 <= value < 2**53 else None


class CodexStream(LineStream):
    """Decode `codex exec --json` for one fresh attempt; only turn.completed, a clean exit and a JSON object as the
    last agent message yield an artifact. The strict copy made optional keys nullable: a null there is dropped, so the
    answer has the shape a Claude session's has, and it must satisfy the original schema (`InvalidOracleOutput`
    otherwise: a failed session, and a stage's plain retry, for the model contradicted itself and nothing is broken). The usage limit is recognised by its message: Codex sends no code."""

    def __init__(self, model: str, schema: dict, *, empty: bool = False) -> None:
        super().__init__()
        self._commands = Commands()
        self._empty = empty
        self._model = model
        self._nullable = nullable_keys(schema)
        self._validator = Draft202012Validator(schema)
        self._begun = False
        self._thread_id: str | None = None
        self._ended = False
        self._message: str | None = None
        self._limit: OracleUsageLimit | None = None
        self._error: str | None = None
        self._turn_error: str | None = None

    def finish(self, exit_code: int | None) -> OracleArtifact:
        if self._closed:
            raise OracleProtocolError("Oracle stream is already closed")
        self._closed = True
        if self._pending:
            self._line()
        clean_exit = type(exit_code) is int and exit_code == 0
        if self._limit is not None and (not clean_exit or self._output is None):
            raise self._limit
        failure = self._turn_error or self._error
        detail = f": {failure}" if failure else ""
        whose = cli_error(failure or "")
        if not clean_exit:
            if self._begun and not self._error and type(exit_code) is int and exit_code > 0:
                raise OracleSessionFailed(f"Codex did not exit successfully{detail}", whose=whose)
            raise OracleProtocolError(f"Codex did not exit successfully{detail}", whose=whose)
        if self._output is not None:
            return OracleArtifact(self._output, (), self._model, native_session_id=self._thread_id, commands=self._commands.results())
        if self._begun and not self._ended and not self._error:
            raise OracleSessionFailed("Codex did not provide a completed turn with structured output", whose="unclear")
        raise OracleProtocolError(f"Codex did not complete its turn{detail}", whose=whose)

    def _error_message(self, raw: object) -> str | None:
        return _bounded_error(raw) if isinstance(raw, str) and raw.strip() else None

    def _turn_failed(self, event: dict) -> None:
        self._ended = True
        message = as_object(event.get("error")).get("message")
        if not isinstance(message, str) or not message.strip():
            raise OracleProtocolError("Codex failed turn did not report an error")
        if permission_denied(message):
            raise OraclePermissionDenied(PROVIDER)
        self._turn_error = _bounded_error(message)
        if USAGE_LIMIT in message:
            self._limit = OracleUsageLimit()

    def _event_kind(self, event: dict) -> str:
        kind = event.get("type")
        if not isinstance(kind, str) or not kind.strip():
            raise OracleProtocolError("Malformed Codex stream event")
        if kind not in _EVENTS:
            raise UnsupportedOracleEvent("Unsupported Codex stream event")
        if self._ended or (kind == "thread.started" and self._begun):
            raise OracleProtocolError("Unexpected Codex stream event order")
        if kind != "thread.started" and not self._begun:
            raise OracleProtocolError("Codex event arrived before thread.started")
        return kind

    def _line(self) -> None:
        event = self._event()
        if event is BLANK:
            return
        event = as_object(event)
        kind = self._event_kind(event)
        if kind == "thread.started":
            self._begun = True
            thread_id = event.get("thread_id")
            self._thread_id = thread_id if isinstance(thread_id, str) else None
            self.model = self._model  # thread.started has no model field: the routed one
        elif kind == "turn.started":
            pass
        elif kind == "error":
            self._error = self._error or self._error_message(event.get("message"))
        elif kind in _ITEM_EVENTS:
            self._item(event, kind)
        elif kind == "turn.failed":
            self._turn_failed(event)
        elif kind == "turn.completed":
            self._completed(event)
            self.terminal = True

    def _item(self, event: dict, kind: str) -> None:
        item = as_object(event.get("item"))
        name = item.get("type")
        if not isinstance(name, str) or name not in _ITEMS:
            raise UnsupportedOracleEvent("Unsupported Codex item type")
        if self._empty and name not in ("agent_message", "reasoning", "error"):
            raise OracleProtocolError("A Codex decision reported a tool call", whose="work")
        self.worked = self.worked or name != "error"
        if name == "command_execution" and event.get("parent_tool_use_id") is None:
            command = codex_command(item.get("command"))
            if kind == "item.started":
                self._commands.start(item.get("id"), command)
            elif kind == "item.completed":
                code = item.get("exit_code")
                ok = item.get("status") == "completed" and type(code) is int and code == 0
                self._commands.end(item.get("id"), ok, command if command is not None else "")
        if kind == "item.completed" and name == "agent_message":
            self._message = item.get("text") if isinstance(item.get("text"), str) else None

    def _completed(self, event: dict) -> None:
        self._ended = True
        tokens = as_object(event.get("usage"))
        counts = [_count(tokens.get(key)) for key in ("input_tokens", "output_tokens", "cached_input_tokens")]
        written = _count(tokens.get("cache_write_input_tokens", 0))  # codex 0.171 may omit it
        # A malformed cache write is stored as NULL like an omitted one and keeps the other counts: the ask budget sums input and
        # output, and losing that spend is worse than understating one bad cache-write count.
        self.usage = SessionUsage(self._model, counts[0], counts[1], counts[2], written, None, None, True)
        try:
            answer = json.loads(self._message) if self._message is not None else None
            answer = tidied(_pruned(answer, self._nullable)) if isinstance(answer, dict) else None
        except (ValueError, RecursionError):
            answer = None
        if answer is None:
            raise OracleSessionFailed("Codex's last message is not a JSON object", said=self._message or "")
        broken = best_match(self._validator.iter_errors(answer))
        if broken is not None:
            # The validator's message and instance path can include arbitrary model output.
            where = "/".join(map(str, broken.absolute_schema_path))
            raise InvalidOracleOutput(f"Codex's answer breaks its schema at /{where[:200]}")
        try:
            self._output = compact_json(answer)
        except (ValueError, RecursionError):  # a lone surrogate escape cannot be written as UTF-8
            raise OracleSessionFailed("Codex's answer cannot be written as JSON") from None
