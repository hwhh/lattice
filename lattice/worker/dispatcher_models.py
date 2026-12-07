"""Closed wire vocabulary for dispatcher reports."""

import re
from typing import Annotated, Literal

from pydantic import AfterValidator, Field, model_validator

from .queue_models import OptionalField, Stage, StrictProjection, WireInteger, _utc_datetime

type DispatcherState = Literal["idle", "running", "usage-hold", "paused", "stopped"]
type DispatcherPhase = Literal[
    "claim", "usage-check", "prelaunch", "fetch", "worktree", "oracle", "agent", "gates",
    "ci-wait", "pr-ready", "merge", "main-ci", "teardown",
]
CODE_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,63}$"
Code = Annotated[str, Field(pattern=CODE_PATTERN)]
Id = Annotated[str, Field(pattern=r"^[A-Za-z0-9-]{1,64}$")]
Agent = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")]


def _milliseconds(value: str) -> str:
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z", value):
        raise ValueError("Expected a UTC timestamp at millisecond precision")
    return _utc_datetime(value)


class DispatcherCurrent(StrictProjection):
    claimId: Id
    issueId: Id
    stage: Stage
    phase: DispatcherPhase


class DispatcherUsage(StrictProjection):
    remainingPercent: Annotated[float, Field(ge=0, le=100)]


class DispatcherReport(StrictProjection):
    agent: Agent
    state: DispatcherState
    intervalSeconds: Annotated[WireInteger, Field(ge=15, le=600)]
    reason: OptionalField[Code] = None
    holdUntil: OptionalField[Annotated[str, AfterValidator(_milliseconds)]] = None
    usage: OptionalField[DispatcherUsage] = None
    current: OptionalField[DispatcherCurrent] = None
    push: OptionalField[bool] = None

    @model_validator(mode="after")
    def validate_stopped(self):
        if self.state == "idle" and self.reason == "stopped":
            raise ValueError("reason stopped is reserved for state stopped")
        return self

