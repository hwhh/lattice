"""Prove the command line files asks and LocalQueue fences and refuses as the HTTP layer does, from an installed wheel with no Node on PATH."""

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
from uuid import uuid4

from http_oracle import require
from support.agent_host import host_keys
from support.project_http import install_wheel

from lattice.localqueue import queue as local
from lattice.localqueue.queue import LOCAL_AGENT, ONE_SLOT_EACH, LocalQueue, capacity_for
from lattice.state.database import open_db
from lattice.state.migrations import MIGRATIONS
from lattice.state.pause import set_paused
from lattice.state.projects import create_project
from lattice.state.result_json import MAX_RESULT_BYTES
from lattice.state.queue import DispatchConfig, QueueScope
from lattice.state.workflow import Context
from lattice.worker.wire import Fenced, HttpStatusError

SCRIPT = Path(__file__).resolve()
ERROR_PREFIX = "python -m lattice: error: "
PROFILE = {"project": "LAT", "branchPrefix": "work/", "members": {"lattice": {
    "local": "/x/lattice", "baseBranch": "main", "installCmd": "true", "pathPrepend": [],
}}}


def lattice(scratch, root, *argv):
    env = {"PATH": str(Path(sys.executable).parent), "HOME": str(scratch / "home"), "TMPDIR": str(scratch)}  # the owner home: closed, and not holding the agent's
    return subprocess.run(
        [sys.executable, "-I", "-B", "-m", "lattice", "--root", root, *argv], cwd=scratch, env=env,
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60,
    )


def synthetic_host(scratch):
    """Scratch files and directories standing in for the owner's tools and login directories."""
    host = scratch / "host"
    host.mkdir()
    (scratch / "home").mkdir(mode=0o700)
    for name in ("claude", "gh"):
        (host / name).write_text("#!/bin/sh\n")
        (host / name).chmod(0o755)
    for name in ("claude-config", "controller-gh"):
        (host / name).mkdir()
    (host / "runs").mkdir(mode=0o700)
    return {
        "claudeBin": str(host / "claude"), "ghBin": str(host / "gh"), "claudeConfigDir": str(host / "claude-config"),
        **host_keys(host), "controllerGithubConfigDir": str(host / "controller-gh"),
        "runsDir": str(host / "runs"),
    }


def private_root(scratch, name, host, mode=0o700):
    root = scratch / name
    (root / "repos").mkdir(parents=True)
    (root / "host.json").write_text(json.dumps(host))
    profile = root / "repos" / "lattice.json"
    profile.write_text(json.dumps(PROFILE))
    profile.chmod(0o600)
    root.chmod(mode)
    return root


def dump(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return list(db.iterdump())


def refusal(stderr):
    """The error: line and what follows it; the usage line above it names every argument."""
    lines = stderr.splitlines()
    return "\n".join(next(lines[at:] for at, line in enumerate(lines) if line.startswith(ERROR_PREFIX)))


def refused(result, *fragments):
    require(result.returncode == 2 and result.stdout == "", f"not refused with exit 2: {result}")
    require("Traceback" not in result.stderr, f"refusal is a traceback: {result.stderr}")
    message = refusal(result.stderr)
    require(all(fragment in message for fragment in fragments), f"refusal lost {fragments}: {result.stderr}")


def prove_init_and_file(scratch, root):
    database = root / "db" / "lattice.sqlite"
    result = lattice(scratch, root, "init", "--repo", "lattice")
    require(result.returncode == 0, f"init failed: {result}")
    with closing(sqlite3.connect(database)) as db:
        require(db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS), "schema is not the latest")
        require(db.execute("SELECT key FROM projects").fetchall() == [("LAT",)], "init lost the profile's project")
    before = database.read_bytes()
    require(lattice(scratch, root, "init", "--repo", "lattice").returncode == 0, "second init failed")
    require(database.read_bytes() == before, "second init changed the database")

    identifiers = {}
    for command, stage in (("question", "answer"), ("change", "plan"), ("ask", "plan")):
        result = lattice(scratch, root, command, "--repo", "lattice", f"A {command}\nwith detail")
        identifiers[command] = result.stdout.strip()
        require(result.returncode == 0 and identifiers[command].startswith("LAT-"), f"{command} failed: {result}")
        shown = lattice(scratch, root, "show", identifiers[command])
        require(shown.stdout == f"status: todo\nstage: {stage}\n", f"show printed {shown.stdout!r}")
    require(len(set(identifiers.values())) == 3, "two asks got one identifier")
    print("PASS init is repeatable; question, change and ask file issues that show reports at their stage")


def prove_show_and_list_edges(scratch, root):
    """An unknown identifier is refused; a leaf whose description is not a published brief shows its title and nothing else;
    a title with control characters is printed as plain text by `show` and `list`."""
    database = root / "db" / "lattice.sqlite"
    queue = LocalQueue(database, DispatchConfig(ONE_SLOT_EACH, {"LAT": "lattice"}, "lattice"), QueueScope(LOCAL_AGENT, "lattice"))
    parent, leaf = (queue.file("LAT", stage="build", title=title, description="not a brief") for title in ("Parent", "Leaf \x1b[2Jcleared"))
    with closing(sqlite3.connect(database, autocommit=True)) as db:
        db.execute("UPDATE issues SET parent_id = (SELECT id FROM issues WHERE number = ?) WHERE number = ?", (int(parent[4:]), int(leaf[4:])))
    refused(lattice(scratch, root, "show", "LAT-9999"), "LAT-9999")
    shown = lattice(scratch, root, "show", leaf)
    require(shown.returncode == 0 and "Traceback" not in shown.stderr and "\x1b" not in shown.stdout, f"show of a leaf: {shown}")
    require(shown.stdout.splitlines()[2:] == ["title: Leaf [2Jcleared"], f"show of a leaf printed {shown.stdout!r}")
    require(f'leaf: {leaf} todo build "Leaf [2Jcleared"' in lattice(scratch, root, "show", parent).stdout.splitlines(), "show of the parent lost its leaf")
    listed = lattice(scratch, root, "list").stdout
    require(f'{leaf} todo build "Leaf [2Jcleared"' in listed.splitlines() and "\x1b" not in listed, f"list printed {listed!r}")
    # Two leaves ordered only through an issue outside the parent: first needs outside, outside needs second.
    chain = [queue.file("LAT", stage="build", title=title, description="not a brief") for title in ("Chain parent", "First", "Second", "Outside")]
    with closing(sqlite3.connect(database, autocommit=True)) as db:
        ids = [db.execute("SELECT id FROM issues WHERE number = ?", (int(identifier[4:]),)).fetchone()[0] for identifier in chain]
        db.executemany("UPDATE issues SET parent_id = ? WHERE id = ?", [(ids[0], ids[1]), (ids[0], ids[2])])
        db.executemany("INSERT INTO dependencies (issue_id, depends_on_id, created_at) VALUES (?, ?, '2026-01-01T00:00:00.000Z')",
                       [(ids[1], ids[3]), (ids[3], ids[2])])
    order = [line.split()[1] for line in lattice(scratch, root, "show", chain[0]).stdout.splitlines() if line.startswith("leaf: ")]
    require(order == [chain[2], chain[1]], f"leaves printed {order}, not the one the outside issue chain makes buildable first")
    # The wait chain leaves the parent through an outside parent: first needs outside, whose child needs second.
    held = [queue.file("LAT", stage="build", title=title, description="not a brief") for title in ("Held parent", "First", "Second", "Outside parent", "Outside child")]
    with closing(sqlite3.connect(database, autocommit=True)) as db:
        ids = [db.execute("SELECT id FROM issues WHERE number = ?", (int(identifier[4:]),)).fetchone()[0] for identifier in held]
        db.executemany("UPDATE issues SET parent_id = ? WHERE id = ?", [(ids[0], ids[1]), (ids[0], ids[2]), (ids[3], ids[4])])
        db.executemany("INSERT INTO dependencies (issue_id, depends_on_id, created_at) VALUES (?, ?, '2026-01-01T00:00:00.000Z')",
                       [(ids[1], ids[3]), (ids[4], ids[2])])
    order = [line.split()[1] for line in lattice(scratch, root, "show", held[0]).stdout.splitlines() if line.startswith("leaf: ")]
    require(order == [held[2], held[1]], f"leaves printed {order}, not the one an outside parent's child makes buildable first")
    claimed = asyncio.run(queue.claim("answer", LOCAL_AGENT, 300, uuid4().hex, repo="lattice"))
    questions = [{"q": "Which?", "options": None, "recommendation": "", "blocking": True}]
    answers = [{"answer": "This one"}]  # settlement accepts an answer without evidence
    done = asyncio.run(queue.complete(claimed.job.issue.id, claimed.claim.token, "done", "answered", {"questions": questions, "answers": answers}))
    shown = lattice(scratch, root, "show", done.issue.identifier)
    require(shown.returncode == 0 and "Traceback" not in shown.stderr and shown.stdout.startswith("status: done\n") and "answer: This one" in shown.stdout.splitlines(), f"show of a completed run holding questions: {shown}")
    prove_show_survives_bad_rows(scratch, root, queue, database)
    print("PASS show refuses an unknown identifier, a leaf whose description is no brief shows only its title, and a title with control characters is printed as plain text")


def prove_show_survives_bad_rows(scratch, root, queue, database):
    """Answers a database can hold in shapes the owner's form never writes are shown or skipped, not a traceback; a parent cycle ends."""
    questions = [{"q": "Which?", "options": [], "recommendation": "", "blocking": True}]
    shapes = {"null": (None, []), "a bare string": (["plain"], ["plain"]), "no answer key": ([{"index": 0}], []),
              "mixed": (["plain", {"index": 1}, {"answer": "kept"}, 7], ["plain", "kept"]),
              "a number": (7, []), "a bare str": ("bare", []), "a mapping": ({"answer": "x"}, []),
              "a non-str answer": ([{"answer": 5}, {"answer": ["x"]}], [])}
    evidences = {"a number": 5, "a bare str": "a string", "a mapping": {"k": "v"}, "a list of mixed items": ["ok", 3, None]}
    for name, (answers, expected) in shapes.items():
        for kind in ("done", "owner"):
            identifier = queue.file("LAT", stage="answer", title=name, description=name)
            claimed = asyncio.run(queue.claim("answer", LOCAL_AGENT, 300, uuid4().hex, repo="lattice"))
            if kind == "done":
                asyncio.run(queue.complete(claimed.job.issue.id, claimed.claim.token, "done", "answered", {"questions": questions, "answers": answers}))
                prefix = "answer: "
            else:
                owner = {"kind": "owner", "reason": "asking", "code": "need-owner", "questions": questions}
                asyncio.run(queue.release(claimed.job.issue.id, claimed.claim.token, owner))
                with closing(sqlite3.connect(database, autocommit=True)) as db:
                    db.execute("UPDATE claims SET result = json_set(result, '$.answers', json(?)) WHERE kind = 'owner' AND issue_id = ?", (json.dumps(answers), claimed.job.issue.id))
                prefix = "answered: "
            shown = lattice(scratch, root, "show", identifier)
            lines = [line[len(prefix):] for line in shown.stdout.splitlines() if line.startswith(prefix)]
            require(shown.returncode == 0 and "Traceback" not in shown.stderr and lines == expected, f"show of {kind} answers {name}: {shown}")
    for name, evidence in evidences.items():  # a done answer's evidence is shown only as a list of strings
        identifier = queue.file("LAT", stage="answer", title=name, description=name)
        claimed = asyncio.run(queue.claim("answer", LOCAL_AGENT, 300, uuid4().hex, repo="lattice"))
        asyncio.run(queue.complete(claimed.job.issue.id, claimed.claim.token, "done", "answered", {"questions": questions, "answers": [{"answer": "x", "evidence": evidence}]}))
        shown = lattice(scratch, root, "show", identifier)
        lines = [line for line in shown.stdout.splitlines() if line.startswith(("answer: ", "evidence: "))]
        require(shown.returncode == 0 and "Traceback" not in shown.stderr and lines == ["answer: x"] + (["evidence: ok"] if isinstance(evidence, list) else []), f"show of evidence {name}: {shown}")
    ids = [queue.file("LAT", stage="build", title=title, description="not a brief") for title in ("Loop A", "Loop B")]
    with closing(sqlite3.connect(database, autocommit=True)) as db:
        rows = [db.execute("SELECT id FROM issues WHERE number = ?", (int(identifier[4:]),)).fetchone()[0] for identifier in ids]
        db.executemany("UPDATE issues SET parent_id = ? WHERE id = ?", [(rows[1], rows[0]), (rows[0], rows[1])])
    shown = lattice(scratch, root, "show", ids[0])
    require(shown.returncode == 0 and "Traceback" not in shown.stderr, f"show of a parent cycle: {shown}")


def usage_line(scratch, root, queue, runs):
    """File a verify issue, give it one ended run per list of sessions (model, counts) and return the `usage:` line `show` prints."""
    issue = queue.file("LAT", stage="verify", title="Usage", description="not a brief")
    for number, sessions in enumerate(runs):
        claimed = asyncio.run(queue.claim("verify", LOCAL_AGENT, 300, uuid4().hex, repo="lattice"))
        spans = [{"spanId": "run", "kind": "run", "name": "verify", "startMs": 0, "status": "open"},
                 {"spanId": "agent", "parentId": "run", "kind": "phase", "name": "agent", "startMs": 1, "status": "open"}]
        spans += [{"spanId": f"s{at}", "parentId": "agent", "kind": "session", "name": "worker", "startMs": 2, "endMs": 3, "status": "ok",
                   "attrs": {"model": model}, **counts} for at, (model, counts) in enumerate(sessions)]
        asyncio.run(queue.telemetry(claimed.job.issue.id, claimed.claim.token, {"spans": spans}))
        asyncio.run(queue.release(claimed.job.issue.id, claimed.claim.token, {"kind": "retry", "reason": f"run {number}"}))
    shown = lattice(scratch, root, "show", issue)
    require(shown.returncode == 0, f"show failed: {shown}")
    with closing(sqlite3.connect(root / "db" / "lattice.sqlite", autocommit=True)) as db:
        db.execute("UPDATE issues SET status = 'done' WHERE number = ?", (int(issue[4:]),))  # so the next case's claim is not this issue
    return next((line for line in shown.stdout.splitlines() if line.startswith("usage: ")), shown.stdout)


def prove_codex_usage(scratch, root):
    """Codex's input counts its cached input and its older spans have no cache write: `show` reads both as the other providers' (input
    is the uncached part, a missing cache write is 0), while a Claude or Antigravity span with no cache write, a Codex span with no input
    and one that cached more than it took in still make their run one without usage."""
    database = root / "db" / "lattice.sqlite"
    queue = LocalQueue(database, DispatchConfig(ONE_SLOT_EACH, {"LAT": "lattice"}, "lattice"), QueueScope(LOCAL_AGENT, "lattice"))

    def counts(input_tokens, cached, written=None):
        return {"inputTokens": input_tokens, "outputTokens": 5, "cacheReadTokens": cached,
                **({} if written is None else {"cacheCreationTokens": written})}
    old, new, claude, agy = ("gpt-6.1-sol", counts(1000, 400)), ("gpt-6.1-sol", counts(300, 100, 0)), ("sonnet", counts(10, 3, 2)), ("gemini-3.8-flash-medium", counts(10, 3, 2))
    cases = (
        ([[old], [new]], "usage: codex 800 in, 10 out, 500 cache read, 0 cache write"),
        ([[("sonnet", counts(10, 3))], [claude]], "usage: claude 10 in, 5 out, 3 cache read, 2 cache write (1 runs without usage)"),
        ([[("gemini-3.8-flash-medium", counts(10, 3))], [agy]], "usage: antigravity 10 in, 5 out, 3 cache read, 2 cache write (1 runs without usage)"),
        ([[old], [("gpt-6.1-sol", {k: v for k, v in counts(9, 1).items() if k != "inputTokens"})], [("gpt-6.1-sol", counts(5, 6))]],
         "usage: codex 600 in, 5 out, 400 cache read, 0 cache write (2 runs without usage)"),
    )
    for runs, expected in cases:
        got = usage_line(scratch, root, queue, runs)
        require(got == expected, f"show printed {got!r}, not {expected!r}")
    print("PASS show counts Codex's uncached input and a missing cache write as 0, and a run with a missing or impossible count stays one without usage")


def prove_bad_host_and_root(scratch, host):
    # Nine bad fields and an unknown key: more text than one error line holds.
    broken = {**dict.fromkeys(host, 1), "extraKey": 1}
    root = private_root(scratch, "bad-host", broken)
    result = lattice(scratch, root, "init", "--repo", "lattice")
    refused(result, *host, "extraKey")
    lines = refusal(result.stderr).splitlines()
    require(len(lines) == len(broken) and all(f"host.json: {field}:" in line for field, line in zip(broken, lines)),
            f"the refusal is not one line per bad field: {lines}")
    require(not (root / "db").exists(), "a refused init created the database directory")
    shared = private_root(scratch, "shared", host, mode=0o755)
    refused(lattice(scratch, shared, "init", "--repo", "lattice"), "--root")
    require(not (shared / "db").exists(), "an init in a shared root created the database directory")
    print("PASS a bad host.json names every bad field and a shared root is refused, creating nothing")


def prove_init_refusals(scratch, root, host):
    database = root / "db" / "lattice.sqlite"
    with closing(sqlite3.connect(database, autocommit=True)) as holder:
        holder.execute("BEGIN IMMEDIATE")  # open_db waits 5 seconds for this, then gives up
        refused(lattice(scratch, root, "init", "--repo", "lattice"), "busy")

    newer = private_root(scratch, "newer", host)
    (newer / "db").mkdir()
    with closing(sqlite3.connect(newer / "db" / "lattice.sqlite", autocommit=True)) as db:
        db.execute(f"PRAGMA user_version = {len(MIGRATIONS) + 1}")
    refused(lattice(scratch, newer, "init", "--repo", "lattice"), str(len(MIGRATIONS) + 1), str(len(MIGRATIONS)))
    print("PASS init on a busy database or a newer schema is refused with exit 2 and no traceback")


def prove_bad_text(scratch, root):
    database = root / "db" / "lattice.sqlite"
    ask = ("question", "--repo", "lattice")
    cases = (
        ((*ask, ""), "text"), ((*ask, " \n\t"), "text"), ((*ask, b"\xff not utf-8"), "text"),
        ((*ask, "q" * 4001), "text"), (("change", "--repo", "lattice", "é" * 16385), "text"),
        (("question", "--repo", "nowhere", "valid text"), "--repo"),
        (("question", "--repo", b"\xff", "valid text"), "--repo"),
        (("show", b"\xff"), "identifier"),
    )
    for argv, name in cases:
        before = dump(database)
        refused(lattice(scratch, root, *argv), name)
        require(dump(database) == before, f"refused {argv[0]} {name} wrote a row")
    print("PASS empty, non-UTF-8 and over-long text, a non-UTF-8 identifier and an unknown or non-UTF-8 repo are refused, writing no row")


def snapshot(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return [db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall() for table in ("issues", "claims")]


def bad_calls(queue, issue_id, token):
    owner = {
        "kind": "owner", "reason": "asking", "code": "need-owner",
        "questions": [{"q": "Which?", "options": [], "recommendation": "", "blocking": True}],
    }
    return {
        "a claim lease of 29 seconds": lambda: queue.claim("answer", LOCAL_AGENT, 29, uuid4().hex, repo="lattice"),
        "a heartbeat lease of 29 seconds": lambda: queue.heartbeat(issue_id, token, 29),
        "a result over the size limit": lambda: queue.complete(issue_id, token, "done", "ok", {"blob": "x" * MAX_RESULT_BYTES}),
        "an empty question list": lambda: queue.release(issue_id, token, {**owner, "questions": []}),
    }


def prove_bad_bodies(queue, file, database):
    file("bodies")
    claimed = asyncio.run(queue.claim("answer", LOCAL_AGENT, 300, uuid4().hex, repo="lattice"))
    issue_id, token = claimed.job.issue.id, claimed.claim.token
    before = snapshot(database)
    for case, call in bad_calls(queue, issue_id, token).items():
        try:
            asyncio.run(call())
        except HttpStatusError as error:
            require(error.status == 400, f"{case}: status {error.status}, not the HTTP client's 400")
        else:
            raise AssertionError(f"{case} was accepted")
        require(snapshot(database) == before, f"{case} changed the issue or claim rows")
    done = asyncio.run(queue.complete(issue_id, token, "done", "answered", {}))
    require(done.issue.status == "done", "the claim could not be completed after the refused bodies")
    print("PASS LocalQueue refuses bodies the HTTP layer refuses, as the client's 400, writing nothing")


def prove_fencing(queue, file, database):
    file("fenced")
    claimed = asyncio.run(queue.claim("answer", LOCAL_AGENT, 300, uuid4().hex, repo="lattice"))
    issue_id, token = claimed.job.issue.id, claimed.claim.token
    with closing(sqlite3.connect(database, autocommit=True)) as db:
        db.execute("UPDATE claims SET lease_expires_at = '2000-01-01T00:00:00.000Z' WHERE token = ?", (token,))
    before = snapshot(database)
    release = {"kind": "retry", "reason": "late"}
    for case, token_used in (("expired", token), ("unknown", "no-such-token")):
        for call in (queue.heartbeat(issue_id, token_used, 300), queue.release(issue_id, token_used, release)):
            try:
                asyncio.run(call)
            except Fenced:
                pass
            else:
                raise AssertionError(f"a {case} token was not fenced")
        require(snapshot(database) == before, f"a fenced {case} call changed the issue or claim rows")
    print("PASS an expired or unknown token is fenced and leaves the issue and claim rows untouched")


def prove_provider(scratch, root):
    """`provider` lists each provider as on or paused and turns one on or off in the stored table; a bad name or word is refused."""
    database = root / "db" / "lattice.sqlite"

    def stored():
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute("SELECT provider, MIN(enabled), MAX(enabled) FROM executor_tiers GROUP BY provider ORDER BY provider").fetchall()

    listed = lattice(scratch, root, "provider")
    require(listed.returncode == 0 and listed.stdout == "claude on\ncodex on\nantigravity paused\nollama paused\n", f"provider printed {listed}")
    for name, word in (("codex", "off"), ("antigravity", "on"), ("claude", "off")):
        done = lattice(scratch, root, "provider", name, word)
        require(done.returncode == 0 and done.stdout == f"{name} -> {word}\n", f"provider {name} {word}: {done}")
    require(stored() == [("antigravity", 1, 1), ("claude", 0, 0), ("codex", 0, 0), ("ollama", 0, 0)], f"the table holds {stored()}")
    require(lattice(scratch, root, "provider").stdout == "claude paused\ncodex paused\nantigravity on\nollama paused\n", "the list does not follow the table")
    require(lattice(scratch, root, "provider", "claude", "on").stdout == "claude -> on\n" and stored()[1] == ("claude", 1, 1), "claude did not come back on")
    before = dump(database)
    for argv, fragment in ((("gemini", "on"), "gemini"), (("codex", "maybe"), "on or off"), (("codex",), "on or off"), (("codex", "on", "extra"), "extra")):
        refused(lattice(scratch, root, "provider", *argv), fragment)
    require(dump(database) == before, "a refused provider command changed the database")
    with closing(sqlite3.connect(database, autocommit=True)) as holder:
        holder.execute("BEGIN IMMEDIATE")
        refused(lattice(scratch, root, "provider", "codex", "on"), "busy")
        holder.execute("ROLLBACK")
        holder.execute(f"PRAGMA user_version = {len(MIGRATIONS) + 1}")
        for argv in ((), ("codex", "on")):
            refused(lattice(scratch, root, "provider", *argv), str(len(MIGRATIONS) + 1))
        holder.execute(f"PRAGMA user_version = {len(MIGRATIONS)}")
    print("PASS provider lists each provider on or paused, sets one on or off in the stored table (Claude included), and refuses an unknown provider, a word other than on/off and a missing word, a busy database and a newer schema with exit 2, empty stdout and no change")


def prove_triage_and_pause(scratch, host):
    """`triage` does what it says or refuses with exit 2 and no change: nothing on a paused ask, and only a backlog issue is
    promoted or deferred. `list` and `show` say what is paused."""
    root = private_root(scratch, "triage", host)
    require(lattice(scratch, root, "init", "--repo", "lattice").returncode == 0, "init failed")
    database = root / "db" / "lattice.sqlite"
    queue = LocalQueue(database, DispatchConfig(capacity_for(2), {"LAT": "lattice"}, "lattice"), QueueScope(LOCAL_AGENT, "lattice"))

    def file(title, status="todo"):
        return queue.file("LAT", stage="answer", title=title, description=title, status=status)

    def claim():
        return asyncio.run(queue.claim("answer", LOCAL_AGENT, 300, uuid4().hex, repo="lattice"))

    done = file("Done")
    claimed = claim()
    asyncio.run(queue.complete(claimed.job.issue.id, claimed.claim.token, "done", "answered", {}))
    running = file("Running")
    claim()
    parked = file("Parked")
    claimed = claim()
    asyncio.run(queue.release(claimed.job.issue.id, claimed.claim.token, {"kind": "owner", "reason": "asking", "code": "needs-input",
                              "questions": [{"q": "Which?", "options": [], "recommendation": "", "blocking": True}]}))
    todo, paused, later = file("Todo"), file("Paused"), file("Later", "backlog")
    with closing(open_db(database)) as db:
        set_paused(Context(db, lambda: datetime.now(UTC), "owner"), paused, True)
        db.execute("UPDATE stages SET paused = 1 WHERE name IN ('plan', 'answer')")

    before = dump(database)
    for identifier, action, fragment in ((done, "promote", "followup"), (running, "promote", "in_progress"), (parked, "promote", "answer"),
                                         (parked, "defer", "answer"), (todo, "defer", "todo"), (todo, "promote", "todo"),
                                         (paused, "close", "resume"), (paused, "comment", "resume"), (paused, "promote", "resume"),
                                         (paused, "defer", "resume")):
        refused(lattice(scratch, root, "triage", identifier, "--action", action), identifier, fragment)
    require(dump(database) == before, "a refused triage changed the database")

    listed = lattice(scratch, root, "list").stdout.splitlines()
    require(listed[:2] == ["paused stage: answer", "paused stage: plan"] and f'{paused} todo answer "Paused" paused' in listed
            and f'{todo} todo answer "Todo"' in listed, f"list printed {listed}")
    require("paused: yes" in lattice(scratch, root, "show", paused).stdout.splitlines()
            and "paused" not in lattice(scratch, root, "show", todo).stdout, "show does not say which ask is paused")
    for identifier, action, status in ((later, "defer", "backlog"), (later, "promote", "todo"), (todo, "close", "canceled")):
        result = lattice(scratch, root, "triage", identifier, "--action", action)
        require(result.returncode == 0 and result.stdout == f"{action} {identifier} -> {status}\n", f"triage {action}: {result}")
    print("PASS triage refuses a done, running, parked or queued issue's promote or defer and every action on a paused ask with no change, "
          "triages a backlog issue, and list and show say what is paused")


def prove_local_queue(scratch):
    database = scratch / "queue.sqlite"
    scope = QueueScope(LOCAL_AGENT, "lattice")
    queue = LocalQueue(database, DispatchConfig(ONE_SLOT_EACH, {"LAT": "lattice"}, "lattice"), scope)
    with closing(open_db(database)) as db:
        create_project(Context(db, lambda: datetime.now(UTC), "owner"), {"name": "Queue fixture", "key": "LAT"})

    def file(title):
        return queue.file("LAT", stage="answer", title=title, description=title)

    prove_fencing(queue, file, database)
    prove_bad_bodies(queue, file, database)


def installed(scratch):
    require(Path(local.__file__).is_relative_to(sys.prefix), "LocalQueue did not come from the installed wheel")
    require(shutil.which("node", path=str(Path(sys.executable).parent)) is None, "a Node tool is on PATH")
    host = synthetic_host(scratch)
    root = private_root(scratch, "root", host)
    prove_init_and_file(scratch, root)
    prove_bad_host_and_root(scratch, host)
    prove_init_refusals(scratch, root, host)
    prove_bad_text(scratch, root)
    prove_show_and_list_edges(scratch, root)
    prove_codex_usage(scratch, root)
    prove_provider(scratch, root)
    prove_triage_and_pause(scratch, host)
    prove_local_queue(scratch)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--installed":
        installed(Path(sys.argv[2]))
    else:
        uv = shutil.which("uv")
        require(uv is not None, "uv is required to build the wheel proof")
        with TemporaryDirectory(prefix="lattice-cli-") as directory:
            scratch = Path(directory)
            python = install_wheel(uv, scratch)
            env = {"PATH": os.defpath, "HOME": directory, "TMPDIR": directory}
            subprocess.run([python, "-B", SCRIPT, "--installed", scratch], cwd=scratch, env=env, check=True)
