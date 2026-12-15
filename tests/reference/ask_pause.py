"""Prove the owner pauses and resumes an ask over `python -m lattice.api`, with the queue called through LocalQueue.
Pausing an ask whose part holds a build claim revokes that claim with a reason naming the pause and returns the part to todo at
build; plan and build claims then skip the ask and its parts while an unrelated ask is still claimed. The ask's trace and the
project board read paused for the ask and its open parts and done for the part finished before. Resuming makes the same part
claimable at build again. Bad input changes no issue or claim row: a non-boolean, an empty body and a pause mixed with another
field are 400, an unknown issue 404, a canceled ask 409, a member 403 and no session 401. A paused ask that is canceled reads canceled."""

import asyncio
import json
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from time import time
from types import SimpleNamespace

from http_oracle import require
from support.api_server import api_start, available_port, get, request, serve, write_profiles

from lattice.auth.routes import SESSION_COOKIE
from lattice.localqueue.queue import LOCAL_AGENT, LocalQueue, capacity_for
from lattice.state.database import open_db
from lattice.state.projects import create_project
from lattice.state.queue import DispatchConfig, QueueScope
from lattice.state.workflow import Context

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
    for label, leaf in (("the trace's ask", trace["leaf"]), ("the trace's part", trace["children"][1]),
                        ("the board's ask", board["LAT-1"]["leaf"]), ("the board's part", board["LAT-3"]["leaf"])):
        require(leaf["state"] == "paused" and "Paused" in leaf["reason"]["label"], f"{label} reads {leaf['state']} {leaf['reason']}")
    require(trace["children"][0]["state"] == "done" and board["LAT-2"]["leaf"]["state"] == "done", "the finished part no longer reads done")
    require(board["LAT-3"]["readiness"]["state"] == "paused", "the part's readiness is not paused")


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
        require(rows(path, "PRAGMA user_version") == [(32,)], "the schema is not version 32")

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

        call("PATCH", "/api/issues/LAT-1", 200, {"paused": True})
        call("PATCH", "/api/issues/LAT-1", 200, {"status": "canceled"})
        require(get(port, owner, "/api/issues/LAT-1/trace")["leaf"]["reason"]["label"] == "Canceled", "a paused ask that was canceled does not read canceled")
        before = state()
        for paused_value in (True, False):
            call("PATCH", "/api/issues/LAT-1", 409, {"paused": paused_value})
        require(state() == before, "a refused pause of a canceled ask changed a row")
    print("PASS pausing an ask revokes its part's claim and queue claims skip it while another ask is claimed; the trace and board read paused, "
          "resuming makes the part claimable at build; a text, an empty body, a mixed body, LAT-999, a canceled ask, a member and no session change nothing")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-pause-") as directory:
        main(Path(directory))
