"""Validated worker telemetry attributes shared by ingestion and trace readers."""

from typing import Annotated, Literal

from pydantic import Field

from .dispatcher_models import Code
from .queue_models import OptionalField, StrictProjection, WireInteger

# What a session transcript may hold: the stream stops at these, and the telemetry batch refuses anything past them.
TRANSCRIPT_ROWS, TRANSCRIPT_TEXT, TRANSCRIPT_CHARS = 200, 2000, 60_000

type Count = Annotated[WireInteger, Field(ge=0, le=2**53 - 1)]


class SessionAttrs(StrictProjection):
    model: OptionalField[Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")]] = None
    attempt: OptionalField[Annotated[WireInteger, Field(ge=1, le=2)]] = None
    family: OptionalField[Literal["claude", "codex"]] = None
    mode: OptionalField[Literal["fresh", "resume", "fallback"]] = None
    turns: OptionalField[Count] = None
    apiRetries: OptionalField[Count] = None
    subtype: OptionalField[Code] = None
    durationApiMs: OptionalField[Count] = None
    refused: OptionalField[dict[Literal["claude", "codex", "antigravity"], Annotated[str, Field(max_length=200)]]] = None
    toolsDropped: OptionalField[Count] = None
    commands: OptionalField[Count] = None
