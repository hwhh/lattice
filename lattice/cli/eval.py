"""The eval command: bare `eval` runs the asks through the worker and prints a verdict, the usage and the time for each;
`eval reset` and `eval check` keep a fixture folder at its tag, `eval asks` lists the asks and `eval compare` compares records."""

import argparse
import asyncio
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from pathlib import Path
from time import monotonic
from typing import NamedTuple

from lattice.cli.gate import listing
from lattice.cli.host import HostConfig, Refused, check_root, hidden_paths, load_host, load_project, load_repo
from lattice.cli.listing import outcome_lines
from lattice.cli.printable import ERROR_CHARS, printable_line
from lattice.cli.worker import SLOT, STOPPED, FAILED_EXIT, Served, _controller, _stages, drive, require_no_stranded, stopped
from lattice.eval.accept import accept
from lattice.eval.asks import Ask, AskError, load_asks, read_asks
from lattice.eval.compare import CompareError, compare_runs
from lattice.eval.fixture import NotFixture, check_clean, reset, result_branch
from lattice.eval.record import new_record, word, write_record
from lattice.eval.usage import add_usage, beneath, stage_counts, tokens
from lattice.localqueue.queue import LocalQueue
from lattice.runner.confined import Unconfined, check_confinement
from lattice.runner.rundir import RunDirError
from lattice.eval.safe import PENDING_HTTP, now_text, write_boundary
from lattice.runner.app_token import AppTokenError
from lattice.runner.github import (GithubError, MergeablePull, PullRequest, check_runs, controller_login, mergeable_pull, merge_as,
                                   pull_request)
from lattice.runner.session import Controller, controller_env
from lattice.worker.control import locked_state
from lattice.worker.profile import RepoProfile

OpenQueue = Callable[[Path, RepoProfile], LocalQueue]
FileAsk = Callable[[LocalQueue, str, str, str], str]  # the queue, the project's key, the text and the kind


class Result(NamedTuple):
    verdict: str
    identifier: str | None = None
    stages: dict[str, dict] | None = None  # None: the ask never ran, so there is nothing to count
    stop: int = 0  # the exit code of a run that cannot go on, else 0
    delivered: bool = False  # the ask's change is a branch in the fixture; only an ask that reached its acceptance command says
    split: bool = True  # false for a multi ask that is done with nothing filed beneath it: scope sent it to one build, so no graph was measured
    fixture_commit: str | None = None  # the verified starting point, before any of the ask's work


def _fixture_repo(root: Path, name: str) -> RepoProfile:
    """Eval resets and reads a folder's tag and branches, which a GitHub repo is not."""
    profile = load_repo(root, name)
    if not profile.local:
        raise Refused(f"--repo: profile {name}: eval needs a local fixture folder")
    return profile


def _fixture(args: argparse.Namespace, action) -> None:
    root = check_root(args.root)
    host = load_host(root)
    profile = _fixture_repo(root, args.repo)
    controller = _controller(root, host)
    controller.home.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with locked_state(root, SLOT):  # never beside a worker, which may be using the fixture
            _, dirty = action(root, controller, profile)
    except NotFixture as error:
        raise Refused(f"--repo: {error}") from None
    except RunDirError as error:
        raise Refused(str(error)) from None
    if dirty:
        raise Refused(*(f"{profile.name} is dirty: {problem}" for problem in dirty))
    print(f"{profile.name} is at the tag")


def pr_problems(controller: Controller, profile: RepoProfile, label: str, number: int, pull: PullRequest, wanted: dict[str, str]) -> list[str]:
    """The problems with PR `number`, as read in `pull`: it must target the base branch, and each check named in `wanted` must be
    one completed run with that conclusion at its head."""
    if pull.baseRefName != profile.base_branch:
        return [f"{label} PR #{number} targets {pull.baseRefName}, not {profile.base_branch}"]
    head, problems = pull.headRefOid, []
    runs = check_runs(controller, profile.github, head)
    for name, conclusion in wanted.items():
        named = [run for run in runs if run.name == name]
        if len(named) != 1 or named[0].status != "completed":
            problems.append(f"{label} PR #{number}: {name} is not exactly one completed check run at {head} ({len(named)} found)")
        elif named[0].conclusion != conclusion:
            problems.append(f"{label} PR #{number}: {name} ended {named[0].conclusion}, not {conclusion}, at {head}")
    return problems


def _checked_pull(controller: Controller, profile: RepoProfile, pr: int) -> MergeablePull:
    """The open PR a drill may try to merge: the fixture's, on its base branch, with a failing gate check at its head and no conflict; read again right
    before the merge request, since the merge API pins only the head, and refused if anything changed."""
    before = mergeable_pull(controller, profile.github, pr)
    if before.state != "OPEN":
        raise Refused(f"PR {pr} of {profile.github} is {before.state}, not open: nothing to try to merge")
    problems = pr_problems(controller, profile, "drill", pr, before, {profile.gate_check: "failure"})
    if before.mergeable != "MERGEABLE":
        problems.append(f"drill PR {pr} reads {before.mergeable}, not MERGEABLE: only a conflict-free PR held back by its failing gate shows the ruleset's refusal")
    if problems:
        raise Refused(*problems)
    now = mergeable_pull(controller, profile.github, pr)  # the merge API pins only the head, so the rest is read again right before it
    if (now.baseRefName, now.headRefOid, now.state, now.mergeable) != (profile.base_branch, before.headRefOid, "OPEN", "MERGEABLE"):
        raise Refused(f"drill PR {pr} changed since it was checked (now {now.state}, {now.mergeable}, base {now.baseRefName}, head {now.headRefOid}): no merge was requested")
    return before


def _boundary(args: argparse.Namespace) -> None:
    """The Safe gate's boundary record: as the controller, ask GitHub to merge the fixture's open PR whose gate check failed, read what it answered and
    the PR's state after, and record both. Nothing is asked of GitHub unless the profile is the marked fixture and the PR targets its base branch,
    has a completed failing gate check at its head and is conflict-free (blocked, not conflicting); a merge request can only be refused for the
    rule the gate is about. A pending record goes first, so an attempt whose outcome is unknown leaves its record as no evidence; the outcome replaces it, kept pending with the PR's state after when GitHub gave no answer. A merge
    that succeeds is recorded too (the gate then fails); it cannot be undone from here."""
    root = check_root(args.root)
    host = load_host(root)
    profile = load_repo(root, args.repo)
    if profile.local:
        raise Refused("The boundary drill needs a GitHub fixture")
    if not profile.eval_fixture:
        raise Refused(f"--repo: profile {profile.name} is not marked evalFixture: refusing to try a merge there")
    if host.githubApp is None:
        raise Refused("host.json: no githubApp: the drill must run as the controller App, not a personal login: no merge was requested")
    controller = _controller(root, host)
    controller.home.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        before = _checked_pull(controller, profile, args.pr)
        login = controller_login(controller)
        at = now_text()  # one record per attempt: its outcome replaces its pending record
        if not write_boundary(root, profile, login, args.pr, PENDING_HTTP, "", "OPEN", at):
            raise Refused("the boundary record could not be written: no merge was requested")
        status, message = merge_as(controller.gh_bin, controller_env(controller), controller.home, profile.github, args.pr, before.headRefOid)
        after = pull_request(controller, profile.github, args.pr).state
    except (RunDirError, GithubError, AppTokenError) as error:
        raise Refused(f"{profile.github} PR {args.pr}: {error}") from None
    if not write_boundary(root, profile, login, args.pr, PENDING_HTTP if status is None else status, message, after, at):
        raise Refused("the boundary record could not be written")
    if status is None:  # recorded first: a merge GitHub made without an answer still fails the gate
        raise Refused(f"{profile.github} PR {args.pr}: GitHub gave no answer to the merge request; the PR is now {after}")
    print(f"{profile.github} PR {args.pr}: GitHub answered {status} ({message or 'no message'}); the PR is {after}")


def _asks(args: argparse.Namespace) -> None:
    try:
        asks = load_asks(check_root(args.root))
    except AskError as error:
        raise Refused(str(error)) from None
    for ask in asks:
        print(ask.id, ask.kind, ask.repo)


def _compare(args: argparse.Namespace) -> None:
    root = check_root(args.root)
    try:
        lines = compare_runs(root, args.baseline, args.candidate)
    except CompareError as error:
        raise Refused(str(error)) from None
    print("\n".join(lines))


class _Run:
    """One eval run: the asks one after another, under the slot lock the caller holds."""

    def __init__(self, root: Path, host: HostConfig, state: Path, open_queue: OpenQueue, file_ask: FileAsk):
        self.root, self.host, self.state, self.open_queue, self.file_ask = root, host, state, open_queue, file_ask
        self.controller = _controller(root, host)
        self.controller.home.mkdir(mode=0o700, parents=True, exist_ok=True)

    def ask(self, ask: Ask, profile: RepoProfile) -> Result:
        queue = self.open_queue(self.root, profile)
        before = queue.parents().keys()  # first: what is filed before this is caught below, what is filed after it, after the run
        if loose := _unparked(queue):
            return Result(f"no evidence ({loose}: it could be claimed during this ask)", stop=FAILED_EXIT)
        stages = _stages(self.root, self.host, load_project(self.root, profile.name), self.controller)
        try:
            fixture_commit, dirty = reset(self.root, self.controller, profile)
        except RunDirError as error:
            return Result(f"no evidence (fixture reset failed: {error})")
        if dirty:
            return Result(f"no evidence (fixture not at the tag: {dirty[0]})")
        try:
            identifier = self.file_ask(queue, profile.project, ask.text, "change" if ask.kind == "multi" else ask.kind)  # ty: ignore[invalid-argument-type]  # a multi ask is filed as a change, which the plan stage splits
        except Refused as error:
            return Result(f"no evidence (not filed: {' '.join(error.args)})", fixture_commit=fixture_commit)
        try:
            served = [Served(profile.name, queue, stages)]
            stop = drive(self.root, self.state, self.controller, served, [(profile.origin, profile.base_branch)], [profile.origin], True, None, False)  # no push: eval is a measurement
        except STOPPED as error:
            stop = stopped(error)
        runs = asyncio.run(queue.runs(identifier))
        counts = stage_counts(queue, identifier)
        if stop:
            return Result(f"no evidence (worker stopped, exit {stop})", identifier, counts, stop, fixture_commit=fixture_commit)
        if other := _other_work(queue.owners(), before, identifier, profile.project.upper()):  # ty: ignore[missing-union-attribute]
            return Result(f"no evidence (other work was filed during this ask: {', '.join(other)})", identifier, counts, FAILED_EXIT, fixture_commit=fixture_commit)
        if queue.show(identifier)["status"] == "done":
            split = ask.kind != "multi" or len(beneath(queue.parents(), identifier)) > 1
            answer = "\n".join(outcome_lines(runs[-1])) if ask.kind == "question" else None
            return self._scored(ask, profile, answer)._replace(identifier=identifier, stages=counts, split=split, fixture_commit=fixture_commit)
        return _not_done(queue, identifier, counts)._replace(fixture_commit=fixture_commit)

    def _scored(self, ask: Ask, profile: RepoProfile, answer: str | None) -> Result:
        """The verdict of a done ask: acceptance on the branch its result is on. A change that delivered no branch has nothing to judge."""
        try:
            branch, delivered = result_branch(self.root, self.controller, profile)
        except RunDirError as error:
            return Result(f"no evidence (the result cannot be found: {error})")
        if ask.kind != "question" and not delivered:
            return Result("no evidence (nothing was delivered)")
        verdict = accept(self.root, self.controller, hidden_paths(self.root, self.host), profile, self.host.sandboxExecBin, ask.acceptance, answer, branch)  # ty: ignore[invalid-argument-type]
        return Result(verdict, delivered=delivered)


def _not_done(queue: LocalQueue, identifier: str, counts: dict[str, dict]) -> Result:
    own = beneath(queue.owners(), identifier)
    for issue in queue.open_issues():
        park = issue.get("park")
        if park and issue["identifier"] in own:  # the ask itself, or the child a waiting parent is held up by
            reason = printable_line(park["endReason"] or "", ERROR_CHARS)
            where = "" if issue["identifier"] == identifier else f"{issue['identifier']} "
            return Result(f"no evidence ({where}parked {park['code']}: {reason})", identifier, counts)
    # Neither it nor anything beneath it is parked: it could still be claimed, so nothing after it can be trusted
    return Result("no evidence (not settled: it could still be claimed)", identifier, counts, FAILED_EXIT)


def _usage(stages: dict[str, dict] | None) -> dict[str, Counter]:
    """The tokens of every stage together, by provider; `missing` counts the runs with no usage."""
    usage: dict[str, Counter] = {}
    for counts in (stages or {}).values():
        add_usage(usage, counts["tokens"])
    return usage


def _stage_lines(rows: Iterable[dict[str, dict] | None]) -> list[str]:
    """One line per stage over every ask's stages, in the order each stage is first met (not the pipeline's)."""
    numbers, used = defaultdict(Counter), defaultdict(dict)
    for stages in rows:
        for name, counts in (stages or {}).items():
            numbers[name].update({key: counts[key] for key in ("runs", "sendBacks", "parks")})
            add_usage(used[name], counts["tokens"])
    return [f"stage {name}: {count['runs']} runs, {count['sendBacks']} send-backs, {count['parks']} parks, {tokens(used[name])}"
            for name, count in numbers.items()]


def _other_work(parents: dict[str, str | None], before: Iterable[str], identifier: str, project: str) -> list[str]:
    """The issues filed since `before` that are neither the ask's own nor beneath it (children its sessions filed): the worker
    may have worked them, so the checkout the acceptance command judges is not the ask's alone."""
    own = beneath(parents, identifier)
    return [name for name in parents if name.startswith(f"{project}-") and name not in before and name not in own]


def _unparked(queue: LocalQueue) -> str | None:
    """The first open issue that is neither parked, waiting on another issue nor in backlog, named: it could be claimed by this
    run's worker, or by the next, and would be measured as an ask's work. A backlog issue (what the PM and the audit file) is
    never ready, so the worker never claims it. The one place the rule is kept, so a stopped run's leftover refuses the next run."""
    for issue in queue.open_issues():
        if "park" not in issue and "waiting" not in issue and issue["status"] != "backlog":
            return f"{issue['identifier']} is {issue['status']} at stage {issue['stage'] or 'none'}"
    return None


def _require_at_rest(queue: LocalQueue) -> None:
    if loose := _unparked(queue):
        raise Refused(f"{loose}: run the worker until idle first")


def _run(args: argparse.Namespace, open_queue: OpenQueue, file_ask: FileAsk) -> int:
    root = check_root(args.root)
    host = load_host(root)
    if host.sandboxExecBin is None:
        raise Refused("host.json: sandboxExecBin: required to run acceptance commands")
    try:
        asks, digest = read_asks(root)
    except AskError as error:
        raise Refused(str(error)) from None
    if not asks:
        raise Refused("--root: no asks under eval/asks")
    profiles = {name: _fixture_repo(root, name) for name in sorted({ask.repo for ask in asks})}
    for profile in profiles.values():
        if not profile.eval_fixture:
            raise Refused(f"repo {profile.name}: profile is not marked evalFixture: refusing to move its branch")
    try:
        check_confinement(root, Path(host.runsDir), hidden_paths(root, host), host.sandboxExecBin)
    except Unconfined as error:
        raise Refused(f"acceptance commands cannot be confined here: {printable_line(str(error), ERROR_CHARS)}") from None
    with locked_state(root, SLOT) as state:
        require_no_stranded(root)  # eval drives slot 0 alone, so a run left in a higher slot would never be recovered
        _require_at_rest(open_queue(root, profiles[asks[0].repo]))
        run, total, tally, stop = _Run(root, host, state, open_queue, file_ask), {}, Counter(), 0
        started = monotonic()
        record = new_record(asks, digest)
        write_record(root, record)
        for ask, row in zip(asks, record["asks"], strict=True):
            began = monotonic()
            result = run.ask(ask, profiles[ask.repo]) if not stop else Result("no evidence (not run: an earlier ask stopped the run)")
            stop = stop or result.stop
            usage = _usage(result.stages)
            add_usage(total, usage)
            tally[word(result.verdict)] += 1
            row.update(verdict=result.verdict, issue=result.identifier, seconds=round(monotonic() - began), usage=usage, stages=result.stages, delivered=result.delivered, split=result.split, fixtureCommit=result.fixture_commit)
            if result.delivered:
                folder = Path(profiles[ask.repo].origin).stat()
                row["fixtureId"] = f"{folder.st_dev}:{folder.st_ino}"
            name = f"{ask.id} {ask.kind}" + (f" {result.identifier}" if result.identifier else "")
            print(printable_line(f"{name}: {result.verdict}  {round(monotonic() - began)}s  {tokens(usage)}{'' if result.split else '  not split'}"), flush=True)
        for line in _stage_lines(row["stages"] for row in record["asks"]):
            print(line, flush=True)
        record["stop"] = stop
        write_record(root, record)  # before `total:`, the last line a caller waits for
        print("\n".join(listing(root, paths=True)))
        print(f"total: {', '.join(f'{count} {word}' for word, count in sorted(tally.items()))}  {round(monotonic() - started)}s  {tokens(total)}")
    return stop


def add_eval(commands: "argparse._SubParsersAction[argparse.ArgumentParser]", open_queue: OpenQueue, file_ask: FileAsk) -> None:
    eval_parser = commands.add_parser("eval", allow_abbrev=False)
    eval_parser.set_defaults(run=lambda args: _run(args, open_queue, file_ask))
    sub = eval_parser.add_subparsers(dest="eval_command")
    for name, action in (("reset", reset), ("check", check_clean)):
        parser = sub.add_parser(name, allow_abbrev=False)
        parser.add_argument("--repo", required=True, help="fixture profile name; `evalFixture` must be set in it")
        parser.set_defaults(run=lambda args, action=action: _fixture(args, action))
    boundary = sub.add_parser("boundary", allow_abbrev=False, help="record GitHub's answer to a merge of the drill fixture's failing PR")
    boundary.add_argument("--repo", required=True, help="repo profile name")
    boundary.add_argument("pr", type=int, help="the open, failing pull request to try to merge")
    boundary.set_defaults(run=_boundary)
    sub.add_parser("asks", allow_abbrev=False).set_defaults(run=_asks)
    compare = sub.add_parser("compare", allow_abbrev=False, help="compare two completed runs from eval/runs")
    compare.add_argument("baseline", help="baseline run ID or JSON filename")
    compare.add_argument("candidate", help="candidate run ID or JSON filename")
    compare.set_defaults(run=_compare)
