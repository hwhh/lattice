"""Prove the owner-only transcript route over `python -m lattice.api` on a database seeded through the real telemetry path.
The owner reads a run's sessions in span order (start time, then span number) and their rows in order, a run with no
rows, or only legacy `task`/`end` rows, reads as no sessions and a session loses them. Bad input, none of whose answers carries a word of any transcript: no cookie is 401, an admitted
member 403, a child's run asked under its parent's reference 404, a path-traversal or non-UUID run 404.
A Claude run's tool rows read with their allowlisted details (src/a.ts, curl, lattice); a secret in a Bash command, a Grep pattern or a
path outside the root is in no byte of SQLite or any answer, and the queue refuses a tool row with a command line, an absolute or `..`
path, or a token in its path, naming the field, with the stored rows unchanged.
A build completion posted with a GitHub token and a right-to-left override in its summary is stored cleaned, so the runs and
trace routes the ask page reads show the token as [hidden] and no override."""

import asyncio
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from time import monotonic, time
from types import SimpleNamespace

from http_oracle import require
from session_transcript import claude_session
from support.api_server import api_start, available_port, get, request, serve, write_profiles

from lattice.auth.routes import SESSION_COOKIE
from lattice.auth.store import AuthStore
from lattice.dispatch.telemetry import record_sessions
from lattice.localqueue.queue import LOCAL_AGENT, ONE_SLOT_EACH, LocalQueue
from lattice.stages.outcome import Advance, Attempt
from lattice.state.database import open_db
from lattice.state.issues import create_issue
from lattice.state.projects import create_project
from lattice.state.rows import get_issue
from lattice.state.queue import DispatchConfig, QueueScope
from lattice.state.workflow import Context
from lattice.worker.wire import HttpStatusError

PARENT_WORDS, CHILD_WORDS = "PARENTWORDS the plan reads well.", "CHILDWORDS the child is built."
LIVE_WORDS = "LIVEWORDS the run is still going."
MEMBER = 202
TOKEN = "ghp_" + "a" * 36
RAW_SUMMARY = f"I rotated the key {TOKEN} and \u202echecked   it."
CLEAN_SUMMARY = "I rotated the key [hidden] and checked it."
SYNTH = "LATTICE_SYNTH_9f3a"  # a synthetic secret a tool call carries: no byte of storage or any response may
SYNTH_TOKEN = "ghp_" + "S" * 36  # one in a path that looks valid


def session(span_id, start, rows):
    return {"kind": "session", "name": "worker", "spanId": span_id, "parentId": "agent", "startMs": start,
            "endMs": start + 1, "status": "ok", "transcript": rows}


def said(text):
    return {"kind": "assistant", "text": text}


def tool(name):
    return {"kind": "assistant", "text": "", "tool": name}


async def tool_run(queue, checkout, ids):
    """A build run whose Claude stream calls Read on a file of its checkout, Bash with a secret in the command, Grep with the secret
    as its pattern in a directory of the checkout, and Read on paths holding the secret: outside the checkout, and in it as a token."""
    calls = [("Read", {"file_path": f"{checkout}/src/a.ts"}), ("Bash", {"command": f"curl https://example.test/?k={SYNTH}"}),
             ("Grep", {"pattern": SYNTH, "path": f"{checkout}/lattice"}), ("Read", {"file_path": f"/etc/{SYNTH}/x.ts"}),
             ("Read", {"file_path": f"{checkout}/src/{SYNTH_TOKEN}/x.ts"}),
             ("Glob", {"pattern": "outsidemarker.ts", "path": "/outside"}), ("Glob", {"pattern": "*.ts", "path": f"{checkout}/src"}),
             ("Read", {"file_path": "./src/example.ts"}), ("Read", {"file_path": "../x"})]
    session = claude_session("build", checkout, *({"type": "tool_use", "id": f"toolu_{at}", "name": name, "input": tool_input}
                                                  for at, (name, tool_input) in enumerate(calls)))
    session.ended = monotonic()
    claimed = await queue.claim("build", LOCAL_AGENT, 300, "seed-tools", repo="lattice")
    issue, claim = claimed.job.issue, claimed.claim
    record = {"requestId": "seed-tools", "stage": "build", "issueId": issue.id, "token": claim.token}
    attempt = Attempt(None, "seed-tools", checkout, claim.id, (), sessions=[session])  # ty: ignore[invalid-argument-type]
    await record_sessions(queue, record, attempt, Advance("verify", "ok", {}), monotonic() - 1)
    await queue.complete(issue.id, claim.token, "advanced", "ok", {}, next_stage="verify")
    ids[issue.identifier, "build"] = claim.id


def prove_refused_details(queue, issue, claim, database):
    """Through LocalQueue.telemetry on the live claim, a tool row whose text is a command line, a path outside the root or with
    `..`, a path holding a GitHub token or the claim's token is refused, naming the field, and the stored rows are unchanged."""
    def batch(tool_name, text):
        row = {"kind": "assistant", "text": text} | ({} if tool_name is None else {"tool": tool_name})
        spans = [{"kind": "run", "name": "build", "spanId": "run", "startMs": 0, "status": "open"},
                 {"kind": "phase", "name": "agent", "spanId": "agent", "parentId": "run", "startMs": 0, "status": "open"},
                 {"kind": "session", "name": "worker", "spanId": "session2", "parentId": "agent", "startMs": 1, "status": "open",
                  "transcript": [row]}]
        return {"spans": spans}

    def state():
        with closing(sqlite3.connect(database)) as db:
            return [db.execute(f"SELECT * FROM {table} ORDER BY 1, 2, 3").fetchall() for table in ("run_spans", "session_transcript")]

    before = state()
    tool_claim = "claimToken_" + "b" * 20  # a claim token shaped like a tool name: the real one is urlsafe and may hold "-"
    for why, tool_name, text, problem in (
        ("a whole command line", "Bash", f"curl https://example.test/?k={SYNTH}", "is not allowed"),
        ("a program that is not listed", "Bash", "curl-but-not", "is not allowed"),
        ("an absolute path", "Read", "/etc/passwd", "is not allowed"),
        ("a path with ..", "Read", "../x", "is not allowed"),
        ("a path with .. inside", "Edit", "src/../x.ts", "is not allowed"),
        ("a Grep search string", "Grep", f"{SYNTH} in src", "is not allowed"),
        ("a text on a tool that has no detail", "StructuredOutput", "x", "is not allowed"),
        ("a path holding a GitHub token", "Read", f"src/{SYNTH_TOKEN}/x.ts", "must not carry a credential"),
        ("a path holding the claim's token", "Read", f"src/{claim.token}/x.ts", "must not carry a credential"),
        ("an assistant text holding a GitHub token", None, f"I used {SYNTH_TOKEN} today", "must not carry a credential"),
        ("an assistant text holding the claim's token", None, f"I used {claim.token} today", "must not carry a credential"),
        ("a tool name that is a GitHub token", TOKEN, "", "must not carry a credential"),
        ("a tool name that is the claim's token", tool_claim, "", "must not carry a credential"),
    ):
        field = "transcript.0.tool" if why.startswith("a tool name") else "transcript.0.text"
        try:
            asyncio.run(queue.telemetry(issue.id, tool_claim if tool_name == tool_claim else claim.token, batch(tool_name, text)))
        except HttpStatusError as error:
            message = str(error.__cause__)
            require(error.status == 400 and field in message, f"{why}: {error.status} {message}")
            require(problem == "is not allowed" or problem in message, f"{why}: refused as {message}")
            require(SYNTH not in message and SYNTH_TOKEN not in message and claim.token not in message, f"{why}: the refusal echoes the text")
        else:
            raise AssertionError(f"{why}: accepted")
        require(state() == before, f"{why}: the refused batch wrote to SQLite")
    print("PASS through LocalQueue.telemetry a tool row carrying a command line, an unlisted program, an absolute path, .., a search "
          "string, or a GitHub or claim token in its text or its tool name is refused naming that field, and the stored rows are unchanged")


def seed(path):
    """LAT-3 with a claim that is still active and an open session saying LIVE_WORDS, kept for the live proof, and LAT-1 with a build run holding three sessions and a verify run with none, and its child LAT-2 with one build run (filed once its parent has run).
    Returns the run ids by (issue, stage), the queue, and the live claim's issue, token and id."""
    path.parent.mkdir(parents=True)
    with closing(open_db(path)) as db:
        ctx = Context(db, lambda: datetime.now(UTC), "owner")
        create_project(ctx, {"name": "Transcript", "key": "LAT"})
        fields = {"projectId": "LAT", "description": "d", "stage": "build"}
        create_issue(ctx, fields | {"title": "parent"})
    queue = LocalQueue(path, DispatchConfig(ONE_SLOT_EACH, {"LAT": "lattice"}, "lattice"), QueueScope(LOCAL_AGENT, "lattice"))
    ids = {}

    def file_child():
        with closing(open_db(path)) as db:
            parent = get_issue(db, "LAT-1")
            create_issue(Context(db, lambda: datetime.now(UTC), "owner"),
                         {"projectId": "LAT", "description": "d", "stage": "build", "title": "child", "parentId": parent["id"]})

    async def run(stage, sessions, then, result=None):
        claimed = await queue.claim(stage, LOCAL_AGENT, 300, f"seed-{len(ids)}", repo="lattice")
        issue, claim = claimed.job.issue, claimed.claim
        if sessions:
            spans = [{"kind": "run", "name": stage, "spanId": "run", "startMs": 0, "status": "open"},
                     {"kind": "phase", "name": "agent", "spanId": "agent", "parentId": "run", "startMs": 0, "status": "open"}]
            await queue.telemetry(issue.id, claim.token, {"spans": spans + sessions})
        outcome = ("advanced", then) if then else ("done", None)
        await queue.complete(issue.id, claim.token, outcome[0], "ok", result or {}, next_stage=outcome[1])
        ids[issue.identifier, stage] = claim.id

    asyncio.run(run("build", [
        session("session1", 30, [said("Last session.")]),
        session("session10", 10, [said("Tenth session, same start.")]),
        session("session2", 10, [said(PARENT_WORDS), tool("Read"), tool("Grep"), said("Then I wrote it."),
                                 {"kind": "truncated", "text": "The rest of this session was not kept."}]),
    ], "verify", {"output": {"summary": RAW_SUMMARY}}))
    asyncio.run(run("verify", [], "merge"))
    file_child()
    asyncio.run(run("build", [session("session1", 0, [said(CHILD_WORDS)])], "verify"))
    with closing(open_db(path)) as db:  # rows of the legacy kinds the table still allows: never the agent's words
        db.execute("INSERT INTO run_spans (claim_id, span_id, kind, name, start_ms, end_ms, status) VALUES (?, 'session1', 'session', 'worker', 0, 1, 'ok')",
                   (ids["LAT-1", "verify"],))
        db.executemany("INSERT INTO session_transcript (claim_id, session_id, seq, kind, text) VALUES (?, ?, ?, ?, 'WORDS legacy')",
                       [(ids["LAT-1", "verify"], "session1", 1, "task"), (ids["LAT-1", "build"], "session2", 99, "end")])
        db.commit()
    with closing(open_db(path)) as db:
        create_issue(Context(db, lambda: datetime.now(UTC), "owner"), fields | {"title": "tools"})
    asyncio.run(tool_run(queue, path.parent.parent / "repo", ids))
    with closing(open_db(path)) as db:
        create_issue(Context(db, lambda: datetime.now(UTC), "owner"), fields | {"title": "live"})
    claimed = asyncio.run(queue.claim("build", LOCAL_AGENT, 300, "seed-live", repo="lattice"))
    issue, claim = claimed.job.issue, claimed.claim
    still_open = {key: value for key, value in session("session1", 0, [said(LIVE_WORDS)]).items() if key != "endMs"} | {"status": "open"}
    spans = [{"kind": "run", "name": "build", "spanId": "run", "startMs": 0, "status": "open"},
             {"kind": "phase", "name": "agent", "spanId": "agent", "parentId": "run", "startMs": 0, "status": "open"}, still_open]
    asyncio.run(queue.telemetry(issue.id, claim.token, {"spans": spans}))
    path.chmod(0o600)  # the API takes only an owner-private database
    return ids, queue, issue, claim


def main(scratch):
    ids, queue, live_issue, live_claim = seed(scratch / "db/lattice.sqlite")
    require(set(ids) == {("LAT-1", "build"), ("LAT-2", "build"), ("LAT-1", "verify"), ("LAT-3", "build")}, f"the seeded runs are {sorted(ids)}")
    prove_refused_details(queue, live_issue, live_claim, scratch / "db/lattice.sqlite")
    root = SimpleNamespace(path=scratch)
    write_profiles(scratch, {"LAT": "lattice"})
    port = available_port()
    command, env, owner, session_cookie = api_start(root, scratch, port)
    member = AuthStore(scratch / f"auth-{port}/auth.sqlite")
    require(member.admit_member(session_cookie, str(MEMBER), clock=time) is not None, "admit the member")
    member_cookie = member.create_session(MEMBER, now=int(time()), ttl=900)
    require(member_cookie is not None, "create the member session")
    built, child, checked = ids["LAT-1", "build"], ids["LAT-2", "build"], ids["LAT-1", "verify"]

    def path(ref, claim):
        return f"/api/issues/{ref}/runs/{claim}/transcript"

    with serve(command, scratch, env, port, [session_cookie, member_cookie]):
        found = get(port, owner, path("LAT-1", built))
        require(found["claimId"] == built and found["stage"] == "build" and found["live"] is False,
                f"the run is {found['claimId']} at {found['stage']}, live {found.get('live')}")
        require([session["id"] for session in found["sessions"]] == ["session2", "session10", "session1"],
                f"the sessions are not in span order: {found['sessions']}")
        require(found["sessions"][0] == {"id": "session2", "name": "worker", "status": "ok", "rows": [
            {"kind": "text", "text": PARENT_WORDS}, {"kind": "tool", "name": "Read"}, {"kind": "tool", "name": "Grep"},
            {"kind": "text", "text": "Then I wrote it."},
            {"kind": "truncated", "text": "The rest of this session was not kept."}]}, f"the rows are {found['sessions'][0]}")
        require(get(port, owner, path("LAT-2", child))["sessions"][0]["rows"] == [{"kind": "text", "text": CHILD_WORDS}],
                "the child's run is not its own words")
        require(get(port, owner, path("LAT-1", checked)) == {"claimId": checked, "stage": "verify", "live": False, "sessions": []},
                "a run with no rows is not an empty list")
        prove_details(port, owner, ids["LAT-3", "build"], scratch / "db/lattice.sqlite", live_claim.token)
        prove_summary(port, owner, built)
        prove_live(port, owner, member_cookie, scratch / "db/lattice.sqlite", queue, live_issue, live_claim)
        headers, _ = request(port, "GET", path("LAT-1", built), 200, host=owner["host"], cookies=owner["cookies"])
        require(headers["Cache-Control"] == "no-store", "the transcript can be cached")

        outsider = {**owner, "cookies": {SESSION_COOKIE: member_cookie}}
        for label, call in (
            ("no cookie", lambda: request(port, "GET", path("LAT-1", built), 401, host=owner["host"])),
            ("a member", lambda: request(port, "GET", path("LAT-1", built), 403, host=owner["host"], cookies=outsider["cookies"])),
            ("a child's run under its parent", lambda: request(port, "GET", path("LAT-1", child), 404, **signed(owner))),
            ("a parent's run under its child", lambda: request(port, "GET", path("LAT-2", built), 404, **signed(owner))),
            ("an unknown issue", lambda: request(port, "GET", path("LAT-9", built), 404, **signed(owner))),
            ("a traversal", lambda: request(port, "GET", path("LAT-1", "..%2F..%2Fetc%2Fpasswd"), 404, **signed(owner))),
            ("a non-UUID run", lambda: request(port, "GET", path("LAT-1", "session1"), 404, **signed(owner))),
            ("an upper-case run", lambda: request(port, "GET", path("LAT-1", built.upper()), 404, **signed(owner))),
            ("a non-UUID run, signed out", lambda: request(port, "GET", path("LAT-1", "x"), 404, host=owner["host"])),
        ):
            body = call()[1]
            require(b"WORDS" not in body and b"Read" not in body, f"{label} answered with transcript text: {body[:200]!r}")
    print("PASS the owner reads a run's sessions in span order and rows in order, an empty run reads as no sessions; signed out is 401, "
          "a member 403, another issue's run, a traversal and a non-UUID run 404, with no transcript text in any refusal")


def prove_details(port, owner, run, database, token):
    """The owner reads a Claude run's tool rows with their allowlisted details; nothing a tool call carried beyond them is in
    any byte of the SQLite file or any answer."""
    rows = get(port, owner, f"/api/issues/LAT-3/runs/{run}/transcript")["sessions"][0]["rows"]
    require(rows == [{"kind": "tool", "name": "Read", "detail": "src/a.ts"}, {"kind": "tool", "name": "Bash", "detail": "curl"},
                     {"kind": "tool", "name": "Grep", "detail": "lattice"}, {"kind": "tool", "name": "Read"}, {"kind": "tool", "name": "Read"},
                     {"kind": "tool", "name": "Glob"}, {"kind": "tool", "name": "Glob", "detail": "*.ts"},
                     {"kind": "tool", "name": "Read", "detail": "src/example.ts"}, {"kind": "tool", "name": "Read"}],
            f"the tool rows are {rows}")
    answers = b"".join(request(port, "GET", route, 200, **signed(owner))[1] for route in (
        f"/api/issues/LAT-3/runs/{run}/transcript", "/api/issues/LAT-3/runs", "/api/issues/LAT-3/trace", "/api/issues/LAT-1/trace"))
    stored = b"".join(file.read_bytes() for file in (database, *database.parent.glob("lattice.sqlite-*")))
    for what, secret in (("the synthetic secret", SYNTH), ("the token-shaped synthetic secret", SYNTH_TOKEN), ("a Glob's outside file", "outsidemarker.ts")):
        require(secret.encode() not in answers and secret.encode() not in stored, f"{what} reached SQLite or an answer")
    with closing(sqlite3.connect(database)) as db:  # the claim's own row holds its token: the spans and rows must not
        spans = repr([db.execute(f"SELECT * FROM {table}").fetchall() for table in ("run_spans", "session_transcript")]).encode()
    require(token.encode() not in answers and token.encode() not in spans, "the claim's token reached the spans, the transcript or an answer")
    print("PASS the owner reads a Claude run's tool rows with details src/a.ts, curl and lattice; the secret in a command, a search "
          "pattern, a path outside the root and a token-shaped directory is in no byte of SQLite and no answer")


def prove_live(port, owner, member_cookie, database, queue, issue, claim):
    """A run still going reads live with its open session; past its lease, unswept, or once released it reads interrupted, rows kept."""
    route = f"/api/issues/{issue.identifier}/runs/{claim.id}/transcript"
    rows = [{"kind": "text", "text": LIVE_WORDS}]
    session = {"id": "session1", "name": "worker", "rows": rows}

    def read():
        return get(port, owner, route)

    require(read() == {"claimId": claim.id, "stage": "build", "live": True, "sessions": [session | {"status": "open"}]},
            f"a live run reads {read()}")
    for label, call in (
        ("no cookie", lambda: request(port, "GET", route, 401, host=owner["host"])),
        ("a member", lambda: request(port, "GET", route, 403, host=owner["host"], cookies={SESSION_COOKIE: member_cookie})),
        ("the runs route", lambda: request(port, "GET", f"/api/issues/{issue.identifier}/runs", 200, **signed(owner))),
        ("the trace route", lambda: request(port, "GET", f"/api/issues/{issue.identifier}/trace", 200, **signed(owner))),
    ):
        body = call()[1]
        require(b"LIVEWORDS" not in body and b'"live":' not in body, f"{label} answered with the live words: {body[:200]!r}")
    with closing(sqlite3.connect(database)) as db:
        lease = db.execute("SELECT lease_expires_at FROM claims WHERE id = ?", (claim.id,)).fetchone()[0]
        db.execute("UPDATE claims SET lease_expires_at = '2000-01-01T00:00:00.000Z' WHERE id = ?", (claim.id,))
        db.commit()
        require(read() == {"claimId": claim.id, "stage": "build", "live": False, "sessions": [session | {"status": "interrupted"}]},
                f"a run past its lease reads {read()}")
        db.execute("UPDATE claims SET lease_expires_at = ? WHERE id = ?", (lease, claim.id))
        db.commit()
    asyncio.run(queue.release(issue.id, claim.token, {"reason": "r", "kind": "retry"}))
    require(read() == {"claimId": claim.id, "stage": "build", "live": False, "sessions": [session | {"status": "interrupted"}]},
            f"a released run reads {read()}")
    print("PASS a live run reads live with its open session; past its lease unswept, or released, it reads not live and interrupted with its rows; "
          "signed out is 401 and a member 403 with none of the live words, and the runs and trace routes hold none")


def prove_summary(port, owner, built):
    """The summary the build posted raw comes back cleaned from both routes the ask page reads."""
    for route in ("runs", "trace"):
        body = request(port, "GET", f"/api/issues/LAT-1/{route}", 200, **signed(owner))[1]
        require(TOKEN.encode() not in body and "\u202e".encode() not in body and b"\\u202e" not in body.lower(),
                f"the {route} route returned the raw summary: {body[:300]!r}")
    runs = get(port, owner, "/api/issues/LAT-1/runs")["runs"]
    summary = next(run["result"]["output"]["summary"] for run in runs if run["id"] == built)
    require(summary == CLEAN_SUMMARY, f"the runs route returned the summary {summary!r}")
    said = get(port, owner, "/api/issues/LAT-1/trace")["said"]
    require(said == CLEAN_SUMMARY, f"the trace says {said!r}")
    print("PASS a build summary posted with a GitHub token and a right-to-left override is stored cleaned: the runs and trace "
          "routes show [hidden] and no override")


def signed(owner):
    return {"host": owner["host"], "cookies": owner["cookies"]}


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-transcript-") as directory:
        main(Path(directory))
