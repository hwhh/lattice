"""Prove the graph executor through the local queue, from an installed wheel, on fixture plans and with no model: the
proof makes the worker's own claim and settle calls. A plan's chunks are published as children and edges, claimed one
block at a time as readiness allows, a split chunk is planned by itself, and each parent goes to verify once its last
child is done, then is done. A reported blocker becomes a new block that the original waits on. Bad inputs: a plan
whose dependencies loop publishes nothing; a failed child keeps its parents open; a blocker with no evidence files
nothing; a settlement the queue refuses inside its transaction is a failed run through the real tick, not a stop."""

import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

from http_oracle import require
from support.agent_host import agent_in
from support.project_http import install_wheel

from lattice.dispatch.settle import admitted, settle
from lattice.dispatch.tick import step
from lattice.localqueue.queue import LOCAL_AGENT, ONE_SLOT_EACH, LocalQueue
from lattice.stages import publication
from lattice.stages.outcome import Advance, Blocked, Done, Retry
from lattice.state.queue import DispatchConfig, QueueScope
from lattice.dispatch.worker import Worker as Handle
from lattice.worker.control import locked_state
from lattice.worker.journal import read_journal
from lattice.worker.lease import claim_stage

SCRIPT = Path(__file__).resolve()
PLANS = SCRIPT.parent / "fixtures/plans"
REPO = "lattice"
ASK = "Show the worker's recent runs on an insights page"
ENDPOINT, CONTRACT, PAGE = "Insights endpoint", "Insights response contract", "Insights page"
ROUTE, PANEL, INDEX = "Insights route", "Runs panel", "Index the runs table"
OTHER = "Rename the heartbeat helper"
# What each stage's session would have reported; the queue stores it and reads none of it.
BUILT, VERIFIED, MERGED = Advance("verify", "built", {}), Advance("merge", "verified", {}), Done("merged", {})
ON_MAIN = Done("verified on main", {})
# An issue with no parent merges on to its live check, which alone is done.
LANDED, LIVE = Advance("verify", "merged", {"pr": 1, "merge": "abc"}), Done("verified on main", {"pr": 1, "merge": "abc", "live": "default-branch@abc"})
FOUND = {"kind": "blocker", "title": INDEX, "done_when": "issue_runs reads the runs through an index", "evidence": [
    {"kind": "file", "path": "lattice/state/issue_runs.py", "line": 12, "observation": "The runs are read by a full scan"},
]}


def fixture(name):
    return json.loads((PLANS / f"{name}.json").read_text())


def split(plan, chunk_id):
    """The plan with that chunk marked to be planned by itself."""
    return {**plan, "chunks": [chunk | {"split": True} if chunk["id"] == chunk_id else chunk for chunk in plan["chunks"]]}


class Planner:
    """The plan stage with no model: the outcome each issue's plan session comes to, by the issue's title."""

    stage = "plan"

    def __init__(self, outcomes):
        self.outcomes = outcomes

    async def run(self, attempt):
        return self.outcomes[attempt.job.issue.title]

    async def cleanup(self, state, request_id):
        return None


class Worker:
    """One slot on a fresh local queue with the ask filed at plan. Each step is the worker's own claim, then its settle."""

    def __init__(self, scratch, name):
        self.root = scratch / name
        self.root.mkdir(mode=0o700)
        self.runs = self.root / "runs"
        self.runs.mkdir(mode=0o700)
        self.database = self.root / "queue.sqlite"
        scope = QueueScope(LOCAL_AGENT, REPO)
        self.queue = LocalQueue(self.database, DispatchConfig(ONE_SLOT_EACH, {"LAT": REPO}, REPO), scope)
        self.queue.ensure_project("Graph", "LAT")
        self.queue.file("LAT", stage="plan", title=ASK, description=ASK)

    async def run(self, stage, title, outcome):
        """Claim at `stage`, require that the claim took the issue titled `title`, and settle `outcome`: the word the
        settle says."""
        with locked_state(self.root, 0) as state:
            path = state / "journal.json"
            claimed = await claim_stage(path, self.queue, stage=stage, agent=LOCAL_AGENT, repo=REPO, slot=0)
            require(claimed is not None, f"nothing was ready at {stage}; expected {title!r}")
            run, job = claimed
            require(job.issue.title == title, f"the {stage} claim took {job.issue.title!r}, not {title!r}")
            return await settle(self.queue, Handle(path, self.root, self.runs, agent_in(self.root)), path, run, admitted(outcome, run["token"]))

    async def nothing(self, stage):
        with locked_state(self.root, 0) as state:
            path = state / "journal.json"
            claimed = await claim_stage(path, self.queue, stage=stage, agent=LOCAL_AGENT, repo=REPO, slot=0)
        require(claimed is None, f"the {stage} claim took {claimed and claimed[1].issue.title!r} with nothing ready")

    async def block(self, title, root=False):
        """Build, verify and merge one block: the tick claims merge and verify before it builds anything else. A block with no
        parent (`root`) is done only by its live check, a verify after the merge."""
        steps = [("build", BUILT, "advance"), ("verify", VERIFIED, "advance"), ("merge", MERGED, "done")]
        if root:
            steps = [*steps[:2], ("merge", LANDED, "advance"), ("verify", LIVE, "done")]
        for stage, outcome, word in steps:
            require(await self.run(stage, title, outcome) == word, f"{title} did not settle at {stage}")

    async def tick(self, stage):
        """One tick of the real worker loop, with `stage` its only stage: the word the tick says."""
        with locked_state(self.root, 0) as state:
            return (await step(self.root, state, worker=Handle(state / "journal.json", self.root, self.runs, agent_in(self.root)), slot=0, queue=self.queue, agent=LOCAL_AGENT, repo=REPO,
                                 stages=[stage])).word

    def file(self, title, priority):
        self.queue.file("LAT", stage="plan", title=title, description=title)
        with closing(sqlite3.connect(self.database, autocommit=True)) as db:
            db.execute("UPDATE issues SET priority = ? WHERE title = ?", (priority, title))

    def journal(self):
        return read_journal(self.root / "state/journal.json")

    def rows(self, sql, *values):
        with closing(sqlite3.connect(self.database.as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute(sql, values).fetchall()

    def state(self, title):
        """The issue's (status, stage)."""
        (row,) = self.rows("SELECT status, stage FROM issues WHERE title = ?", title)
        return row

    def brief(self, title):
        """The issue's description, which is all its session is given, read as the JSON a published child holds."""
        ((description,),) = self.rows("SELECT description FROM issues WHERE title = ?", title)
        return json.loads(description)

    def children(self, title):
        """Each child's (title, stage), in publication order."""
        return self.rows("""SELECT c.title, c.stage FROM issues c JOIN issues p ON p.id = c.parent_id
                            WHERE p.title = ? ORDER BY c.number""", title)

    def edges(self):
        """Each dependency as (the waiting issue's title, the title of the one it waits on)."""
        return self.rows("""SELECT i.title, d.title FROM dependencies e JOIN issues i ON i.id = e.issue_id
                            JOIN issues d ON d.id = e.depends_on_id ORDER BY i.number, d.number""")


async def prove_looped_plan(scratch):
    worker = Worker(scratch, "loop")
    plan = fixture("insights")
    # Bad input: the contract made to depend on the endpoint, which already depends on it.
    looped = {**plan, "chunks": [chunk | {"depends": ["api"]} if chunk["id"] == "contract" else chunk
                                 for chunk in plan["chunks"]]}
    require(await worker.run("plan", ASK, publication.published(looped, "planned")) == "retry",
            "the looped plan was not a failed run")
    ((kind, reason),) = worker.rows("SELECT kind, end_reason FROM claims")
    require(kind == "retry" and reason.startswith("plan.chunks.0.depends: "), f"the refusal named no field: {reason}")
    require(worker.rows("SELECT count(*) FROM issues") == [(1,)] and worker.edges() == [], "the looped plan published")
    require(worker.state(ASK) == ("todo", "plan"), "the ask did not return to plan")
    print("PASS a plan whose dependencies loop is a failed run naming plan.chunks.0.depends, and nothing is published")


async def prove_plans_run_in_order(scratch):
    worker = Worker(scratch, "order")
    plan = fixture("insights")
    require(await worker.run("plan", ASK, publication.published(plan, "planned")) == "advance",
            "the plan was not published")
    require(worker.children(ASK) == [(ENDPOINT, "build"), (CONTRACT, "build"), (PAGE, "plan")]
            and worker.edges() == [(ENDPOINT, CONTRACT)], "the plan's children or edges differ")
    # The contract cites criterion c1; the split page's own plan names this plan as its parent.
    require(worker.brief(CONTRACT)["criteria"] == [plan["criteria"][0]]
            and worker.brief(PAGE)["plan"] == {"slug": "lat-1", "depth": 1}, "a child's description lacks what it needs")
    require(await worker.run("build", CONTRACT, BUILT) == "advance", "the contract was not built first")
    # The endpoint was published first, but it waits until the contract is done; the split page waits for the plan stage.
    await worker.nothing("build")
    require(await worker.run("verify", CONTRACT, VERIFIED) == "advance", "the contract was not verified")
    require(await worker.run("merge", CONTRACT, MERGED) == "done", "the contract did not merge")
    require(worker.state(ASK) == ("todo", "close"), "the ask left close with children still open")
    await worker.block(ENDPOINT)
    require(worker.state(ASK) == ("todo", "close"), "the ask left close with the page still open")
    await worker.nothing("build")
    require(await worker.run("plan", PAGE, publication.published(fixture("insights-page"), "planned")) == "advance"
            and worker.children(PAGE) == [(ROUTE, "build"), (PANEL, "build")], "the page's plan was not published")
    await worker.block(PANEL)

    # Bad input: the last open block fails its build. Neither parent moves, so nothing is claimed at verify.
    require(await worker.run("build", ROUTE, Retry("gate red")) == "retry", "the failed build was not a failed run")
    require(worker.state(PAGE) == worker.state(ASK) == ("todo", "close"), "a failed child let a parent leave close")
    await worker.nothing("verify")
    print("PASS a failed child keeps its parent and the ask open, and nothing is claimed at verify")

    await worker.block(ROUTE)
    require(worker.state(PAGE) == ("todo", "verify") and worker.state(ASK) == ("todo", "close"),
            "the page did not go to verify, alone, when its last child was done")
    require(await worker.run("verify", PAGE, ON_MAIN) == "done" and worker.state(ASK) == ("todo", "verify"),
            "the ask did not go to verify when its last child was done")
    require(await worker.run("verify", ASK, ON_MAIN) == "done" and worker.state(ASK) == ("done", "close"),
            "the ask was not done after its verify")
    print("PASS two fixture plans run through the local queue: blocks claimed one at a time in dependency order, the "
          "split block planned by itself, and each parent sent to verify only once its last child was done, then done")


async def prove_blocker(scratch):
    worker = Worker(scratch, "blocker")
    plan = fixture("insights")
    # The plan without its split block, so the blocker filed below is the only issue at the plan stage.
    leaves = {**plan, "chunks": [chunk for chunk in plan["chunks"] if not chunk.get("split")]}
    require(await worker.run("plan", ASK, publication.published(leaves, "planned")) == "advance",
            "the plan was not published")
    # Bad input: keys that scrub to the marker's own text and to each other must not stop the worker or lose an entry.
    clash = {"[hidden]": 1, "gh" + "p_" + "A1b2" * 9: 2, "gh" + "s_" + "C3d4" * 9: 3}
    require(await worker.run("build", CONTRACT, Blocked("blocked", [FOUND], clash)) == "blocked",
            "the blocker was not settled")
    with closing(sqlite3.connect(worker.database.as_uri() + "?mode=ro", uri=True)) as db:
        stored = "\n".join(db.iterdump())
    require(all(f'"{key}"' in stored for key in ("[hidden]", "[hidden] 2", "[hidden] 3")) and "A1b2A1b2" not in stored and "C3d4C3d4" not in stored,
            "the colliding keys were lost or stored raw")
    require(worker.state(INDEX) == ("todo", "plan") and worker.edges() == [(ENDPOINT, CONTRACT), (CONTRACT, INDEX)],
            f"the blocker is not a new block the contract waits on: {worker.edges()}")
    await worker.nothing("build")
    require(await worker.run("plan", INDEX, Advance("build", "scoped", {})) == "advance", "the new block was not scoped")
    await worker.block(INDEX, root=True)

    # Bad input: the contract's next session reports a blocker with no evidence.
    issues = worker.rows("SELECT count(*) FROM issues")
    unfounded = FOUND | {"title": "Rewrite the queue", "evidence": []}
    require(await worker.run("build", CONTRACT, Blocked("blocked", [unfounded], {})) == "blocked",
            "the unfounded blocker was not settled")
    require(worker.rows("SELECT count(*) FROM issues") == issues and worker.state(CONTRACT) == ("backlog", "build"),
            "a blocker with no evidence was filed, or the contract was not parked")
    require(worker.rows("SELECT kind, code FROM claims ORDER BY claimed_at DESC, rowid DESC LIMIT 1")
            == [("owner", "blocked")], "the contract was not parked for the owner")
    await worker.nothing("build")
    require(worker.state(ASK) == ("todo", "close"), "the ask left close")
    print("PASS a reported blocker with evidence becomes a new block that the original waits on, and the original is "
          "claimed again once it is done; one with no evidence parks the original for the owner and files nothing")


async def prove_refused_settlement(scratch):
    worker = Worker(scratch, "refused")
    plan, page = fixture("insights"), fixture("insights-page")
    # Each level's panel is split again under its own title, down to the panel planned at depth 5.
    p4, p5 = f"{PANEL} at depth 4", f"{PANEL} at depth 5"

    def panel(title):
        retitled = {**page, "chunks": [chunk | {"title": title} if chunk["id"] == "panel" else chunk for chunk in page["chunks"]]}
        return publication.published(split(retitled, "panel"), "planned")

    # Bad input: the depth 5 panel's plan holds a split block, which exceeds the queue's depth cap. Only the queue's
    # transaction sees it; no validator can.
    planner = Planner({
        ASK: publication.published(plan, "planned"), PAGE: publication.published(split(page, "panel"), "planned"),
        PANEL: panel(p4), p4: panel(p5), p5: publication.published(split(page, "panel"), "planned"),
        OTHER: Advance("build", "scoped", {}),
    })
    words = [await worker.tick(planner) for _ in range(6)]
    require(words == ["advance"] * 4 + ["retry", "park"], f"the refused plan did not settle as failed runs: {words}")
    require(worker.children(p4) == [(ROUTE, "build"), (p5, "plan")], f"the depth 4 plan did not publish: {worker.children(p4)}")
    refused = worker.rows("""SELECT c.kind, c.code, c.end_reason FROM claims c JOIN issues i ON i.id = c.issue_id
                             WHERE i.title = ? ORDER BY c.claimed_at, c.rowid""", p5)
    require([row[:2] for row in refused] == [("retry", None), ("owner", "stuck")]
            and refused[0][2] and "depth_cap" in refused[0][2] and "plan depth 5" in refused[0][2]
            and worker.children(p5) == [], f"the refusal is not the recorded reason, or it published: {refused}")
    (parked,) = worker.rows("""SELECT c.kind, c.code, c.end_reason FROM claims c JOIN issues i ON i.id = c.issue_id
                               WHERE i.title = ? ORDER BY c.claimed_at DESC, c.rowid DESC LIMIT 1""", p5)
    require(parked[:2] == ("owner", "stuck") and "depth_cap" in parked[2], f"the stop lost the cause: {parked}")
    require(worker.state(p5) == ("backlog", "plan") and worker.state(ASK) == ("todo", "close") and "paused" not in worker.journal(), "the slot was paused")
    print("PASS through the real tick, a plan the queue refuses inside its transaction is a failed run whose reason is "
          "the queue's code and message; the worker keeps ticking, and the second identical refusal leaves that block alone stuck with "
          "that cause while the slot keeps running")


def installed(scratch):
    require(Path(publication.__file__).is_relative_to(sys.prefix), "not the installed wheel")
    for case in (prove_looped_plan, prove_plans_run_in_order, prove_blocker, prove_refused_settlement):
        asyncio.run(case(scratch))


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--installed":
        installed(Path(sys.argv[2]))
    else:
        uv = shutil.which("uv")
        require(uv is not None, "uv is required to build the wheel proof")
        with TemporaryDirectory(prefix="lattice-graph-") as directory:
            scratch = Path(directory).resolve()
            python = install_wheel(uv, scratch)
            env = {"PATH": os.defpath, "HOME": directory, "TMPDIR": directory}
            subprocess.run([python, "-B", SCRIPT, "--installed", scratch], cwd=scratch, env=env, check=True)
