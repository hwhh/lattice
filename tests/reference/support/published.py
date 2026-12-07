"""A plan's blocks published in-process on a root's database, with the scripted build and verify of its first block."""

from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import sqlite3

from http_oracle import require
from support.agent_host import agent_in
from worker_build import FIRST, OPENED
from worker_verify import report, row

from lattice.cli.host import load_project
from lattice.cli.main import _project_queue
from lattice.dispatch.settle import admitted, settle
from lattice.dispatch.worker import Worker
from lattice.localqueue.queue import LOCAL_AGENT
from lattice.stages import publication
from lattice.stages.outcome import Advance
from lattice.state.assignments import NativeCompletion, origins_of
from lattice.worker.control import locked_state
from lattice.worker.lease import claim_stage

PLAN = json.loads((Path(__file__).resolve().parents[1] / "fixtures/plans/insights.json").read_text())
BRANCH = "work/lat-3"  # LAT-1 is the root, LAT-2 the api block, LAT-3 the contract block the worker builds first
BUILD = {"commands": FIRST, "output": OPENED}
EXISTS, NOT_EMPTY = "test -f change.txt", "test -s change.txt"
VERIFY = {"commands": [EXISTS, NOT_EMPTY], "output": report("verified", [row("d1", EXISTS), row("d2", NOT_EMPTY)])}


def two(plan):
    """The plan with only the api and contract blocks, the first needing the second."""
    return {**plan, "chunks": [chunk for chunk in plan["chunks"] if chunk["id"] in ("api", "contract")]}


async def publish(root, plan):
    """Claim the root's plan stage and settle publication with the worker's configured member origins."""
    project = load_project(root.path, "lattice")
    queue = _project_queue(root.path, project)
    with locked_state(root.path, 0) as state:
        path = state / "journal.json"
        claimed = await claim_stage(path, queue, stage="plan", agent=LOCAL_AGENT, repo=project.name, slot=0)
        require(claimed is not None, "the root's issue was not claimed at plan")
        run, job = claimed
        outcome = publication.published(plan, "planned")
        if isinstance(outcome, Advance) and origins_of(queue.github, queue.members):
            issue = job.issue
            native = NativeCompletion(queue.github, issue.projectId, issue.title, issue.description, None, queue.members)
            outcome = replace(outcome, native=native)
        worker = Worker(path, root.path, root.runs, agent_in(root.path))
        return await settle(queue, worker, path, run, admitted(outcome, run["token"]))


def rows(root, sql, params=()):
    with closing(sqlite3.connect((root.path / "db/lattice.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute(sql, params).fetchall()
