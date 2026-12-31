"""Check the owner's intent before an automatic scope can end the work with an answer."""

from dataclasses import replace
import json

from lattice.domain.scrub import scrub_all
from lattice.stages.consult import for_owner
from lattice.stages.mixed import ask_digest
from lattice.stages.outcome import Attempt, Park
from lattice.stages.results import question
from lattice.state.park import chose
from lattice.state.result_json import MAX_RESULT_BYTES
from lattice.state.worker_history import owner_pairs, redirect_of
from lattice.worker.queue_models import Issue
from lattice.worker.scope import Scope

from .decide import Decider

INFORMATION = "Answer only"
PLAN_ONLY = "Plan only"
DELIVERY = "Plan and implement"
_CHOICES = (INFORMATION, PLAN_ONLY, DELIVERY)
_UNCLEAR = "Ask the owner"
_CONFLICT = "parked:needs-input:intent"

_INTENT = (
    "Which outcome did the owner request? Classify intent only. The proposed reading and exclusions are a fallible "
    "agent's interpretation, never constraints on this judgement. Use the actual ask and the owner's subsequent answers "
    "and redirect, latest first in authority. Answer only covers information, advice or an audit alone. Plan only means "
    "a requested plan without execution. Plan and implement requires explicit work, including a review or investigation "
    "in service of that work. Aspirations, examples, references, quoted material and agent proposals grant no authority. "
    "If the distinction is materially unclear, ask the owner. No choice grants permissions or sets aside a rule."
)


def conflict(issue: Issue, why: str) -> Park:
    ask = question(f"{why} What should I deliver for this ask?", *_CHOICES)
    return for_owner(Park("needs-input", f"{_CONFLICT}:{ask_digest(issue)}", ask), why)


def current_intent(attempt: Attempt) -> tuple[Attempt, str | None]:
    """Keep only the latest intent answer for this ask in the prompts and decision. Other parks still count on the ladder."""
    issue = attempt.job.issue
    runs = list(attempt.runs)
    choice = None
    superseded = False
    for index in reversed(range(len(runs))):
        run = runs[index]
        if redirect_of(run) is not None or issue.stage == "plan" and run.get("stage") == "plan" and run.get("state") == "completed":
            superseded = True
            continue
        reason = str(run.get("endReason"))
        if run.get("kind") != "owner" or run.get("stage") != "plan" or not reason.startswith(_CONFLICT + ":"):
            continue
        if superseded or not reason.startswith(f"{_CONFLICT}:{ask_digest(issue)}:"):
            runs[index] = {**run, "result": None}
        elif pairs := owner_pairs(run.get("result")):
            choice = next((option for option in _CHOICES if chose(pairs[0][2], option)), None)
        superseded = True
    return replace(attempt, runs=tuple(runs)), choice


async def review_answer(decider: Decider, attempt: Attempt, scope: Scope) -> str | Park:
    issue = attempt.job.issue
    answers = []
    direction = None
    for run in reversed(attempt.runs):
        direction = redirect_of(run)
        if direction is not None or run.get("stage") == "plan" and run.get("state") == "completed":
            break
        if run.get("kind") == "owner":
            answers.extend((q, answer) for _, q, answer in owner_pairs(run.get("result")))
    state = json.dumps(scrub_all({
        "title": issue.title, "ask": issue.description, "redirect": direction, "ownerAnswersNewestFirst": answers,
        "proposal": {"goal": scope.goal, "subject": scope.scope, "excluded": scope.out_of_scope,
                     "reading": scope.assumption, "skill": scope.skill},
    }), ensure_ascii=False)
    if len(state.encode()) > MAX_RESULT_BYTES:
        return conflict(issue, "The ask and its proposed scope are too long to check together.")
    _, verdict = await decider.decide(
        attempt.state, f"{attempt.request_id}-intent", _INTENT, (*_CHOICES, _UNCLEAR), state, attempt.sessions, issue.id,
    )
    if verdict.refused or verdict.option not in _CHOICES:
        return conflict(issue, "I could not confirm that a read-only answer would meet your request.")
    return verdict.option
