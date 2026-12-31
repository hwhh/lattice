"""Response projections of the queue's dispatch wire contract."""

from datetime import date
import re
from typing import Annotated, Any, Literal

from pydantic import AfterValidator, BaseModel, BeforeValidator, ConfigDict, Field, ValidationError

from .skills import SkillName

type Stage = Literal["plan", "build", "verify", "merge", "answer"]
type IssueStage = Stage | Literal["close"]
type DiscoveryKind = Literal["blocker", "follow-up"]
type Nonempty = Annotated[str, Field(min_length=1)]


def _utc_datetime(value: str) -> str:
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9](?:\.[0-9]+)?Z", value):
        raise ValueError("expected a UTC datetime")
    day = value[:10]
    # ISO year zero follows the same Gregorian leap rules as 2000.
    date.fromisoformat("2000" + day[4:] if day.startswith("0000") else day)
    return value


def _integer(value: Any) -> Any:
    # JSON numbers have no distinct integer representation in the Zod contract.
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def _non_null(value: Any) -> Any:
    if value is None:
        raise ValueError("expected a value when present")
    return value


type UtcDatetime = Annotated[str, AfterValidator(_utc_datetime)]
type WireInteger = Annotated[int, BeforeValidator(_integer)]
type OptionalField[T] = Annotated[T | None, BeforeValidator(_non_null)]


def field_path(error: ValidationError) -> str:
    """Name the first offending field as a dotted path; never any input value."""
    location = error.errors(include_input=False, include_url=False, include_context=False)[0]["loc"]
    return ".".join(map(str, location)) or "request"


class Projection(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


StrictProjection = Projection


class Discovery(StrictProjection):
    sourceIssueId: str
    sourceIdentifier: str
    kind: DiscoveryKind


class RelatedIssue(Projection):
    id: Nonempty
    identifier: Nonempty


class EvidenceRow(Projection):
    criterion: str
    check: str
    result: str


class Issue(RelatedIssue):
    title: Nonempty
    description: str
    projectId: Nonempty
    origin: Literal["ordinary", "publication"] | None = None
    discoveryDepth: OptionalField[Annotated[WireInteger, Field(ge=0, le=2)]] = None
    discovery: OptionalField[Discovery] = None
    skill: OptionalField[SkillName] = None  # the skill the owner forced (executionSettings.skill)
    continuation: OptionalField[Nonempty] = None  # quoted facts from a completed conversation
    confirmedChange: OptionalField[bool] = None
    inheritedSkill: OptionalField[SkillName] = None  # the skill a Lattice-filed issue was filed carrying
    prerequisiteOf: OptionalField[RelatedIssue] = None  # the whole ask this issue, or the one it is part of, was filed to unblock
    publishFor: OptionalField[RelatedIssue] = None  # the finished ask this issue publishes, and the commit the owner's press approved
    publishHead: OptionalField[Nonempty] = None
    publishSource: OptionalField[Nonempty] = None  # original local delivery when this folder has several
    publishResume: OptionalField[Nonempty] = None  # verified before cancellation
    publishResumeBase: OptionalField[Nonempty] = None
    publishResumeEngine: OptionalField[Nonempty] = None
    publishPrevious: OptionalField[Nonempty] = None  # preceding delivery in this folder
    publishMerge: OptionalField[Nonempty] = None  # its squash on main, absent when kept locally
    publishLater: OptionalField[bool] = None  # a part of the same ask follows it, which waits for this one's merge to settle
    publishEvidence: OptionalField[list[EvidenceRow]] = None  # the verifier's rows for publishHead; none where no verify checked that commit
    stage: Stage


class Ancestor(RelatedIssue):
    stage: IssueStage | None


class Child(RelatedIssue):
    title: Nonempty
    status: Nonempty


class Workflow(RelatedIssue):
    title: str
    brief: str
    recent: list[dict[str, str]]
    parts: int
    done: int


class Job(Projection):
    workflow: OptionalField[Workflow] = None
    issue: Issue
    ancestors: list[Ancestor]
    children: list[Child]


class Claim(Projection):
    id: Nonempty
    agent: Nonempty
    token: Nonempty = Field(repr=False)
    leaseExpiresAt: UtcDatetime


class ClaimResponse(StrictProjection):
    job: Job | None
    claim: Claim | None
    summary: Any


class HeartbeatResponse(StrictProjection):
    claimId: Nonempty
    leaseExpiresAt: UtcDatetime


class OutcomeIssue(RelatedIssue):
    status: Nonempty
    stage: IssueStage | None


class DiscoveryTarget(StrictProjection):
    ordinal: Annotated[WireInteger, Field(ge=0, le=3)]
    targetIssueId: Nonempty
    targetIdentifier: Nonempty
    kind: DiscoveryKind
    created: bool


class SettlementResponse(StrictProjection):
    replayed: bool
    issue: OutcomeIssue
    targets: OptionalField[Annotated[list[DiscoveryTarget], Field(min_length=1, max_length=4)]] = None
