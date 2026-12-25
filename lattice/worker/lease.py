"""Durable stage claims and lease fencing for worker attempts."""

import asyncio
from collections.abc import Awaitable, Callable, Collection, Mapping
from pathlib import Path
from time import monotonic

from lattice.localqueue.queue import LocalQueue

from .journal import Journal, RunRecord, new_request_id, read_journal, update
from .oracle_process import _shield_cleanup
from .queue_models import Job, Stage
from .wire import Fenced, QueueBusy

LEASE_SECONDS = 300
HEARTBEAT_SECONDS = 60


class WorkerLeaseError(RuntimeError):
    """The server receipt or local journal cannot authorize the worker's next action."""


class WorkerCleanupError(WorkerLeaseError):
    """Attempt resources could not be proved clean, so settlement must stay pending."""


async def _claim(
    path: Path, queue: LocalQueue, run: RunRecord, *, stage: Stage, agent: str, repo: str, over: Collection[str] = (),
) -> tuple[RunRecord, Job] | None:
    response = await queue.claim(stage, agent, LEASE_SECONDS, run["requestId"], repo=repo, over=over)
    job, claim = response.job, response.claim
    if job is None and claim is None:
        return None
    if job is None or claim is None or job.issue.stage != stage or claim.agent != agent:
        raise WorkerLeaseError("Unexpected worker claim receipt")
    claimed: RunRecord = {
        **run, "issueId": job.issue.id, "identifier": job.issue.identifier,
        "claimId": claim.id, "token": claim.token, "unlaunched": True,
    }
    update(path, run=claimed)
    return claimed, job


async def claim_stage(
    path: Path, queue: LocalQueue, *, stage: Stage, agent: str, repo: str, slot: int, over: Collection[str] = (),
) -> tuple[RunRecord, Job] | None:
    """Persist the request before its first claim, which passes `over` those issues. The caller holds the slot lock."""
    if "run" in read_journal(path):
        raise WorkerLeaseError("Recover the recorded run before claiming")
    run: RunRecord = {"requestId": new_request_id(slot), "stage": stage, "repo": repo}
    update(path, run=run)
    claimed = await _claim(path, queue, run, stage=stage, agent=agent, repo=repo, over=over)
    if claimed is None:
        update(path, run=None)
    return claimed


async def heartbeat(queue: LocalQueue, run: RunRecord) -> None:
    receipt = await queue.heartbeat(run["issueId"], run["token"], LEASE_SECONDS)
    if receipt.claimId != run["claimId"]:
        raise WorkerLeaseError("Heartbeat did not renew the recorded claim")


def _renewals(queue: LocalQueue, run: RunRecord, every: float) -> Callable[[], Awaitable[None]]:
    """What renews the lease each time it is called. A busy database is a missed renewal, not a lost lease, while the lease outlasts
    the wait for the next one. The first call must renew: nothing is known of the lease before it."""
    renewed = float("-inf")

    async def beat() -> None:
        nonlocal renewed
        began = monotonic()
        try:
            await heartbeat(queue, run)
        except QueueBusy:
            if monotonic() + every >= renewed + LEASE_SECONDS:
                raise
        else:
            renewed = began

    return beat


async def run_with_lease[T](
    queue: LocalQueue, run: RunRecord, *, work: Callable[[], Awaitable[T]],
    cleanup: Callable[[], Awaitable[None]], heartbeat_seconds: float = HEARTBEAT_SECONDS,
) -> T:
    """Fence work before launch and after cleanup, retaining renewals throughout both."""
    ready, stop = asyncio.Event(), asyncio.Event()
    beat = _renewals(queue, run, heartbeat_seconds)

    async def renew() -> None:
        await beat()
        ready.set()
        while True:
            try:
                await asyncio.wait_for(stop.wait(), heartbeat_seconds)
            except TimeoutError:
                await beat()
            else:
                return

    async def perform() -> T:
        await ready.wait()
        return await work()

    renewal = asyncio.create_task(renew())
    attempt = asyncio.create_task(perform())

    async def finish() -> None:
        attempt.cancel()
        try:
            await asyncio.gather(attempt, return_exceptions=True)
            try:
                await cleanup()
            except Exception as error:
                raise WorkerCleanupError("Worker attempt cleanup remains unproven") from error
        finally:
            # Wake a sleeping renewal without cancelling an in-flight heartbeat.
            stop.set()
            await asyncio.gather(renewal, return_exceptions=True)

    try:
        done, _ = await asyncio.wait((attempt, renewal), return_when=asyncio.FIRST_COMPLETED)
        if renewal in done:
            renewal.result()
        result = await attempt
    finally:
        await _shield_cleanup(asyncio.create_task(finish()))
        # A lost renewal during cleanup is sticky even if another heartbeat could succeed.
        renewal.result()
    await beat()
    return result


async def recover_stage(
    path: Path, journal: Journal, queue: LocalQueue, *, stage: Stage, agent: str, repo: str,
    cleanup: Callable[[Path, str], Awaitable[None]], release: Mapping[str, object],
) -> bool:
    """Replay an unseen claim and release only after any launched work is safely stopped.

    True only when this call's release was accepted; no claim, or a fenced one, is False.
    """
    run = journal["run"]
    if run.get("stage") != stage or run.get("mergeArmed"):
        raise WorkerLeaseError("Another stage owns the recorded run")
    try:
        if "token" not in run:
            claimed = await _claim(path, queue, run, stage=stage, agent=agent, repo=repo)
            if claimed is None:
                return False
            run, _ = claimed
        if run.get("unlaunched"):
            await heartbeat(queue, run)
        else:
            async def no_work() -> None:
                return None

            await run_with_lease(queue, run, work=no_work, cleanup=lambda: cleanup(path.parent, run["requestId"]))
        receipt = await queue.release(run["issueId"], run["token"], release)
        if receipt.issue.id != run["issueId"]:
            raise WorkerLeaseError("Recovery released a different issue")
    except Fenced:
        # A launched attempt was cleaned before acknowledging the stale claim.
        return False
    return True
