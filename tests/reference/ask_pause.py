"""Prove the owner pauses and resumes an ask over `python -m lattice.api`, with the queue called through LocalQueue.
Pausing an ask whose part holds a build claim revokes that claim with a reason naming the pause and returns the part to todo at
build; plan and build claims then skip the ask and its parts while an unrelated ask is still claimed. The ask's trace and the
project board read paused for the ask and its open parts and done for the part finished before. Resuming makes the same part
claimable at build again. GET /api/work, the board and the trace agree the ask is paused, and a PATCH answers with the issue exactly as
a GET reads it straight after, whether the claim it took back was a part's or the unsplit ask's own. With the real worker running a
part's build session, a pause takes the claim back and the worker settles nothing; a resume has the part claimed again at build, with
no failure counted for the revoked run. Bad input changes no issue or claim row: a non-boolean, an empty body and a pause mixed with
another field are 400, an unknown issue 404, a part of an ask, a canceled ask or a pause that changes nothing 409, a member 403 and no session 401.
A paused ask that is canceled reads canceled. A cancel of a finished issue is 409 and changes nothing."""

import asyncio
import json
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic, sleep, time
from types import SimpleNamespace

from http_oracle import require
from support.api_server import api_start, available_port, get, request, serve, write_profiles
from support.published import PLAN, publish, two
from worker_build import FIRST, OPENED, case as worker_case
from worker_plan import local_queue

from lattice.auth.routes import SESSION_COOKIE
from lattice.localqueue.queue import LOCAL_AGENT, LocalQueue, capacity_for
from lattice.state.database import open_db
from lattice.state.migrations import MIGRATIONS
from lattice.state.projects import create_project
from lattice.state.queue import DispatchConfig, QueueScope
from lattice.state.workflow import Context
from lattice.worker.ladder import failure_window

MEMBER = 202


def rows(path, sql, params=()):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute(sql, params).fetchall()


def refuse_bad_input(call, state, member_cookie):
    before = state()
    for what, body in (("a text", {"paused": "yes"}), ("an empty body", {}), ("a pause with a title", {"paused": True, "title": "x"})):
        call("PATCH", "/api/issues/LAT-1", 400, body)
        require(state() == before, f"{what} changed an issue or claim row")
    call("PATCH", "/api/issues/LAT-999", 404, {"paused": True})
    call("PATCH", "/api/issues/LAT-1", 401, {"paused": True}, cookies=None)
    call("PATCH", "/api/issues/LAT-1", 403, {"paused": True}, cookies={SESSION_COOKIE: member_cookie})
    require(state() == before, "a refused pause changed an issue or claim row")


def prove_paused_reads(port, owner):
    trace = get(port, owner, "/api/issues/LAT-1/trace")
    board = {item["identifier"]: item for item in get(port, owner, "/api/projects/LAT/board")["issues"]}
    (listed,) = [row for row in get(port, owner, "/api/work")["asks"]["open"] if row["identifier"] == "LAT-1"]
    require(listed["state"] == "paused" == trace["leaf"]["state"] == board["LAT-1"]["leaf"]["state"],
            f"the work list reads {listed['state']}, the trace {trace['leaf']['state']}, the board {board['LAT-1']['leaf']['state']}")
    for label, leaf in (("the trace's ask", trace["leaf"]), ("the trace's part", trace["children"][1]),
                        ("the board's ask", board["LAT-1"]["leaf"]), ("the board's part", board["LAT-3"]["leaf"])):
        require(leaf["state"] == "paused" and "Paused" in leaf["reason"]["label"], f"{label} reads {leaf['state']} {leaf['reason']}")
    require(trace["children"][0]["state"] == "done" and board["LAT-2"]["leaf"]["state"] == "done", "the finished part no longer reads done")
    require(board["LAT-3"]["readiness"]["state"] == "paused", "the part's readiness is not paused")


def prove_unsplit(call, path, other):
    """An unsplit ask is its own part: pausing it while it holds its own claim answers as a GET does straight after."""
    require(rows(path, "SELECT state FROM claims WHERE issue_id = ? AND state = 'active'", (other["id"],)) == [("active",)], "the unsplit ask holds no claim")
    solo = call("PATCH", f"/api/issues/{other['identifier']}", 200, {"paused": True})["issue"]
    require(solo["status"] == "todo" and solo.get("claim") is None, f"the response says {solo['status']} with claim {solo.get('claim')}")
    read = call("GET", f"/api/issues/{other['identifier']}", 200)["issue"]
    # The GET adds the issue's readiness; every field the PATCH answers must be the one the GET reads.
    require(read | solo == read, f"the PATCH response is not what the GET reads: {solo} {read}")


def prove_canceled(call, state, port, owner):
    call("PATCH", "/api/issues/LAT-1", 200, {"paused": True})
    call("PATCH", "/api/issues/LAT-1", 200, {"status": "canceled"})
    require(get(port, owner, "/api/issues/LAT-1/trace")["leaf"]["reason"]["label"] == "Canceled", "a paused ask that was canceled does not read canceled")
    require(get(port, owner, "/api/issues/LAT-1")["issue"]["pausedAt"] is None, "a canceled ask still reads paused")
    require(all(row[3] is None for row in state()[0] if row[1] == "canceled"), "a canceled issue kept paused_at")
    before = state()
    for paused_value in (True, False):
        call("PATCH", "/api/issues/LAT-1", 409, {"paused": paused_value})
    require(state() == before, "a refused pause of a canceled ask changed a row")
    refused = call("PATCH", "/api/issues/LAT-2", 409, {"status": "canceled"})["error"]["message"]  # a Stop that arrives after the work finished
    require("LAT-2 is done" in refused and state() == before, f"a stop of a finished issue said {refused!r} or changed a row")


def prove_worker(scratch):
    """The real worker holds a build session on a part of a published ask; the owner pauses the ask over the API."""
    world, root = worker_case(scratch, "pause-worker", [{"commands": [], "output": OPENED, "hold": True}, {"commands": FIRST, "output": OPENED}])
    sidecar = Path(f"{world.claude}.json")
    sidecar.write_text(json.dumps({"sessions": json.loads(sidecar.read_text())["sessions"][1:]}))  # the plan is published in-process: no scope session
    require(asyncio.run(publish(root, two(PLAN))) == "advance", "the plan was not published")
    lat = "LAT-3"
    port = available_port()
    command, env, owner, session, _ = api_start(root, scratch, port)

    def patch(paused, expected=200):
        body = request(port, "PATCH", "/api/issues/LAT-1", expected, host=owner["host"], cookies=owner["cookies"],
                       origin="https://" + owner["host"], body={"paused": paused})[1]
        return json.loads(body)

    def part_claims():
        return rows(root.path / "db/lattice.sqlite", "SELECT c.stage, c.state FROM claims c JOIN issues i ON i.id = c.issue_id "
                    "WHERE i.number = 3 ORDER BY c.claimed_at, c.rowid")

    worker = subprocess.Popen(root.command("worker", "--repo", "lattice", "--until-idle"), cwd=scratch, env=root.env(),
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        with serve(command, scratch, env, port, [session]):
            until = monotonic() + 90
            while not Path(f"{world.claude}.held-0-0").exists():
                require(worker.poll() is None and monotonic() < until, "the build session never held")
                sleep(0.05)
            require(part_claims()[-1] == ("build", "active"), f"the part's claims are {part_claims()}")
            patch(True)
            require(part_claims()[-1] == ("build", "revoked"), f"the pause left the part's claims at {part_claims()}")
            Path(f"{world.claude}.release-0-0").touch()
            out, err = worker.communicate(timeout=120)
            require("Traceback" not in err and out.splitlines()[-1] == "idle", f"the worker ended with {out!r} {err!r}")
            require(part_claims() == [("build", "revoked")], f"the worker settled the held build: {part_claims()}")
            require(rows(root.path / "db/lattice.sqlite", "SELECT stage, status FROM issues WHERE number = 3") == [("build", "todo")], "the part is not todo at build")
            before = part_claims()
            patch(False)
            patch(False, 409)
            require(part_claims() == before, "resuming changed a claim")
            require(root.ticks(1) == [f"advance {lat} build"], f"the resumed part was not built again: {part_claims()}")
    finally:
        if worker.poll() is None:
            worker.kill()
            worker.wait()
    require(part_claims() == [("build", "revoked"), ("build", "completed")], f"the part's claims are {part_claims()}")
    (issue,) = rows(root.path / "db/lattice.sqlite", "SELECT id FROM issues WHERE number = 3")
    runs = asyncio.run(local_queue(root).runs(issue[0]))
    newest = max(runs, key=lambda run: run["claimedAt"])
    require(newest["state"] == "completed" and failure_window(runs, newest["id"]) == [], f"the failure window holds {failure_window(runs, newest['id'])}")


def main(scratch):
    path = scratch / "db/lattice.sqlite"
    path.parent.mkdir(parents=True)
    with closing(open_db(path)) as db:
        create_project(Context(db, lambda: datetime.now(UTC), "owner"), {"name": "Pause", "key": "LAT"})
    path.chmod(0o600)  # the API takes only an owner-private database
    queue = LocalQueue(path, DispatchConfig(capacity_for(2), {"LAT": "lattice"}, "lattice"), QueueScope(LOCAL_AGENT, "lattice"))
    write_profiles(scratch, {"LAT": "lattice"})
    port = available_port()
    command, env, owner, session_cookie, store = api_start(SimpleNamespace(path=scratch), scratch, port)
    require(store.admit_member(session_cookie, str(MEMBER), clock=time) is not None, "admit the member")
    member_cookie = store.create_session(MEMBER, now=int(time()), ttl=900)
    origin = "https://" + owner["host"]

    def call(method, route, expected, body=None, cookies=owner["cookies"]):
        answer = request(port, method, route, expected, host=owner["host"], cookies=cookies, origin=origin, body=body)[1]
        return json.loads(answer) if answer else None

    def issue(title, parent=None, status="todo", stage="build"):
        body = {"projectId": "LAT", "title": title, "stage": stage, "status": status}
        return call("POST", "/api/issues", 201, body | ({"parentId": parent} if parent else {}))["issue"]

    def claim(stage):
        return asyncio.run(queue.claim(stage, LOCAL_AGENT, 300, f"pause-{stage}-{time()}", repo="lattice"))

    def state():
        return rows(path, "SELECT id, status, stage, paused_at, updated_at FROM issues ORDER BY number"), rows(
            path, "SELECT id, state, end_reason FROM claims ORDER BY rowid")

    with serve(command, scratch, env, port, [session_cookie, member_cookie]):
        ask = issue("The ask", stage="plan")
        done_part = issue("Finished part", ask["id"], "done")
        part = issue("Running part", ask["id"])
        built = claim("build")
        require(built.job.issue.identifier == part["identifier"], f"the build claim took {built.job.issue.identifier}")
        other = issue("Unrelated ask")
        require(rows(path, "PRAGMA user_version") == [(len(MIGRATIONS),)], "the schema is not current")

        refuse_bad_input(call, state, member_cookie)

        paused = call("PATCH", "/api/issues/LAT-1", 200, {"paused": True})["issue"]
        require(paused["pausedAt"] is not None, "the ask has no pausedAt")
        revoked = rows(path, "SELECT state, end_reason FROM claims WHERE id = ?", (built.claim.id,))[0]
        require(revoked[0] == "revoked" and "Paused" in revoked[1], f"the part's claim is {revoked}")
        require(rows(path, "SELECT status, stage FROM issues WHERE id = ?", (part["id"],)) == [("todo", "build")], "the part is not todo at build")

        require(claim("plan").job is None, "a plan claim took work while the ask was paused")
        require(claim("build").job.issue.identifier == other["identifier"], "the unrelated ask was not claimed")
        require(claim("build").job is None, "a build claim took the paused ask or its parts")

        prove_paused_reads(port, owner)

        resumed = call("PATCH", "/api/issues/LAT-1", 200, {"paused": False})["issue"]
        require(resumed["pausedAt"] is None, "the resumed ask still has pausedAt")
        again = claim("build")
        require(again.job.issue.identifier == part["identifier"] and again.job.issue.stage == "build", "the resumed part is not claimable at build")
        require(rows(path, "SELECT status FROM issues WHERE id = ?", (done_part["id"],)) == [("done",)], "the finished part is not done")
        before = state()
        call("PATCH", "/api/issues/LAT-1", 409, {"paused": False})
        require(state() == before, "resuming a running ask changed a row")
        for paused_value in (True, False):
            call("PATCH", f"/api/issues/{part['identifier']}", 409, {"paused": paused_value})
        require(state() == before, "pausing or resuming a part changed an issue or claim row, or revoked its active claim")

        prove_unsplit(call, path, other)

        prove_canceled(call, state, port, owner)
    prove_worker(scratch)
    print("PASS pausing an ask revokes its part's claim and queue claims skip it while another ask is claimed; GET /api/work, the trace and board read paused, "
          "the response equals the GET, resuming makes the part claimable at build, a worker's running build settles nothing and resumes with no failure counted; a text, an empty body, a mixed body, LAT-999, a canceled ask, an unchanged pause, a member and no session change nothing")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-pause-") as directory:
        main(Path(directory))
