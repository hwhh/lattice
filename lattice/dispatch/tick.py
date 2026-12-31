"""One tick for every stage: sweep, recover, pause, claim, run under the lease, settle."""

from collections.abc import Awaitable, Iterable, Mapping
from dataclasses import replace
from pathlib import Path
from time import monotonic
from typing import NamedTuple

from lattice.domain.scrub import one_line
from lattice.localqueue.queue import LocalQueue
from lattice.runner.kept import drop, records
from lattice.runner.rundir import FolderError, RunDirError, rename_paths, sweep
from lattice.runner.service import NoConfiguredExecutor
from lattice.worker.fault import SessionFault
from lattice.stages.outcome import INFRA_STREAK, Advance, Attempt, Audit, Held, Outcome, Park, Retry, Stage, TurnLimit, Usage
from lattice.stages.replan import TURN_LIMIT, exhausted, replan
from lattice.state.assignments import NativeCompletion
from lattice.state.budget import allowance
from lattice.stages.results import folder_park, owner_park, turn_limit
from lattice.worker.control import require_current
from lattice.worker.journal import Journal, RunRecord, read_journal, take_pause_request, update
from lattice.worker.ladder import INTERRUPTED, KEPT, OVER_BUDGET, carries_on
from lattice.worker.lease import WorkerLeaseError, claim_stage, recover_stage, run_with_lease
from lattice.worker.oracle import InvalidOracleOutput, OraclePermissionDenied, OracleUsageLimit
from lattice.worker.oracle_process import OracleCleanupError, OracleProcessError
from lattice.worker.queue_models import Job
from lattice.worker.wire import Fenced, HttpStatusError
from lattice.worker.scope import Scope

from .awake import keep_awake
from .budget import over
from .fault import MACHINE_PAUSE, judged, machine_trouble, said, wait
from .settle import admitted, commit_run, failed_run, settle
from .telemetry import _spans, record_sessions, with_live_telemetry
from .worker import Worker

CLAIM_ORDER = ("merge", "verify", "build", "plan", "answer")
READERS = {"plan": "planner", "build": "builder", "verify": "verifier", "answer": "planner"}  # the role each stage's session reads context entries as
WORKER_DEFECT = "worker-defect"


class Tick(NamedTuple):
    """What one step did: the word, and the run it acted on when it acted on one."""

    word: str
    run: RunRecord | None = None
    audited: bool = False


async def recover(
    private_root: Path, state: Path, *, worker: Worker, slot: int, queue: LocalQueue, agent: str, repo: str, stages: Iterable[Stage],
) -> Tick | None:
    """Sweep the runs `slot` owns and recover the run its journal names, for the slot whose lock the caller holds: the
    recovered tick, or None when the journal names no run."""
    require_current()
    path = state / "journal.json"
    journal = read_journal(path)
    # A leftover that cannot be proven dead stops the step here: nothing is claimed.
    await sweep(private_root, worker.runs, worker.agent, state, journal.get("run", {}).get("requestId"), slot)
    if "run" not in journal:
        return None
    registered = {stage.stage: stage for stage in stages}
    return await _recover(path, worker, journal, queue, registered, agent, repo)  # ty: ignore[invalid-argument-type]


def may_claim(worker: Worker) -> bool:
    """The one check before every claim: no stop recorded, no pause request (which this writes as the pause), and no pause
    on the worker journal as it is now, so a pause a peer's settle just wrote stops this claim too."""
    return worker.admitting and not take_pause_request(worker.journal) and not read_journal(worker.journal).get("paused")


async def step(
    private_root: Path, state: Path, *, worker: Worker, slot: int, queue: LocalQueue, agent: str, repo: str, stages: Iterable[Stage],
    audit: Audit | None = None,
) -> Tick:
    """Do at most one step for the slot whose lock the caller holds and say which: recovered, paused, idle, or how the claim settled."""
    stages = list(stages)
    if slot == 0:
        await _let_go(private_root, queue)
    recovered = await recover(private_root, state, worker=worker, slot=slot, queue=queue, agent=agent, repo=repo, stages=stages)
    if recovered is not None:
        return recovered
    registered = {stage.stage: stage for stage in stages}
    path = state / "journal.json"
    for stage in (registered[name] for name in CLAIM_ORDER if name in registered):
        # Before every claim, so a pause that landed during the sweep or an empty claim is not left to a whole run. A stop
        # the loop recorded is the loop's to report: this slot has nothing to say.
        async with worker.settling:  # the check and the claim as one unit: no claim lands between a stopping settle's release and its stop
            if not may_claim(worker):
                return Tick("paused" if worker.admitting else "idle")
            claimed = await claim_stage(path, queue, stage=stage.stage, agent=agent, repo=repo, slot=slot,
                                        over=[issue for issue, hold in worker.held.items() if hold.before > monotonic()])
        if claimed is not None:
            with keep_awake():
                return await _marked(path, _run(worker, path, queue, stage, claimed, state, audit))
    return Tick("idle")


async def _let_go(root: Path, queue: LocalQueue) -> None:
    """Stop keeping the files of a build whose ask was canceled, closed or sent elsewhere: the sweep that follows deletes them."""
    for name, kept in records(root).items():
        if not await queue.building(kept.issue):
            drop(root, name)


async def _recover(
    path: Path, worker: Worker, journal: Journal, queue: LocalQueue, registered: Mapping[str, Stage], agent: str, repo: str,
) -> Tick:
    run = journal["run"]
    stage = registered.get(run.get("stage"))
    if stage is None:
        raise WorkerLeaseError("No registered stage owns the recorded run")
    async with worker.settling:
        # A run that held no claim ran nothing: its replay's claim is released without a failure.
        changes: dict[str, object] = {}
        release: dict[str, object] = {"kind": "retry", "reason": INTERRUPTED}
        if "token" in run:
            try:
                # Interrupted by its worker or the Mac stopping, which is no failure of the ask. One that ended the worker itself is.
                if not run.get("crashed") and carries_on(await queue.runs(run["issueId"])):
                    release["record"] = {KEPT: True}
                else:
                    changes, release = await failed_run(queue, worker, run, INTERRUPTED, None)
            except HttpStatusError as error:
                if error.status != 404:
                    raise
                # The ask was removed with its project: there is no failure to count, and the stale claim is fenced once its session is cleaned up.
        released = await recover_stage(path, journal, queue, stage=stage.stage, agent=agent, repo=repo, cleanup=stage.cleanup,
                                       release=release)
        # A fenced claim counts nothing.
        commit_run(worker, path, changes if released else {})
    return Tick("recovered", run)


async def _marked(path: Path, ran: Awaitable[Tick]) -> Tick:
    """The run's tick. An error that ends the worker is journaled as the run's own, unless it is the machine's: recovery then counts it."""
    try:
        return await ran
    except Exception as error:
        if machine_trouble(error) is None and (left := read_journal(path).get("run")) is not None:
            update(path, run={**left, "crashed": True})
        raise


async def _run(worker: Worker, path: Path, queue: LocalQueue, stage: Stage, claimed: tuple[RunRecord, Job], state: Path, audit: Audit | None) -> Tick:
    run, job = claimed
    del run["unlaunched"]
    update(path, run=run)
    try:
        budget = await _over_budget(queue, stage, job)
        if isinstance(budget, Park):
            return Tick(await settle(queue, worker, path, run, admitted(budget, run["token"])), run)
        role = READERS.get(stage.stage)
        context = tuple(await queue.brief(run["issueId"], role)) if role else ()
        # Merge launches no session, so it is handed no pictures.
        pictures = () if stage.stage == "merge" else await queue.pictures([*(ancestor.id for ancestor in job.ancestors), job.issue.id])
        runs = tuple(await queue.runs(run["issueId"]))
        assignment = await queue.assignment(job.issue.id, stage.stage, runs)
        landed = await queue.landed(job.issue.id) if stage.stage == "verify" else ()
        repair_of = await queue.repair_of(job.issue.id) if stage.stage == "verify" else None
        policy = await queue.scope_policy(job.issue.id)
        async def admitted_audit(attempt: Attempt, head: str, scope: Scope) -> list[str] | Retry | Park | Held:
            # The budget counts this verify too, even when it finished between telemetry batches.
            if queue.ask_token_budget is not None:
                if spans := _spans(run, attempt, started, None):
                    await queue.telemetry(run["issueId"], run["token"], {"spans": spans})
                if isinstance(parked := await _over_budget(queue, stage, job), Park):
                    return parked
            if not may_claim(worker):
                return Held("milestone audit interrupted")
            assert audit is not None
            return await audit(attempt, head, scope)

        attempt = Attempt(
            job, run["requestId"], state, run["claimId"], runs, context, pictures,
            assignment=assignment, landed=landed, repair_of=repair_of, scope_policy=policy,
            budget_warning=budget, audit=admitted_audit if audit else None,
            begin_landing=lambda: queue.begin_landing(run["issueId"], run["token"]),
        )
        started = monotonic()
        outcome = await run_with_lease(
            queue, run, work=lambda: with_live_telemetry(queue, run, attempt, started, lambda: _work(stage, attempt, worker)),
            cleanup=lambda: stage.cleanup(state, run["requestId"]),
        )
        outcome = exhausted(attempt, outcome)
        if isinstance(outcome, Advance) and queue.members:
            outcome = replace(outcome, native=NativeCompletion(job.issue.projectId, assignment.id if assignment else None, queue.members))
        outcome = admitted(outcome, run["token"])
        await record_sessions(queue, run, attempt, outcome, started)
        return Tick(await settle(queue, worker, path, run, outcome), run, any(s.role == "audit" for s in attempt.sessions))
    except Fenced:
        update(path, run=None)
        return Tick("fenced", run)


async def _over_budget(queue: LocalQueue, stage: Stage, job: Job) -> Park | str | None:
    """Park only for actual overspend. Low headroom is advice to the builder alone. A publish part is not held: the owner asked for it on finished work."""
    budget = queue.ask_token_budget
    if budget is None or stage.stage == "merge" or job.issue.publishFor is not None:
        return None
    usage = await queue.ask_usage(job.issue.id)
    allowed = allowance(budget, usage.answered)
    if over(usage.tokens, budget, usage.answered):
        return owner_park(OVER_BUDGET, f"This ask has spent {usage.tokens} tokens and is allowed {allowed}. How should it proceed?")
    if stage.stage == "build" and usage.tight(budget):
        return (f"Only {allowed - usage.tokens} tokens remain for this ask. Its last verification used {usage.verification}. "
                "Keep the change focused and run every required check.")
    return None


async def _work(stage: Stage, attempt: Attempt, worker: Worker) -> Outcome:
    """Passing trouble of the machine holds the claim until it is over. Any other exception from the stage or from mapping its own is a
    defect, which pauses the worker."""
    try:
        return await _outcome(stage, attempt, worker)
    except (Fenced, OracleCleanupError):
        raise
    except Exception as error:
        if (trouble := machine_trouble(error)) is not None:
            return Held(f"held by this machine: {trouble}", f"{MACHINE_PAUSE}: {trouble}")
        update(worker.journal, paused=True, pauseReason=WORKER_DEFECT)
        raise


def _git_failed(error: RunDirError, worker: Worker) -> Outcome:
    """A local folder git cannot read is its own ask's trouble; any other git failure may be the worker's, so it strikes. Members read the reason,
    so it does not say where the worker keeps its files."""
    if isinstance(error, FolderError):
        return folder_park(str(error), error.folder)
    told = rename_paths(str(error), {str(worker.root): "<root>", str(worker.runs): "<runs>"})
    return Retry(f"controller git failed: {one_line(told, 300)}", INFRA_STREAK)


def _failed_session(error: SessionFault, worker: Worker, issue: str) -> Outcome:
    """What a failed session process of `issue` becomes, by whose fault it is."""
    if isinstance(error, OracleUsageLimit):
        return Usage(error.resets_at)
    if error.whose in ("provider", "owner") and wait(worker, issue, error):
        needs = ", which needs you" if error.whose == "owner" else ""
        return Held(f"held by {error.provider or 'the provider'}{needs}: {said(error)}")
    if isinstance(error, OracleProcessError):
        return Retry("oracle process failed", INFRA_STREAK)
    if error.whose == "work":
        return Retry(f"oracle protocol error: {said(error)}", detail=error.said, provider=error.provider or "")
    return Retry(f"oracle protocol error: {said(error)}", INFRA_STREAK)


async def _outcome(stage: Stage, attempt: Attempt, worker: Worker) -> Outcome:
    """The same exception means the same outcome for every stage."""
    try:
        outcome = await stage.run(attempt)
        if not isinstance(outcome, Outcome.__value__):
            raise TypeError(f"stage {stage.stage} returned {type(outcome).__name__}, not an Outcome")
        return outcome
    except OracleCleanupError:
        raise
    except TurnLimit as hit:
        stopped = turn_limit(attempt.runs, attempt.claim_id, stage.stage, hit.limit)
        return replan(attempt, stopped, TURN_LIMIT) if isinstance(stopped, Park) else stopped
    except OraclePermissionDenied as error:
        return owner_park("needs-input", f"{error} How should this issue proceed?")
    except NoConfiguredExecutor as error:
        return owner_park("needs-input", f"{error}. {error.repair}, then resume this issue.")
    except InvalidOracleOutput:
        return Retry("invalid oracle output")
    except (SessionFault, RunDirError) as error:
        if machine_trouble(error) is not None:
            raise
        if isinstance(error, RunDirError):
            return _git_failed(error, worker)
        return _failed_session(await judged(worker, worker.health, attempt.state, f"{attempt.request_id}-p", error), worker, attempt.job.issue.id)
