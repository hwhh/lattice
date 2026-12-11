"""A question a stage stop asks, settled by decide() or the ladder before it can reach the owner."""

from collections.abc import Mapping
from dataclasses import replace
import json
from typing import Any

from lattice.domain.scrub import cut, scrub
from lattice.team.decide import Decider
from lattice.worker.ladder import OWNER_ONLY_VERDICT, UNDECIDED, asked_before
from lattice.worker.scope import carried_scope, latest_scope

from .bounds import questions as bounded
from .outcome import Attempt, Closed, Outcome, Park, Retry

STATE_CHARS = 8 * 1024
ASKED_CHARS = 300
# The two options decide() is always offered, both the controller's own words. A session with fewer than two options of its own
# is offered PROCEED alone; OWNER_ONLY names what only the owner can give, so no session can decide those for itself.
PROCEED = "Proceed on the most reasonable reading of the ask"
OWNER_ONLY = ("Only the owner can settle this: it needs a secret or a sign-in, a setting outside the repo, an override of a rule in "
              "the repo's AGENTS.md, a merge of an ownerPaths file, or more budget")


def _state(attempt: Attempt, question: Mapping[str, Any]) -> str:
    """What decide may know of the issue: its ask, the assigned scope and what it excludes, the question's recommendation, the
    description unless it carries the scope, and the context left for it. The JSON is cut from its end, so the bulkiest fields go last."""
    issue = attempt.job.issue
    carried = carried_scope(issue.description)
    scope = latest_scope(attempt.runs) or carried
    known = {
        "title": issue.title,
        **({"goal": scope.goal, "done_when": list(scope.done_when), "out_of_scope": list(scope.out_of_scope),
                                   "scope": cut(scope.scope, 2000)} if scope else {}),
        "recommendation": question["recommendation"],
        **({} if carried else {"description": cut(issue.description, 2000)}),
        "context": list(attempt.context),
    }
    return json.dumps(known)[:STATE_CHARS]


def _options(question: Mapping[str, Any]) -> list[str]:
    offered = question["options"] if len(question["options"]) >= 2 else [PROCEED]
    return list(dict.fromkeys([*offered, OWNER_ONLY]))


def _asked(question: str) -> str:
    """The question for a reason or a reply: a token hidden before the cut could straddle it."""
    return cut(scrub(question), ASKED_CHARS)


def _closed(stage: str, question: str) -> Closed:
    asked = _asked(question)
    return Closed(f"{stage} asked a second question", f"Closed as failed: the {stage} session asked a question again after Lattice had already "
                  f"settled or parked one at this stage, so it is not decided again. The question: {asked} Follow up to try again.")


async def consulted(decider: Decider, attempt: Attempt, park: Park) -> Outcome:
    """What a stage stop that asks a question becomes. A second question at the stage closes the ask (the ladder). Otherwise every
    question is decided in turn (run `<request id>-d<index>`) among its own options, or PROCEED when it has fewer than two, and
    OWNER_ONLY: all accepted is the park answered, so the stage re-runs with each decision binding; OWNER_ONLY is the park for
    the owner, once; any verdict not accepted is a retry that binds nothing. The questions are decided as the queue will store
    them (cut by `bounded`), so an answer is always a stored option."""
    if park.code not in ("needs-input", "blocked"):
        return park
    try:
        questions = bounded(park.questions)
    except UnicodeEncodeError:
        return park  # settle refuses this text, as it would without decide
    if not questions:
        return park
    stage = attempt.job.issue.stage
    if asked_before(attempt.runs, attempt.claim_id, stage):
        return _closed(stage, questions[0]["q"])
    answers = []
    for index, question in enumerate(questions):
        name = f"{attempt.request_id}-d{index}"
        logged, decided = await decider.decide(attempt.state, name, question["q"], _options(question), _state(attempt, question), attempt.sessions, attempt.job.issue.id)
        if decided.refused is not None:
            return Retry(f"{UNDECIDED}: {_asked(question['q'])} ({decided.refused})")
        if decided.option == OWNER_ONLY:
            return replace(park, reason=f"{park.reason}:{OWNER_ONLY_VERDICT}", questions=questions,
                           oracle={"verdict": OWNER_ONLY_VERDICT, "reason": f"decide:{logged}: {decided.reason}"})
        answers.append({"index": index, "answer": decided.option, "evidence": [f"decide:{logged}", decided.reason]})
    return replace(park, questions=questions, oracle={"verdict": "answered", "answers": answers})
