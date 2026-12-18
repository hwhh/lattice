"""The worker command: tick each slot in one loop and say what each tick did; and the resume that clears its pause."""

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from contextlib import ExitStack, suppress
from datetime import UTC, datetime
from functools import partial
import json
from pathlib import Path
import sys
from time import monotonic
from typing import Any, Literal, NamedTuple

from lattice.cli.host import HostConfig, Refused, agent_user, hidden_paths, session_runner
from lattice.cli.printable import ERROR_CHARS, printable_line
from lattice.cli.push import Outbox, digest, message
from lattice.dispatch.probe import PROVIDER_PAUSE, ProviderDown, ProviderProbe
from lattice.dispatch.tick import CLAIM_ORDER, Tick, may_claim, recover, step
from lattice.dispatch.worker import Worker, command
from lattice.eval.evidence import TIME_FORMAT, write_evidence
from lattice.eval.uptime import Uptime
from lattice.gate.branch import BranchMergeStage
from lattice.gate.local import LocalMergeStage, LocalRefused
from lattice.gate.merge import MergeStage
from lattice.gate.ready import ToolMissing, merge_path
from lattice.localqueue.queue import LOCAL_AGENT, LocalQueue
from lattice.runner.app_token import AppTokenError
from lattice.runner.confined import Unconfined, check_confinement
from lattice.runner.github import GithubError, open_pull_requests
from lattice.runner.rundir import ControllerGitError, GitLoginError, RunDirError, clone_path, is_folder, refreshed_base, require_git, sweep_pm, takes_files
from lattice.runner.service import NoConfiguredExecutor
from lattice.runner.session import Controller, controller_gh_config
from lattice.state.model_tiers import TierError
from lattice.state.park import PREVERIFY_HEAD, PREVERIFY_WAITS
from lattice.stages.answer import AnswerStage, ReadOnlyAnswerActor
from lattice.stages.build import BuildStage
from lattice.stages.members import MemberRouter
from lattice.stages.critic import critic_rules
from lattice.stages.design import DesignCheckError
from lattice.stages.fault import FaultStage
from lattice.stages.moved import ELSEWHERE
from lattice.stages.outcome import INFRA_STREAK_GITHUB, Closed, Stage
from lattice.stages.plan import PlanStage, plan_schema
from lattice.stages.readonly import ReadOnlySession, Target, member_targets, solo
from lattice.stages.scope import ScopeStage
from lattice.stages.verify import VerifyStage, published_receipt
from lattice.team import reply
from lattice.team.audit import audit_schema
from lattice.team.autopilot import Autopilot
from lattice.team.milestone_audit import MilestoneAudit
from lattice.team.pm import ProjectManager
from lattice.worker.agent_user import agent_can_use_runs
from lattice.worker.oracle import OracleProtocolError
from lattice.worker.control import LockBusy, LockUnavailable, Superseded, locked_state, require_current
from lattice.worker.dispatcher_models import DispatcherReport
from lattice.worker.journal import (
    RunRecord, OWNER_PAUSE, JournalReadError, clear_pause, new_request_id, pause_request, read_journal, recovery_for, request_slot, resume_if,
    sticky_reason, take_pause_request, update,
)
from lattice.worker.ladder import INFRA_PAUSE_STREAK
from lattice.worker.lease import WorkerLeaseError
from lattice.worker.oracle import ORACLE_OUTPUT_SCHEMA, ORACLE_TOOLS, oracle_prompt
from lattice.worker.oracle_process import OracleCleanupError
from lattice.worker.profile import RepoProfile
from lattice.worker.project import Project
from lattice.worker.scope import SCOPE_TOOLS, scope_transport_schema
from lattice.worker.skills import SKILLS, PinError, require_pinned_skills
from lattice.worker.wire import HttpStatusError, QueueBusy, QueueTransportError, WorkerQueueError

SLOT = 0
# Nothing to do now: no work, or the provider's window is spent (the queue does not hold the issue, so claiming
# again at once would only hit the limit again). After a retry the cause may be a blip; paused is the probe interval.
# A reply that finds every executor cooling down (two minutes, after process failures) looks again at the `cooling` interval.
WAIT_SECONDS = {"idle": 5, "usage": 300, "retry": 5, "paused": 10, "cooling": 30}
# How often the worker re-runs the check that parked each cause-clearing park (`PARKS`).
PARK_PROBE_SECONDS = 60
# Minimum interval between idle PM backlog grooming sweeps per repo when no work just completed.
GROOM_SECONDS = 300.0
# How often the worker re-reports that it is alive; the dispatcher record counts it live for twice this.
REPORT_SECONDS = 15
# The dispatcher state each tick word leaves the worker in; any other word is work done, so the worker is running.
REPORTED_STATE = {"idle": "idle", "paused": "paused", "usage": "usage-hold"}
# Pauses the worker clears by itself without a success in between; the streak is durable, so a restart cannot reset it.
MAX_AUTO_RESUMES = 3
_NO_REPO = "Could not resolve to a Repository"  # what `gh` says of one that is gone, or that this login cannot see
FAILED_EXIT = 1
# Exit after `deploy` moved the `current` link: any non-zero exit restarts the service, now through the new environment.
RESTART_EXIT = 5
# The one table from a tick that stops the worker to its exit code. Idle and usage stop it only with --until-idle.
STOP_EXIT = {"idle": 0, "paused": 3, "usage": 4}
# What stops a worker without it being a defect. A defect pauses the slot as worker-defect and shows its traceback.
# A busy slot is not here: the worker holds the lock from before its loop, so a second worker is a refused input.
STOPPED = (WorkerQueueError, LockUnavailable, JournalReadError, WorkerLeaseError, RunDirError, OracleCleanupError, TierError)
# The pinned skills every stage prompt quotes, whole and in this order, as its protocol block.
PROTOCOL_SKILLS = ("skills/execution-protocol/SKILL.md", "skills/code-rules/SKILL.md")


def _protocol() -> str:
    protocol = "\n\n".join((SKILLS / path).read_text(encoding="utf-8").strip() for path in PROTOCOL_SKILLS)
    try:  # the prompt builder holds the size bound; ask it now rather than at the first claim
        oracle_prompt(protocol=protocol, ask="", questions=["?"], decisions=[], head="0" * 40, date="2000-01-01")
    except ValueError:
        raise Refused(f"the pinned skills: {' and '.join(PROTOCOL_SKILLS)} are larger than the oracle prompt accepts") from None
    return protocol


def _controller(root: Path, host: HostConfig) -> Controller:
    """Controller git reads only this HOME's .gitconfig, never the host's, which a session can write. The directory
    is made by run_worker once the start is accepted, or by the App's first token."""
    hidden = hidden_paths(root, host)
    return Controller(home=root / "state" / "controller-home", gh_bin=Path(host.ghBin), gh_config=Path(host.controllerGithubConfigDir),
                      runs=Path(host.runsDir), agent=agent_user(host), app=host.githubApp,
                      protected=(*hidden.dirs, *hidden.files))


def _merge(root: Path, host: HostConfig, profile: RepoProfile, controller: Controller) -> MergeStage | LocalMergeStage | BranchMergeStage:
    if profile.by_branch:
        return BranchMergeStage(root, controller, profile)
    return _local_merge(root, host, profile, controller) if profile.local else MergeStage(controller, profile)


def _local_merge(root: Path, host: HostConfig, profile: RepoProfile, controller: Controller) -> LocalMergeStage:
    """A gated folder's delivery runs the owner's gate under seatbelt, so the worker will not start where that cannot be confined."""
    if host.sandboxExecBin is None:
        raise Refused("host.json: sandboxExecBin: required to run a local profile's gate")
    hidden = hidden_paths(root, host)
    try:
        check_confinement(root, controller.runs, hidden, host.sandboxExecBin)
    except Unconfined as error:
        raise Refused(f"the gate cannot be confined here: {printable_line(str(error), ERROR_CHARS)}") from None
    return LocalMergeStage(root, controller, profile, host.sandboxExecBin, hidden)


def _pm(
    root: Path, host: HostConfig, project: Project, controller: Controller, health: dict[str, Any] | None = None,
) -> ProjectManager:
    return ProjectManager(root, session_runner(root, host, project.profiles, controller, health), project.key.upper())


def _audit_session(
    root: Path, host: HostConfig, profile: RepoProfile, controller: Controller, health: dict[str, Any] | None = None,
) -> ReadOnlySession:
    """The audit's one launch shape, for the `audit` command and the milestone audit alike."""
    try:
        require_pinned_skills()
    except PinError as error:
        raise Refused(f"the pinned skills: {error}") from None
    session = ReadOnlySession(
        root=root, controller=controller, runner=session_runner(root, host, [profile], controller, health), targets=solo(profile),
        role="audit", difficulty="high", tools=SCOPE_TOOLS, schema=audit_schema(),
    )
    try:
        session.check()
    except NoConfiguredExecutor as error:
        raise Refused(str(error)) from None
    except OracleProtocolError:
        raise Refused("--root and the host.json paths: one is a path the session settings cannot name "
                      "(a `..` part or a pattern character)") from None
    return session


def _milestone_audit(
    root: Path, host: HostConfig, project: Project, controller: Controller, health: dict[str, Any] | None = None,
) -> MilestoneAudit:
    """The audit reads one repo, at its base (a folder's, the ask's own branch), so a project with not exactly one delivering member has
    none: its audit is a named skip."""
    if len(project.profiles) != 1:
        return MilestoneAudit(None, controller, None, project.key)
    profile = project.profiles[0]
    return MilestoneAudit(_audit_session(root, host, profile, controller, health), controller, clone_path(root, profile.origin), project.key)


def _targets(project: Project, *, goal: bool = False) -> tuple[tuple[Target, ...], tuple[str, ...]]:
    """What a read-only run checks out: the one member's plain checkout, else every member by key, with the ones that cannot deliver."""
    if (profile := project.served) is not None:
        return solo(profile, goal=goal), ()
    return member_targets(project, goal=goal)


def _replies(root: Path, host: HostConfig, project: Project, controller: Controller) -> ReadOnlySession:
    targets, read_only = _targets(project)
    # Its own provider health: a usage limit or a failure a reply meets holds replies, never a stage.
    runner = session_runner(root, host, project.profiles, controller)
    return ReadOnlySession(root=root, controller=controller, runner=runner, targets=targets, read_only=read_only, role="oracle",
                           difficulty="high", tools=SCOPE_TOOLS, schema=reply.SCHEMA, deadline_ms=reply.DEADLINE_MS)


def _stages(
    root: Path, host: HostConfig, project: Project, controller: Controller, health: dict[str, Any] | None = None,
) -> list[Stage]:
    if project.fault is not None:
        _warn(f"project {project.name}: {project.fault}")
        return [FaultStage(name, project.fault, project.paths, root, controller.runs, controller.agent) for name in CLAIM_ORDER]  # ty: ignore[invalid-explicit-return]
    if host.impeccableBin is None:
        raise Refused("host.json: impeccableBin: required to run the design check of a verify")
    try:  # the guarded sessions quote and run the pinned skills: refuse now if they differ from PIN.json
        require_pinned_skills()
        critic_rules()
    except PinError as error:
        raise Refused(f"the pinned skills: {error}") from None
    profiles = project.profiles
    runner = session_runner(root, host, profiles, controller, health)
    targets, read_only = _targets(project)
    goals, _ = _targets(project, goal=True)
    session = partial(ReadOnlySession, root=root, controller=controller, runner=runner, targets=targets, read_only=read_only)
    protocol = _protocol()
    autopilot = Autopilot(root, host.autopilot)
    answer = session(role="oracle", difficulty="high", tools=ORACLE_TOOLS,
                     schema=ORACLE_OUTPUT_SCHEMA)
    scope = session(role="scope", difficulty="high", tools=SCOPE_TOOLS, schema=scope_transport_schema(), targets=goals)
    planner = PlanStage(session(role="plan", difficulty="high", tools=SCOPE_TOOLS, schema=plan_schema(), targets=goals), merge_path(controller), profiles)
    # The tick claims by its own stage order (CLAIM_ORDER), not by this list's.
    members = []
    for profile in profiles:
        guarded = (root, controller, runner, profile, protocol)
        members.append((profile.origin, (BuildStage(*guarded, autopilot=autopilot), VerifyStage(*guarded, autopilot=autopilot, impeccable=host.impeccableBin), _merge(root, host, profile, controller))))
    keys = {member.origin: key for key, member in project.members.items()}
    # Each of build, verify and merge runs on the member its leaf is bound to.
    delivery = [MemberRouter(name, {origin: stages[index] for origin, stages in members}, keys,  # ty: ignore[invalid-argument-type]
                             len(project.members) > 1, project.key.upper(), root, controller.runs, controller.agent)
                for index, name in enumerate(("build", "verify", "merge"))]
    stages = [AnswerStage(ReadOnlyAnswerActor(answer, protocol)), ScopeStage(scope, protocol, planner, project.name), *delivery]
    _checked(stages)
    return stages  # ty: ignore[invalid-explicit-return]


def _warn(problem: str) -> None:
    """What is wrong with one project's folder, which does not stop the worker: that project's own asks park."""
    print(f"error: {printable_line(problem, ERROR_CHARS)}", file=sys.stderr, flush=True)


def _checked(stages: Sequence[Any]) -> None:
    """Each stage's own start check, refused with the owner's input it names. A local folder's is only said: its merge parks on it."""
    for stage in stages:
        try:  # the settings builder holds the path rule; ask it now rather than at the first claim
            stage.check()
        except NoConfiguredExecutor as error:
            raise Refused(str(error)) from None
        except OracleProtocolError:
            raise Refused("--root and the host.json paths: one is a path the session settings cannot name "
                          "(a `..` part or a pattern character)") from None
        except ToolMissing as error:
            raise Refused(f"ghBin: {error}") from None
        except LocalRefused as error:
            _warn(str(error))
        except GitLoginError as error:
            raise Refused(f"host.json: githubApp: {error}") from None
        except DesignCheckError as error:
            raise Refused(f"host.json: impeccableBin: {error}") from None
        except PinError as error:  # the owner's user settings, which the sessions load, grant more than the sandbox allows
            raise Refused(f"the agent config directory: {error}") from None
        except (ControllerGitError, TierError) as error:
            raise Refused(str(error)) from None


def resume_command(root: Path) -> str:
    return command(root, "resume")


def _github_answers(controller: Controller, github: str) -> None:
    """Raise unless GitHub answers about the repository; that it is gone is an answer, so one such repository holds no other project back."""
    try:
        open_pull_requests(controller, github)
    except GithubError as error:
        if _NO_REPO not in str(error):
            raise


def _git_probe(root: Path, controller: Controller, members: Sequence[tuple[str, str | None]], delivering: Sequence[str], reason: str) -> None:
    """Ask what failed: GitHub for the pause that names it, of each repo the worker delivers to (a folder has none to ask), else the
    git origin of every member (origin, base branch), read only ones too, and that the base branch is still there, as a claim needs it.
    The pause is the worker's, so it clears only when GitHub or all of those origins answer, git starts and has its login and the places it writes to take files; a
    folder never causes one, so it is not asked."""
    if reason != INFRA_STREAK_GITHUB:
        if any(not is_folder(origin) for origin, _ in members):  # a worker of folders alone has no login to check
            try:
                controller_gh_config(controller)
            except AppTokenError as error:
                raise GitLoginError(str(error)) from error
        require_git(root, controller)
        for place in (root / "clones", controller.runs):
            if place.exists() and not takes_files(place):
                raise RunDirError(f"{place} takes no files")
        for origin, branch in members:
            if branch and not is_folder(origin):
                refreshed_base(root, controller, origin, branch)
        return
    for origin in delivering:
        if not is_folder(origin):
            _github_answers(controller, origin)


async def _probe(
    root: Path, controller: Controller, members: Sequence[tuple[str, str | None]], delivering: Sequence[str], provider: ProviderProbe | None, state: Path, reason: str,
) -> None:
    """Ask what failed: the provider for the pause that names it (when the host runs a provider probe), else git or GitHub."""
    if reason == PROVIDER_PAUSE and provider is not None:
        await provider.require(state, f"{new_request_id(SLOT)}-p")
        return
    await asyncio.to_thread(_git_probe, root, controller, members, delivering, reason)


async def _healed(path: Path, probe: Callable[[str], Awaitable[None]], until_idle: bool) -> bool:
    """Clear an infra pause once what failed answers (see `_probe`). Not healed: the pause is not one to clear by itself,
    its budget is spent, or with until_idle the probe still fails. A failed probe adds no strike."""
    journal = read_journal(path)
    reason = journal.get("pauseReason")
    if recovery_for(reason) != "infra" or journal["infraStreak"] >= INFRA_PAUSE_STREAK + MAX_AUTO_RESUMES:
        return False
    while True:
        await asyncio.sleep(WAIT_SECONDS["paused"])
        require_current()
        if take_pause_request(path):
            return False
        try:
            await probe(reason)  # ty: ignore[invalid-argument-type]
        except (RunDirError, GithubError, ProviderDown) as error:
            print(f"probe failed: {printable_line(str(error), ERROR_CHARS)}", flush=True)
            if until_idle:
                return False
            continue
        return resume_if(path, reason)


def _line(tick: Tick) -> str:
    """The word, then the issue and stage the tick acted on when it acted on one."""
    run = tick.run or {}
    if "identifier" not in run:
        return tick.word
    return printable_line(f"{tick.word} {run['identifier']} {run['stage']}")


async def _report(queue: LocalQueue, last: list[str], lock: asyncio.Lock, uptime: Uptime) -> None:
    """Liveness is advisory: a busy database skips this report, the next one is the retry."""
    async with lock:  # one report at a time, each reading the state as its turn comes: an old state never lands after a new one
        await asyncio.to_thread(uptime.beat, datetime.now(UTC))
        try:
            await asyncio.to_thread(queue.report, DispatcherReport(agent=LOCAL_AGENT, state=last[0], intervalSeconds=REPORT_SECONDS))  # ty: ignore[invalid-argument-type]
        except QueueTransportError:
            pass


async def _keep_reporting(queue: LocalQueue, last: list[str], lock: asyncio.Lock, uptime: Uptime) -> None:
    """Re-report the last known state for as long as the worker lives, through a long session or a pause probe."""
    while True:
        await asyncio.sleep(REPORT_SECONDS)
        await _report(queue, last, lock, uptime)


async def _message(queue: LocalQueue, run: RunRecord | None) -> str | None:
    """The push a tick's run earned. None for one journaled before its claim receipt (a slot killed during claim acquisition), which
    has no issue to report, and for one whose issue was removed with its project."""
    if run is None or "issueId" not in run:
        return None
    try:
        runs = await queue.runs(run["issueId"])
    except HttpStatusError as error:
        if error.status != 404:
            raise
        return None
    return message(run, runs)


async def _queue_pushes(outbox: Outbox, root: Path, queue: LocalQueue, tick: Tick) -> None:
    """Queue the push this tick earned and the day's digest when due."""
    if (body := await _message(queue, tick.run)) is not None:
        outbox.add(body)
    if outbox.new_day(datetime.now(UTC).date().isoformat()):
        outbox.add(await digest(root, queue))


async def _paused(root: Path, state: Path, probe: Callable[[str], Awaitable[None]], until_idle: bool, outbox: Outbox | None) -> bool:
    """True when the pause healed; else say the worker gives up on it, and queue that line as a push."""
    if await _healed(state / "journal.json", probe, until_idle):
        print("resumed", flush=True)
        return True
    reason = read_journal(state / "journal.json").get("pauseReason")
    line = f"paused: {printable_line(str(reason))}; clear it with: {resume_command(root)}"
    print(line, flush=True)
    if outbox is not None:
        outbox.add(line)
    return False


class Served(NamedTuple):
    """One repo the worker serves: the queue scoped to its project and the stages built from its profile."""

    repo: str
    queue: LocalQueue
    stages: list[Stage]
    pm: ProjectManager | None = None
    audit: MilestoneAudit | None = None
    replies: ReadOnlySession | None = None


async def _keep_replying(
    state: Path, worker: Worker, served: list[Served], until_idle: bool, idle: asyncio.Event,
) -> int | None:
    """Answer the owner's messages one at a time beside the stages. Ends with a STOP_EXIT: usage, at a usage limit or with
    every executor cooling down, under `until_idle`; idle, once the stages are `idle` and no message is owed. Ends with None after a
    reply or a pause once they are `idle`, or when a reply ran before: the stages look again."""
    sessions = {repo.pm.project: repo.replies for repo in served if repo.pm is not None and repo.replies is not None}
    ran = False
    while True:
        try:
            word, line = await reply.reply_next(state, worker, served[0].queue, sessions)
        except QueueBusy:
            await asyncio.sleep(WAIT_SECONDS["retry"])
            continue
        if line is not None:
            print(line, flush=True)
        if until_idle and word in ("usage", "cooling"):
            return STOP_EXIT["usage"]
        if word not in STOP_EXIT:
            ran = True
            await asyncio.sleep(WAIT_SECONDS.get(word, 0))
            if idle.is_set():
                return None
            continue
        if idle.is_set():
            return None if ran or word == "paused" else STOP_EXIT[word]
        with suppress(TimeoutError):
            await asyncio.wait_for(idle.wait(), WAIT_SECONDS[word])


async def _finish[T](wanted: asyncio.Task[T], *others: asyncio.Task) -> T:
    """The result of `wanted`; a failure of one of the others first is raised, and `wanted` cancelled."""
    pending = {wanted, *others}
    try:
        while not wanted.done():
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        return wanted.result()
    finally:
        wanted.cancel()


async def _loop(
    root: Path, state: Path, controller: Controller, worker: Worker, stranded: Sequence[tuple[int, Path]], lanes: Sequence[tuple[int, Path]],
    served: list[Served], until_idle: bool, probe: Callable[[str], Awaitable[None]], push_url: str | None, uptime: Uptime,
) -> int:
    queue = served[0].queue  # liveness is the worker's, not a repo's: any queue on this root's database reports it
    last, lock = ["running"], asyncio.Lock()
    await _report(queue, last, lock, uptime)
    keeper = asyncio.create_task(_keep_reporting(queue, last, lock, uptime))
    ticks = asyncio.create_task(_ticks(root, state, controller, worker, stranded, lanes, served, until_idle, probe, push_url, last, lock, uptime))
    try:
        return await _finish(ticks, keeper)
    finally:
        keeper.cancel()
        await asyncio.wait((ticks,))  # a cancelled one still ends its reply


async def _cleared(queue: LocalQueue, merge: MemberRouter, issue: dict, runs: list[dict]) -> bool | Literal["elsewhere"]:
    """Whether the cause of the issue's park is gone on every member it is on, or `ELSEWHERE` when a member the project no longer
    delivers to is named, or a PR has moved on (a fresh claim judges it). A parent is on the members its landed leaves touched, a leaf on its own."""
    leaf = (await asyncio.to_thread(queue.show, issue["identifier"]))["id"]
    landed = await queue.landed(leaf)
    members = merge.touched(landed) if landed else merge.member(await queue.assignment(leaf, issue["stage"], runs))
    if isinstance(members, Closed):
        return ELSEWHERE
    for stage in members.values() if isinstance(members, dict) else [members]:
        if not isinstance(stage, MergeStage | BranchMergeStage):
            return False
        asked = " ".join(item["q"] for item in (issue["park"]["result"] or {}).get("questions", ()))
        if (cleared := await stage.cleared(issue["park"]["code"], runs, issue["park"]["endReason"] or "", issue["stage"], asked)) is not True:
            return cleared
    return True


async def _preverify_cleared(queue: LocalQueue, verify: MemberRouter, issue: dict, runs: list[dict]) -> bool | Literal["elsewhere"]:
    if issue["stage"] != "verify" or not runs or runs[-1]["id"] != issue["park"]["claimId"]:
        return False
    identifier = issue["identifier"]
    leaf = (await asyncio.to_thread(queue.show, identifier))["id"]
    assignment = await queue.assignment(leaf, "verify", runs)
    receipt = published_receipt(leaf, assignment, runs)
    code = issue["park"]["code"]
    if receipt is not None and code == PREVERIFY_HEAD:
        if (push := receipt.get("push")) is None:
            return False
        receipt["observedHead"] = push["predecessor"]
    stored = issue["park"]["result"]
    # Compare JSON to preserve number and boolean types, including the push timestamps.
    if receipt is None or json.dumps(stored, sort_keys=True) != json.dumps(receipt, sort_keys=True):
        return False
    member = verify.member(assignment)
    if isinstance(member, Closed):
        return ELSEWHERE
    return isinstance(member, VerifyStage) and await member.cleared(identifier, receipt, code)


async def _requeue_cleared(root: Path, worker: Worker, queue: LocalQueue, stages: list[Stage]) -> bool:
    """Probe the parked issue's member and return it to the queue for a fresh stage preflight when ready."""
    merge = next((stage for stage in stages if isinstance(stage, MemberRouter) and stage.stage == "merge"), None)
    verify = next((stage for stage in stages if isinstance(stage, MemberRouter) and stage.stage == "verify"), None)
    if merge is None:
        return False
    requeued = False
    for issue in await asyncio.to_thread(queue.open_issues):
        park, identifier = issue.get("park"), issue["identifier"]
        if not park or park["class"] != "cause-clears" or identifier.partition("-")[0] != merge.project:  # the queue lists the whole root; another project's parks are checked with its own stages
            continue
        try:
            runs = await queue.runs(identifier)
            if park["code"] in PREVERIFY_WAITS:
                cleared = await _preverify_cleared(queue, verify, issue, runs) if verify is not None else False
            else:
                cleared = await _cleared(queue, merge, issue, runs)
        except GithubError as error:
            print(f"probe failed: {identifier}: {printable_line(str(error), ERROR_CHARS)}", flush=True)
            continue
        # A moved or changed PR requeues for a fresh claim to judge, even though the original cause did not clear.
        if cleared is False:
            continue
        observed = datetime.now(UTC).isoformat(timespec="milliseconds")
        async with worker.settling:
            if not may_claim(worker):
                return requeued
            changed = await asyncio.to_thread(queue.requeue_cleared, identifier, park["claimId"])
        if not changed:
            continue
        requeued = True
        print(f"requeued {identifier} {issue['stage']}", flush=True)
        if cleared == ELSEWHERE:
            continue
        time = datetime.now(UTC).strftime(TIME_FORMAT)
        observation = {"waitClaim": park["claimId"], "observedHead": park["result"]["head"]} if park["code"] == PREVERIFY_HEAD else {}
        write_evidence(root, "parks", f"probe-{identifier}-{time}",
                       {"issue": identifier, "code": park["code"], "time": time, "observedAt": observed, **observation})
    return requeued


async def _step_served(
    root: Path, state: Path, worker: Worker, served: list[Served], start: int, slot: int,
) -> tuple[Tick, Served, int]:
    """One step on `slot`: the repo the journaled run names (a journal without one falls back to turn order), else each
    served repo in turn from `start`. The first tick that is not idle ends the turn; idle means every repo was.
    Returns the tick, the repo it came from and where the next turn starts: after that repo, but at it after a recovery,
    whose replay is that repo's own work."""
    named = read_journal(state / "journal.json").get("run", {}).get("repo")
    turn = [index for index, repo in enumerate(served) if repo.repo == named]
    turn = turn or [(start + offset) % len(served) for offset in range(len(served))]
    for index in turn:
        tick = await step(root, state, worker=worker, slot=slot, queue=served[index].queue, agent=LOCAL_AGENT,
                          repo=served[index].repo, stages=served[index].stages)
        if tick.word != "idle":
            return tick, served[index], index if tick.word == "recovered" else index + 1
    return tick, served[index], start


async def _announce(tick: Tick, queue: LocalQueue, outbox: Outbox | None, root: Path) -> None:
    """Say what a tick did, and queue its push."""
    print(_line(tick), flush=True)
    if outbox is not None:
        await _queue_pushes(outbox, root, queue, tick)


async def _recover_stranded(
    root: Path, slots: Sequence[tuple[int, Path]], worker: Worker, served: list[Served], outbox: Outbox | None,
) -> dict[int, int]:
    """Recover the run each slot's journal names, one slot at a time, before the first claim: a past worker's leftover, on
    the repo its run names or else the first served: a run that holds its claim is only cleaned up, though its project was removed
    since; the claim of a repo that is there but not served is left to run out. A run with no claim yet whose repo has no project file
    any more is forgotten: it launched nothing, and its replay would claim in another repo's queue. A higher slot's run of another slot, or one with no claim yet on a repo
    not served, is a refused input: it is not that slot's to recover, or its replay would claim in the wrong repo's queue. Slot 0's is the worker's own journal; a pause a higher slot's journal
    carries (only an older worker or a hand edit writes one there) is the worker's, so it is copied to the worker journal
    first, then cleared from the slot. Returns, for each slot that recovered a run, the repo its next turn starts at."""
    starts = {}
    for slot, state in slots:
        path = state / "journal.json"
        journal = read_journal(path)
        run = journal.get("run", {})
        named = run.get("repo")
        foreign = slot and run and request_slot(run["requestId"]) != slot
        unclaimed = named and "token" not in run and all(repo.repo != named for repo in served)
        if unclaimed and not foreign and not (root / "repos" / f"{named}.json").exists():
            update(path, run=None)
        elif foreign or (slot and unclaimed):
            raise Refused(f"{path}: its run belongs to another slot or names a repo this worker does not serve")
        paused = path != worker.journal and bool(journal.get("paused"))
        if paused:
            held = read_journal(worker.journal)  # the worker's pause is the older: it keeps a reason of the same rank or a higher one
            update(worker.journal, paused=True, pauseReason=sticky_reason(journal.get("pauseReason"), held.get("pauseReason") if held.get("paused") else None))
            print(f"slot {slot}: moved its pause to the worker journal: {printable_line(str(journal.get('pauseReason')))}", flush=True)
        index = next((index for index, repo in enumerate(served) if repo.repo == named), 0)
        repo = served[index]
        tick = await recover(root, state, worker=worker, slot=slot, queue=repo.queue, agent=LOCAL_AGENT, repo=repo.repo,
                             stages=repo.stages)
        if tick is not None:
            starts[slot] = index  # the replay is that repo's own work, so its turn goes first
            await _announce(tick, repo.queue, outbox, root)
        if paused:
            clear_pause(path)
    if starts and outbox is not None:
        await outbox.flush()
    return starts


class _Slots:
    """Where each slot's step task is, and what the ticks so far have decided: the first stop (an exit code), the first
    failure of a step or of the loop's own work, and the slots idle since the last tick that did work. `awake` holds the slots whose step is past
    its wait, the only ones that count as the worker running."""

    def __init__(self, paths: dict[int, Path], worker: Worker, until_idle: bool, starts: dict[int, int], last: list[str]):
        self.paths, self.worker, self.until_idle, self.last = paths, worker, until_idle, last
        self.awake = set[int]()
        self.probed: float | None = None
        self.groomed: dict[str, float] = {}
        self.starts = {slot: starts.get(slot, 0) for slot in paths}
        self.running: dict[asyncio.Task, int] = {}
        self.pending, self.quiet = dict.fromkeys(paths, 0.0), set[int]()
        self.stop: int | None = None
        self.failure: Exception | None = None
        self.holding = False

    async def _step(self, root: Path, served: list[Served], slot: int, delay: float) -> tuple[Tick, Served, int]:
        await asyncio.sleep(delay)
        self.awake.add(slot)
        self.last[0] = "running"
        return await _step_served(root, self.paths[slot], self.worker, served, self.starts[slot], slot)

    def launch(self, root: Path, served: list[Served]) -> None:
        for slot, delay in self.pending.items():
            self.running[asyncio.create_task(self._step(root, served, slot, delay))] = slot
        self.pending.clear()

    def note(self, slot: int, word: str) -> None:
        """Decide what a finished tick means: a stop (the first one counts), a slot with nothing to do, or a slot to step again."""
        if word == "idle" and self.until_idle:
            self.quiet.add(slot)
        elif word in STOP_EXIT and (self.until_idle or word == "paused"):
            self.stop = STOP_EXIT[word] if self.stop is None else self.stop
            self.worker.admitting = False
        elif word == "usage":  # one provider: no slot claims until the window may have reopened (`_drained` waits, then `reopen`)
            self.worker.admitting, self.holding = False, True
        else:
            self.pending[slot] = WAIT_SECONDS.get(word, 0)
            if word != "idle":  # work was done: the slots that found none may find some now
                self.wake()

    def fail(self, error: Exception) -> None:
        self.failure = self.failure or error
        self.worker.admitting = False

    def replied(self, replies: asyncio.Task[int | None]) -> None:
        if not replies.cancelled() and isinstance(error := replies.exception(), Exception):
            self.fail(error)

    def reopen(self) -> None:
        """A healed pause or a spent usage window: every slot steps again."""
        self.worker.admitting, self.stop, self.holding = True, None, False
        self.pending, self.quiet = dict.fromkeys(self.paths, 0.0), set()

    def wake(self) -> None:
        """Give quiet slots another chance to claim, leaving active or delayed slots alone."""
        if self.worker.admitting and self.stop is None and not self.holding and self.quiet:
            self.pending.update(dict.fromkeys(self.quiet, 0.0))
            self.quiet.clear()

    def ended(self) -> bool:
        return self.until_idle and len(self.quiet) == len(self.paths)


async def _drained(
    slots: _Slots, root: Path, state: Path, probe: Callable[[str], Awaitable[None]], outbox: Outbox | None,
) -> int | None:
    """Nothing is in flight: give a pause its chance to heal, and say the exit code once the worker is done; None when it goes on."""
    healed = slots.stop == STOP_EXIT["paused"] and await _paused(root, state, probe, slots.until_idle, outbox)
    if outbox is not None and slots.stop is not None:
        await outbox.flush()
    if healed:
        slots.reopen()
        return None
    if slots.holding and slots.stop is None:  # nothing is in flight: wait out the window, then every slot steps again
        await asyncio.sleep(WAIT_SECONDS["usage"])
        slots.reopen()
        return None
    return slots.stop if slots.stop is not None else 0 if slots.ended() else None


async def _parent_done(tick: Tick, queue: LocalQueue) -> bool:
    """A parent's verify settled done: what the PM and the milestone audit follow. A leaf's live check also ends done at
    verify, but it has no parts, and only a parent has any."""
    if tick.word != "done" or tick.run is None or tick.run["stage"] != "verify":
        return False
    return tick.run["identifier"] in (await asyncio.to_thread(queue.parents)).values()


async def _pm_events(slots: _Slots, served: list[Served], ticked: Served, tick: Tick, parent_done: bool) -> None:
    """Run PM follow-up proposals on parent done AND sweep due backlog items on work completion or cadence."""
    if not slots.worker.admitting:
        return
    now = monotonic()
    for repo in [ticked, *(repo for repo in served if repo is not ticked)]:
        done = tick.run if repo is ticked and parent_done else None
        if not repo.pm:
            continue
        if line := await repo.pm.after(slots.paths[SLOT], slots.worker, repo.queue, done):
            print(line, flush=True)
        work_completed = repo is ticked and tick.word in ("done", "advance", "recovered")
        cadence_due = repo.repo not in slots.groomed or now - slots.groomed[repo.repo] >= GROOM_SECONDS
        if not (work_completed or cadence_due):
            continue
        slots.groomed[repo.repo] = monotonic()
        groom, promoted = await repo.pm.groom_tick(slots.paths[SLOT], slots.worker, repo.queue)
        if groom:
            print(groom, flush=True)
        if promoted > 0:
            slots.wake()


async def _finished(
    slots: _Slots, task: asyncio.Task, root: Path, served: list[Served], outbox: Outbox | None, last: list[str], lock: asyncio.Lock,
    uptime: Uptime,
) -> None:
    """One slot's step is done: report and say what it did, then run milestone audit BEFORE PM so PM triages new findings."""
    slot = slots.running.pop(task)
    slots.awake.discard(slot)
    if (error := task.exception()) is not None:
        slots.fail(error)  # ty: ignore[invalid-argument-type]
        return
    tick, ticked, slots.starts[slot] = task.result()
    slots.note(slot, tick.word)  # first: a stop closes admission before any await below lets a peer claim
    state = REPORTED_STATE.get(tick.word, "running")
    last[0] = "running" if slots.awake else "usage-hold" if slots.holding and state != "paused" else state
    await _report(ticked.queue, last, lock, uptime)
    await _announce(tick, ticked.queue, outbox, root)
    if outbox is not None and tick.word != "paused":  # a pause's push goes out with the heal's, in one flush
        await outbox.flush()  # the one flush of the tick, so a stalled receiver holds it for one timeout
    parent_done = await _parent_done(tick, ticked.queue)
    if parent_done and ticked.audit:
        if lines := await ticked.audit.run(slots.paths[slot], slot, slots.worker, ticked.queue, tick.run):
            print(*lines, sep="\n", flush=True)
    await _pm_events(slots, served, ticked, tick, parent_done)


async def _probe_parks(slots: _Slots, root: Path, served: list[Served]) -> None:
    slots.probed = monotonic()
    async with slots.worker.settling:
        admitting = may_claim(slots.worker)
    if not admitting:
        slots.wake()  # a quiet slot reports the pause through the normal tick
        return
    for repo in served:
        if await _requeue_cleared(root, slots.worker, repo.queue, repo.stages):
            slots.wake()
    if read_journal(slots.worker.journal).get("paused"):
        slots.wake()


async def _advance(
    slots: _Slots, root: Path, served: list[Served], outbox: Outbox | None, lock: asyncio.Lock, uptime: Uptime,
) -> None:
    """Start due slots and wait for a completion or the next queue check."""
    if slots.worker.admitting and (slots.pending or slots.quiet):
        if slots.probed is None or monotonic() - slots.probed >= PARK_PROBE_SECONDS:
            await _probe_parks(slots, root, served)
        if slots.worker.admitting:
            slots.launch(root, served)  # no await: every slot is started before any tick is handled
    if slots.running:
        timeout = None
        if slots.worker.admitting and slots.quiet and slots.probed is not None:
            timeout = min(WAIT_SECONDS["idle"], max(0.0, slots.probed + PARK_PROBE_SECONDS - monotonic()))
        done, _ = await asyncio.wait(slots.running, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        if not done:
            slots.wake()
        for task in done:
            await _finished(slots, task, root, served, outbox, slots.last, lock, uptime)
    if slots.worker.admitting and slots.ended():
        await _probe_parks(slots, root, served)


async def _ticks(
    root: Path, state: Path, controller: Controller, worker: Worker, stranded: Sequence[tuple[int, Path]], lanes: Sequence[tuple[int, Path]],
    served: list[Served], until_idle: bool, probe: Callable[[str], Awaitable[None]], push_url: str | None, last: list[str],
    lock: asyncio.Lock, uptime: Uptime,
) -> int:
    """The one loop over every slot, and the replies beside it: a step task per slot, each finished tick handled here and its slot stepped again
    after the wait the tick asks for. A stop clears `worker.admitting` and the loop drains: the steps in flight finish
    and settle (nothing is cancelled), then the first stop's exit code is the worker's, a failure of a step or of the replies, or an error of the loop's own work, is raised, and
    a pause is given the chance to heal. With until_idle the worker ends when every slot has been idle since the last
    tick that did work and the last reply, and no reply is owed."""
    outbox = Outbox(state, push_url) if push_url is not None else None
    starts = await _recover_stranded(root, [(SLOT, state), *stranded], worker, served, outbox)
    await sweep_pm(root, controller.runs, controller.agent, state)  # no PM or reply session runs yet: a PM directory now is a crashed one's
    slots = _Slots({SLOT: state, **dict(lanes)}, worker, until_idle, starts, last)
    idle = asyncio.Event()

    def reply_beside() -> asyncio.Task[int | None]:
        task = asyncio.create_task(_keep_replying(state, worker, served, until_idle, idle))
        task.add_done_callback(slots.replied)
        return task

    replies = reply_beside()
    try:
        while True:
            [error] = await asyncio.gather(_advance(slots, root, served, outbox, lock, uptime), return_exceptions=True)
            if isinstance(error, Exception):  # the loop's own work failed like a step: the runs in flight finish and settle, not cancelled
                slots.fail(error)
            if slots.running:
                continue
            if slots.failure is not None:
                raise slots.failure
            # A pause or a usage window is waited out here, so a reply that fails meanwhile ends the wait.
            code = await _finish(asyncio.create_task(_drained(slots, root, state, probe, outbox)), replies)
            if code is None:
                continue
            idle.set()
            code = code or await replies
            if code is not None:
                return code
            idle.clear()
            slots.reopen()
            replies = reply_beside()
    finally:
        for task in (*slots.running, replies):
            task.cancel()
        await asyncio.wait((replies,))  # it gives its try back and removes its run
        if sys.exception() is None and not replies.cancelled():  # an earlier failure, or Ctrl-C, stays the loop's outcome
            replies.result()


def drive(root: Path, state: Path, controller: Controller, served: list[Served], members: Sequence[tuple[str, str | None]], delivering: list[str], until_idle: bool,
          push_url: str | None, service: bool, stranded: Sequence[tuple[int, Path]] = (),
          lanes: Sequence[tuple[int, Path]] = (), provider: ProviderProbe | None = None) -> int:
    """The worker loop for the slot whose lock the caller holds and for each of `lanes` (a higher slot's number and state
    directory, its lock held too), after recovering each `stranded` slot's run, likewise; STOP_EXIT of the tick that
    stopped it, RESTART_EXIT when a deploy replaced its environment. `service` is recorded as the evidence of an unattended run (`lattice.eval.uptime`)."""
    controller.home.mkdir(mode=0o700, exist_ok=True)
    probe = partial(_probe, root, controller, members, delivering, provider, state)
    uptime = Uptime(root, service, bool(read_journal(state / "journal.json").get("paused")), datetime.now(UTC))
    try:
        code = asyncio.run(_loop(root, state, controller, Worker(state / "journal.json", root, controller.runs, controller.agent, provider=provider), stranded, lanes, served, until_idle, probe, push_url, uptime))
        uptime.end(datetime.now(UTC), next(word for word, stop in STOP_EXIT.items() if stop == code))
        return code
    except Superseded:
        print("restart", flush=True)
        return RESTART_EXIT


def stopped(error: Exception) -> int:
    """Say what stopped the worker; FAILED_EXIT."""
    print("error: " + printable_line(f"{type(error).__name__}: {error}", ERROR_CHARS), file=sys.stderr)
    return FAILED_EXIT


def _lock_slots(locks: ExitStack, root: Path, slots: int) -> tuple[list[tuple[int, Path]], list[tuple[int, Path]]]:
    """Lock every higher slot this worker uses or a past worker left a state directory for, in order. Returns the left
    ones (to recover) and the ones this worker runs (`slots` - 1 of them), each with its state directory. A slot another
    worker holds is a refused input, as slot 0 is."""
    left = sorted(int(path.name) for path in (root / "state/slots").glob("[1-3]") if path.is_dir())
    held = {}
    for slot in sorted({*left, *range(1, slots)}):
        try:
            held[slot] = locks.enter_context(locked_state(root, slot))
        except LockBusy:
            raise Refused(f"{root / 'state/slots' / str(slot)}: another worker holds this slot") from None
    return [(slot, held[slot]) for slot in left], [(slot, held[slot]) for slot in range(1, slots)]


def require_no_stranded(root: Path) -> None:
    """A higher slot's journaled run is a past worker's: only the worker recovers it, so a command that drives slot 0
    alone refuses a root that has one."""
    for path in sorted((root / "state/slots").glob("[1-3]/journal.json")):
        if "run" in read_journal(path):
            raise Refused(f"{path}: a run is journaled; start the worker, which recovers it first")


def run_worker(
    root: Path, host: HostConfig, projects: list[Project], queue_for: Callable[[Project], LocalQueue], until_idle: bool,
    service: bool,
) -> int:
    """STOP_EXIT of the tick that stopped it, FAILED_EXIT when a tick raised, RESTART_EXIT when a deploy replaced its environment."""
    controller = _controller(root, host)
    if not agent_can_use_runs(controller.agent, controller.runs):
        raise Refused("host.json: runsDir: the agent's read/write preflight failed")
    if host.githubApp is not None and any(not is_folder(profile.origin) for project in projects for profile in project.profiles):
        try:  # the key and GitHub's answer to it are checked now, not at the first merge, when a project delivers to GitHub
            controller_gh_config(controller)
        except AppTokenError as error:
            raise Refused(f"host.json: githubApp: {error}") from None
    health: dict[str, Any] = {}
    served = [
        Served(
            project.name, queue_for(project), _stages(root, host, project, controller, health),
            _pm(root, host, project, controller, health), _milestone_audit(root, host, project, controller, health),
            _replies(root, host, project, controller),
        )
        for project in projects
    ]
    provider = ProviderProbe(root, session_runner(root, host, projects[0].profiles, controller, health)) if host.providerProbe else None
    try:
        with ExitStack() as locks:  # the slots are this worker's from here to its exit, not only during a step
            state = locks.enter_context(locked_state(root, SLOT))
            stranded, lanes = _lock_slots(locks, root, host.slots)
            members = [(member.origin, member.base_branch) for project in projects for member in project.members.values()]
            delivering = [profile.origin for project in projects for profile in project.profiles]
            return drive(root, state, controller, served, members, delivering, until_idle, host.pushUrl, service, stranded, lanes, provider)
    except STOPPED as error:
        return stopped(error)


def resume(root: Path) -> None:
    """Clear the slot's pause and its infra streak, and say which pause it was."""
    with locked_state(root, SLOT) as state:
        journal = read_journal(state / "journal.json")
        if "run" in journal:
            raise Refused("a run is journaled; start the worker, which recovers it first")
        if not journal.get("paused"):
            raise Refused("the worker is not paused")
        pause_request(state / "journal.json").unlink(missing_ok=True)  # first: a crash between the two leaves a pause, not a live request
        clear_pause(state / "journal.json")
        print(f"cleared: {printable_line(str(journal.get('pauseReason')))}", flush=True)


def pause(root: Path) -> None:
    """Pause the slot as the owner: now when no worker holds it, else by a request the worker takes up between runs."""
    try:
        with locked_state(root, SLOT) as state:
            path = state / "journal.json"
            journal = read_journal(path)
            reason = journal.get("pauseReason")
            if journal.get("paused") and recovery_for(reason) == "manual":
                raise Refused(f"the worker is already paused: {printable_line(str(reason))}")
            update(path, paused=True, pauseReason=OWNER_PAUSE)
            pause_request(path).unlink(missing_ok=True)
            print("paused", flush=True)
    except LockBusy:
        pause_request(root / "state" / "journal.json").touch()
        print("pause requested: the worker stops after its current run", flush=True)
