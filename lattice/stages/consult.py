"""A question a stage stop asks, settled by decide() or the ladder before it can reach the owner."""

from collections.abc import Mapping
from dataclasses import replace
import json
from typing import Any

from lattice.domain.scrub import cut, scrub, scrub_all
from lattice.state.park import STUCK
from lattice.state.worker_history import STANDING, decided_pairs, owner_pairs, redirect_of
from lattice.team.decide import Decider
from lattice.worker.ladder import OWNER_ONLY_VERDICT, UNDECIDED, answered_before, asked_before
from lattice.worker.scope import Scope, carried_scope, latest_scope

from .bounds import questions as bounded
from .outcome import Attempt, Outcome, Park, Retry

STATE_CHARS = 8 * 1024
ASKED_CHARS = 300
# The two options decide() is always offered, both the controller's own words. A session with fewer than two options of its own
# is offered PROCEED alone; OWNER_ONLY names what only the owner can give, so no session can decide those for itself.
PROCEED = "Proceed on the most reasonable reading of the ask"
OWNER_ONLY = ("Only the owner can settle this: it needs a secret or a sign-in, a setting outside the repo, an override of a rule in "
              "the repo's AGENTS.md, a merge of an ownerPaths file, or more budget")


def _fit(known: dict[str, Any], key: str, value: Any) -> dict[str, Any]:
    """`known` with `value` under `key`, cut from its end until the whole JSON fits, or without it when none of it does."""
    while len(json.dumps({**known, key: value}, ensure_ascii=False)) > STATE_CHARS:
        if not value:
            return known
        value = value[:len(value) // 2] if isinstance(value, str) else value[:-1]
    return {**known, key: value}


def _answers(attempt: Attempt) -> list[tuple[str, str]]:
    answers = []
    for run in reversed(attempt.runs):
        if redirect_of(run) or run.get("stage") == attempt.job.issue.stage and run.get("state") == "completed":
            break
        if run.get("stage") == attempt.job.issue.stage:
            result = run.get("result")
            answers.extend((q, answer) for _, q, answer in owner_pairs(result) + decided_pairs(result))
    return answers


def _state(attempt: Attempt, question: Mapping[str, Any], active: Scope | None) -> str | None:
    """What decide may know of the issue: its ask, the scope that governs the stage, its boundary and what it excludes, the owner's
    latest redirect, the question's recommendation, the description unless it carries the scope, and the context left for it. The
    title, the recommendation, the redirect, the goal, the boundary and the exclusions are kept whole, else None (nothing fits to
    decide on); each other field is cut to what is left, in priority order, so the JSON is always valid and the exclusions are
    never cut."""
    issue = attempt.job.issue
    carried = carried_scope(issue.description)
    scope = active or latest_scope(attempt.runs) or carried
    known: dict[str, Any] = {"title": issue.title, "recommendation": question["recommendation"]}
    if redirect := next((direction for run in reversed(attempt.runs) if (direction := redirect_of(run)) is not None), None):
        known["redirect"] = redirect
    if scope:
        known |= {"goal": scope.goal, "scope": scope.scope, "out_of_scope": list(scope.out_of_scope)}
    if workflow := attempt.job.workflow:
        known["workflow"] = {"ask": workflow.identifier, "title": cut(workflow.title, 500), "part": issue.identifier,
                             "done": workflow.done, "parts": workflow.parts, "stage": issue.stage}
    known = scrub_all(known)
    if len(json.dumps(known, ensure_ascii=False)) > STATE_CHARS:
        return None
    if scope:
        known = _fit(known, "done_when", [cut(item, 500) for item in scope.done_when])
    answers = _answers(attempt)
    if answers:
        known = _fit(known, "answers", scrub_all(answers))
    if workflow and workflow.brief:
        known = _fit(known, "rootBrief", workflow.brief)
    if workflow and workflow.recent:
        known = _fit(known, "otherParts", workflow.recent)
    if not carried:
        known = _fit(known, "description", cut(issue.description, 2000))
    return json.dumps(_fit(known, "context", list(attempt.context)), ensure_ascii=False)


def _options(question: Mapping[str, Any]) -> list[str]:
    offered = question["options"] if len(question["options"]) >= 2 else [PROCEED]
    return list(dict.fromkeys([*offered, OWNER_ONLY]))


def _asked(question: str) -> str:
    """The question for a reason: a token hidden before the cut could straddle it."""
    return cut(scrub(question), ASKED_CHARS)


def for_owner(park: Park, reason: str) -> Park:
    """The park as a question only the owner can settle."""
    return replace(park, reason=f"{park.reason}:{OWNER_ONLY_VERDICT}", oracle={"verdict": OWNER_ONLY_VERDICT, "reason": reason})


def _limit(attempt: Attempt, park: Park) -> Park:
    """A question asked again after a stop: the agent cannot get past it. A part of an ask is stuck on it, and is tried again once other work of the ask
    has landed. A whole ask has no such work coming, so the question is the owner's, and so is one with a plan kept for its answer."""
    said = f"{attempt.job.issue.stage} reached its question limit"
    if park.record is not None or not attempt.job.ancestors:
        return for_owner(park, said)
    return replace(park, code=STUCK, reason=f"{STUCK}:{said}")


def standing(attempt: Attempt, park: Park, answer: str, reason: str) -> Park:
    """A stop Lattice has one `answer` to, for the `reason` given: it is given once, without a decide session. After it, or at the stage's question
    limit, the question is the owner's."""
    stage = attempt.job.issue.stage
    if answered_before(attempt.runs, attempt.claim_id, stage, answer) or asked_before(attempt.runs, attempt.claim_id, stage, [item["q"] for item in park.questions]):
        return for_owner(park, reason)
    return replace(park, oracle={"verdict": "answered", "answers": [{"index": index, "answer": answer, "evidence": [STANDING, reason]}
                                                                    for index in range(len(park.questions))]})


async def consulted(decider: Decider, attempt: Attempt, park: Park, scope: Scope | None = None) -> Outcome:
    """What a stage stop that asks a question becomes. The ladder bounds repeated questions. Each
    question is decided in turn (run `<request id>-d<index>`) among its own options, or PROCEED when it has fewer than two, and
    OWNER_ONLY: all accepted is the park answered, so the stage re-runs with each decision binding; OWNER_ONLY is the park for
    the owner, once; any verdict not accepted is a retry that binds nothing. The questions are decided as the queue will store
    them (cut by `bounded`), so an answer is always a stored option. `scope` is the one the stage runs under, when it has parsed or
    been given one; else the decider's state rebuilds it from the issue's runs and description."""
    if park.code not in ("needs-input", "blocked"):
        return park
    try:
        questions = bounded(park.questions)
    except UnicodeEncodeError:
        return park  # settle refuses this text, as it would without decide
    if not questions:
        return park
    stage = attempt.job.issue.stage
    if asked_before(attempt.runs, attempt.claim_id, stage, [item["q"] for item in questions]):
        return _limit(attempt, replace(park, questions=questions))
    answers = []
    for index, question in enumerate(questions):
        name = f"{attempt.request_id}-d{index}"
        if (state := _state(attempt, question, scope)) is None:
            return Retry(f"{UNDECIDED}: {_asked(question['q'])} (the scope does not fit the decider's state)")
        logged, decided = await decider.decide(attempt.state, name, question["q"], _options(question), state, attempt.sessions, attempt.job.issue.id)
        if decided.refused is not None:
            return Retry(f"{UNDECIDED}: {_asked(question['q'])} ({decided.refused})")
        if decided.option == OWNER_ONLY:
            return for_owner(replace(park, questions=questions), f"decide:{logged}: {decided.reason}")
        answers.append({"index": index, "answer": decided.option, "evidence": [f"decide:{logged}", decided.reason]})
    return replace(park, questions=questions, oracle={"verdict": "answered", "answers": answers})
