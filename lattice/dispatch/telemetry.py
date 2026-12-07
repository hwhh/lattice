"""The run's telemetry: a live batch every few seconds while its sessions run, then one final batch that closes everything."""

import asyncio
from collections.abc import Awaitable, Callable
from time import monotonic

from lattice.localqueue.queue import LocalQueue
from lattice.stages.outcome import Advance, Attempt, Done, Outcome
from lattice.worker.oracle import Session
from lattice.worker.journal import RunRecord
from lattice.worker.oracle_process import _shield_cleanup
from lattice.worker.wire import Fenced, QueueBusy

LIVE_SECONDS = 5
_SESSION_NAMES = {"scope": "scope", "plan": "planner", "critic": "critic", "oracle": "oracle"}  # by the call's role; the rest write


def _session_span(number: int, session: Session, offset: Callable[[float], int], *, final: bool = False) -> dict | None:
    """Report sessions with observed data and retain ended silent attempts in the final batch."""
    usage, rows, model = session.usage, list(session.stream.rows), session.stream.model
    if usage is None and not rows and model is None and (not final or session.ended is None):
        return None
    span = {"spanId": f"session{number}", "parentId": "agent", "kind": "session", "name": _SESSION_NAMES.get(session.role, "worker"),
            "startMs": offset(session.started), **({"transcript": rows} if rows else {})}
    if session.ended is None:
        return {**span, "status": "open", **({"attrs": {"model": model}} if model else {})}
    counts = {} if usage is None else {"inputTokens": usage.input_tokens, "outputTokens": usage.output_tokens,
                                       "cacheReadTokens": usage.cache_read_tokens, "cacheCreationTokens": usage.cache_creation_tokens}
    attrs = {"model": model} if usage is None else {"model": usage.model, "turns": usage.turns, "durationApiMs": usage.api_ms,
                                                    "mode": "fallback" if usage.fallback else None,
                                                    "refused": session.refused or None}
    return {
        **span, "endMs": offset(session.ended), "status": "ok" if usage is not None and usage.ok else "error",
        **{key: value for key, value in counts.items() if value is not None},
        "attrs": {key: value for key, value in attrs.items() if value is not None},
    }


def _spans(run: RunRecord, attempt: Attempt, started: float, status: str | None) -> list[dict]:
    """The run, its agent phase and its sessions to send; none when no session has anything to send. `status` closes the run."""
    def offset(at: float) -> int:
        return round((at - started) * 1000)

    sessions = [span for number, session in enumerate(attempt.sessions, 1)
                if (span := _session_span(number, session, offset, final=status is not None)) is not None]
    if not sessions:
        return []
    end = {} if status is None else {"endMs": offset(monotonic())}
    return [
        {"spanId": "run", "kind": "run", "name": run["stage"], "startMs": 0, "status": status or "open", **end},
        {"spanId": "agent", "parentId": "run", "kind": "phase", "name": "agent", "startMs": 0, "status": status or "open", **end},
        *sessions,
    ]


async def record_sessions(queue: LocalQueue, run: RunRecord, attempt: Attempt, outcome: Outcome, started: float) -> None:
    """Close the claim's spans, including ended attempts that reported nothing."""
    status = "ok" if isinstance(outcome, Advance | Done) else "error"
    if spans := _spans(run, attempt, started, status):
        await queue.telemetry(run["issueId"], run["token"], {"final": True, "spans": spans})


async def _send_live(queue: LocalQueue, run: RunRecord, attempt: Attempt, started: float, stop: asyncio.Event, period: float) -> None:
    """Send the whole list of what the sessions have said whenever it differs from the last send. A busy database skips
    that send, the next carries it all; a fenced claim ends the loop quietly, the lease owns that failure; a refusal is raised."""
    last: list[dict] = []
    while not stop.is_set():
        spans = _spans(run, attempt, started, None)
        if spans and spans != last:
            try:
                await queue.telemetry(run["issueId"], run["token"], {"spans": spans})
            except QueueBusy:
                pass
            except Fenced:
                return
            else:
                last = spans
        try:
            await asyncio.wait_for(stop.wait(), period)
        except TimeoutError:
            pass


async def with_live_telemetry[T](
    queue: LocalQueue, run: RunRecord, attempt: Attempt, started: float, work: Callable[[], Awaitable[T]],
    *, period: float = LIVE_SECONDS,
) -> T:
    """`work` with its sessions' words sent every `period` seconds. The sender is stopped and joined, never cancelled, since
    a queue write in its thread outlives a cancelled await: none lands after this returns or raises, and a refusal is raised here."""
    stop = asyncio.Event()
    sender = asyncio.create_task(_send_live(queue, run, attempt, started, stop, period))
    try:
        return await work()
    finally:
        stop.set()
        await _shield_cleanup(sender)
