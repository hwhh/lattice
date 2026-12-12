"""python -m lattice --root <dir> <command>."""

import argparse
import asyncio
from collections.abc import Callable, Mapping, Sequence
from functools import partial
from pathlib import Path
import sys
from typing import NamedTuple

from lattice.cli.answer import answer, decisions, dismiss, redirect
from lattice.cli.audit import add_audit
from lattice.cli.deploy import run as deploy
from lattice.cli.eval import add_eval
from lattice.cli.gate import add_gate
from lattice.cli.followup import follow_up, retry_closed
from lattice.cli.host import Refused, check_root, load_host, load_project, load_repos
from lattice.cli import service
from lattice.cli.listing import cost_lines, issue_lines, outcome_lines, result_lines, structure_lines, worker_lines
from lattice.cli.log import add_log
from lattice.cli.onboard import add_onboard
from lattice.cli.plan import plan
from lattice.cli.printable import ERROR_CHARS, TITLE_CHARS, printable_line
from lattice.cli.provider import provider
from lattice.cli.worker import STOP_EXIT, pause, resume, run_worker
from lattice.localqueue.queue import LOCAL_AGENT, LocalQueue, capacity_for
from lattice.state.errors import DomainError
from lattice.state.executors import PROVIDERS
from lattice.state.model_tiers import TierError
from lattice.state.queue import DEFAULT_REPO, DispatchConfig, QueueScope
from lattice.team.autopilot import AutopilotError, undo
from lattice.worker.control import LockBusy, pin_environment, watch_repos
from lattice.worker.oracle import MAX_QUESTION
from lattice.worker.profile import RepoProfile
from lattice.worker.project import Project
from lattice.worker.queue_models import Stage
from lattice.worker.wire import WorkerQueueError


def _utf8_size(text: str) -> int:
    return len(text.encode("utf-8"))


class Ask(NamedTuple):
    stage: Stage
    size: Callable[[str], int]
    limit: int


QUESTION = Ask("answer", len, MAX_QUESTION)
FOLLOW_UP = Ask("answer", len, 2000)  # leaves room under QUESTION for the earlier question and answer
CHANGE = Ask("plan", _utf8_size, 32 * 1024)
ASKS = {"question": QUESTION, "change": CHANGE}


FLAGS = {"root": "--root", "repo": "--repo"}


def _check_utf8(args: argparse.Namespace) -> None:
    """Bytes of argv that are not UTF-8 arrive as lone surrogates, which SQLite cannot store."""
    for name, value in vars(args).items():
        if not isinstance(value, str):
            continue
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            raise Refused(f"{FLAGS.get(name, name)}: is not valid UTF-8") from None


def _check_text(text: str, ask: Ask) -> None:
    if not text.strip():
        raise Refused("text: must not be empty")
    if ask.size(text) > ask.limit:
        raise Refused("text: is too long")


def _database(root: Path) -> Path:
    return root / "db" / "lattice.sqlite"


def _queue(
    root: Path, repo: str, repos: Mapping[str, str], ask_token_budget: int | None = None, slots: int = 1, *, github: str | None = None,
    members: Mapping[str, str] | None = None,
) -> LocalQueue:
    """Only the worker claims, so only it is given more than one slot; with more, the queue also holds the file rule."""
    config = DispatchConfig(capacity_for(slots), repos, None, file_rule=slots > 1)
    return LocalQueue(_database(root), config, QueueScope(LOCAL_AGENT, repo), ask_token_budget, github=github, members=members)


def _profile_queue(root: Path, profile: RepoProfile, slots: int = 1) -> LocalQueue:
    return _queue(root, profile.name, {profile.project.upper(): profile.name},  # ty: ignore[missing-union-attribute]
                  profile.ask_token_budget, slots, github=None if profile.local else profile.github)


def _project_queue(root: Path, project: Project, slots: int = 1) -> LocalQueue:
    """The queue of a project a worker serves: a project of one member keeps that member's origin, a project of several maps each
    deliverable member's key to its origin."""
    if (profile := project.served) is not None:
        return _profile_queue(root, profile, slots)
    members = {key: member.origin for key, member in project.members.items() if member.profile is not None}
    return _queue(root, project.name, {project.key.upper(): project.name}, project.ask_token_budget, slots, members=members)


def _init(args: argparse.Namespace) -> None:
    root = check_root(args.root)
    load_host(root)
    project = load_project(root, args.repo)
    database = _database(root)
    database.parent.mkdir(mode=0o700, exist_ok=True)
    database.parent.chmod(0o700)
    database.touch(mode=0o600)
    database.chmod(0o600)
    _queue(root, project.name, {project.key.upper(): project.name}).ensure_project(project.title or project.name, project.key.upper(), rename=project.title is not None)
    for key, member in project.members.items():
        deliver = "yes" if member.undeliverable is None else f"no ({member.undeliverable})"
        print(f"{key}  {member.origin}  {member.base_branch or 'HEAD'}  can deliver: {deliver}")
    for line in project.skipped:
        print(f"left out: {printable_line(line)}", file=sys.stderr)


def _open_queue(root: Path, profile: RepoProfile) -> LocalQueue:
    if not _database(root).is_file():
        raise Refused("--root: no database here; run init first")
    return _profile_queue(root, profile)


def _file_ask(queue: LocalQueue, project: str, text: str, kind: str) -> str:
    ask = ASKS[kind]
    _check_text(text, ask)
    title = text.strip().splitlines()[0][:TITLE_CHARS]
    return queue.file(project, stage=ask.stage, title=title, description=text)


def _file(args: argparse.Namespace, kind: str) -> None:
    root = check_root(args.root)
    project = load_project(root, args.repo)
    if not _database(root).is_file():
        raise Refused("--root: no database here; run init first")
    print(_file_ask(_project_queue(root, project), project.key, args.text, kind))


def _followup(args: argparse.Namespace) -> None:
    root = check_root(args.root)
    _check_text(args.text, FOLLOW_UP)
    if not _database(root).is_file():
        raise Refused("--root: no database here; run init first")
    queue = _queue(root, DEFAULT_REPO, {})
    earlier = queue.show(args.identifier)
    reply = queue.closure(args.identifier) if earlier["status"] == "canceled" else None
    if reply is None:
        ask, description = FOLLOW_UP, follow_up(args.text, earlier, asyncio.run(queue.runs(args.identifier)), QUESTION.limit)
    else:
        ask, description = CHANGE, retry_closed(args.text, earlier, reply, CHANGE.limit)
    title = args.text.strip().splitlines()[0][:TITLE_CHARS]
    print(queue.file(earlier["projectId"], stage=ask.stage, title=title, description=description))


def _show(args: argparse.Namespace) -> None:
    root = check_root(args.root)
    if not _database(root).is_file():
        raise Refused("--root: no database here; run init first")
    queue = _queue(root, DEFAULT_REPO, {})
    issue = queue.show(args.identifier)
    runs = asyncio.run(queue.runs(args.identifier))
    print(f"status: {printable_line(issue['status'])}\nstage: {printable_line(issue['stage'] or 'none')}")
    for line in result_lines(runs):
        print(line)
    if (reply := queue.closure(args.identifier)) is not None and issue["status"] == "canceled":
        print(f"closed: {printable_line(reply)}")
    for line in outcome_lines(runs[-1]) if runs and issue["status"] != "canceled" else ():
        print(line)
    for line in structure_lines(queue, issue):
        print(line)
    for line in cost_lines(queue, args.identifier):
        print(line)


def _list(args: argparse.Namespace) -> None:
    root = check_root(args.root)
    if not _database(root).is_file():
        raise Refused("--root: no database here; run init first")
    queue = _queue(root, DEFAULT_REPO, {})
    for line in worker_lines(queue.worker_status()) + issue_lines(queue.open_issues(), args.parked):
        print(line)


def _load_problem(root: Path) -> str | None:
    try:
        load_repos(root)
    except Refused as error:
        return printable_line("; ".join(error.args))
    return None


def _worker(args: argparse.Namespace) -> int:
    pin_environment()
    root = check_root(args.root)
    host = load_host(root)
    if args.service and args.repo is None:  # only launchd relaunches the exit a change causes
        watch_repos(root / "repos", lambda: _load_problem(root))  # first: a file that lands while loading restarts the worker
    projects = [load_project(root, args.repo)] if args.repo is not None else load_repos(root)
    if not _database(root).is_file():
        raise Refused("--root: no database here; run init first")
    code = run_worker(root, host, projects, partial(_project_queue, root, slots=host.slots), args.until_idle, args.service)
    return 0 if args.service and code == STOP_EXIT["paused"] else code


def _resume(args: argparse.Namespace) -> None:
    root = check_root(args.root)
    resume(root)
    service.kick(root)


def _autopilot(args: argparse.Namespace) -> None:
    root = check_root(args.root)
    try:
        undo(root, args.identifier)
    except AutopilotError as error:
        raise Refused(f"identifier: {error}") from None


def _comment(args: argparse.Namespace) -> None:
    root = check_root(args.root)
    if not _database(root).is_file():
        raise Refused("--root: no database here; run init first")
    _check_text(args.text, FOLLOW_UP)
    created = _queue(root, DEFAULT_REPO, {}).comment(args.identifier, args.text, author_role="owner", author="owner")
    print(f"commented {created['identifier']}")


def _triage(args: argparse.Namespace) -> None:
    root = check_root(args.root)
    if not _database(root).is_file():
        raise Refused("--root: no database here; run init first")
    reason = (args.reason or f"Owner {args.action}d {args.identifier}").strip()
    done = _queue(root, DEFAULT_REPO, {}).triage(
        args.identifier, args.action, reason, author="owner", author_role="owner", resolution=args.resolution,
    )
    print(f"{done['action']} {done['issue']['identifier']} -> {done['issue']['status']}")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m lattice", allow_abbrev=False)
    parser.add_argument("--root", required=True, help="private root directory (absolute, mode 0700)")
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name: str, run: Callable[[argparse.Namespace], int | None], *arguments: str) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, allow_abbrev=False)
        for argument in arguments:
            sub.add_argument(argument)
        sub.set_defaults(run=run)
        return sub

    def with_repo(sub: argparse.ArgumentParser) -> argparse.ArgumentParser:
        sub.add_argument("--repo", required=True, help="repo profile name")
        return sub

    with_repo(command("init", _init))
    with_repo(command("question", lambda args: _file(args, "question"), "text"))
    with_repo(command("change", lambda args: _file(args, "change"), "text"))
    with_repo(command("ask", lambda args: _file(args, "change"), "text"))
    with_repo(command("plan", plan, "text"))
    command("followup", _followup, "identifier", "text")
    command("show", _show, "identifier")
    command("list", _list).add_argument("--parked", action="store_true", help="only the parked issues (the worker line still leads)")
    command("answer", answer, "identifier", "text")
    command("redirect", redirect, "identifier", "text")
    command("comment", _comment, "identifier", "text")
    triage_sub = command("triage", _triage, "identifier")
    triage_sub.add_argument("--action", required=True, choices=("promote", "comment", "defer", "close"))
    triage_sub.add_argument("--reason", default="", help="rationale recorded as a triage comment")
    triage_sub.add_argument("--resolution", choices=("completed", "duplicate", "superseded", "stale", "wontfix"))
    command("decisions", decisions)
    command("dismiss", dismiss, "identifier")
    switch = command("provider", provider)
    switch.add_argument("name", nargs="?", help=f"{', '.join(PROVIDERS)} (none: list them), or check")
    switch.add_argument("state", nargs="?", help="on or off; with check, the one to check (none: all)")
    worker = command("worker", _worker)
    worker.add_argument("--repo", help="serve only this repo profile (default: every profile in the root)")
    worker.add_argument("--until-idle", action="store_true", help="stop at the first idle tick (exit 0) or usage hold (exit 4)")
    worker.add_argument("--service", action="store_true", help="under launchd: exit 0 when paused, so it is not restarted")
    command("resume", _resume)
    autopilot = command("autopilot", _autopilot)
    autopilot.add_argument("action", choices=("undo",))
    autopilot.add_argument("identifier")
    command("pause", lambda args: pause(check_root(args.root)))
    command("deploy", deploy, "repository", "commit")
    sub = command("service", service.run)
    sub.add_argument("action", choices=("install", "uninstall"))
    sub.add_argument("--repo", help="repo profile name (install)")
    add_eval(commands, _open_queue, _file_ask)
    add_audit(commands, _open_queue)
    add_gate(commands)
    add_log(commands)
    add_onboard(commands)
    return parser


def main(argv: Sequence[str] | None = None) -> None:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        _check_utf8(args)
        code = args.run(args)
    except (Refused, DomainError, WorkerQueueError, LockBusy, TierError) as error:
        problems = error.args if isinstance(error, Refused) else (str(error),)
        parser.error("\n".join(printable_line(problem, ERROR_CHARS) for problem in problems))
    if code:
        raise SystemExit(code)
