"""Prove the worker command answers a question end to end and recovers from a crash, from an installed wheel. An answer whose
citation does not check (a commit outside main's history, a missing pull request, a pull request of another repository, another
issue's run) is retried once with the reason, then the question closes with the diagnostic if the retry is refused too (an answer
the session itself calls unknown closes at once); a cut stream is a retried protocol error, never a guessed result; a stored answer shows as
plain text; a rate-limited session holds the worker with exit 4; a worker idle between ticks still owns its slot.

A local bare repository stands in for GitHub through an insteadOf entry in a scratch home, seeded with the files the
real recording cites. No Node tool is on PATH and no real model runs: the Claude binary is the stand-in replaying a
recording. Each case has its own private root, database and issue.
"""

from contextlib import closing, contextmanager
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time

from http_oracle import require
from process_adapter import group_alive
from support.project_http import install_wheel
from support.worker_world import EXIT_USAGE, QUESTION, Root, World, git, require_exit

from lattice.cli import worker as cli_worker
from lattice.state.database import open_db
from lattice.state.executors import write_quota_cache
from lattice.state.trace import get_trace
from lattice.state.workflow import Context

SCRIPT = Path(__file__).resolve()
FIXTURES = SCRIPT.parent / "fixtures"
REAL, UNCITED = FIXTURES / "stand-in/answer-real.jsonl", FIXTURES / "stand-in/answer-uncited.jsonl"
RATE_LIMIT = FIXTURES / "providers/claude-rate-limit-rejected.jsonl"


def folder_refs(world):
    return git(world.home, world.folder, "for-each-ref", "--format=%(refname) %(objectname)")


def require_wiring(world, root, session):
    """What the actor gave the session: a settings file that existed while it ran, and where it ran."""
    argv = session["argv"]
    settings = Path(argv[argv.index("--settings") + 1])
    run = settings.parent
    require(settings.name == "settings.json" and run.parent == root.runs, f"settings were at {settings}")
    require(session["cwd"] == str(run / "repo"), f"the session ran in {session['cwd']}, not {run / 'repo'}")
    require(session["settings"] is not None, "no settings file was readable while the session ran")


def recorded_spans(root):
    with closing(sqlite3.connect((root.path / "db/lattice.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute(
            """SELECT span_id, parent_id, kind, name, status, end_ms IS NOT NULL, json_extract(attrs, '$.model'),
                      input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens,
                      EXISTS (SELECT 1 FROM session_transcript AS t
                              WHERE t.claim_id = s.claim_id AND t.session_id = s.span_id)
               FROM run_spans AS s ORDER BY span_id"""
        ).fetchall()


def prove_answer(world):
    root = Root(world, "answer")
    refs = folder_refs(world)
    seen = world.stand_in(REAL)
    result = root.worker()
    require_exit(result, 0, "answer")
    require(result.stdout == f"done {root.identifier} answer\nidle\n", f"the worker printed {result.stdout!r}")
    shown = root.show().splitlines()
    cites = [line for line in shown if line.startswith("evidence: ")]
    require(shown[:2] == ["status: done", "stage: none"] and shown[2].startswith("answer: There are two openers."),
            f"show printed {shown}")
    require(len(cites) == 7 and all(cite.endswith(f"@{world.head}") for cite in cites)
            and "evidence: src/server/db.ts:334@" + world.head in cites, f"show cited {cites}")
    require(not world.gh_calls.exists() and folder_refs(world) == refs, "the answer opened a PR or changed the folder")
    session = json.loads(seen.read_text())
    require_wiring(world, root, session)
    require("owner-only" not in session["prompt"] and "Never answer" not in session["prompt"],
            "the answer prompt still carries the old oracle's owner-only list")
    spans = recorded_spans(root)
    require([span[2:] for span in spans if span[2] == "session"] == [
        ("session", "oracle", "ok", 1, "claude-opus-5-5", 6, 1243, 16830, 10769, 1)
    ], f"answer: recorded spans {spans}")
    root.require_clean("answer", seen)
    print(f"PASS a question is answered: worker prints done then idle, show prints done and {len(cites)} "
          "path:line@head citations, the recorded model and token counters are retained, no PR, run directory or process left")


def prove_silent_session(world):
    root = Root(world, "silent-session")
    recording = world.scratch / "answer-silent.jsonl"
    recording.write_bytes(b"")
    seen = world.stand_in(recording, exit=0)
    root.ticks(1)
    claims = root.claims()
    require([claim[:3] for claim in claims] == [("released", "retry", None)], f"silent EOF: claims {claims}")
    require("answer:" not in root.show() and not world.gh_calls.exists(), "silent EOF produced an answer or called GitHub")
    require(seen.is_file(), "the silent stand-in did not start")
    root.require_clean("silent EOF", seen)
    spans = recorded_spans(root)
    require(spans == [
        ("agent", "run", "phase", "agent", "error", 1, None, None, None, None, None, 0),
        ("run", None, "run", "answer", "error", 1, None, None, None, None, None, 0),
        ("session1", "agent", "session", "oracle", "error", 1, None, None, None, None, None, 0),
    ], f"silent EOF: recorded spans {spans}")
    print("PASS a clean silent EOF settles for retry and records the ended session and its parents with unknown usage")


def codex_answering(world, root):
    """Give the root a Codex that answers every question, and return the place it cites."""
    codex = world.host / f"codex-{root.path.name}"
    cite = f"lattice/state/database.py:15@{world.head}"
    answer = {"verdict": "answered", "answers": [{"index": 0, "answer": "open_db", "evidence": [cite]}], "findings": [], "followup": "Rename open_db."}
    events = [{"type": "thread.started"},
              {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(answer)}},
              {"type": "turn.completed"}]
    stream = "\n".join(map(json.dumps, events))
    codex.write_text(f"#!{sys.executable}\nimport sys\nsys.stdin.read()\nprint({stream!r})\n")
    codex.chmod(0o700)
    host_file = root.path / "host.json"
    host_file.write_text(json.dumps({**json.loads(host_file.read_text()), "codexBin": str(codex)}))
    return cite


def prove_codex_only_answer(world):
    root = Root(world, "codex-only")
    cite = codex_answering(world, root)
    with closing(sqlite3.connect(root.path / "db/lattice.sqlite")) as db, db:
        db.execute("UPDATE executor_tiers SET enabled = 0 WHERE provider = 'claude'")
    seen = world.stand_in(REAL)
    result = root.worker()
    require_exit(result, 0, "codex-only answer")
    require(result.stdout.splitlines() == [f"done {root.identifier} answer", "idle"], f"codex-only answer: {result.stdout}, {root.claims()}")
    require(f"evidence: {cite}" in root.show() and not seen.exists(), "Codex did not complete the question alone")
    with closing(sqlite3.connect(root.path / "db/lattice.sqlite")) as db, db:
        ((stored,),) = db.execute("SELECT result FROM claims WHERE result IS NOT NULL").fetchall()
        require(json.loads(stored).get("followup") == "Rename open_db.", f"the recommended follow-up was not stored: {stored}")
        db.execute("UPDATE executor_tiers SET enabled = 0 WHERE provider = 'codex'")
    refused = root.worker()
    require_exit(refused, 2, "no read executor")
    require("No eligible executor for read" in refused.stderr, refused.stderr)
    root.require_clean("codex-only answer")


REFUSED = "answer refused: "


REPLY = "could not answer with citations: "


def require_closed(root, case, issue=None):
    """The question is canceled with the one closure comment, whose reply is the diagnostic; `show` prints it. Returns `show`'s lines."""
    issue = issue or root.identifier
    shown = root.run("show", issue).stdout.splitlines()
    (reply,) = [line.removeprefix("closed: ") for line in shown if line.startswith("closed: ")]
    require(shown[0] == "status: canceled" and reply.startswith(REPLY) and len(reply) > len(REPLY), f"{case}: show printed {shown}")
    require(root.claims()[-1][:3] == ("released", "owner", "closed") and root.claims()[-1][3].startswith("closed:unanswered:"), f"{case}: claims {root.claims()}")
    return shown


def require_refused_then_closed(root, case, stdout):
    """The refused answer was retried once and the retry was refused too: two sessions, then the close."""
    require(stdout == f"retry {root.identifier} answer\nclosed {root.identifier} answer\nidle\n", f"{case}: the worker printed {stdout!r}")
    claims = root.claims()
    require(len(claims) == 2 and claims[0][:3] == ("released", "retry", None) and claims[0][3].startswith(REFUSED)
            and claims[1][:3] == ("released", "owner", "closed"), f"{case}: claims {claims}")


def prove_uncited(world):
    root = Root(world, "uncited")
    seen = world.stand_in(UNCITED)
    result = root.worker()
    require_exit(result, 0, "uncited")
    require_refused_then_closed(root, "uncited", result.stdout)
    shown = require_closed(root, "uncited")
    require(any(line.startswith("seconds: ") for line in shown) and any(line.startswith("usage: claude ") for line in shown), f"show lost its cost lines: {shown}")
    require(root.run("list", "--parked").stdout.count(root.identifier) == 0, "the closed question is on the desk")
    root.require_clean("uncited", seen)
    print("PASS an answer whose citation does not check is retried once, then the question closes with the diagnostic when refused again: "
          "show prints the reply, the ask is canceled and on no desk, the worker exits idle, no third session")


def prove_refused_stop_keeps_words(world):
    """Five earlier failures and then a refused citation trip the backstop: the question waits for the owner as stuck, and the reason ends with
    the refused session's own words, as every park's does."""
    root = Root(world, "refused-parked")
    seen = world.stand_in(UNCITED)
    require(root.ticks(1) == [f"retry {root.identifier} answer"], "a refused answer was not retried")
    with closing(sqlite3.connect(root.path / "db/lattice.sqlite")) as db, db:
        db.execute("UPDATE claims SET end_reason = 'oracle process failed'")
        columns = [name for _, name, *_ in db.execute("PRAGMA table_info(claims)")]
        for number in range(4):
            copy = ", ".join(f"'seed-{number}'" if name in ("id", "token") else "NULL" if name == "request_id" else name for name in columns)
            db.execute(f"INSERT INTO claims ({', '.join(columns)}) SELECT {copy} FROM claims LIMIT 1")
    again = world.stand_in(UNCITED)
    result = root.worker()
    require_exit(result, 0, "refused-parked")
    require(result.stdout == f"park {root.identifier} answer\nidle\n", f"the worker printed {result.stdout!r}")
    state, kind, code, reason = root.claims()[-1]
    require((state, kind, code) == ("released", "owner", "stuck") and "; the session said: " in reason and len(reason) <= 1000,
            f"the stop's reason lost the session's words: {root.claims()[-1]}")
    root.require_clean("refused-parked", seen, again)
    print("PASS a stop over a refused answer is stuck and ends its reason with the refused session's words")


def prove_refusal_retried(world):
    """The first session's citation is refused; the retry is told why and its good answer completes the issue."""
    root = Root(world, "refused-once")
    seen = world.stand_in(UNCITED)
    require(root.ticks(1) == [f"retry {root.identifier} answer"], "a refused answer was not retried")
    (claim,) = root.claims()
    require(claim[:3] == ("released", "retry", None) and claim[3].startswith(REFUSED), f"claims {claim}")
    again = world.stand_in(REAL)
    result = root.worker()
    require_exit(result, 0, "refused-once")
    require(result.stdout == f"done {root.identifier} answer\nidle\n", f"the worker printed {result.stdout!r}")
    prompt = json.loads(again.read_text())["prompt"]
    require(json.dumps(claim[3]) in prompt, "the second session's prompt does not carry the refusal")
    require(root.show().startswith("status: done"), root.show())
    root.require_clean("refused-once", seen, again)
    print("PASS a refused citation is retried once with the reason in the next session's prompt, and a good second answer completes the issue")


def prove_session_unknown(world):
    """A session that says `unknown` itself closes the question at once: no retry."""
    event = json.loads(REAL.read_bytes().splitlines()[-1])
    event["structured_output"]["output"].update(verdict="unknown", answers=[])
    event["result"] = json.dumps(event["structured_output"], separators=(",", ":"))
    path = world.scratch / "answer-unknown.jsonl"
    path.write_bytes(b"".join(REAL.read_bytes().splitlines(True)[:-1]) + json.dumps(event).encode() + b"\n")
    root = Root(world, "unknown")
    seen = world.stand_in(path)
    result = root.worker()
    require_exit(result, 0, "unknown")
    require(result.stdout == f"closed {root.identifier} answer\nidle\n", f"the worker printed {result.stdout!r}")
    require([claim[:3] for claim in root.claims()] == [("released", "owner", "closed")], root.claims())
    require_closed(root, "unknown")
    root.require_clean("unknown", seen)
    print("PASS an answer the session itself calls unknown closes the question at once, with the reply, and no retry")


def broken(scratch, name, cut):
    """The real recording cut mid-run: `cut` of its result line is kept, the whole answer still being in the
    `StructuredOutput` tool call before it."""
    *whole, result = REAL.read_bytes().splitlines(True)
    path = scratch / f"answer-{name}.jsonl"
    path.write_bytes(b"".join(whole) + result[:cut(len(result))])
    return path


def set_probe(root, enabled):
    host_file = root.path / "host.json"
    host = json.loads(host_file.read_text())
    host_file.write_text(json.dumps({**host, "providerProbe": enabled}))


def prove_broken_stream(world):
    """A broken stream is a failed run; only a host that opts in launches the probe."""
    probe_log = Path(f"{world.claude}.probe")
    recording = broken(world.scratch, "half-result", lambda size: size // 2)
    for name, enabled in (("probe-absent", None), ("probe-disabled", False), ("probe-enabled", True)):
        root = Root(world, name)
        if enabled is not None:
            set_probe(root, enabled)
        probe_log.unlink(missing_ok=True)
        seen = world.stand_in(recording)
        ticks = root.ticks(1)
        claims = root.claims()
        require(ticks == [f"retry {root.identifier} answer"], f"{name}: ticks {ticks}, claims {claims}")
        require(len(claims) == 1 and claims[0][:2] == ("released", "retry")
                and claims[0][3] == "oracle protocol error: Malformed oracle stream event", f"{name}: claims {claims}")
        require("answer:" not in root.show(), f"{name}: show printed {root.show()!r}")
        observed = probe_log.read_text() if probe_log.exists() else ""
        require(observed == ("probe\n" if enabled else ""), f"{name}: unexpected provider probe log {observed!r}")
        root.require_clean(name, seen)
    print("PASS a cut answer stream is retried as a protocol error; only providerProbe=true runs one probe")


def prove_failed_result(world):
    """A failed result is retried naming its subtype; an oversized one is cut well under the queue's reason limit."""
    *whole, result = REAL.read_bytes().splitlines(True)
    event = {**json.loads(result), "is_error": True, "subtype": "error_" * 1000}
    path = world.scratch / "answer-failed.jsonl"
    path.write_bytes(b"".join(whole) + json.dumps(event).encode() + b"\n")
    root = Root(world, "failed-result")
    seen = world.stand_in(path)
    require(root.ticks(1) == [f"retry {root.identifier} answer"], f"claims {root.claims()}")
    ((_, kind, _, reason),) = root.claims()
    expected = "oracle protocol error: " + f"Oracle CLI reported a failed result ({event['subtype']}"[:300]
    require(kind == "retry" and reason == expected and len(reason) < 1000, f"the retry's reason is {reason!r}")
    root.require_clean("failed-result", seen)
    # A token the 300-character cut straddles, leaving 35 of its 40 characters, is hidden before the cut.
    token = "gh" + "p_" + "A1b2" * 9
    said = "Oracle CLI reported a failed result ("
    event = {**event, "subtype": "e" * (300 - len(said) - 36) + f" {token} " + "z" * 100}
    path.write_bytes(b"".join(whole) + json.dumps(event).encode() + b"\n")
    root = Root(world, "failed-token")
    seen = world.stand_in(path)
    require(root.ticks(1) == [f"retry {root.identifier} answer"], f"failed-token: claims {root.claims()}")
    stored = repr(root.claims())
    require(token[:30] not in stored and "[hidden]" in stored, f"failed-token: the claims are {stored}")
    root.require_clean("failed-token", seen)
    print("PASS a failed result is retried naming the CLI's subtype, an oversized one is cut to one bounded line, and a token "
          "straddling that cut is hidden")


def ending(scratch, name, text, **result):
    """The recorded session with this text, and these fields, as its result in place of an answer."""
    *whole, last = REAL.read_bytes().splitlines(True)
    event = {**json.loads(last), "result": text, **result}
    del event["structured_output"]
    path = scratch / f"answer-{name}.jsonl"
    path.write_bytes(b"".join(whole) + json.dumps(event).encode() + b"\n")
    return path


def prove_refused_asks(world):
    """An ask that the model refuses, or that does not fit it, ends by itself, quoting it, and never waits as for an outage or strikes the
    worker, whether the model says so or the CLI does under its `API Error:`. A model's own words are never read as the CLI's."""
    for name, text, failed in (
        ("said", "I can't help with this request.", False),
        ("refusal", "API Error: Claude can't help with this. Start a new session to continue.", True),
        ("output-limit", "API Error: Claude's response exceeded the 32000 output token maximum.", True),
        ("model-words", "API Error: 500 is what the log shows.", False),
    ):
        root = Root(world, f"refused-{name}")
        seen = world.stand_in(ending(world.scratch, f"refused-{name}", text, is_error=failed))
        result = root.worker()
        require_exit(result, 0, name)
        require("paused" not in result.stdout and root.journal() == {"infraStreak": 0}, f"{name} struck the worker: {result.stdout!r} {root.journal()}")
        require("held" not in result.stdout and text in root.show(), f"{name}: {result.stdout!r} {root.show()}")
        root.require_clean(name, seen)
    print("PASS an ask the model refuses, or that is too large for it, ends in its words, with no wait and no strike of the worker")


def prove_other_work_goes_on(world):
    """Claude's login is gone and one ask may use only Claude: it waits, and the ask that Codex can take is answered."""
    root = Root(world, "elsewhere")
    other = world.scratch / "elsewhere-folder"
    git(world.home, world.scratch, "clone", "-q", str(world.folder), str(other))
    git(world.home, other, "remote", "remove", "origin")
    (other / ".codex").mkdir()  # its own Codex settings: Lattice does not run Codex there
    (other / ".codex/config.toml").write_text("model = 'x'\n")
    git(world.home, other, "add", "-A")
    git(world.home, other, "commit", "-qm", "codex settings")
    profile = root.path / "repos/other.json"
    profile.write_text(json.dumps({"project": "OTH", "branchPrefix": "work/", "members": {"other": {"local": str(other)}}}))
    profile.chmod(0o600)
    require_exit(root.run("init", "--repo", "other"), 0, "init other")
    pinned = root.run("question", "--repo", "other", QUESTION).stdout.strip()
    codex_answering(world, root)
    world.stand_in(ending(world.scratch, "login", "API Error: 401 OAuth token has been revoked.", is_error=True, api_error_status=401))
    result = root.run("worker", "--until-idle")
    require_exit(result, 3, "elsewhere")
    lines = result.stdout.splitlines()
    require(f"done {root.identifier} answer" in lines and f"held {pinned} answer" in lines, f"other work did not go on: {result.stdout!r} {root.claims()}")
    require("paused" not in lines and root.journal() == {"infraStreak": 0} and result.stdout.count("claude needs you") == 1, f"{result.stdout!r} {root.journal()}")
    with closing(open_db(root.path / "db/lattice.sqlite")) as db:
        leaf = get_trace(Context(db, lambda: datetime.now(UTC), "owner"), pinned)["leaf"]
    require(leaf["reason"]["class"] == "usage-hold" and "needs you" in leaf["reason"]["label"] and "revoked" in leaf["reason"]["label"], f"the ask that waits says only {leaf}")
    print("PASS with Claude's login gone, the ask that needs Claude waits and says why, Codex answers the other, the owner is told once and --until-idle exits 3")


def citing(scratch, name, *evidence):
    """The real recording whose answer cites exactly this evidence."""
    event = json.loads(REAL.read_bytes().splitlines()[-1])
    event["structured_output"]["output"]["answers"][0]["evidence"] = list(evidence)
    event["result"] = json.dumps(event["structured_output"], separators=(",", ":"))
    path = scratch / f"answer-{name}.jsonl"
    path.write_bytes(b"".join(REAL.read_bytes().splitlines(True)[:-1]) + json.dumps(event).encode() + b"\n")
    return path


def side_world(scratch):
    """A world with a `side` branch commit that is not in main's history; returns it with the side commit."""
    scratch.mkdir()
    world = World(scratch)
    tree = git(world.home, world.folder, "rev-parse", "main^{tree}")
    side = git(world.home, world.folder, "commit-tree", tree, "-p", world.head, "-m", "side")
    git(world.home, world.folder, "update-ref", "refs/heads/side", side)
    return world, side


def prove_commit_not_in_history(world, side):
    root = Root(world, "side-commit")
    seen = world.stand_in(citing(world.scratch, "side-commit", f"commit:{side}"))
    result = root.worker()
    require_exit(result, 0, "side-commit")
    require_refused_then_closed(root, "side-commit", result.stdout)
    shown = require_closed(root, "side-commit")
    require(side not in "\n".join(shown) and side not in json.dumps(root.claims()), f"the commit is named: {shown}")
    root.require_clean("side-commit", seen)
    print("PASS an answer citing a commit outside the head's history is retried, then the question closes without naming the commit")


def prove_line_missing(world):
    """A citation of a line the file does not have is refused like any other, then the question closes with the diagnostic."""
    root = Root(world, "line-missing")
    seen = world.stand_in(citing(world.scratch, "line-missing", f"lattice/state/database.py:99999@{world.head}"))
    result = root.worker()
    require_exit(result, 0, "line-missing")
    require_refused_then_closed(root, "line-missing", result.stdout)
    shown = require_closed(root, "line-missing")
    require("99999" not in "\n".join(shown), f"the missing line is named: {shown}")
    root.require_clean("line-missing", seen)
    print("PASS an answer citing a line the file does not have is retried once, then the question closes without naming the citation")


def gh_count(world):
    """How many calls the fake `gh` has recorded so far."""
    state = Path(f"{world.gh}.json")
    return len(json.loads(state.read_text()).get("calls", [])) if state.exists() else 0


def cite_case(world, name, *evidence, root=None):
    """One answer citing `evidence` in its own root (or the given one): the worker's output, the root, the stand-in's record and
    the calls the fake `gh` took."""
    root = root or Root(world, name)
    seen = world.stand_in(citing(world.scratch, name, *evidence))
    before = gh_count(world)
    result = root.worker()
    require_exit(result, 0, name)
    root.require_clean(name, seen)
    return result.stdout, root, gh_count(world) - before


def require_accepted(world, name, evidence, calls, root=None):
    stdout, root, taken = cite_case(world, name, *evidence, root=root)
    require(stdout == f"done {root.identifier} answer\nidle\n", f"{name}: the worker printed {stdout!r}")
    require(f"evidence: {evidence[0]}" in root.show().splitlines(), f"{name}: show printed {root.show()!r}")
    require(taken == calls, f"{name}: the fake gh took {taken} calls, not {calls}")


def require_unanswered(world, name, evidence, calls, why="", root=None, issue=None):
    """The question is closed with the diagnostic, the citation is not in what `show` prints, and `why` is in the reply."""
    stdout, root, taken = cite_case(world, name, *evidence, root=root)
    issue = issue or root.identifier
    require(stdout == f"retry {issue} answer\nclosed {issue} answer\nidle\n", f"{name}: the worker printed {stdout!r}")
    shown = require_closed(root, name, issue)
    require(any(why in line for line in shown if line.startswith("closed: ")), f"{name}: the reply lacks {why!r}: {shown}")
    require(not any(cite in "\n".join(shown) for cite in evidence), f"{name}: show printed a citation: {shown}")
    require(taken == 2 * calls, f"{name}: the fake gh took {taken} calls, not {calls} for each of the two sessions")


def prove_pr_unreachable(world):
    """A folder has no pull requests: a `pr:` citation closes the question without naming it, and `gh` is never called."""
    require_unanswered(world, "pr-folder", ["pr:1"], 0, root=Root(world, "pr-folder"))
    print("PASS an answer citing a pull request of a folder closes the question without naming the citation and without calling gh")


def claim_ids(root, state):
    """The ids of the root's claims in this state, oldest first."""
    with closing(sqlite3.connect((root.path / "db/lattice.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
        return [row[0] for row in db.execute("SELECT id FROM claims WHERE state = ? ORDER BY claimed_at, rowid", (state,))]


def prove_run_cited(world):
    root = Root(world, "run-cited")
    world.stand_in(broken(world.scratch, "run-cut", lambda size: size // 2))
    require(root.ticks(1) == [f"retry {root.identifier} answer"], "the cut stream was not retried")
    (earlier,) = claim_ids(root, "released")
    require_accepted(world, "run-earlier", [f"run:{earlier}"], 0, root=root)
    other = root.run("question", "--repo", "lattice", QUESTION).stdout.strip()
    require_unanswered(world, "run-other-issue", [f"run:{earlier}"], 0, root=root, issue=other)
    require(not world.gh_calls.exists(), "a run citation called gh")
    print("PASS an answer citing an earlier ended attempt of its own issue is accepted with no gh call; the same citation from "
          "another issue closes the question")


def started(seen):
    """The stand-in's record, once it has run far enough to write it."""
    deadline = time.monotonic() + 30
    while not seen.exists():
        require(time.monotonic() < deadline, "the stand-in never started")
        time.sleep(0.05)
    return json.loads(seen.read_text())


@contextmanager
def killed_mid_session(world, root):
    """A worker killed while its session holds: yields the stand-in's record; the journal holds the claimed run."""
    hung = world.stand_in(REAL, hold=True)
    worker = subprocess.Popen(root.command("worker", "--repo", "lattice", "--until-idle"), cwd=world.scratch,
                              env=root.env(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    group = None
    try:
        group = started(hung)["pgid"]
        worker.kill()
        worker.wait(timeout=10)
        run = root.journal().get("run")
        require(run is not None and "token" in run, f"the killed worker left no claimed run: {root.journal()}")
        require([path.name for path in root.runs.iterdir()] == [run["requestId"]], "run directory missing")
        yield hung
    finally:
        if worker.poll() is None:
            worker.kill()
            worker.wait(timeout=10)
        if group is not None and group_alive(group):
            os.killpg(group, signal.SIGKILL)


def prove_probe_down(world):
    """A session process that fails while the probe gets no answer means the provider is down: the claim is held with no strike and the
    worker does not pause."""
    root = Root(world, "probe-down")
    set_probe(root, True)
    seen = world.stand_in(broken(world.scratch, "probe-down", lambda size: size // 2), probe="down")
    words = root.ticks(1)
    claims = root.claims()
    require(len(claims) == 1 and claims[0][:2] == ("released", "usage"), f"the failed claim was {claims}, words {words}")
    require("held by claude" in claims[0][3] and root.journal() == {"infraStreak": 0}, f"claims {claims}, the journal holds {root.journal()}")
    root.require_clean("probe-down", seen)
    print("PASS a failed session process whose probe gets no answer is held with no strike and no pause of the worker")


def prove_probe_pinned(world, *, tool_call=False):
    name = "probe-pinned-tools" if tool_call else "probe-pinned-quota"
    root = Root(world, name)
    codex = world.host / name
    cache = root.state / "quotas.json"
    next_reading = root.state / "after-answer.json"
    # After the answer fails, an unpinned diagnostic would select Claude, who alone has measured headroom.
    write_quota_cache(root.path, [{"provider": "claude", "state": "connected",
                                  "windows": [{"window": "weekly", "usedPercent": 55}]}])
    cache.replace(next_reading)
    codex.write_text(
        f"#!{sys.executable}\nimport json, pathlib, sys\n"
        'probe = sys.stdin.read().startswith("lattice-provider-probe")\n'
        'with pathlib.Path(sys.argv[0] + ".calls").open("a") as calls:\n'
        '    print("probe" if probe else "answer", file=calls)\n'
        'print(json.dumps({"type": "thread.started"}))\n'
        'if not probe:\n'
        f'    pathlib.Path({str(next_reading)!r}).replace({str(cache)!r})\n'
        'if probe:\n'
        '    assert "--skip-git-repo-check" in sys.argv and "code_mode_host" in sys.argv\n'
        f'    if {tool_call!r}:\n'
        '        print(json.dumps({"type": "item.started", "item": {"type": "command_execution"}}))\n'
        '        print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps({"ok": True})}}))\n'
        '        print(json.dumps({"type": "turn.completed"}))\n'
        '    else:\n'
        '        print(json.dumps({"type": "turn.failed", "error": {"message": "hit your usage limit"}}))\n'
    )
    codex.chmod(0o700)
    host_file = root.path / "host.json"
    host_file.write_text(json.dumps({**json.loads(host_file.read_text()), "codexBin": str(codex), "providerProbe": True}))
    # Measure only Claude so its broken answer comes first; the read then fails over to the unmeasured Codex.
    write_quota_cache(root.path, [{"provider": "claude", "state": "connected",
                                  "windows": [{"window": "weekly", "usedPercent": 10}]}])
    seen = world.stand_in(broken(world.scratch, name, lambda size: size // 2))
    claude_probe = Path(f"{world.claude}.probe")
    claude_probe.unlink(missing_ok=True)
    root.ticks(1)
    require([claim[:2] for claim in root.claims()] == [("released", "usage")], f"{name}: {root.claims()}")
    require(Path(f"{codex}.calls").read_text().splitlines() == ["answer", "probe"]
            and seen.is_file() and not claude_probe.exists(), f"{name}: the failed Codex was not diagnosed on Codex")
    if tool_call:
        require("held by codex" in root.claims()[0][3], f"{name}: accepted a tool-bearing probe")
    require(root.journal() == {"infraStreak": 0}, f"{name}: the journal holds {root.journal()}")
    root.require_clean(name, seen)
    print(f"PASS {name}: a failed Codex is diagnosed on Codex while Claude is healthy")


def prove_killed_worker(world):
    root = Root(world, "killed")
    with killed_mid_session(world, root) as hung:
        answered = world.stand_in(REAL)
        result = root.worker()
        require_exit(result, 0, "killed")
        require(result.stdout == f"recovered {root.identifier} answer\ndone {root.identifier} answer\nidle\n", f"the restarted worker printed {result.stdout!r}")
        claims = root.claims()
        require([claim[:3] for claim in claims] == [("released", "retry", None), ("completed", None, None)]
                and claims[0][3] == "interrupted", f"claims {claims}")
        shown = root.show()
        require(shown.startswith("status: done\n") and "\nevidence: " in shown,
                "show did not print the latest run's answer after the restart")
        root.require_clean("killed", hung, answered)
    print("PASS a worker killed mid-session is started again: recovered, its claim released as a retry interrupted, "
          "its run directory and process group gone, then the issue is answered")


def rate_limited(scratch):
    """The usage-limit events of the provider recording after the stand-in recording's own init, in its session."""
    session = json.loads(REAL.read_bytes().splitlines()[0])["session_id"]
    limit = RATE_LIMIT.read_bytes().splitlines(True)[1:]
    recorded = json.loads(limit[0])["session_id"].encode()
    path = scratch / "answer-rate-limited.jsonl"
    path.write_bytes(REAL.read_bytes().splitlines(True)[0] + b"".join(line.replace(recorded, session.encode()) for line in limit))
    return path


def escaping(scratch):
    """The real recording whose answer text tries to rewrite the line `show` printed before it."""
    event = json.loads(REAL.read_bytes().splitlines()[-1])
    event["structured_output"]["output"]["answers"][0]["answer"] = "\x1b[1A\x1b[2K\rstatus: parked"
    event["result"] = json.dumps(event["structured_output"], separators=(",", ":"))
    path = scratch / "answer-escaping.jsonl"
    path.write_bytes(b"".join(REAL.read_bytes().splitlines(True)[:-1]) + json.dumps(event).encode() + b"\n")
    return path


def plain(text):
    return all(char == "\n" or " " <= char < "\x7f" for char in text)


def prove_plain_show(world):
    root = Root(world, "escaping")
    world.stand_in(escaping(world.scratch))
    require_exit(root.worker(), 0, "escaping")
    # A citation is checked before it is stored, so its escape sequences can only be planted afterwards.
    with closing(sqlite3.connect(root.path / "db/lattice.sqlite")) as db, db:
        (stored,) = db.execute("SELECT result FROM claims WHERE result IS NOT NULL").fetchall()
        result = json.loads(stored[0])
        result["answers"][0]["evidence"][0] = "x\x1b[2K\rstatus: parked\nevidence: forged"
        db.execute("UPDATE claims SET result = ?", (json.dumps(result).encode(),))
    shown = root.show()
    require(plain(shown), f"show printed a control character: {shown!r}")
    lines = shown.splitlines()
    require(sum(line.startswith("status:") for line in lines) == 1 and lines[0] == "status: done", f"show printed {lines}")
    print("PASS a stored answer and citation carrying terminal escape sequences are shown as plain text: no control "
          "character and one status line")


def prove_one_worker_per_slot(world):
    root = Root(world, "one-worker")
    world.stand_in(REAL)
    worker = subprocess.Popen(root.command("worker", "--repo", "lattice"), cwd=world.scratch, env=root.env(),
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True)

    def read_line():
        # A worker that never prints must not hang the proof; the timer covers one read, not the whole slow-CI sequence.
        guard = threading.Timer(60, worker.kill)
        guard.start()
        try:
            return worker.stdout.readline()
        finally:
            guard.cancel()

    try:
        require([read_line(), read_line()] == [f"done {root.identifier} answer\n", "idle\n"],
                "the worker did not answer, then idle")
        # It now waits for the next tick with no session running: the slot is still its own.
        second = root.run("worker", "--repo", "lattice", "--until-idle")
        require_exit(second, 2, "a second worker")
        require("holds the singleton lock" in second.stderr and second.stdout == "", f"the refusal said {second.stderr!r}")
        resumed = root.run("resume")
        require_exit(resumed, 2, "resume beside a worker")
        require("holds the singleton lock" in resumed.stderr, f"the refusal said {resumed.stderr!r}")
        require(worker.poll() is None, "the first worker stopped")
        second_question = root.run("question", "--repo", "lattice", QUESTION).stdout.strip()
        lines = [read_line()]
        # It prints idle on every 5-second tick, so a slow stretch above leaves several unread; a worker that only idles fails after 24.
        while lines[-1] == "idle\n" and len(lines) < 24:
            lines.append(read_line())
        lines.append(read_line())
        require(lines[-2:] == [f"done {second_question} answer\n", "idle\n"], f"the first worker did not answer the next question: {lines!r}")
        require(root.show().startswith("status: done\n"), "the first worker's answer was not stored")
    finally:
        if worker.poll() is None:
            worker.terminate()
        worker.wait(timeout=10)
        worker.stdout.close()
    print("PASS a worker idle between ticks still owns its slot: a second worker and a resume are refused with exit 2, "
          "and the first worker answers the next question")


def prove_usage_hold(world):
    root = Root(world, "usage")
    seen = world.stand_in(rate_limited(world.scratch))
    result = root.worker()
    require_exit(result, EXIT_USAGE, "usage")
    require(result.stdout == f"usage {root.identifier} answer\n", f"the worker printed {result.stdout!r}")
    require([claim[:3] for claim in root.claims()] == [("released", "usage", None)], f"claims {root.claims()}")
    require(root.journal() == {"infraStreak": 0}, f"a usage limit left {root.journal()}")
    with closing(sqlite3.connect(root.path / "db/lattice.sqlite")) as db:
        ((until,),) = db.execute("SELECT hold_until FROM dispatcher_status WHERE state = 'usage-hold'").fetchall()
    require(until == "2030-03-17T17:46:40.000Z", f"the hold does not say when the limit ends: {until!r}")
    root.require_clean("usage", seen)
    print("PASS a rate-limited session releases a usage hold: no strike, no pause, the worker exits 4 for the window")


def prove_unusable_session_paths(world):
    # A root the session settings cannot name (a parenthesis, a space) still files and shows; only the worker refuses it.
    root = Root(world, "Dropbox (Personal)")
    shutil.rmtree(root.state / "controller-home")  # the helper seeded it; a refused start must not create it
    seen = world.stand_in(REAL)
    result = root.worker()
    require_exit(result, 2, "a root the session settings refuse")
    errors = [line for line in result.stderr.splitlines() if "error:" in line]
    require(result.stdout == "" and len(errors) == 1 and "--root" in errors[0] and "host.json" in errors[0]
            and root.claims() == [] and not list(root.runs.iterdir())
            and not (root.state / "controller-home").exists(),
            f"the worker said {result.stdout!r} {result.stderr!r}, claims {root.claims()}")
    require(root.show() == "status: todo\nstage: answer\n", f"show of that root printed {root.show()!r}")
    require(not seen.exists() and not recorded_spans(root), "a refused start ran the stand-in or recorded a span")
    print("PASS a root the session settings refuse is refused at start with exit 2 naming the paths, no claim, no run "
          "directory; init, question and show still work there")


def installed(scratch):
    require(Path(cli_worker.__file__).is_relative_to(sys.prefix), "not the installed wheel")
    require(shutil.which("node", path=str(Path(sys.executable).parent)) is None, "a Node tool is on PATH")
    world = World(scratch)
    for case in (prove_answer, prove_silent_session, prove_codex_only_answer, prove_uncited, prove_refused_stop_keeps_words, prove_refusal_retried, prove_session_unknown, prove_broken_stream, prove_failed_result, prove_refused_asks, prove_other_work_goes_on, prove_probe_down, prove_probe_pinned, prove_killed_worker, prove_plain_show, prove_unusable_session_paths, prove_one_worker_per_slot, prove_usage_hold):
        case(world)
    prove_probe_pinned(world, tool_call=True)
    side_root, side = side_world(scratch / "commits")
    prove_commit_not_in_history(side_root, side)
    prove_run_cited(world)
    prove_line_missing(world)
    prove_pr_unreachable(world)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--installed":
        installed(Path(sys.argv[2]))
    else:
        uv = shutil.which("uv")
        require(uv is not None, "uv is required to build the wheel proof")
        with TemporaryDirectory(prefix="lattice-worker-") as directory:
            scratch = Path(directory).resolve()
            python = install_wheel(uv, scratch)
            env = {"PATH": os.defpath, "HOME": directory, "TMPDIR": directory}
            subprocess.run([python, "-B", SCRIPT, "--installed", scratch], cwd=scratch, env=env, check=True)
