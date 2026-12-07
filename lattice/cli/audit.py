"""The audit command: one read-only session over a finished ask. The controller files each finding whose evidence checks
out at backlog and refuses the rest; nothing the session says is believed without a file at the commit it read."""

import argparse
import asyncio
from collections.abc import AsyncIterator, Callable
from pathlib import Path

from lattice.cli.host import Refused, check_root, load_host, load_repo
from lattice.cli.worker import SLOT, _audit_session, _controller
from lattice.localqueue.queue import LocalQueue
from lattice.runner.rundir import RunDirError, clone_path
from lattice.team.audit import AuditRefused, audit
from lattice.worker.oracle import OracleProtocolError
from lattice.worker.control import locked_state
from lattice.worker.oracle_process import OracleProcessError
from lattice.worker.processes import ProcessError
from lattice.worker.profile import RepoProfile

OpenQueue = Callable[[Path, RepoProfile], LocalQueue]


def _done_ask(queue: LocalQueue, project: str, identifier: str) -> dict:
    issue = queue.show(identifier)
    if issue["identifier"].rsplit("-", 1)[0] != project.upper():
        raise Refused(f"identifier: is not in project {project.upper()}")
    if issue["status"] != "done":
        raise Refused("identifier: is not done")
    return issue


async def _print(lines: AsyncIterator[str]) -> None:
    """Every filing first, then the lines made, also when a filing failed part-way: filing never waits on stdout."""
    made = []
    try:
        async for line in lines:
            made.append(line)
    finally:
        if made:
            print(*made, sep="\n", flush=True)
    if not made:
        print("no findings")


def _audit(args: argparse.Namespace, open_queue: OpenQueue) -> None:
    root = check_root(args.root)
    host, profile = load_host(root), load_repo(root, args.repo)
    project = profile.project
    if project is None:
        raise Refused("--repo: has no project")
    if not (root / "db" / "lattice.sqlite").is_file():
        raise Refused("--root: no database here; run init first")
    queue = open_queue(root, profile)
    issue = _done_ask(queue, project, args.identifier)
    controller = _controller(root, host)
    session = _audit_session(root, host, profile, controller)
    with locked_state(root, SLOT) as state:  # the worker's slot: an audit never runs beside a worker
        controller.home.mkdir(mode=0o700, exist_ok=True)
        try:
            asyncio.run(_print(audit(session, state, SLOT, queue, project=project, issue=issue, controller=controller,
                                     clone=clone_path(root, profile.origin))))
        except AuditRefused as error:
            raise Refused(*error.args) from None
        except (OracleProtocolError, OracleProcessError, RunDirError, ProcessError) as error:
            raise Refused(f"the audit session failed: {error}") from None


def add_audit(commands: "argparse._SubParsersAction[argparse.ArgumentParser]", open_queue: OpenQueue) -> None:
    parser = commands.add_parser("audit", allow_abbrev=False)
    parser.add_argument("identifier")
    parser.add_argument("--repo", required=True, help="repo profile name")
    parser.set_defaults(run=lambda args: _audit(args, open_queue))
