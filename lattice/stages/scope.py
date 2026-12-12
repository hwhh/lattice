"""The scope stage: a read-only session scopes a plan-stage issue, which is then built."""

import asyncio
from dataclasses import replace
from pathlib import Path

from lattice.state.completion_inputs import MAX_DESCRIPTION
from lattice.state.result_json import MAX_RESULT_BYTES, result_size
from lattice.team.decide import Decider
from lattice.worker.oracle import MAX_QUESTION
from lattice.worker.queue_models import Issue
from lattice.worker.scope import InvalidScopeOutput, Scope, parse_scope_output, scope_prompt
from lattice.worker.skills import READ_ONLY

from . import mixed
from .bounds import questions as bounded
from .consult import consulted
from .critic import PlanQuestion, PlanRefused
from .handoff import redirected
from .outcome import Advance, Attempt, Outcome, Park, Retry
from .plan import Parent, Planned, PlanStage, resumable, split_parent
from .publication import published
from .readonly import ReadOnlyBase, ReadOnlySession
from .resume import Kept
from .results import displayed, owner_park, routed, summarized

RESUME_HEADROOM = 16_384  # the owner's answers are stored beside the kept candidate


def _undeliverable(base: ReadOnlyBase) -> Park:
    """The remedy comes first and the members last, so the park's clip only ever loses the tail of the member list."""
    return owner_park("needs-input", "This asks for a change, and no member of this project can deliver one yet. Add the missing settings to each member "
                                     "in the project file (init --repo <key> lists them), restart the worker so it reads them (pause, then resume once it has "
                                     "stopped; a worker started by hand: run its command again), then answer here, or file the ask again as a question. "
                                     f"Members: {'; '.join(base.read_only)}.")


def _fitting(kind: str, skill: str) -> str:
    """The skill when it fits the route `kind` takes (a read-only skill answers, any other builds), else that route's default
    (answer, or none for a change)."""
    reads = kind in ("question", "mixed")
    return skill if skill and (skill in READ_ONLY) == reads else ("answer" if reads else "none")


def _stored(record: dict, skill: str, forced: bool, planned: Planned) -> dict:
    """The plan's result with its route, summary and display record. A corrected review's receipt (its rounds) is required, so
    the summary, then the route, yield to it; the result without the rounds parks."""
    route = routed(record, skill, forced)
    result = displayed(summarized(route, planned.summary), planned.prose, planned.rounds)
    for base in (route, record) if planned.citation_history else ():
        if "rounds" in result:
            break
        result = displayed(base, planned.prose, planned.rounds)
    return result


def _forced_answer(issue: Issue, skill: str) -> Outcome:
    """A forced read-only skill answers the ask's text with no scope session, so it can never reach build; the record has no
    `change`, so the answer files nothing."""
    if not issue.description.strip() or len(issue.description) > MAX_QUESTION:
        return owner_park("needs-input", f"This ask is set to the {skill} skill, which answers the question in its text, and its text is "
                                         f"empty or over {MAX_QUESTION} characters. Edit the text to hold the question, then answer here.")
    return Advance("answer", f"skill:{skill}", routed({}, skill, True))


class ScopeStage:
    stage = "plan"

    def __init__(self, session: ReadOnlySession, protocol: str, planner: PlanStage, repo: str):
        self._session, self._protocol, self._planner, self._repo = session, protocol, planner, repo

    def check(self) -> None:
        self._session.check()
        self._planner.check()

    async def _planned(
        self, attempt: Attempt, base: ReadOnlyBase, skill: str, forced: bool, parent: Parent | None = None,
        scope: Scope | None = None,
    ) -> Outcome:
        """The scope run's directory goes first: the planner's sessions reuse the claim's request id."""
        if not base.can_deliver:
            return _undeliverable(base)
        await self._session.cleanup(attempt.state, attempt.request_id)
        try:
            planned = await self._planner.run(
                attempt, repo=self._repo, ask=attempt.job.issue.description, base=base,
                policy=attempt.scope_policy, parent=parent,
            )
            record = {key: value for key, value in base.with_record(planned.plan).items() if key != "resumed"}  # only the controller says
            if planned.resumed:
                record["resumed"] = planned.resumed
            result = _stored(record, skill, forced, planned)
            outcome = published(result, f"planned@{base.head}: {planned.review}", dict(parent.siblings) if parent else None, skill)
            children = outcome.publication["children"] if isinstance(outcome, Advance) and outcome.publication else []
            over = [child["key"] for child in children if len(child["description"]) > MAX_DESCRIPTION]
            if planned.parked and (result_size(result) > MAX_RESULT_BYTES or over):
                raise PlanQuestion(planned.parked, resume=planned.resume)  # a cut-out that cannot be stored is asked as the still-open finding it is
            if over:
                raise PlanRefused(*(f"chunk {key}'s child description is over {MAX_DESCRIPTION} characters" for key in over))
            if planned.citation_history and "rounds" not in result:
                raise PlanQuestion({
                    "q": f"The corrected review record does not fit in the {MAX_RESULT_BYTES}-byte plan result. "
                         f"{planned.citation_history}How should the plan be shortened?",
                    "recommendation": "Shorten the plan so its review record fits.",
                })
        except PlanRefused as refused:
            return Retry("; ".join(refused.args))
        except PlanQuestion as asked:
            try:
                questions = bounded([{"options": [], **question, "blocking": True} for question in asked.args])  # as settlement stores them
            except UnicodeEncodeError:
                return Retry("agent text is not valid unicode")
            resume = {**asked.resume, "skill": skill} if asked.resume is not None else None
            kept = resume is not None and result_size({"questions": questions, "resume": resume}) + RESUME_HEADROOM <= MAX_RESULT_BYTES
            park = Park("needs-input", "parked:needs-input:plan", questions, record={"resume": resume} if kept else None)
            return await consulted(Decider(self._session.root, self._session.runner), attempt, park, scope)
        return outcome

    async def run(self, attempt: Attempt) -> Outcome:
        """A forced read-only skill is checked first: no split, kept plan or scope session may route it to a build."""
        issue = attempt.job.issue
        forced = issue.skill or ""
        if forced in READ_ONLY:
            return _forced_answer(issue, forced)
        base = await asyncio.to_thread(self._session.capture_base)
        if (parent := split_parent(issue.description)) is not None:
            return await self._planned(attempt, base, forced or _fitting("change", issue.inheritedSkill or ""), bool(forced),
                                       replace(parent, redirected=redirected(attempt.runs)))
        if isinstance(kept := resumable(attempt, base, issue.description, attempt.scope_policy, None), Kept):
            # scope chose to plan before the park; a fresh scope session must not overrule it
            return await self._planned(attempt, base, forced or _fitting("change", kept.skill), bool(forced))
        return await self._scoped(attempt, base, forced)

    async def _scoped(self, attempt: Attempt, base: ReadOnlyBase, forced: str) -> Outcome:
        """One scope session routes the ask by its kind; a forced change skill holds the kind to change."""
        issue = attempt.job.issue
        _, head, artifact = await self._session.run(attempt, lambda head: scope_prompt(
            protocol=self._protocol, title=issue.title, description=issue.description, skill=forced,
        ), base=base)
        try:
            scope, said = parse_scope_output(artifact.output)
        except InvalidScopeOutput:
            return Retry("invalid scope output")
        if forced and scope.kind in ("question", "mixed"):
            return owner_park("needs-input", f"This ask is set to the {forced} skill, which changes code, but it reads as a question. "
                                             "Answer here with the change to make, or file it again without the skill.")
        scope = replace(scope, skill=forced or _fitting(scope.kind, issue.inheritedSkill or scope.skill))  # a published child keeps its skill
        carried = base.with_record({"scope": scope.as_wire(), "head": head})
        if scope.kind == "question" and (scope.done_when or scope.plan):
            return Retry("a question has no done_when and no plan: scope a change with kind change")
        if scope.kind == "question" and len(issue.description) > MAX_QUESTION:
            return owner_park("needs-input", f"This reads as a question and is over {MAX_QUESTION} characters, too long to answer. File it again shorter "
                                             "with the question command, or answer here that it is a change to make.")
        if scope.kind == "question":
            return Advance("answer", f"scoped@{head}", summarized(routed(carried, scope.skill, bool(forced)), said))
        if scope.kind == "mixed":
            return mixed.scoped(scope, issue, carried, head, said, bool(forced))
        if scope.kind != "change":
            return Retry("scope did not say whether the ask is a question or a change")
        return await self._change(attempt, base, scope, carried, head, said, bool(forced))

    async def _change(
        self, attempt: Attempt, base: ReadOnlyBase, scope: Scope, carried: dict, head: str, said: str | None, forced: bool,
    ) -> Outcome:
        if not base.can_deliver:  # before the done_when check: an empty done_when or a question must not slip past it
            return _undeliverable(base)
        if not scope.done_when and (scope.question or not scope.plan):
            return owner_park("needs-input", scope.question) if scope.question else Retry("scope has no done_when")
        if scope.plan or not base.solo:  # a project of several members plans every change: only a plan names the member
            return await self._planned(attempt, base, scope.skill, forced, scope=scope)
        return Advance("build", f"scoped@{head}", summarized(routed(carried, scope.skill, forced), said))

    async def cleanup(self, state: Path, request_id: str) -> None:
        await self._session.cleanup(state, request_id)
