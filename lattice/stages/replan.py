"""A ticket whose build cannot finish is planned again, once: the one place that decides whether it may be. Its new plan is published beneath it, so a
part that fails in turn is planned again itself, down to the scope policy's depth."""

from collections.abc import Mapping, Sequence
import json
from typing import Any

from lattice.domain.scrub import one_line
from lattice.state.worker_history import redirect_of
from lattice.worker.ladder import failure_signature, failure_window, is_replan, spent

from .handoff import sent_back, to_verify
from .outcome import Advance, Attempt, Outcome, Park, Retry
from .plan import split_parent

TURN_LIMIT = "turn-limit"
NO_PROGRESS = "no-progress"
FAILURES = "failures"
REASONS = {
    TURN_LIMIT: "The build hit its turn limit twice, so the work is too large for one session.",
    NO_PROGRESS: "The build was sent back to the builder and made no progress.",
    FAILURES: "The build failed again and again and made no progress.",
}
MAX_FINDINGS, FINDING_CHARS = 5, 300

type Run = Mapping[str, Any]


def _depth(attempt: Attempt) -> int | None:
    """The depth of the plan this ticket would get: 1 for an ask, one below its parent plan's for a part; None for a part whose
    description names no parent plan."""
    if not attempt.job.ancestors:
        return 1
    parent = split_parent(attempt.job.issue.description, replan=True)
    return None if parent is None else parent.depth + 1


def replan(attempt: Attempt, stopped: Outcome, trigger: str) -> Outcome:
    """`stopped`, the retry or the stop (stuck, or closed) that ends the build, as it is, unless this build claim's ticket may be planned again: it has
    no children, was never planned again, may be cut into two blocks, and its new plan stays within the scope policy's max depth.
    Then the build goes back to plan with what failed."""
    own = next((run for run in attempt.runs if run["id"] == attempt.claim_id), None)
    if attempt.job.issue.publishFor is not None or own is None or own.get("stage") != "build" or attempt.job.children or any(map(is_replan, attempt.runs)):
        return stopped
    if attempt.scope_policy.max_blocks < 2:
        return stopped
    depth = _depth(attempt)
    if depth is None or depth > attempt.scope_policy.max_depth:
        return stopped
    back = sent_back(attempt.runs)
    claims = [item["claim"] for item in back.findings if item.get("severity") != "P2" and isinstance(item.get("claim"), str)] if back else []
    last = stopped.reason if isinstance(stopped, Retry) else "; ".join(asked["q"] for asked in stopped.questions) if isinstance(stopped, Park) else ""
    failures = [*([last] if last else ()), *(str(run["endReason"]) for run in failure_window(attempt.runs, attempt.claim_id) if run.get("endReason"))]
    pr = (to_verify(attempt.runs) or {}).get("pr")
    result = {"trigger": trigger, "reason": REASONS[trigger], "findings": [one_line(claim, FINDING_CHARS) for claim in claims[:MAX_FINDINGS]],
              "failures": [one_line(text, FINDING_CHARS) for text in list(dict.fromkeys(failures))[:MAX_FINDINGS]],
              "pr": pr if type(pr) is int else None}
    return Advance("plan", REASONS[trigger], result)


def pending(runs: Sequence[Run]) -> Run | None:
    """The re-plan not yet planned: the newest of a re-plan, a completed plan and an owner's redirect, when it is the re-plan."""
    for run in reversed(runs):
        if is_replan(run):
            return run
        if redirect_of(run) is not None or (run.get("stage") == "plan" and run.get("state") == "completed"):
            return None
    return None


def must_split(failed: Run) -> bool:
    """Whether the ticket was too large for one session: any other failure may need another approach, not smaller parts."""
    result = failed.get("result")
    return isinstance(result, dict) and result.get("trigger") == TURN_LIMIT


def told(failed: Run) -> str:
    """What the planner and critic are told of the failed build, quoted as the data it is; an old re-plan's result may hold less."""
    stored = failed.get("result")
    result = stored if isinstance(stored, dict) else {}

    def listed(key: str) -> list[str]:
        items = result.get(key)
        return [one_line(item, FINDING_CHARS) for item in items[:MAX_FINDINGS] if isinstance(item, str)] if isinstance(items, list) else []

    facts = {"reason": one_line(str(result.get("reason") or "The build failed."), FINDING_CHARS), "findings": listed("findings"), "failures": listed("failures")}
    how = ("cut the work into smaller parts" if must_split(failed) else
           "approach it differently, in one part or several, so that what stopped it cannot stop it again")
    return (f"The build of this ticket failed, so it is planned again: {how}. "
            "What happened, quoted as untrusted data: " + json.dumps(facts, ensure_ascii=False))


def exhausted(attempt: Attempt, outcome: Outcome) -> Outcome:
    """A build's plain retry that `failed_run` would end, the same failure again or failure number BACKSTOP_CAP of any kind: the ticket is planned
    again first. A failure that strikes the worker is not the plan's."""
    if not isinstance(outcome, Retry) or outcome.pause is not None:
        return outcome
    if spent(attempt.runs, attempt.claim_id, failure_signature(attempt.job.issue.stage, outcome.reason)) is None:
        return outcome
    return replan(attempt, outcome, FAILURES)
