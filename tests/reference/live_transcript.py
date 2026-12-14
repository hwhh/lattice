"""Prove a running Claude session's words reach the owner while it runs, from an installed wheel.

k4: a build claim through the real worker, its stand-in CLI held twice before its result. At the first hold the owner read
(`GET /api/issues/{ref}/runs/{claim}/transcript`) shows the session's first text and a tool's name, live and open, and none
of the tool's input or output; the session then says another line and calls another tool, and the second hold shows those too;
after the release the same rows and the rest are stored, ok, with token counts; and a session that reports a result with no
rows is stored with its token counts. Bad input: a session that speaks and exits with no result before any live send closes as
`error` with its rows kept.
k5: three sessions of one claim run through the real runner and the live loop, in process with a short period. The second
launched finishes first while the first is held: it reads closed (ok) and the first still open, each with its own rows, and the
ask's spend counts the finished sessions' tokens, the one with no rows too; the final batch stores the same sessions. Bad input:
the writer lock held past SQLite's busy wait while a held session speaks loses nothing (the next live send carries the rows once
the lock is released, before the session says or reports more); a live batch the queue refuses is raised as a worker defect."""

import asyncio
from contextlib import closing
from datetime import UTC, datetime
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from agent_phase import GITHUB, ROUTE, commit, make_world, session_of
from http_oracle import require
from support import stand_in_session
from support.api_server import api_start, available_port, get, serve
from support.project_http import install_wheel
from worker_build import FIRST, INFRA, OPENED, case
from worker_scope import query

from lattice.dispatch.telemetry import record_sessions, with_live_telemetry
from lattice.localqueue.queue import LOCAL_AGENT, ONE_SLOT_EACH, LocalQueue
from lattice.runner import rundir
from lattice.runner.phase import cleanup_phase
from lattice.stages.outcome import Attempt, Retry
from lattice.state.database import open_db
from lattice.state.queue import DispatchConfig, QueueScope
from lattice.state.transcript import read_transcript
from lattice.state.workflow import Context
from lattice.worker.oracle import ORACLE_TOOLS
from lattice.worker.wire import HttpStatusError

SCRIPT = Path(__file__).resolve()
PERIOD = 0.2
# The stand-in prints OUTMARK from a command that holds INMARK: the marker `printf` produces is in no command text.
MARKED = "printf 'OUT%s' MARK  # INMARK"


def text(words):
    return {"kind": "text", "text": words}


def tool(name, detail=""):
    return {"kind": "tool", "name": name, **({"detail": detail} if detail else {})}


def poll(read, done, why, seconds=40):
    end = monotonic() + seconds
    while True:
        seen = read()
        if done(seen):
            return seen
        require(monotonic() < end, f"{why}: last read {seen!r}")
        sleep(0.1)


def release(world, entry, stage):
    Path(f"{world.claude}.release-{entry}-{stage}").touch()


def wait_held(world, entry, stage):
    path = Path(f"{world.claude}.held-{entry}-{stage}")
    poll(path.exists, bool, f"stand-in {entry} never reached hold {stage}")


def start_worker(root):
    return subprocess.Popen(root.command("worker", "--repo", "lattice"), cwd=root.world.scratch, env=root.env(),
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)


def stop_worker(worker, ticks):
    """The lines of the worker's next `ticks` ticks, then it is stopped."""
    try:
        return [worker.stdout.readline().strip() for _ in range(ticks)]
    finally:
        worker.terminate()
        worker.wait(timeout=10)
        worker.stdout.close()


def prove_running(scratch):
    """The owner reads a held build session's rows live, at each hold, and the rest and its tokens once it ends."""
    first = {"say": ["First line."], "commands": [MARKED], "hold": True, "effort": "medium",
             "then": [{"say": ["Second line."], "commands": [MARKED], "hold": True}, {"commands": FIRST}],
             "output": OPENED, "usage": {"input_tokens": 111, "output_tokens": 222}}
    checked = {"output": INFRA, "bare": True, "effort": "medium", "usage": {"input_tokens": 7, "output_tokens": 9}}
    world, root = case(scratch, "running", [first, checked])
    lat = root.identifier
    port = available_port()
    command, env, owner, session, _ = api_start(root, world.scratch, port)
    with serve(command, world.scratch, env, port, [session]):
        worker = start_worker(root)
        try:
            wait_held(world, 1, 0)
            (claim,) = query(root, "SELECT id FROM claims WHERE stage = 'build'")[0]

            def read():
                return get(port, owner, f"/api/issues/{lat}/runs/{claim}/transcript")

            def rows_of(seen):
                return seen["sessions"][0]["rows"] if seen["sessions"] else None

            one = [text("First line."), tool("Bash", "other")]  # printf is no listed program
            seen = poll(read, lambda seen: rows_of(seen) == one, "the first hold's rows were not read")
            require(seen["live"] is True and seen["sessions"][0]["status"] == "open", f"the first hold reads {seen}")
            release(world, 1, 0)
            wait_held(world, 1, 1)
            both = [*one, text("Second line."), tool("Bash", "other")]
            seen = poll(read, lambda seen: rows_of(seen) == both, "the second hold's rows were not read")
            require(seen["live"] is True and seen["sessions"][0]["status"] == "open", f"the second hold reads {seen}")
            require(query(root, "SELECT COUNT(*) FROM run_spans s JOIN claims c ON c.id = s.claim_id "
                                "WHERE c.stage = 'build' AND s.kind = 'session' AND s.input_tokens IS NOT NULL") == [(0,)],
                    "a running session already holds token counts")
            release(world, 1, 1)
            lines = stop_worker(worker, 3)
        finally:
            if worker.poll() is None:
                worker.kill()
        require(lines == [f"advance {lat} plan", f"advance {lat} build", f"retry {lat} verify"], f"the ticks were {lines}")
        done = get(port, owner, f"/api/issues/{lat}/runs/{claim}/transcript")
        require(done["live"] is False and done["sessions"][0]["status"] == "ok", f"the finished run reads {done}")
        require(rows_of(done) == [*both, *(tool("Bash", program) for program in ("other", "git", "git", "git", "git")), tool("StructuredOutput")], f"the stored rows are {rows_of(done)}")
        for marker in (b"INMARK", b"OUTMARK"):
            require(marker not in json.dumps(done).encode(), f"{marker!r} reached the owner read")
    spans = query(root, "SELECT c.stage, s.span_id, s.status, s.input_tokens, s.output_tokens FROM run_spans s "
                        "JOIN claims c ON c.id = s.claim_id WHERE s.kind = 'session' ORDER BY c.claimed_at, c.rowid")
    require(spans == [("plan", "session1", "ok", 12, 34), ("build", "session1", "ok", 111, 222), ("verify", "session1", "ok", 7, 9)],
            f"the session spans are {spans}")
    require(query(root, "SELECT COUNT(*) FROM session_transcript t JOIN claims c ON c.id = t.claim_id WHERE c.stage = 'verify'") == [(0,)],
            "the session with a result and no rows stored rows")
    print("PASS a build session's first text and tool name read live and open at the first hold, the next line and tool at the "
          "second, none of a tool's input or output; after the release the rows and the rest are stored ok with token counts, "
          "and a session with a result and no rows is stored with its tokens")


def prove_died(scratch):
    """A session that speaks and exits with no result before any live send closes as error with its rows kept."""
    world, root = case(scratch, "died", [{"say": ["I begin."], "die": True, "effort": "medium"}])
    lines = root.ticks(2)
    require(lines[1].startswith("retry"), f"the build tick was {lines}")
    spans = query(root, "SELECT s.span_id, s.status, s.input_tokens FROM run_spans s JOIN claims c ON c.id = s.claim_id "
                        "WHERE c.stage = 'build' AND s.kind = 'session'")
    require(spans == [("session1", "error", None)], f"the died session's span is {spans}")
    rows = query(root, "SELECT t.kind, t.text FROM session_transcript t JOIN claims c ON c.id = t.claim_id WHERE c.stage = 'build'")
    require(rows == [("assistant", "I begin.")], f"the died session's rows are {rows}")
    print("PASS a session that spoke and exited with no result closes as error and keeps its rows")


def entry(match, say, usage=(1, 1), **more):
    return {"match": match, "model": ROUTE.model, "tools": list(ORACLE_TOOLS), "say": say, "output": {"answer": match},
            "usage": {"input_tokens": usage[0], "output_tokens": usage[1]}, **more}


class Live:
    """In process: the real runner, queue and live loop over a world whose stand-in CLI holds as the entries say."""

    def __init__(self, scratch, entries):
        scratch.mkdir()
        self.world = make_world(scratch)
        commit(self.world, "first")
        rundir.refresh_clone(self.world.root, self.world.controller, GITHUB)
        self.head = commit(self.world, "second")
        rundir.refresh_clone(self.world.root, self.world.controller, GITHUB)
        self.claude = scratch / "claude"
        self.claude.write_text(f"#!{sys.executable}\n{Path(stand_in_session.__file__).read_text()}")
        self.claude.chmod(0o700)
        Path(f"{self.claude}.json").write_text(json.dumps({"sessions": entries}))
        self.database = scratch / "queue.sqlite"
        self.queue = LocalQueue(self.database, DispatchConfig(ONE_SLOT_EACH, {"LAT": "lattice"}, "lattice"), QueueScope(LOCAL_AGENT, "lattice"))
        self.queue.ensure_project("Live", "LAT")
        self.runs = 0

    async def claim(self):
        """A fresh claim of its own issue, as the tick's attempt and run record."""
        self.queue.file("LAT", stage="build", title="Probe", description="d")
        claimed = await self.queue.claim("build", LOCAL_AGENT, 300, f"request-{self.runs}", repo="lattice")
        issue, claim = claimed.job.issue, claimed.claim
        run = {"requestId": "r", "stage": "build", "issueId": issue.id, "token": claim.token}
        return issue, claim, run, Attempt(claimed.job, "r", self.world.state, claim.id, ())

    def launch(self, attempt, match):
        """One session of the claim, on its own run directory, as a task."""
        self.runs += 1
        run = rundir.prepare(self.world.root, self.world.controller, GITHUB, f"live-{self.runs}", self.head)
        runner, spec = session_of(self.world.root, self.world.host, self.world.controller, run, self.claude)

        async def go():
            try:
                return await runner.run(replace(spec, prompt=match), self.world.state, attempt.sessions)
            finally:
                await cleanup_phase(run, self.world.state, self.world.controller.agent)
        return asyncio.create_task(go())

    def read(self, issue, claim):
        with closing(open_db(self.database)) as db:
            return read_transcript(Context(db, lambda: datetime.now(UTC), "owner"), issue.identifier, claim.id)

    def spans(self, claim):
        with closing(sqlite3.connect(self.database)) as db:
            return db.execute("SELECT span_id, status, input_tokens, output_tokens FROM run_spans WHERE claim_id = ? AND kind = 'session' "
                              "ORDER BY span_id", (claim.id,)).fetchall()

    def released(self, index, stage):
        Path(f"{self.claude}.release-{index}-{stage}").touch()

    async def until(self, ready, why, seconds=40):
        end = monotonic() + seconds
        while not ready():
            require(monotonic() < end, why)
            await asyncio.sleep(0.05)


async def prove_overlap(scratch):
    """Three sessions overlap; the second and third launched finish while the first is held."""
    live = Live(scratch / "overlap", [
        entry("ALPHA", ["Alpha begins."], (100, 10), hold=True, then=[{"say": ["Alpha ends."]}]),
        entry("BRAVO", ["Bravo done."], (30, 3)),
        entry("CHARLIE", [], (5, 1), bare=True),
    ])
    issue, claim, run, attempt = await live.claim()
    started = monotonic()
    held = Path(f"{live.claude}.held-0-0")

    async def work():
        first = live.launch(attempt, "ALPHA")
        await live.until(lambda: len(attempt.sessions) == 1, "the first session never launched")
        await live.launch(attempt, "BRAVO")
        await live.launch(attempt, "CHARLIE")
        await live.until(held.exists, "the first session never held")
        closed = [("session1", "open", None, None), ("session2", "ok", 30, 3), ("session3", "ok", 5, 1)]
        await live.until(lambda: live.spans(claim) == closed, "the finished sessions were not sent while the first was held")
        alpha, bravo = live.read(issue, claim)["sessions"]
        require(alpha == {"id": "session1", "name": "worker", "status": "open", "rows": [text("Alpha begins.")]}, f"the first session reads {alpha}")
        require(bravo == {"id": "session2", "name": "worker", "status": "ok", "rows": [text("Bravo done."), tool("StructuredOutput")]},
                f"the second launched reads {bravo}")
        require(await live.queue.ask_spend(issue.id) == (39, 0), f"the ask's spend is {await live.queue.ask_spend(issue.id)}")
        live.released(0, 0)
        return await first

    await with_live_telemetry(live.queue, run, attempt, started, work, period=PERIOD)
    await record_sessions(live.queue, run, attempt, Retry("proof"), started)
    final = live.read(issue, claim)["sessions"]
    require([(session["id"], session["status"], session["rows"]) for session in final] == [
        ("session1", "ok", [text("Alpha begins."), text("Alpha ends."), tool("StructuredOutput")]),
        ("session2", "ok", [text("Bravo done."), tool("StructuredOutput")])], f"the final batch stored {final}")
    require(live.spans(claim) == [("session1", "ok", 100, 10), ("session2", "ok", 30, 3), ("session3", "ok", 5, 1)],
            f"the final spans are {live.spans(claim)}")
    require(await live.queue.ask_spend(issue.id) == (149, 0), "the final spend is not every session's")
    print("PASS two overlapping sessions: the second launched reads closed ok and the first still open with its own rows, the ask's "
          "spend counts the finished sessions (one with no rows) before the run ends, and the final batch stores the same sessions")


async def prove_busy(scratch):
    """The writer lock held past the busy wait while a held session speaks: the rows said then are stored once it is released."""
    live = Live(scratch / "busy", [entry("DELTA", ["Row one."], hold=True, then=[{"say": ["Row two."], "hold": True}])])
    issue, claim, run, attempt = await live.claim()
    started = monotonic()
    rows = [text("Row one."), text("Row two.")]

    async def work():
        session = live.launch(attempt, "DELTA")
        await live.until(Path(f"{live.claude}.held-0-0").exists, "the session never held")
        await live.until(lambda: live.read(issue, claim)["sessions"] and live.read(issue, claim)["sessions"][0]["rows"] == rows[:1],
                         "the first row was never sent")
        with closing(sqlite3.connect(live.database, autocommit=True)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            live.released(0, 0)
            await live.until(Path(f"{live.claude}.held-0-1").exists, "the session never said its second row")
            await asyncio.sleep(5.6)  # past SQLite's 5-second busy wait and the period: a send begun in the hold has timed out
            lock.execute("COMMIT")
        await live.until(lambda: live.read(issue, claim)["sessions"][0]["rows"] == rows, "the row said during the hold was never sent", 15)
        require(live.read(issue, claim)["sessions"][0]["status"] == "open" and live.spans(claim) == [("session1", "open", None, None)],
                "the session was not still open after the lock was released")
        live.released(0, 1)
        return await session

    await with_live_telemetry(live.queue, run, attempt, started, work, period=PERIOD)
    print("PASS the writer lock held past SQLite's busy wait loses no row: once released, before the session says or reports more, "
          "the row said during the hold is stored and the session reads open")


async def prove_refused(scratch):
    """A live batch the queue refuses is raised when the loop is joined."""
    live = Live(scratch / "refused", [entry("ECHO", ["Echo speaks."], hold=True)])
    issue, claim, run, attempt = await live.claim()
    forged = {"kind": "assistant", "text": "forged"}
    open_span = {"startMs": 0, "status": "open"}
    await live.queue.telemetry(issue.id, claim.token, {"spans": [
        {"spanId": "run", "kind": "run", "name": "build", **open_span},
        {"spanId": "agent", "parentId": "run", "kind": "phase", "name": "agent", **open_span},
        {"spanId": "session1", "parentId": "agent", "kind": "session", "name": "worker", **open_span, "transcript": [forged]}]})

    async def work():
        session = live.launch(attempt, "ECHO")
        await live.until(Path(f"{live.claude}.held-0-0").exists, "the session never held")
        await asyncio.sleep(1)  # many periods: the loop has sent the session's rows and been refused
        live.released(0, 0)
        return await session

    try:
        await with_live_telemetry(live.queue, run, attempt, monotonic(), work, period=PERIOD)
    except HttpStatusError as error:
        require(error.status == 400, f"the refusal was {error.status}")
    else:
        raise AssertionError("a refused live batch was dropped")
    print("PASS a live batch the queue refuses is raised when the loop is joined")


def installed(scratch):
    require(Path(sys.modules["lattice"].__file__).is_relative_to(sys.prefix), "not the installed wheel")
    prove_running(scratch)
    prove_died(scratch)
    asyncio.run(prove_overlap(scratch))
    asyncio.run(prove_busy(scratch))
    asyncio.run(prove_refused(scratch))


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--installed":
        installed(Path(sys.argv[2]))
    else:
        uv = shutil.which("uv")
        require(uv is not None, "uv is required to build the wheel proof")
        with TemporaryDirectory(prefix="lattice-live-") as directory:
            scratch = Path(directory).resolve()
            python = install_wheel(uv, scratch)
            env = {"PATH": os.defpath, "HOME": directory, "TMPDIR": directory}
            subprocess.run([python, "-B", SCRIPT, "--installed", scratch], cwd=scratch, env=env, check=True)
