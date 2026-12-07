"""Store only typed, bounded telemetry on the matching live stage claim."""

import json
import re
from typing import Annotated, Literal, get_args

from pydantic import Field, ValidationError, ValidationInfo, field_validator, model_validator

from ..domain.scrub import scrub
from ..worker.dispatcher_models import DispatcherPhase
from ..worker.queue_models import OptionalField, Stage, StrictProjection, WireInteger, field_path
from ..worker.telemetry_models import TRANSCRIPT_CHARS, TRANSCRIPT_ROWS, TRANSCRIPT_TEXT, Count, SessionAttrs
from .errors import DomainError, invalid_field
from .queue import DispatchConfig, QueueScope, _assert_scoped_live, find_scoped_claim
from .workflow import Context, write

_MAX_SPANS_PER_CLAIM = 2000
type SpanId = Annotated[str, Field(pattern=r"^[a-z0-9]{1,64}$")]
type Offset = Annotated[WireInteger, Field(ge=0, le=86_400_000)]
type Program = Literal[
    "pnpm", "npm", "npx", "node", "tsx", "vitest", "tsc", "eslint", "next", "git", "gh", "rg", "grep",
    "find", "ls", "cat", "sed", "awk", "head", "tail", "wc", "jq", "diff", "python3", "make", "curl",
    "mkdir", "rm", "mv", "cp", "echo", "sleep", "agent-wait", "pr-ready", "other",
]
PROGRAMS = get_args(Program.__value__)
_PATH = re.compile(r"[A-Za-z0-9._@+-]+(/[A-Za-z0-9._@+-]+)*")
_GLOB = re.compile(r"[A-Za-z0-9._@+*?{},-]+(/[A-Za-z0-9._@+*?{},-]+)*")
_DETAIL_SHAPES = {"Read": (_PATH, 300), "Edit": (_PATH, 300), "Write": (_PATH, 300), "Grep": (_PATH, 300), "Glob": (_GLOB, 120)}


def detail_allowed(tool: str, text: str) -> bool:
    """Whether `text` is an allowed one-line detail of a Claude tool call: a repo-relative path (a glob for Glob) or, for Bash,
    a listed program name. An allowlist: anything else, such as a command line or an absolute path, is not."""
    if not text:
        return True
    if tool == "Bash":
        return text in PROGRAMS
    shape, limit = _DETAIL_SHAPES.get(tool, (None, 0))
    return shape is not None and len(text) <= limit and shape.fullmatch(text) is not None and ".." not in text and "." not in text.split("/")


class _Span(StrictProjection):
    spanId: SpanId
    startMs: Offset
    endMs: OptionalField[Offset] = None
    status: Literal["open", "ok", "error", "interrupted"]

    @model_validator(mode="after")
    def interval(self):
        if ((self.status == "open") != (self.endMs is None)
                or self.endMs is not None and self.endMs < self.startMs):
            raise ValueError("Invalid span interval")
        return self


class RunSpan(_Span):
    kind: Literal["run"]
    name: Stage


class _ChildSpan(_Span):
    parentId: SpanId


class PhaseSpan(_ChildSpan):
    kind: Literal["phase"]
    name: DispatcherPhase


class TranscriptRow(StrictProjection):
    kind: Literal["assistant", "truncated"]
    tool: OptionalField[Annotated[str, Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,63}$")]] = None
    text: Annotated[str, Field(max_length=TRANSCRIPT_TEXT)]

    @field_validator("text")
    @classmethod
    def tool_call_carries_its_detail_only(cls, text: str, info: ValidationInfo):
        tool = info.data.get("tool")
        if tool is not None and not detail_allowed(tool, text):
            raise ValueError("A tool call carries its name and an allowed detail only")
        return text

    @model_validator(mode="after")
    def tool_call_is_assistant(self):
        if self.tool is not None and self.kind != "assistant":
            raise ValueError("A tool call is an assistant row")
        return self


class SessionSpan(_ChildSpan):
    kind: Literal["session"]
    name: Literal["worker", "scope", "planner", "critic", "oracle"]
    inputTokens: OptionalField[Count] = None
    outputTokens: OptionalField[Count] = None
    cacheReadTokens: OptionalField[Count] = None
    cacheCreationTokens: OptionalField[Count] = None
    attrs: OptionalField[SessionAttrs] = None
    transcript: OptionalField[Annotated[list[TranscriptRow], Field(max_length=TRANSCRIPT_ROWS + 1)]] = None

    @field_validator("transcript")
    @classmethod
    def truncated_is_last(cls, rows: list[TranscriptRow] | None):
        if rows is not None and any(row.kind == "truncated" for row in rows[:-1]):
            raise ValueError("Only the last transcript row may be truncated")
        kept = [row for row in rows or [] if row.kind != "truncated"]
        if len(kept) > TRANSCRIPT_ROWS or sum(len(row.text) for row in kept) > TRANSCRIPT_CHARS:
            raise ValueError("A transcript holds at most 200 rows and 60,000 characters of text")
        return rows


class GateSpan(_ChildSpan):
    kind: Literal["gate"]
    name: Literal["admission", "parse", "threads", "full-ci"]


class ToolSpan(_ChildSpan):
    kind: Literal["tool"]
    name: Literal["Bash", "Read", "Edit", "Write", "Grep", "Glob", "StructuredOutput", "command", "other"]
    program: OptionalField[Program] = None

    @model_validator(mode="after")
    def program_presence(self):
        if (self.name in ("Bash", "command")) != (self.program is not None):
            raise ValueError("Invalid tool program")
        return self


type Span = Annotated[RunSpan | PhaseSpan | SessionSpan | GateSpan | ToolSpan, Field(discriminator="kind")]


class TelemetryBatch(StrictProjection):
    token: Annotated[str, Field(min_length=1, repr=False)]
    final: OptionalField[bool] = None
    spans: Annotated[list[Span], Field(min_length=1, max_length=200)]

    @field_validator("spans")
    @classmethod
    def batch_shape(cls, spans: list[Span], info: ValidationInfo):
        if len({span.spanId for span in spans}) != len(spans):
            raise ValueError("Duplicate span IDs")
        if bool(info.data.get("final")) != any(span.kind == "run" and span.status != "open" for span in spans):
            raise ValueError("Only a final batch closes the run")
        return spans


def span_path(at: int, span: Span, key: str = "") -> str:
    """Spell a span field as pydantic does for a tagged union, so every refusal names it the same way."""
    return ".".join(filter(None, ("spans", str(at), span.kind, key)))


def telemetry_input(value: object) -> TelemetryBatch:
    try:
        batch = TelemetryBatch.model_validate(value)
    except ValidationError as error:
        # An unknown key's name is the sender's text: name the object that holds it, not the key.
        first = error.errors(include_input=False, include_url=False, include_context=False)[0]
        if first["type"] == "extra_forbidden":
            raise invalid_field("telemetry batch", ".".join(map(str, first["loc"][:-1])) or "request",
                                "has an unknown field") from None
        raise invalid_field("telemetry batch", field_path(error)) from None
    for at, span in enumerate(batch.spans):
        names: dict[str, str | None] = {"spanId": span.spanId}
        if span.kind != "run":
            names["parentId"] = span.parentId
        if span.kind == "session" and span.attrs is not None:
            names |= {f"attrs.{key}": getattr(span.attrs, key) for key in ("model", "subtype")}
        if span.kind == "session":
            for row_at, row in enumerate(span.transcript or ()):
                names |= {f"transcript.{row_at}.text": row.text, f"transcript.{row_at}.tool": row.tool}
        for key, name in names.items():
            if name is not None and (batch.token in name or scrub(name) != name):
                raise invalid_field("telemetry batch", span_path(at, span, key), "must not carry a credential")
    return batch


_PARENTS = {
    "phase": ("run", ()),
    "session": ("phase", ("agent", "oracle")),
    "gate": ("phase", ("agent", "gates")),
    "tool": ("session", ()),
}

_UPSERT = """
    INSERT INTO run_spans (claim_id, span_id, parent_id, kind, name, program, start_ms, end_ms, status,
                           input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens, attrs)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ON CONFLICT (claim_id, span_id) DO UPDATE SET
        end_ms = excluded.end_ms, status = excluded.status, input_tokens = excluded.input_tokens,
        output_tokens = excluded.output_tokens, cache_read_tokens = excluded.cache_read_tokens,
        cache_creation_tokens = excluded.cache_creation_tokens, attrs = excluded.attrs
    WHERE run_spans.status = 'open'
"""


_TRANSCRIPT = "INSERT INTO session_transcript (claim_id, session_id, seq, kind, text, tool) VALUES (?, ?, ?, ?, ?, ?)"


def _params(claim_id: str, span: Span) -> tuple:
    session = span if span.kind == "session" else None
    attrs = session.attrs.model_dump(exclude_unset=True) if session and session.attrs is not None else {}
    return (
        claim_id, span.spanId, None if span.kind == "run" else span.parentId, span.kind, span.name,
        span.program if span.kind == "tool" else None, span.startMs, span.endMs, span.status,
        session.inputTokens if session else None, session.outputTokens if session else None,
        session.cacheReadTokens if session else None, session.cacheCreationTokens if session else None,
        json.dumps(attrs, separators=(",", ":")),
    )


def _transcript_tail(tx: Context, claim_id: str, at: int, span: SessionSpan) -> list[tuple]:
    """The rows of a session's whole transcript not yet stored; nothing for a replay, a refusal for a list that disagrees."""
    sent = [(row.kind, row.text, row.tool) for row in span.transcript or ()]
    stored = [tuple(row) for row in tx.db.execute(
        "SELECT kind, text, tool FROM session_transcript WHERE claim_id = ? AND session_id = ? ORDER BY seq",
        (claim_id, span.spanId),
    )]
    shared = min(len(stored), len(sent))
    if stored[:shared] != sent[:shared]:
        raise invalid_field("telemetry batch", span_path(at, span, "transcript"), "must continue the stored rows")
    return [(claim_id, span.spanId, seq, *row) for seq, row in enumerate(sent[shared:], shared + 1)]


def record_telemetry(ctx: Context, config: DispatchConfig, scope: QueueScope, ref: str, batch: TelemetryBatch) -> None:
    def record(tx: Context) -> None:
        claim, _ = find_scoped_claim(tx, config, scope, ref, batch.token)
        _assert_scoped_live(tx, claim)
        claim_id = claim["id"]
        stored = {span_id: (parent, kind, name, start, status) for span_id, parent, kind, name, start, status in tx.db.execute(
            """SELECT span_id, parent_id, kind, name, start_ms, status FROM run_spans
               WHERE claim_id = ? LIMIT ?""", (claim_id, _MAX_SPANS_PER_CLAIM + 1),
        )}
        added = [span for span in batch.spans if span.spanId not in stored]
        if len(stored) + len(added) > _MAX_SPANS_PER_CLAIM:
            raise DomainError(400, "span_limit", f"A claim holds at most {_MAX_SPANS_PER_CLAIM} spans")

        known = {span_id: (row[1], row[2]) for span_id, row in stored.items()}
        known.update((span.spanId, (span.kind, span.name)) for span in added)
        if sum(kind == "run" for kind, _ in known.values()) > 1:
            raise invalid_field("telemetry batch", "spans", "holds a second run span for the claim")

        for at, span in enumerate(batch.spans):
            parent_id = None if span.kind == "run" else span.parentId
            prior = stored.get(span.spanId)
            if prior and (prior[:3] != (parent_id, span.kind, span.name)
                          or prior[4] == "open" and prior[3] != span.startMs):
                raise invalid_field("telemetry batch", span_path(at, span), "cannot change an existing span")
            if span.kind == "run":
                if span.name != claim["stage"]:
                    raise invalid_field("telemetry batch", span_path(at, span, "name"), "must match the claim stage")
                continue
            parent = known.get(parent_id)
            parent_kind, parent_names = _PARENTS[span.kind]
            if parent is None or parent[0] != parent_kind or (parent_names and parent[1] not in parent_names):
                raise invalid_field("telemetry batch", span_path(at, span, "parentId"), "is not a valid parent")
        tails = [
            row for at, span in enumerate(batch.spans) if span.kind == "session" and span.transcript
            if (prior := stored.get(span.spanId)) is None or prior[4] == "open"
            for row in _transcript_tail(tx, claim_id, at, span)
        ]
        tx.db.executemany(_UPSERT, (_params(claim_id, span) for span in batch.spans))
        tx.db.executemany(_TRANSCRIPT, tails)

    write(ctx, record)
