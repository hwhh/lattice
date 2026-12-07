"""Prove a Claude session's words, tool names and each tool's allowlisted detail are kept in session_transcript, and nothing else of it,
from an installed wheel: a plan claim's sessions are named for their call's role (scope, planner, critic in launch order), an open one
carries its model, and a session named repair or admin is refused with nothing stored. A build claim runs through the real stream,
controller and database with a stand-in CLI, and its rows are read back in order (the agent's texts, then each tool by name and its
detail, a program name for Bash, the claim settling as ever). Bad input: a tool's input and its result appear nowhere in the database; a text with a lone surrogate is stored with it replaced and a GitHub token as
[hidden]; a 5,000-character text is cut to 2,000; 300 texts, or enough to pass 60,000 characters, keep their first rows and
one truncated row. Migration 22 adds `tool`. The queue refuses a transcript row with both a tool and text, a truncated row
that is not last, 202 rows and a transcript on a gate span, each with 400 invalid_request and no row written; an open session
stores the new tail of its whole list each batch, a replay or stale list changes nothing, a list that differs from the stored
rows is refused with the batch, and the caps hold on it; a replayed final batch leaves the same rows."""

import asyncio
from contextlib import closing
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic

from http_oracle import require
from support.claims import snapshot
from support.project_http import install_wheel
from worker_build import FIRST, OPENED, case as build_case
from worker_scope import query

from lattice.dispatch.telemetry import _session_span, _spans, record_sessions
from lattice.localqueue.queue import LOCAL_AGENT, ONE_SLOT_EACH, LocalQueue
from lattice.runner.antigravity import AntigravityStream
from lattice.runner.claude import OracleStream
from lattice.runner.codex import CodexStream
from lattice.stages.outcome import Advance, Attempt
from lattice.state.database import open_db
from lattice.state.migrations import MIGRATIONS
from lattice.state.queue import DispatchConfig, QueueScope
from lattice.worker.oracle import Session
from lattice.worker.wire import HttpStatusError

SCRIPT = Path(__file__).resolve()
TOKEN = "ghp_" + "a" * 36
# A control character inside a token: removing it after the scrub would rejoin a full token.
SPLIT = "Split ghp_" + "A" * 18 + "\x01" + "B" * 18 + " end"
ROWS = "SELECT claim_id, session_id, seq, kind, text, tool FROM session_transcript ORDER BY claim_id, session_id, seq"
BUILD_ROWS = ROWS.replace("FROM session_transcript", "FROM session_transcript WHERE claim_id IN (SELECT id FROM claims WHERE stage = 'build')")
# The stand-in prints OUTMARK from a command that holds INMARK: the marker `printf` produces is in no command text.
MARKED = "printf 'OUT%s' MARK  # INMARK"
CUT = "The rest of this session was not kept."


def build(scratch, name, say):
    """A build claim whose session says `say` first and then runs the markers' command and the real commit and PR."""
    world, root = build_case(scratch, name, [{"say": say, "commands": [MARKED, *FIRST], "output": OPENED, "effort": "medium"}])
    lat = root.identifier
    require(root.ticks(2) == [f"advance {lat} plan", f"advance {lat} build"], f"{name}: the build did not advance")
    root.require_clean(name)
    return root


def prove_stream(scratch):
    """Texts and tool names in order, with no tool input or result anywhere, and the odd texts cleaned."""
    said = ["First I read the file.", f"Token {TOKEN} here", "x" * 5000, "bad \ud800 end", "ctl\x07 ok\tand\nnewline", " \n ", SPLIT, "Last words."]
    root = build(scratch, "stream", said)
    kept = [row[3:] for row in query(root, BUILD_ROWS)]
    texts = ["First I read the file.", "Token [hidden] here", "x" * 1999 + "…", "bad ? end", "ctl ok\tand\nnewline", "Split [hidden] end", "Last words."]
    tools = [("Bash", program) for program in ("other", "other", "git", "git", "git", "git")] + [("StructuredOutput", "")]  # printf, then FIRST
    require(kept == [("assistant", text, None) for text in texts] + [("assistant", detail, tool) for tool, detail in tools],
            f"the build transcript is {kept}")
    ids = {row[:2] for row in query(root, BUILD_ROWS)}
    require(len(ids) == 1 and next(iter(ids))[1] == "session1", f"the rows are not one claim's session1: {ids}")
    with closing(sqlite3.connect((root.path / "db/lattice.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
        dump = "\n".join(db.iterdump())
    for marker in ("INMARK", "OUTMARK", TOKEN, "A" * 18 + "B" * 18):
        require(marker not in dump, f"{marker} reached the database")
    print("PASS a build claim's rows are its texts then its tool names, in order, and settle as ever; a tool's input and its result "
          "are nowhere in the database, a lone surrogate is replaced, a GitHub token is [hidden], a 5,000-character text is cut to 2,000")


def prove_caps(scratch):
    """Past 200 rows or 60,000 characters of text, one truncated row ends the transcript."""
    many = build(scratch, "rows", [f"t{number}" for number in range(300)])
    kept = [row[3:] for row in query(many, BUILD_ROWS)]
    require(kept == [("assistant", f"t{number}", None) for number in range(200)] + [("truncated", CUT, None)],
            f"300 texts stored {len(kept)} rows ending {kept[-2:]}")
    long = build(scratch, "chars", ["y" * 2000] * 40)
    kept = [row[3:] for row in query(long, BUILD_ROWS)]
    require(kept == [("assistant", "y" * 2000, None)] * 30 + [("truncated", CUT, None)], f"40 long texts stored {len(kept)} rows")
    print("PASS 300 texts keep 200 rows and one truncated row; texts past 60,000 characters keep 30 and one truncated row")


def prove_migration(scratch):
    """Version 22 adds the nullable `tool` column to a version 21 database and keeps its rows."""
    require(len(MIGRATIONS) >= 22 and "tool" in MIGRATIONS[21], "migration 22 is not the tool column")
    file = scratch / "v21.sqlite"
    with closing(sqlite3.connect(file)) as db:
        db.execute("PRAGMA foreign_keys = ON")
        for sql in MIGRATIONS[:21]:
            db.executescript(sql)
        db.execute("PRAGMA user_version = 21")
        require("tool" not in [row[1] for row in db.execute("PRAGMA table_info(session_transcript)")], "version 21 has a tool column")
    with closing(open_db(file)) as db:
        columns = {row[1]: row[2:] for row in db.execute("PRAGMA table_info(session_transcript)")}
        require(db.execute("PRAGMA user_version").fetchone() == (len(MIGRATIONS),) and columns["tool"][1] == 0, "version 22 has no nullable tool")
    print("PASS migration 22 adds the nullable tool column to a version 21 database")


MODEL = "claude-opus-5-5"
TOOLS = ("Read", "Edit", "Write", "Grep", "Glob", "Bash")


def claude_session(role, root, *blocks, model=MODEL):
    """A session read from the Claude CLI's own stream (the process boundary is all that is faked): its init, then one assistant
    message holding `blocks`. It is still open; set `ended` to close it."""
    events = [{"type": "system", "subtype": "init", "session_id": "s", "model": model, "tools": sorted([*TOOLS, "StructuredOutput"]),
               "mcp_servers": [], "permissionMode": "dontAsk"}]
    if blocks:
        events.append({"type": "assistant", "message": {"role": "assistant", "content": list(blocks)}, "parent_tool_use_id": None})
    stream = OracleStream(model, TOOLS, root)
    stream.feed("".join(json.dumps(event) + "\n" for event in events).encode(), observed_at=datetime.now(UTC))
    return Session(stream, False, role)


async def plan_claim(queue, title):
    queue.file("LAT", stage="plan", title=title, description="d")
    claimed = await queue.claim("plan", LOCAL_AGENT, 300, title, repo="lattice")
    require(claimed.job is not None, f"claim {title}")
    return claimed.job.issue.id, {"requestId": title, "stage": "plan", "issueId": claimed.job.issue.id, "token": claimed.claim.token}


async def prove_roles(scratch):
    """k3: a plan claim's sessions are named for their call's role in launch order, and an open one already carries its model."""
    issues = scratch / "roles.sqlite"
    queue = LocalQueue(issues, DispatchConfig(ONE_SLOT_EACH, {"LAT": "lattice"}, "lattice"), QueueScope(LOCAL_AGENT, "lattice"))
    queue.ensure_project("Roles", "LAT")
    said = {"type": "text", "text": "I looked."}
    issue, closed = await plan_claim(queue, "closed")
    sessions = [claude_session(role, None, said) for role in ("scope", "plan", "critic", "plan", "critic")]
    for session in sessions:
        session.ended = monotonic()
    attempt = Attempt(None, "closed", scratch, "c", (), sessions=sessions)  # ty: ignore[invalid-argument-type]
    await record_sessions(queue, closed, attempt, Advance("build", "ok", {}), monotonic() - 1)
    await queue.complete(issue, closed["token"], "advanced", "ok", {}, next_stage="build")
    _, live = await plan_claim(queue, "live")
    attempt = Attempt(None, "live", scratch, "c", (), sessions=[claude_session("critic", None)])  # ty: ignore[invalid-argument-type]
    # An open session that has said nothing yet and has no result: only its init has been read.
    await queue.telemetry(live["issueId"], live["token"], {"spans": _spans(live, attempt, monotonic() - 1, None)})
    with closing(sqlite3.connect(issues)) as db:
        names = db.execute("SELECT name FROM run_spans WHERE kind = 'session' AND status != 'open' ORDER BY CAST(substr(span_id, 8) AS INTEGER)").fetchall()
        open_one = db.execute("SELECT name, json_extract(attrs, '$.model') FROM run_spans WHERE kind = 'session' AND status = 'open'").fetchall()
    require([name for (name,) in names] == ["scope", "planner", "critic", "planner", "critic"], f"the plan claim's sessions were {names}")
    require(open_one == [("critic", MODEL)], f"the open session was {open_one}")
    # A name that is no call's role refuses the whole batch and stores nothing.
    with closing(open_db(issues)) as db:
        before = snapshot(db), db.execute("SELECT * FROM run_spans").fetchall()
        for name in ("repair", "admin"):
            batch = [{**span, "name": name} if span["kind"] == "session" else span for span in _spans(live, attempt, monotonic() - 1, None)]
            await refused(queue.telemetry(live["issueId"], live["token"], {"spans": batch}), f"a session named {name}")
            require((snapshot(db), db.execute("SELECT * FROM run_spans").fetchall()) == before, f"a session named {name} wrote to SQLite")
    print("PASS a plan claim's sessions are named scope, planner, critic, planner, critic in launch order, an open session already carries "
          "its model, and a session named repair or admin is refused with nothing stored")


def prove_models():
    """A live Codex or Antigravity session carries its model as an open span as soon as its startup event is accepted."""
    schema = {"type": "object"}
    init = {"event": "init", "init": {"agent": "lattice-read", "model": "gemini-x", "permission_mode": "strict", "json_schema": schema, "tools": []}}
    for stream, event in ((CodexStream("gpt-x", schema), {"type": "thread.started"}), (AntigravityStream("gemini-x", schema), init)):
        stream.feed(json.dumps(event).encode() + b"\n", observed_at=datetime.now(UTC))
        span = _session_span(1, Session(stream, False, "critic"), lambda at: 0)
        require(span is not None and span["status"] == "open" and span["attrs"] == {"model": stream._model},
                f"the live {type(stream).__name__} span is {span}")
    print("PASS a live Codex or Antigravity session's open span carries its model once its startup event is accepted")


def row_state(db):
    return snapshot(db), db.execute(ROWS).fetchall()


async def refused(call, why):
    try:
        await call
    except HttpStatusError as error:
        code = getattr(error.__cause__, "code", None)
        require(error.status == 400 and code == "invalid_request", f"{why}: {error.status} {code}")
    else:
        raise AssertionError(f"{why}: accepted")


async def prove_queue(scratch):
    """The refusals write nothing; the final batch, sent twice on the live claim, leaves the same rows."""
    issues = scratch / "queue.sqlite"
    queue = LocalQueue(issues, DispatchConfig(ONE_SLOT_EACH, {"LAT": "lattice"}, "lattice"), QueueScope(LOCAL_AGENT, "lattice"))
    queue.ensure_project("Transcript", "LAT")
    queue.file("LAT", stage="build", title="Probe", description="d")
    claimed = await queue.claim("build", LOCAL_AGENT, 300, "request", repo="lattice")
    require(claimed.job is not None, "claim the probe issue")
    ref, token = claimed.job.issue.id, claimed.claim.token
    run = {"spanId": "run", "kind": "run", "name": "build", "startMs": 0, "endMs": 9, "status": "ok"}
    agent = {"spanId": "agent", "parentId": "run", "kind": "phase", "name": "agent", "startMs": 0, "endMs": 9, "status": "ok"}
    session = {"spanId": "session1", "parentId": "agent", "kind": "session", "name": "worker", "startMs": 1, "endMs": 8, "status": "ok"}
    text = {"kind": "assistant", "text": "I read it."}
    tool = {"kind": "assistant", "text": "", "tool": "Read"}
    cut = {"kind": "truncated", "text": CUT}
    rows = [text, tool, cut]

    def send(*spans, final=True):
        return queue.telemetry(ref, token, {"final": final, "spans": list(spans)})

    with closing(open_db(issues)) as db:
        before = row_state(db)
        for why, spans in (
            ("a row with a tool and text", [run, agent, session | {"transcript": [text | {"tool": "Read"}]}]),
            ("a tool on a truncated row", [run, agent, session | {"transcript": [cut | {"text": "", "tool": "Read"}]}]),
            ("a truncated row that is not last", [run, agent, session | {"transcript": [cut, text]}]),
            ("202 rows", [run, agent, session | {"transcript": [text] * 202}]),
            ("31 texts of 2,000 characters", [run, agent, session | {"transcript": [text | {"text": "x" * 2000}] * 31}]),
            ("a text of 2,001 characters", [run, agent, session | {"transcript": [text | {"text": "x" * 2001}]}]),
            ("a tool name with a space", [run, agent, session | {"transcript": [tool | {"tool": "Read it"}]}]),
            ("a transcript on a gate span", [run, agent, {"spanId": "gate1", "parentId": "agent", "kind": "gate", "name": "parse",
                                                          "startMs": 1, "endMs": 2, "status": "ok", "transcript": [text]}]),
        ):
            await refused(send(*spans), why)
            require(row_state(db) == before, f"{why}: the refused batch wrote to SQLite")
        def opened(span):
            return {key: value for key, value in span.items() if key != "endMs"} | {"status": "open"}
        def stored(span_id):
            return [row[2:] for row in db.execute(ROWS) if row[1] == span_id]

        def from_open(*sessions):
            return send(opened(run), opened(agent), *sessions, final=False)

        # k1: an open session sends its whole list each time; only the new tail is stored.
        await from_open(opened(session) | {"transcript": [text]})
        await from_open(opened(session) | {"transcript": [text, tool]})
        grown = row_state(db)
        require([row[1:] for row in stored("session1")] == [("assistant", "I read it.", None), ("assistant", "", "Read")],
                f"open batches stored {stored('session1')}")
        await from_open(opened(session) | {"transcript": [text, tool]})
        await from_open(opened(session) | {"transcript": [text]})
        require(row_state(db) == grown, "a replayed or stale open batch changed the database")
        await refused(send(run, agent, session | {"transcript": [text | {"text": "other"}, tool, cut]}), "a first row that differs, in a closing batch")
        require(row_state(db) == grown, "a differing closing batch wrote to SQLite")

        # k2: the caps hold on an open session, whose stored rows are always a prefix of a list that passed them.
        full = [text | {"text": f"t{number}"} for number in range(200)]
        await from_open(opened(session) | {"spanId": "session2", "transcript": full})
        await from_open(opened(session) | {"spanId": "session3", "transcript": [text, cut]})
        capped = row_state(db)
        require(len(stored("session2")) == 200 and len(stored("session3")) == 2, "the open sessions did not store their rows")
        for why, rows_ in (
            ("201 kept rows on an open session", full + [text]),
            ("202 rows on an open session", full + [text, text]),
            ("31 texts of 2,000 characters on an open session", [text | {"text": "x" * 2000}] * 31),
            ("a text of 2,001 characters on an open session", [text | {"text": "x" * 2001}]),
        ):
            await refused(from_open(opened(session) | {"spanId": "session2", "transcript": rows_}), why)
            require(row_state(db) == capped, f"{why}: the refused batch wrote to SQLite")
        await refused(from_open(opened(session) | {"spanId": "session3", "transcript": [text, cut, text]}), "a row after a truncated row")
        require(row_state(db) == capped, "a row after a truncated row: the refused batch wrote to SQLite")
        await send(run, agent, session | {"transcript": rows})
        first = row_state(db)
        kept = [row[2:] for row in first[1] if row[1] == "session1"]
        require(kept == [(1, "assistant", "I read it.", None), (2, "assistant", "", "Read"), (3, "truncated", CUT, None)],
                f"the final batch stored {kept}")
        await send(run, agent, session | {"transcript": rows})
        require(row_state(db) == first, "the replayed final batch changed the database")
        await send(run, agent, session | {"transcript": [text, tool, text | {"text": "more"}, cut]})
        require(row_state(db) == first, "a longer second final batch changed the stored transcript")
    print("PASS the queue refuses a row with a tool and text, a truncated row not last, 202 rows, a long text, 31 long texts, a bad tool name, "
          "and a transcript on a gate span with 400 invalid_request and no row written; open batches append only the new tail, a replay or stale batch changes nothing, a differing first row, 201 kept rows, "
          "202 rows, long texts and a row after truncated are refused on an open session; the final batch sent twice, or again longer, leaves the same rows")


def installed(scratch):
    require(Path(sys.modules["lattice"].__file__).is_relative_to(sys.prefix), "not the installed wheel")
    prove_migration(scratch)
    prove_models()
    asyncio.run(prove_roles(scratch))
    asyncio.run(prove_queue(scratch))
    prove_stream(scratch)
    prove_caps(scratch)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--installed":
        installed(Path(sys.argv[2]))
    else:
        uv = shutil.which("uv")
        require(uv is not None, "uv is required to build the wheel proof")
        with TemporaryDirectory(prefix="lattice-transcript-") as directory:
            scratch = Path(directory).resolve()
            python = install_wheel(uv, scratch)
            env = {"PATH": os.defpath, "HOME": directory, "TMPDIR": directory}
            subprocess.run([python, "-B", SCRIPT, "--installed", scratch], cwd=scratch, env=env, check=True)
