"""The one result a stage returns to the tick, and the shape every stage has."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from lattice.domain.goal import pinned_goal
from lattice.domain.timeline import ScopePolicy
from lattice.state.assignments import Landed, LeafAssignment, NativeCompletion
from lattice.state.park import tabled
from lattice.worker.oracle import Session
from lattice.worker.queue_models import IssueStage, Job
from lattice.worker.queue_models import Stage as StageName
from lattice.worker.scope import Scope, carried_goal, carried_scope, latest_scope, parse_scope, with_cases


@dataclass(frozen=True, slots=True)
class Advance:
    next_stage: IssueStage
    reason: str
    result: Any
    # Only with next stage close: the plan's blocks as the issue's children, {"children": [...], "edges": [...]}.
    publication: Mapping[str, Any] | None = None
    # Context entries the claim leaves for later runs, written before the completion; the queue's own validator may refuse one.
    entries: Sequence[Mapping[str, Any]] = ()
    native: NativeCompletion | None = None


@dataclass(frozen=True, slots=True)
class Done:
    reason: str
    result: Any
    # Only from an answer: a mixed ask's change, {"change": {"title": ..., "description": ...}}, filed when the answer settles.
    publication: Mapping[str, Any] | None = None


# The slot pause a failed run can count toward (the journal's pause reason).
INFRA_STREAK = "infra-streak"


@dataclass(frozen=True, slots=True)
class Retry:
    """A failed run. It counts toward the issue's run cap; with `pause` it also strikes the slot toward that pause."""

    reason: str
    pause: str | None = None
    # What the session said, kept beside the reason: wording differs run to run, so it is never part of the failure's identity.
    detail: str = ""
    # With `detail`: the provider of the session that said it, recorded with the retry.
    provider: str = ""
    # What the settled claim's result holds for this retry, which a plain retry otherwise stores nothing of: bounded by `_bounded`.
    record: Mapping[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class Usage:
    """The provider's usage window is spent, until `until` (epoch seconds) when the CLI said so: the claim is released with no strike and
    the issue returns to todo."""

    until: float | None = None


@dataclass(frozen=True, slots=True)
class Held:
    """Release without a strike or a usage cooldown. Keep the existing stop unless a new pause is requested."""

    reason: str
    pause: str | None = None


@dataclass(frozen=True, slots=True)
class Park:
    code: str
    reason: str
    questions: Sequence[Mapping[str, Any]]
    # The queue's oracle verdict on the questions: `answered` releases the park to todo with the answers, `unknown` keeps it for the owner.
    oracle: Mapping[str, Any] | None = None
    # Stored beside the questions: `{"resume": ...}`, the reviewed candidate a plan park keeps.
    record: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        tabled(self.code)


@dataclass(frozen=True, slots=True)
class Closed:
    """Recovery is spent. `why` is the short reason the claim is released with, `reply` what the owner reads: what was tried and why
    Lattice stopped. A whole ask that no other work waits for closes as failed, so nothing waits on the owner, who may follow up to try
    again. A part of an ask, or a prerequisite other work needs, is left stuck instead (`giving_up`). A stopped publish part and a repair
    close; so does a prerequisite Lattice refuses when only the builds that reported it wait for it."""

    why: str
    reply: str


@dataclass(frozen=True, slots=True)
class Blocked:
    """The session reported a missing prerequisite. The queue files an evidenced blocker as a new issue that the claimed
    issue waits on; with none evidenced, it parks the claimed issue for the owner."""

    reason: str
    discovered: Sequence[Mapping[str, Any]]
    result: Any


@dataclass(frozen=True, slots=True)
class Repair:
    """A live check found the merged change broken: the queue files one change that repairs it, makes the ask wait on it and
    checks again once it is done. `listed` are the admitted findings that fit and `omitted` how many did not; `reply` is what the
    check found, in words for the owner."""

    listed: Sequence[str]
    omitted: int
    reply: str
    audit: bool = False
    check: Mapping[str, Any] | None = None


class TurnLimit(Exception):
    """A session stopped at its turn limit, `limit` turns."""

    def __init__(self, limit: int) -> None:
        super().__init__(limit)
        self.limit = limit


type Outcome = Advance | Done | Retry | Usage | Held | Park | Blocked | Closed | Repair

type Audit = Callable[[Attempt, str, Scope], Awaitable[list[str] | Retry | Park | Held]]

REPLY_PAUSE = 10  # seconds between asks to land while the owner waits for a reply


async def _no_landing() -> bool:
    raise RuntimeError("this attempt was given no landing gate")


@dataclass(frozen=True, slots=True)
class Attempt:
    """What a stage needs for one claim."""

    job: Job
    request_id: str
    state: Path
    claim_id: str
    runs: tuple[Mapping[str, Any], ...]
    context: tuple[Mapping[str, Any], ...] = ()
    # The claimed issue's pictures and its ancestors', root first: (stored content type, bytes).
    pictures: tuple[tuple[str, bytes], ...] = ()
    sessions: list[Session] = field(default_factory=list)
    assignment: LeafAssignment | None = None
    landed: tuple[Landed, ...] = ()  # deliveries by the issue's parts and repairs, including a repair that split
    repair_of: str | None = None  # a verify's: the title of the issue whose failed live check filed this issue or an ancestor as its repair
    scope_policy: ScopePolicy = field(default_factory=ScopePolicy)
    # Called by a merge stage right before its point of no return (`lattice.state.landing.begin_landing`): True marks the claim landing,
    # False is not yet, while the owner waits for a reply whose change may stop the merge; a claim no longer live raises Fenced.
    begin_landing: Callable[[], Awaitable[bool]] = _no_landing

    audit: Audit | None = None
    budget_warning: str | None = None

    async def land(self) -> None:
        """Wait until the claim may land and is marked landing, for a stage that reads its target again after this."""
        while not await self.begin_landing():
            await asyncio.sleep(REPLY_PAUSE)

    def after_merge(self, outcome: Outcome) -> Outcome:
        """A merge that landed the change: a part of a split ask is done, its parent's verify covers it; an issue with no parent
        goes on to verify, which checks it live on the base branch, and only that check settles it done."""
        if not isinstance(outcome, Done) or self.job.ancestors:
            return outcome
        return Advance("verify", outcome.reason, outcome.result)

    @property
    def goal(self) -> dict | None:
        """The owner's North Star pinned when the leaf was scoped, and None when none was set then (the owner may have removed it): its assignment's,
        else (a one-folder project binds none) its own latest completed plan run's, else only a published leaf's: what its publishing plan carried."""
        if self.assignment is not None:
            return self.assignment.goal
        for run in reversed(self.runs):
            if run.get("stage") == "plan" and run.get("state") == "completed" and isinstance(result := run.get("result"), dict):
                return pinned_goal(result.get("projectGoal"))
        return carried_goal(self.job.issue.description)

    def leaf_work(self) -> tuple[str, str, Scope | None]:
        if self.assignment is not None:
            source = self.assignment
            return source.title, source.description, with_cases(parse_scope(source.scope, historical=True), source.description)
        issue = self.job.issue
        scope = latest_scope(self.runs) or carried_scope(issue.description)
        return issue.title, issue.description, with_cases(scope, issue.description) if scope else None


class Stage(Protocol):
    stage: StageName

    def check(self) -> None:
        """Raise OracleProtocolError now if the root or host paths are ones every session would be refused."""

    async def run(self, attempt: Attempt) -> Outcome: ...

    async def cleanup(self, state: Path, request_id: str) -> None:
        """Stop and remove this attempt's resources idempotently. Raise if ownership is uncertain."""
