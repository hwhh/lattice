"""A needs-input park, offered to decide() before it reaches the owner."""

from collections.abc import Mapping
from dataclasses import replace
import json
from typing import Any

from lattice.domain.scrub import cut
from lattice.state.worker_history import decided_pairs
from lattice.team.decide import Decider
from lattice.worker.scope import carried_scope, latest_scope

from .bounds import questions as bounded
from .outcome import Attempt, Park

STATE_CHARS = 8 * 1024
DECIDE_CAP = 3  # decided parks per issue; the next one goes to the owner


def _state(attempt: Attempt, question: Mapping[str, Any]) -> str:
    """What decide may know of the issue: its ask, scope, the question's recommendation, the description unless it carries
    the scope, and the context left for it. The JSON is cut from its end, so the bulkiest fields go last."""
    issue = attempt.job.issue
    carried = carried_scope(issue.description)
    scope = latest_scope(attempt.runs) or carried
    known = {
        "title": issue.title,
        **({"goal": scope.goal, "done_when": list(scope.done_when)} if scope else {}),
        "recommendation": question["recommendation"],
        **({} if carried else {"description": cut(issue.description, 2000)}),
        "context": list(attempt.context),
    }
    return json.dumps(known)[:STATE_CHARS]


async def consulted(decider: Decider, attempt: Attempt, park: Park) -> Park:
    """`park`, with the verdict of the oracle: every question decided in turn (run `<request id>-d<index>`), answered when
    each verdict is accepted, else unknown at the first one that is not. A park whose questions do not all offer a choice
    of options, or an issue that already has DECIDE_CAP decided parks, is returned as it is: no human bounds a decided loop.
    The questions are decided as the queue will store them (cut by `bounded`), so an answer is always a stored option."""
    if park.code != "needs-input":
        return park
    try:
        questions = bounded(park.questions)
    except UnicodeEncodeError:
        return park  # settle refuses this text, as it would without decide
    if not questions or any(len(question["options"]) < 2 for question in questions):
        return park
    if sum(1 for run in attempt.runs if run.get("state") == "released" and run.get("kind") == "owner"
           and decided_pairs(run.get("result"))) >= DECIDE_CAP:
        return park
    answers = []
    for index, question in enumerate(questions):
        name = f"{attempt.request_id}-d{index}"
        logged, decided = await decider.decide(attempt.state, name, question["q"], question["options"], _state(attempt, question), attempt.sessions, attempt.job.issue.id)
        if decided.refused is not None:
            return replace(park, questions=questions, oracle={"verdict": "unknown", "reason": f"question {index}: {decided.refused}"})
        answers.append({"index": index, "answer": decided.option, "evidence": [f"decide:{logged}", decided.reason]})
    return replace(park, questions=questions, oracle={"verdict": "answered", "answers": answers})
