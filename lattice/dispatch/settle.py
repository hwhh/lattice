"""Settle one stage Outcome: the queue call and the journal update, with failures going through the ladder."""

from collections.abc import Mapping
from dataclasses import fields, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any, assert_never

from lattice.domain.scrub import scrub_all
from lattice.localqueue.queue import LocalQueue
from lattice.stages.anchors import bounded_drops
from lattice.stages.bounds import line, questions
from lattice.stages.outcome import Advance, Blocked, Closed, Done, Held, Outcome, Park, Repair, Retry, Usage
from lattice.stages.results import question, stuck
from lattice.state.completion_inputs import completion_input
from lattice.state.errors import DomainError
from lattice.state.events import iso_timestamp
from lattice.state.park import CLOSED, STUCK
from lattice.state.release_inputs import release_input
from lattice.state.ownership import LIVE_CHECK_FAILED
from lattice.worker.journal import RunRecord, read_journal, recovery_for, update
from lattice.worker.ladder import BACKSTOP_CAP, INFRA_BLOCKS, INTERRUPTED, Evidence, FailureOutcome, failure_evidence, failure_outcome, failure_signature, infra_stop, infra_reporters, infra_said, signature_text, spent
from lattice.worker.queue_models import SettlementResponse
from lattice.worker.wire import HttpStatusError, Refused

from .fault import counted
from .worker import Worker, command

_PUBLICATION = ("children", "edges", "change", "assumption", "start")
def strike(streak: int, window_spent: bool, pause: str) -> tuple[dict[str, object], FailureOutcome]:
    """The worker-wide journal changes after one failure, by the ladder: the one place a strike is counted."""
    decision = failure_outcome(window_spent, streak)
    changes: dict[str, object] = {"infraStreak": decision.streak}
    if decision.pause:
        changes.update(paused=True, pauseReason=pause)
    return changes, decision


def commit_run(worker: Worker, path: Path, changes: dict[str, object]) -> None:
    """End the run journaled at `path`, with the worker-wide `changes` applied to the worker journal first, so a crash
    between the two writes leaves a run whose release the queue has already taken: recovery finds it fenced and counts
    nothing. Slot 0's journal is the worker's, and then it is one write."""
    if path == worker.journal:
        update(path, run=None, **changes)
        return
    if changes:
        update(worker.journal, **changes)
    update(path, run=None)


def _bounded_record(record: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    """A retry's record with each dropped claim cut, at most ten, so the stored result stays small."""
    if record is None:
        return None
    if "unproven" in record:
        return record
    return {"dropped": bounded_drops(record["dropped"])}


def _bounded[O: Outcome](outcome: O) -> O:
    """The outcome as the queue stores it and the next stage reads it: every string scrubbed whole, then cut."""
    if isinstance(outcome, Usage):
        return outcome
    outcome = replace(outcome, **{field.name: scrub_all(getattr(outcome, field.name)) for field in fields(outcome)})
    if isinstance(outcome, Closed):
        return replace(outcome, why=line(outcome.why, 900), reply=line(outcome.reply, 3000))
    if isinstance(outcome, Repair):
        return replace(outcome, reply=line(outcome.reply, 3000))
    outcome = replace(outcome, reason=line(outcome.reason, 1000))
    if isinstance(outcome, Retry):
        outcome = replace(outcome, detail=line(outcome.detail, 300), record=_bounded_record(outcome.record))
    if isinstance(outcome, Park):
        outcome = replace(outcome, questions=questions(outcome.questions))
    return outcome


def _completion(token: str, outcome: Advance | Done) -> dict[str, Any]:
    body: dict[str, Any] = {"token": token, "reason": outcome.reason, "result": outcome.result}
    if isinstance(outcome, Done):
        return {**(outcome.publication or {}), **body, "outcome": "done"}
    return {**(outcome.publication or {}), **body, "outcome": "advanced", "nextStage": outcome.next_stage}


def _release(token: str, outcome: Park | Blocked | Closed | Repair) -> dict[str, Any]:
    if isinstance(outcome, Closed):
        # The reply is its one question, which the queue stores as the closure comment.
        return {"token": token, "kind": "owner", "code": CLOSED, "reason": f"{CLOSED}:{outcome.why}", "questions": question(outcome.reply)}
    if isinstance(outcome, Repair):
        return {"token": token, "kind": "repair", "reason": LIVE_CHECK_FAILED,
                "repair": {"listed": list(outcome.listed), "omitted": outcome.omitted, "reply": outcome.reply, "audit": outcome.audit,
                           **({"check": outcome.check} if outcome.check else {})}}
    if isinstance(outcome, Blocked):
        blocked = {"discovered": list(outcome.discovered), "result": outcome.result}
        return {"token": token, "kind": "blocked", "reason": outcome.reason, "blocked": blocked}
    return {"token": token, "kind": "owner", "code": outcome.code, "reason": outcome.reason,
            "questions": list(outcome.questions),
            **({"oracle": outcome.oracle} if outcome.oracle else {}), **({"record": outcome.record} if outcome.record else {})}


def _refused(token: str, outcome: Outcome) -> bool:
    """Whether the queue's own validator refuses the body `settle` sends for this outcome."""
    match outcome:
        case Advance() | Done():
            check, body = completion_input, _completion(token, outcome)
        case Park() | Blocked() | Closed() | Repair():
            check, body = release_input, _release(token, outcome)
        case _:
            return False
    try:
        check(body)
    except DomainError:
        return True
    return False


def admitted(outcome: Outcome, token: str) -> Outcome:
    """What every outcome meets before the queue: text it accepts and a body its validators accept, so a refusal never
    stops the worker with the run journaled and its session re-run at every restart."""
    try:
        outcome = _bounded(outcome)
    except UnicodeEncodeError:
        return Retry("agent text is not valid unicode")
    return Retry("the queue would refuse this outcome") if _refused(token, outcome) else outcome


async def _send(queue: LocalQueue, issue: str, token: str, outcome: Advance | Done | Park | Blocked | Closed | Repair) -> str:
    """The settlement call, sending the body `admitted` checked: how the run ended, as the queue stored it."""
    if isinstance(outcome, Park | Blocked | Closed | Repair):
        return _ended(await queue.release(issue, token, _release(token, outcome)), type(outcome).__name__.lower())
    body = _completion(token, outcome)
    await queue.complete(issue, token, body["outcome"], body["reason"], body["result"], next_stage=body.get("nextStage"),
                         publication={key: body[key] for key in _PUBLICATION if key in body} or None,
                         native=outcome.native if isinstance(outcome, Advance) else None)
    return type(outcome).__name__.lower()


def _ended(receipt: SettlementResponse, stopped: str) -> str:
    """A stop the queue stored as the other: `giving_up` leaves a part of an ask stuck though it was sent as a close, and closes a publish part or a
    repair though it was sent as a park."""
    if stopped not in ("park", "closed"):
        return stopped
    return "closed" if receipt.issue.status == "canceled" else "park"


async def _leave(queue: LocalQueue, issue: str, token: str, outcome: Advance | Done | Park | Blocked | Closed | Repair) -> None:
    """Write an advancing claim's context entries. The store's refusal of one (HTTP 400) drops that entry alone."""
    for entry in outcome.entries if isinstance(outcome, Advance) else ():
        try:
            await queue.write_entry(issue, token, entry)
        except HttpStatusError as error:
            if error.status != 400:
                raise


async def _settled(queue: LocalQueue, issue: str, token: str, outcome: Advance | Done | Park | Blocked | Closed | Repair) -> str | Retry:
    """Make the settlement call: how the run ended once the queue took it, else the failure its refusal is, after which the
    claim is still live. `admitted` already ran the queue's validators, so a 400 is the queue's transaction refusing
    the body, as a Refused is."""
    try:
        return await _send(queue, issue, token, outcome)
    except Refused as refused:
        return Retry(f"the queue refused this outcome: {refused.code}: {refused}")
    except HttpStatusError as error:
        if error.status != 400:
            raise
        return Retry(f"the queue refused this outcome: {error}")


def _reset_time(until: float | None) -> str | None:
    """When the CLI says its window opens again, as a dispatcher report holds it; None when it said nothing usable."""
    try:
        return None if until is None else iso_timestamp(datetime.fromtimestamp(until, UTC))
    except (OverflowError, OSError, ValueError):
        return None


async def settle(queue: LocalQueue, worker: Worker, path: Path, run: RunRecord, outcome: Outcome) -> str:
    """Complete or release the claim (`outcome` already `admitted`), then end the run journaled at `path`. A settlement the queue refuses is a failed run, with the queue's reason."""
    issue, token = run["issueId"], run["token"]
    if not isinstance(outcome, Held | Retry):
        worker.held.pop(issue, None)
    match outcome:
        case Held():
            # The release and the pause under one `settling`, so no claim lands between them, and never over a pause already on
            # file: a peer's pause keeps its own reason.
            async with worker.settling:
                await queue.release(issue, token, {"kind": "usage", "reason": outcome.reason})
                pause = outcome.pause and not read_journal(worker.journal).get("paused")
                worker.pauses += bool(pause)
                commit_run(worker, path, {"paused": True, "pauseReason": outcome.pause} if pause else {})
        case Usage():
            # Closed once the release is accepted, under `settling`: a peer's claim sees the issue taken or the stop, never the freed issue and no stop.
            async with worker.settling:
                await queue.release(issue, token, {"kind": "usage", "reason": "usage held"})
                worker.admitting = False
                worker.hold_until = _reset_time(outcome.until) or worker.hold_until
                commit_run(worker, path, {})
        case Retry():
            return await _retry(queue, worker, path, run, outcome)
        case Advance() | Done() | Park() | Blocked() | Closed() | Repair():
            await _leave(queue, issue, token, outcome)
            ended = await _settled(queue, issue, token, outcome)
            if isinstance(ended, Retry):
                return await _retry(queue, worker, path, run, _bounded(ended))
            # A completion is a success, which ends the infra streak; a park or a filed blocker leaves it as it was. Under
            # `settling`, so a failure that read the streak before this success cannot write its stale count over the reset.
            async with worker.settling:
                succeeded = isinstance(outcome, Advance | Done)
                commit_run(worker, path, {"infraStreak": 0} if succeeded else {})
                if succeeded:
                    worker.pauses, worker.hold_until = 0, None
            return ended
        case _:
            assert_never(outcome)
    return type(outcome).__name__.lower()


async def failed_run(
    queue: LocalQueue, worker: Worker, run: RunRecord, reason: str, pause: str | None, detail: str = "", provider: str = "",
    record: Mapping[str, Any] | None = None,
) -> tuple[dict[str, object], dict[str, object]]:
    """The worker-wide journal changes after one failed run and the release body the ladder decides: a stop as `stuck` or a
    plain retry. A stop's reason ends with the session's `detail`, which never enters the failure's signature; an infra
    block's retry reason carries it too, named by its provider. Only a failure marked with a `pause` strikes the worker;
    any other counts toward the issue's cap alone.
    The streak is read here, so the caller holds `worker.settling` until it has committed the changes."""
    failure = failure_signature(run["stage"], reason)
    runs = await queue.runs(run["issueId"])
    window = spent(runs, run["claimId"], failure, pause is not None or reason == INTERRUPTED)
    changes, park = {}, window is not None
    if pause is not None:
        journal = read_journal(worker.journal)
        # A peer's failure may have paused the worker for the infra streak while this run was in flight: this failure
        # still counts toward the streak, but the outage is the cause, so it never stops the issue.
        outage = bool(journal.get("paused")) and recovery_for(journal.get("pauseReason")) == "infra"
        changes, decision = strike(journal["infraStreak"], window is not None and not outage, pause)
        park = decision.park
    infra = reason in INFRA_BLOCKS
    if not park:
        return changes, {"kind": "retry", "reason": reason + (infra_said(provider, detail) if infra else ""),
                         **({"record": record} if record else {})}
    said = infra_said(provider, detail) if infra else f"; the session said: {detail}" if detail else ""
    why = failure_evidence(window.previous, Evidence(signature_text(failure), reason))  # ty: ignore[invalid-argument-type, missing-union-attribute]
    cause = "failed the same way repeatedly" if window.by == "same" else f"reached the failure limit ({BACKSTOP_CAP} failures)"  # ty: ignore[missing-union-attribute]
    told = f"The {run['stage']} stage {cause}. The last failure was `{line(reason, 300)}`{said}."
    if (reporters := infra_reporters(runs, run["claimId"], run["stage"], reason, provider)) is not None:
        told = infra_stop(run["stage"], detail, reporters, partial(command, worker.root))
    return changes, _release(run["token"], stuck(why[:1000 - len(said) - len(STUCK) - 1] + said, told))


async def _retry(queue: LocalQueue, worker: Worker, path: Path, run: RunRecord, outcome: Retry) -> str:
    # A crash before the release leaves the run journaled with the old streak: recovery then decides this failure
    # again as `interrupted` and writes the journal after its release.
    async with worker.settling:
        changes, release = await failed_run(queue, worker, run, outcome.reason, outcome.pause, outcome.detail, outcome.provider, outcome.record)
        receipt = await queue.release(run["issueId"], run["token"], release)
        commit_run(worker, path, changes)
    # A failure that counts because its provider answers leaves the wait as it is, so the next one counts too.
    if release["kind"] == "owner" or not counted(worker, run["issueId"]):
        worker.held.pop(run["issueId"], None)
    return _ended(receipt, "park") if release["kind"] == "owner" else "retry"
