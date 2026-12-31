"""The answer stage: a read-only session's answer, with every citation re-checked."""

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, Protocol

from lattice.runner.askbranch import ask_branch
from lattice.runner.github import GithubError, pull_request, workflow_run_commit
from lattice.runner.rundir import folder_failures, history, in_history, is_folder
from lattice.runner.session import Controller
from lattice.worker.oracle import OracleProtocolError
from lattice.worker.oracle import (
    AnswerDecision, Checkout, InvalidOracleOutput, Records, ResearchReceipt, _parse, judge_oracle, oracle_prompt,
)
from lattice.worker.queue_models import Issue
from lattice.worker.routing import provider_of

from . import mixed
from .handoff import earlier, last_refusal
from .outcome import Attempt, Closed, Outcome, Retry
from .prompts import context_lines
from .readonly import MemberBase, ReadOnlyBase, ReadOnlySession


@dataclass(frozen=True)
class AnswerAttempt:
    head: str  # the commit of a project of one member, else the composite head over the members' commits
    checkouts: Mapping[str | None, Checkout]  # the one repo (key None) of a project of one member, else each member by key
    structured: bytes
    receipts: tuple[ResearchReceipt, ...] = ()


class AnswerActor(Protocol):
    def check(self) -> None:
        """Raise OracleProtocolError now if the root or host paths are ones every run would be refused."""

    async def answer(self, attempt: Attempt) -> AnswerAttempt:
        """Run one model session. Raise OracleProcessError or OracleProtocolError when it fails."""
        ...

    async def cleanup(self, state: Path, request_id: str) -> None:
        """Stop and remove this attempt's resources idempotently. Raise if ownership is uncertain."""


@dataclass(frozen=True)
class ReadOnlyAnswerActor:
    """One read-only agent session at the base branch's head."""

    session: ReadOnlySession
    protocol: str

    def check(self) -> None:
        self.session.check()

    async def answer(self, attempt: Attempt) -> AnswerAttempt:
        issue = attempt.job.issue
        question = issue.description if issue.description.strip() else issue.title
        session = self.session
        record = mixed.plan_result(attempt.runs)
        plan_only = isinstance(record, dict) and record.get("planOnly") is True and record.get("askDigest") == mixed.ask_digest(issue)
        base = await asyncio.to_thread(session.capture_base, ask_branch(attempt.job))
        run, head, artifact = await session.run(attempt, lambda head: "\n".join((oracle_prompt(
            protocol=self.protocol, ask=issue.title, questions=[question], decisions=[], head=head,
            date=datetime.now(UTC).date().isoformat(), history=self._history(base),
            members=None if base.solo else {key: member.head for member in base.members if (key := member.target.key) is not None},
            skill=_skill(attempt.runs), reading=_reading(issue, attempt.runs), plan_only=plan_only,
        ), earlier(issue), *context_lines(attempt.context))), base=base)
        try:  # the stream no longer checks the output, so a session off the answer schema is still a failed run
            _parse(artifact.output)
        except InvalidOracleOutput:
            error = OracleProtocolError("Oracle CLI structured result was malformed or oversized")
            error.provider = provider_of(artifact.model)
            raise error from None
        runs = frozenset(run["id"] for run in attempt.runs if run["state"] != "active")  # the active claim is this attempt
        checkouts = {member.target.key: self._checkout(member, run.repo, runs) for member in base.members}
        return AnswerAttempt(head, checkouts, artifact.output, artifact.receipts)

    def _history(self, base: ReadOnlyBase) -> tuple[str, ...]:
        """Each member's latest commits at its own head, a project of several labelled by key."""
        session, lines = self.session, []
        for member in base.members:
            with folder_failures(member.target.origin):
                commits = history(member.clone, session.controller, member.head)
            lines += commits if member.target.key is None else [f"{member.target.key}: {line}" for line in commits]
        return tuple(lines)

    def _checkout(self, member: MemberBase, repo: Path, runs: frozenset[str]) -> Checkout:
        session, origin = self.session, member.target.origin

        def reaches(commit: str) -> bool:
            with folder_failures(origin):
                return in_history(member.clone, session.controller, member.head, commit)

        records = Records(
            in_history=reaches,
            pull_exists=partial(_pull_exists, session.controller, origin),
            run_commit=partial(_run_commit, session.controller, origin),
            runs=runs,
        )
        return Checkout(member.head, repo if member.target.key is None else repo / member.target.key, records)

    async def cleanup(self, state: Path, request_id: str) -> None:
        await self.session.cleanup(state, request_id)


def _reading(issue: Issue, runs: Sequence[Mapping[str, Any]]) -> str:
    """The reading scope took of a vague question, for the ask it read; "" for a record without one, a malformed one, or an ask edited since."""
    record = mixed.plan_result(runs)
    if not isinstance(record, dict) or record.get("askDigest") != mixed.ask_digest(issue):
        return ""
    scope = record.get("scope")
    reading = scope.get("assumption") if isinstance(scope, dict) else None
    return reading if isinstance(reading, str) else ""


def _skill(runs: Sequence[Mapping[str, Any]]) -> str:
    """The skill the route recorded; "" for a record from before skills."""
    record = mixed.plan_result(runs)
    skill = record.get("skill") if isinstance(record, dict) else None
    return skill if isinstance(skill, str) else ""


def _pull_exists(controller: Controller, github: str, number: int) -> bool:
    if is_folder(github):  # a folder has no pull requests: a cited one does not exist
        return False
    try:
        pull_request(controller, github, number)
    except GithubError:
        return False
    return True


def _run_commit(controller: Controller, github: str, run_id: int) -> str | None:
    if is_folder(github):
        return None
    try:
        return workflow_run_commit(controller, github, run_id)
    except GithubError:
        return None


def _answered(issue: Issue, runs: Sequence[Mapping[str, Any]], head: str, decision: AnswerDecision) -> Outcome:
    result = {
        "verdict": "answered",
        "answers": [{"index": answer.index, "answer": answer.answer, "evidence": list(answer.evidence)}
                    for answer in decision.answers],
        "head": head,
        **({"followup": decision.followup} if decision.followup is not None else {}),
    }
    return mixed.answered(issue, runs, f"answered@{head}", result, decision.summary)


def _unanswered(decision: AnswerDecision) -> Closed:
    """The question closes with the diagnostic the controller wrote, never a session's own words about a citation."""
    diagnostic = decision.adjudication_reason or "; ".join(decision.findings) or "No answer."
    return Closed(f"unanswered:{decision.verdict}", f"could not answer with citations: {diagnostic}")


REFUSED = "answer refused: "  # the reason of a retry after the controller refused what a session returned


class AnswerStage:
    stage = "answer"

    def __init__(self, actor: AnswerActor):
        self._actor = actor

    def check(self) -> None:
        self._actor.check()

    async def run(self, attempt: Attempt) -> Outcome:
        issue = attempt.job.issue
        answered = await self._actor.answer(attempt)
        decision = await asyncio.to_thread(
            judge_oracle, answered.structured, checkouts=answered.checkouts, question_indexes=(0,), receipts=answered.receipts,
        )
        if decision.verdict == "answered":
            return _answered(issue, attempt.runs, answered.head, decision)
        # A refusal (a citation in the wrong format) can be one session's slip: the next session is told why, once.
        # The session's own `unknown`, and a second refusal in a row, close the question.
        if decision.adjudication_reason and not (last_refusal(attempt.runs, attempt.claim_id) or "").startswith(REFUSED):
            return Retry(f"{REFUSED}{decision.adjudication_reason}", detail=decision.reason or "")
        return _unanswered(decision)

    async def cleanup(self, state: Path, request_id: str) -> None:
        await self._actor.cleanup(state, request_id)
