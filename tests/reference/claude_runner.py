"""Prove the Claude runner on the real CLI recordings, and that a recovered run settles as a failed run."""

import asyncio
from contextlib import closing, redirect_stderr
from datetime import UTC, datetime
import errno
from functools import partial
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from http_oracle import require
from support.agent_host import agent_in
from support.project_http import install_wheel

from lattice.domain.summary import tidied
from lattice.dispatch import tick as ticking
from lattice.dispatch.tick import step
from lattice.localqueue.queue import LOCAL_AGENT, ONE_SLOT_EACH, LocalQueue
from lattice.stages.answer import AnswerAttempt, AnswerStage
from lattice.stages.members import MemberRouter
from lattice.state.database import open_db
from lattice.state.projects import create_project
from lattice.state.queue import DispatchConfig, QueueScope
from lattice.state.workflow import Context
from lattice.worker.oracle import OracleProtocolError, OracleTurnLimit, OracleUsageLimit
from lattice.runner.claude import OracleStream
from lattice.runner.rundir import Controller, require_git
from lattice.dispatch.worker import Worker
from lattice.worker.control import locked_state
from lattice.worker.fault import cli_error
from lattice.worker.journal import read_journal, recovery_for, write_journal
from lattice.worker.ladder import KEPT_CAP
from lattice.worker.lease import WorkerCleanupError
from lattice.worker.oracle import Checkout, Records, command_key
from lattice.worker import oracle_process
from lattice.worker.oracle_process import OracleProcessError, cleanup_oracle_process, run_readonly_process
from lattice.worker.wire import QueueBusy, QueueTransportError

SCRIPT = Path(__file__).resolve()
RECORDINGS = SCRIPT.parent / "fixtures/providers"


class RecordedStream(OracleStream):
    """The production parser, set up with the tools of the recording's run."""

    def __init__(self, path):
        init = json.loads(path.read_bytes().splitlines()[0])
        super().__init__(init["model"])
        self._native_tools = self._reported_tools = frozenset(init["tools"])


async def expect(path, decode):
    """Decode one recording; it must end the way its result event shows."""
    events = [json.loads(line) for line in path.read_bytes().splitlines()]
    init, result = events[0], events[-1]
    require(init["subtype"] == "init" and result["type"] == "result", f"{path.name}: not a whole recording")
    try:
        artifact = await decode(path)
    except OracleUsageLimit:
        require(result["is_error"] is True and result.get("api_error_status") == 429,
                f"{path.name}: unexpected usage limit")
        return "usage limit"
    except OracleTurnLimit:
        require(result["is_error"] is True and result["subtype"] == "error_max_turns", f"{path.name}: unexpected turn limit")
        return "turn limit"
    except OracleProtocolError as error:
        require(result["is_error"] is True and result.get("api_error_status") != 429
                and str(error) == f"Oracle CLI reported a failed result ({result['subtype']})", f"{path.name}: rejected with {error}")
        return "failed result"
    require(result["is_error"] is False, f"{path.name}: a failed result yielded an artifact")
    if path.name == "claude-verify-bash.jsonl":
        good = events[1]["message"]["content"][0]["input"]["command"]
        failed = events[2]["message"]["content"][0]["input"]["command"]
        require(artifact.commands == {command_key(good): True, command_key(failed): False}, "the successful assertion and exit 3 were not distinguished")
    # The stream keeps a summary only when it is a clean one of at most 600 characters; some recordings hold a long report.
    require(json.loads(artifact.output) == tidied(result["structured_output"]["output"]) and artifact.model == init["model"],
            f"{path.name}: artifact differs from the recorded result")
    return "artifact"


async def decode_bytes(path):
    stream = RecordedStream(path)
    stream.feed(path.read_bytes(), observed_at=datetime.now(UTC))
    return stream.finish(0)


def stand_in(folder, path):
    """A stand-in CLI: read the prompt, print a copy of the recording, exit 0.

    The copy sits under this run's own folder, so the `cat` the script becomes is found by that path alone.
    """
    copy = folder / path.name
    copy.write_bytes(path.read_bytes())
    executable = folder / f"claude-{path.stem}"
    executable.write_text(f"#!/bin/sh\n/bin/cat >/dev/null\nexec /bin/cat '{copy}'\n")
    executable.chmod(0o700)
    return executable


async def run_process(state, request_id, path):
    return await run_readonly_process(
        state, request_id, argv=(str(stand_in(state.parent, path)),), cwd=state, env={"PATH": "/usr/bin:/bin"},
        prompt="prompt", deadline_ms=20_000, stream=RecordedStream(path),
    )


async def prove_preinit_events():
    """A system notice ahead of init is ignored; any other event ahead of init is still a protocol error."""
    path = RECORDINGS / "claude-build-tools.jsonl"
    lines = path.read_bytes().splitlines(True)
    notice = b'{"type":"system","subtype":"ui_invalidate","event":"ui.render","session_id":"6a76c252-3c54-4d59-95ba-fe0a61d18edd","uuid":"u"}\n'
    stream = RecordedStream(path)
    stream.feed(notice + b"".join(lines), observed_at=datetime.now(UTC))
    require(stream.finish(0).model == json.loads(lines[0])["model"], "a system notice before init changed the artifact")
    stream = RecordedStream(path)
    try:
        stream.feed(b'{"type":"assistant"}\n' + b"".join(lines), observed_at=datetime.now(UTC))
        stream.finish(0)
    except OracleProtocolError as error:
        require(str(error) == "Oracle event arrived before init", f"wrong rejection: {error}")
    else:
        raise AssertionError("an assistant event before init was accepted")
    print("PASS a system notice before init is ignored; an assistant event before init is rejected")


async def prove_missing_tool_call():
    """A call to a tool the session was not given is the CLI's to refuse: the session goes on only when it did."""
    path = RECORDINGS / "claude-build-tools.jsonl"
    init, *rest = path.read_bytes().splitlines(True)
    session = json.loads(init)["session_id"]

    def message(role, **block):
        return json.dumps({"type": role, "session_id": session, "message": {"role": role, "content": [block]}}).encode() + b"\n"

    call = message("assistant", type="tool_use", id="t1", name="bash", input={"command": "ls"})
    refusal = "<tool_use_error>Error: No such tool available: bash. Tool names are case-sensitive.</tool_use_error>"
    stream = RecordedStream(path)
    stream.feed(b"".join((init, call, message("user", type="tool_result", tool_use_id="t1", is_error=True, content=refusal), *rest)),
                observed_at=datetime.now(UTC))
    require(stream.finish(0).output and stream.rows[0]["tool"] == "bash", "the refused call ended the session or left no transcript row")
    for name, answer in (("ran", {"is_error": False, "content": refusal}), ("ran and failed", {"is_error": True, "content": "Exit code 1"}), ("unanswered", None)):
        answered = (message("user", type="tool_result", tool_use_id="t1", **answer),) if answer else ()
        try:
            RecordedStream(path).feed(b"".join((init, call, *answered, *rest)), observed_at=datetime.now(UTC))
        except OracleProtocolError as error:
            require(str(error) == "Oracle reported an unexpected tool call to bash", f"{name}: {error}")
        else:
            raise AssertionError(f"a call to a missing tool that {name} was accepted")
    print("PASS a call to a tool the session lacks is survived when the CLI refused it, and fails the session when it ran or went unanswered")


async def prove_background_work():
    """A helper that outlives the turn that started it wakes the session for another: the process then holds a second init and
    result. The last result is the session's, with its helpers' tokens; a turn on other terms, or an unclean end, is refused."""
    init, *_, last = map(json.loads, (RECORDINGS / "claude-build-tools.jsonl").read_bytes().splitlines())
    tools = ("Bash", "Read", "Agent")
    init["tools"] = ["Task", "Bash", "Read", "StructuredOutput"]
    spent = {"inputTokens": 10, "outputTokens": 900, "cacheReadInputTokens": 5, "cacheCreationInputTokens": 7}

    def result(text, **change):
        usage = {"input_tokens": 1, "output_tokens": 20, "cache_read_input_tokens": 2, "cache_creation_input_tokens": 3}
        return {**last, "num_turns": 4, "usage": usage, "modelUsage": {"m": spent}, "structured_output": {"output": {"said": text}}, **change}

    def read(events, *, resumed=False, code=0):
        stream = OracleStream(init["model"], tools, resumed=resumed)
        stream.feed(b"".join(json.dumps(event).encode() + b"\n" for event in events), observed_at=datetime.now(UTC))
        return json.loads(stream.finish(code).output)["said"], stream.usage

    helper = {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "h1", "name": "Agent", "input": {}}]}}
    turns = (init, helper, result("waiting"), init, result("done"))
    await prove_missing_exit((init, result("whole")), tools)
    await quiet_helper(turns, tools)
    said, usage = read(turns)
    require((said, usage.output_tokens, usage.cache_creation_tokens, usage.turns) == ("done", 900, 7, 8), f"two turns read as {said}, {usage}")
    require(read(turns, resumed=True)[1].output_tokens == 40, "a resumed conversation counted what its earlier processes spent")
    require(read((*turns, init, result("", structured_output=None)))[0] == "done", "a turn with nothing to add dropped the result")
    for name, events, code in (
        ("another model", (init, result("a"), {**init, "model": "claude-other"}), 0),
        ("another tool", (init, result("a"), {**init, "tools": [*init["tools"], "WebFetch"]}), 0),
        ("another session", (init, result("a"), {**init, "session_id": "other"}), 0),
        ("a failed last turn", (init, result("a"), init, result("b", is_error=True, subtype="error_during_execution")), 0),
        ("an unclean exit", (init, result("a"), init), 1),
    ):
        try:
            read(events, code=code)
        except OracleProtocolError:
            continue
        raise AssertionError(f"a second turn with {name} yielded a result")
    print("PASS a session woken by its background work ends on its last result with its helpers' tokens; a turn on other terms or an unclean end is refused")


async def prove_missing_exit(turns, tools):
    """A process that gives its whole result and stays is ended soon after, its result used; one that says nothing is
    the provider's fault, one that worked and fell silent is not. A line cut short by that end is no part of the result."""
    script = "import sys, time; print(sys.stdin.read(), end='', flush=True); time.sleep(60)"
    working = {"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "On it."}]}}
    limits = oracle_process._EXIT_SECONDS, oracle_process._SILENT_SECONDS
    oracle_process._EXIT_SECONDS, oracle_process._SILENT_SECONDS = 0.5, 2
    try:
        with TemporaryDirectory() as directory:
            for name, events, rest in (("whole", turns, '{"type": "sys'), ("silent", turns[:1], ""), ("worked", (turns[0], working), "")):
                try:
                    artifact = await run_readonly_process(
                        Path(directory).resolve(), name, argv=(sys.executable, "-I", "-B", "-c", script), cwd=directory, env={"PATH": os.defpath},
                        prompt="".join(json.dumps(event) + "\n" for event in events) + rest, deadline_ms=20_000, stream=OracleStream(turns[0]["model"], tools),
                    )
                    require(name == "whole" and json.loads(artifact.output)["said"] == "whole", f"{name}: a session with no result gave one")
                except OracleProcessError as error:
                    require(error.whose == {"silent": "provider", "worked": "unclear"}.get(name), f"{name}: ended as {error} ({error.whose})")
    finally:
        oracle_process._EXIT_SECONDS, oracle_process._SILENT_SECONDS = limits
    print("PASS a whole result is used though its process never exits, and a session gone silent is ended as the provider's fault")


def prove_error_texts():
    """Whose fault the CLIs' own errors are: as Claude's real sessions ended, then by the text alone."""
    init = json.loads((RECORDINGS / "claude-build-tools.jsonl").read_bytes().splitlines()[0])
    for case in map(json.loads, (RECORDINGS / "session-errors.jsonl").read_bytes().splitlines()):
        stream = RecordedStream(RECORDINGS / "claude-build-tools.jsonl")
        try:
            for event in (init, *({**event, "session_id": init["session_id"]} for event in case["events"])):
                stream.feed(json.dumps(event).encode() + b"\n", observed_at=datetime.now(UTC))
            stream.finish(1)
        except OracleProtocolError as error:
            require(error.whose == case["whose"], f"{case['case']}: {error} is {error.whose}, not {case['whose']}")
            continue
        raise AssertionError(f"{case['case']}: a failed session yielded a result")
    for text, whose in (("API Error: Connection error.", "provider"), ("API Error: Unable to connect to API (ECONNREFUSED)", "provider"),
                        ("exceeded retry limit, last status: 429 Too Many Requests", "provider"), ("API Error: 529 Overloaded", "provider"),
                        ("stream disconnected before completion: Your input exceeds the context window of this model.", "work"),
                        ("API Error: The model has reached its context window limit.", "work"), ("Invalid API key · Please run /login", "owner"),
                        ("API Error: something new", "unclear")):
        require(cli_error(text) == whose, f"{text!r} is {cli_error(text)}, not {whose}")
    for text, status, whose in (("API Error: Request blocked before it reached Anthropic's API (HTTP 403)", 403, "owner"),
                                ("Failed to refresh OAuth token: the disk that holds the config directory, or your disk quota on it, is full.", None, "provider")):
        require(cli_error(text, status, "invalid_request") == whose, f"{text!r} is not {whose} under a refusal's code")
    print("PASS a CLI's own error text is the provider's, the owner's or the work's, or says nothing")


async def quiet_helper(turns, tools):
    """The process stays alive while its helper works. Blank output must neither hide silence nor delay the next turn."""
    script = """
import sys, time
for line in sys.stdin:
    print(line, end="", flush=True)
    if "waiting" in line:
        for _ in range(30):
            print(" ", flush=True)
            time.sleep(0.05)
"""
    quiet, grace = oracle_process._QUIET_SECONDS, oracle_process._EXIT_SECONDS
    oracle_process._QUIET_SECONDS = oracle_process._EXIT_SECONDS = 0.5
    try:
        with TemporaryDirectory() as directory, redirect_stderr(StringIO()) as diagnostic:
            root = Path(directory).resolve()
            artifact = await run_readonly_process(
                root, "helper", argv=(sys.executable, "-I", "-B", "-c", script), cwd=root, env={"PATH": os.defpath},
                prompt="".join(json.dumps(event) + "\n" for event in turns), deadline_ms=10_000,
                stream=OracleStream(turns[0]["model"], tools),
            )
    finally:
        oracle_process._QUIET_SECONDS, oracle_process._EXIT_SECONDS = quiet, grace
    require(json.loads(artifact.output)["said"] == "done", "Claude did not reach its second result")
    lines = diagnostic.getvalue().splitlines()
    require(len(lines) == 1 and "waiting" not in lines[0] and turns[0]["session_id"] not in lines[0],
            "blank output hid silence, or the warning repeated or leaked session content")
    print("PASS blank output during a quiet helper produces one safe warning and the next Claude turn completes")


async def prove_recordings(scratch):
    paths = sorted(RECORDINGS.glob("claude-*.jsonl"))
    require(len(paths) == 4, "expected four Claude recordings")
    for path in paths:
        print(f"PASS {path.name} parses to its result: {await expect(path, decode_bytes)}")
    state = scratch / "process"
    state.mkdir(mode=0o700)
    path = RECORDINGS / "claude-build-tools.jsonl"
    outcome = await expect(path, lambda path: run_process(state, "process-1", path))
    require(outcome == "artifact", "the real process entry point did not yield the recorded artifact")
    require(not (state / "oracle-process-process-1.json").exists(), "a process record was left behind")
    print(f"PASS {path.name} parses through the real process entry point")
    await prove_preinit_events()
    await prove_missing_tool_call()
    prove_error_texts()
    await prove_background_work()


def make_repo(scratch):
    """A throwaway git repository with one three-line file; returns its path and head."""
    repo = scratch / "repo"
    repo.mkdir()
    (repo / "notes.txt").write_text("one\ntwo\nthree\n")
    env = {"PATH": os.defpath, "HOME": str(scratch), "GIT_CONFIG_GLOBAL": "/dev/null"}
    commit = ("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "x")
    for argv in (("init", "-q"), ("add", "."), commit):
        subprocess.run(("git", *argv), cwd=repo, env=env, check=True)
    head = subprocess.run(("git", "rev-parse", "HEAD"), cwd=repo, env=env, check=True, capture_output=True, text=True)
    return repo, head.stdout.strip()


def refuse(*_):
    raise AssertionError("a notes.txt citation reached a GitHub or history check")


REFUSING = Records(in_history=refuse, pull_exists=refuse, run_commit=refuse, runs=frozenset())


def citing(repo, head, line):
    """An answer citing one line of notes.txt at the repository's head."""
    answer = {"verdict": "answered", "findings": [], "answers": [
        {"index": 0, "answer": "The file has lines.", "evidence": [f"notes.txt:{line}@{head}"]},
    ]}

    async def script(state, request_id):
        return AnswerAttempt(head, {None: Checkout(head, repo, REFUSING)}, json.dumps(answer).encode())

    return script


def recording(path):
    async def script(state, request_id):
        await run_process(state, request_id, path)
        raise AssertionError("a failing recording yielded an artifact")

    return script


class ScriptedActor:
    """The answer actor stand-in: an issue's title names the script that plays its model session."""

    def __init__(self, scripts):
        self.scripts = scripts

    def check(self):
        pass

    async def answer(self, attempt):
        return await self.scripts[attempt.job.issue.title](attempt.state, attempt.request_id)

    async def cleanup(self, state, request_id):
        await cleanup_oracle_process(state, request_id)


class BrokenQueue:
    """The queue, except that each call named in `fail` raises: the worker dying where that call is made.

    A call named in `lose` is made, then raises: the worker dying right after it, before its next write.
    """

    def __init__(self, queue):
        self._queue, self.fail, self.lose = queue, set(), set()

    def __getattr__(self, name):
        method = getattr(self._queue, name)
        if name in self.lose:
            async def lost(*args, **kwargs):
                await method(*args, **kwargs)
                raise QueueTransportError(f"{name} done, then the worker died")

            return lost
        if name not in self.fail:
            return method

        async def broken(*args, **kwargs):
            raise QueueTransportError(f"{name} failed")

        return broken


class Slot:
    """A fresh database, queue and private root, ticked with the answer stage."""

    def __init__(self, scratch, name, scripts):
        self.root = scratch / name.replace(" ", "-")
        self.root.mkdir(mode=0o700)
        (self.root / "runs").mkdir(mode=0o700)
        self.database = self.root / "queue.sqlite"
        scope = QueueScope(LOCAL_AGENT, "lattice")
        self.queue = LocalQueue(self.database, DispatchConfig(ONE_SLOT_EACH, {"LAT": "lattice"}, "lattice"), scope)
        with closing(open_db(self.database)) as db:
            create_project(Context(db, lambda: datetime.now(UTC), "owner"), {"name": "Runner", "key": "LAT"})
        self.broken = BrokenQueue(self.queue)
        self.state = self.root / "state/slots/1"
        self.scripts = scripts

    def file(self, title, priority=None):
        identifier = self.queue.file("LAT", stage="answer", title=title, description=title)
        if priority is not None:
            self.sql("UPDATE issues SET priority = ? WHERE id = ?", priority, self.queue.show(identifier)["id"])
        return identifier

    def sql(self, statement, *values):
        with closing(sqlite3.connect(self.database, autocommit=True)) as db:
            return db.execute(statement, values).fetchall()

    async def tick(self, stage=None):
        stages = [stage or AnswerStage(ScriptedActor(self.scripts))]
        with locked_state(self.root, 1) as state:
            word = (await step(self.root, state, worker=Worker(state / "journal.json", self.root, self.root / "runs", agent_in(self.root)), slot=1, queue=self.broken, agent=LOCAL_AGENT,
                                 repo="lattice", stages=stages)).word
        require("run" not in self.journal(), f"a tick that returned {word} left its run in the journal")
        return word

    async def stop(self, title):
        """A tick whose worker is stopped, as a restart does, while the issue's session runs."""
        running = asyncio.Event()

        async def session(state, request_id):
            running.set()
            await asyncio.sleep(60)

        self.scripts[title] = session
        tick = asyncio.create_task(self.tick())
        await running.wait()
        tick.cancel()
        await asyncio.gather(tick, return_exceptions=True)
        require("token" in self.journal()["run"], "the stopped tick left no claimed run")

    async def crash(self):
        """A tick that dies on a queue error, leaving whatever it had journaled."""
        try:
            await self.tick()
        except QueueTransportError:
            return self.journal()
        raise AssertionError("the tick did not die")

    def issue(self, identifier):
        shown = self.queue.show(identifier)
        return shown["status"], shown["stage"]

    def claims(self, identifier):
        """Each claim's (state, kind, code, end_reason, result), oldest first."""
        return self.sql("""SELECT state, kind, code, end_reason, result FROM claims WHERE issue_id = ?
                           ORDER BY claimed_at, rowid""", self.queue.show(identifier)["id"])

    def journal(self):
        return read_journal(self.state / "journal.json")


def truncated_recording(scratch):
    """Bad input: the build recording cut before its result event."""
    path = scratch / "claude-truncated.jsonl"
    path.write_bytes(b"".join((RECORDINGS / "claude-build-tools.jsonl").read_bytes().splitlines(True)[:-1]))
    return path


async def prove_same_failure_stops(scratch, repo, head, cut):
    """Issue A's session process fails the same way: two identical failures never park it (the first repeat may be the outage
    itself), B answered between ends the streak, and the third parks A as stuck with one question while the slot stays unpaused."""
    slot = Slot(scratch, "run cap", {"A": cut, "B": citing(repo, head, 1)})
    first = slot.file("A")
    require([await slot.tick() for _ in range(2)] == ["retry", "retry"], "A did not retry twice")
    answered = slot.file("B", priority=1)
    require(await slot.tick() == "done" and slot.issue(answered)[0] == "done", "B was not answered")
    require(await slot.tick() == "park", "A's third failure did not stop it")
    claims = slot.claims(first)
    require([claim[1:3] for claim in claims] == [("retry", None)] * 2 + [("owner", "stuck")], f"A's claims were {claims}")
    require(slot.issue(first) == ("backlog", "answer") and len(json.loads(claims[-1][4])["questions"]) == 1,
            "A did not wait with one question")
    reply = json.loads(claims[-1][4])["questions"][0]["q"]
    require("failed the same way repeatedly" in reply and "twice" not in reply, f"the reply says how often it failed: {reply!r}")  # three, not two, stopped it
    require("pauseReason" not in slot.journal(), "one issue's cap paused the slot")
    print("PASS A's identical session failures do not stop it twice in a row; the third parks it as stuck with one question "
          "and never pauses the slot")


async def prove_ladder(scratch):
    repo, head = make_repo(scratch / "ladder")
    cut = recording(truncated_recording(scratch))
    await prove_same_failure_stops(scratch, repo, head, cut)


async def prove_crash_loop_parks(scratch, repo, head, cut):
    """Issue A's run kills the worker by its own error: the third such run parks A, and none strikes the worker."""
    slot = Slot(scratch, "crash cap", {"A": cut, "B": citing(repo, head, 1)})
    first = slot.file("A")

    async def crash():
        slot.broken.fail = {"runs"}
        await slot.crash()
        slot.broken.fail = set()
        require(await slot.tick() == "recovered", "the journaled run was not recovered")

    await crash()
    await crash()
    answered = slot.file("B", priority=1)
    require(await slot.tick() == "done" and slot.issue(answered)[0] == "done", "B was not answered")
    await crash()
    claims = slot.claims(first)
    require([claim[1:3] for claim in claims] == [("retry", None)] * 2 + [("owner", "stuck")], f"A's claims were {claims}")
    require(slot.issue(first) == ("backlog", "answer") and len(json.loads(claims[-1][4])["questions"]) == 1,
            "A did not wait with one question")
    require("pauseReason" not in slot.journal(), "one issue's cap paused the slot")
    print("PASS A's third recovered crash parks it as stuck with one question, never left retrying")


async def prove_recovery_counts_strikes(scratch):
    """A run whose own error ended the worker is a failure of its issue when recovered, never a strike of the worker. One that a stopped
    worker left is neither, however often, until the issue's cap."""
    repo, head = make_repo(scratch / "recovery")
    cut = recording(truncated_recording(scratch))
    slot = Slot(scratch, "crash loop", {"A": cut})
    slot.file("A")
    slot.broken.fail = {"runs"}
    for strikes in (1, 2, 3):
        require("token" in (await slot.crash())["run"], "the crash did not leave a claimed run")
        if strikes == 1:
            require("token" in (await slot.crash())["run"], "recovery without the run history lost the claim")
        slot.broken.fail = set()
        require(await slot.tick() == "recovered", "the journaled run was not recovered")
        require(slot.journal() == {"infraStreak": 0}, f"recovery {strikes} counted {slot.journal()}")
        slot.broken.fail = {"runs"}
    print("PASS three ticks each left a claimed run journaled and recovered, with no strike of the worker")

    slot = Slot(scratch, "stopped", {})
    stopped = slot.file("A")
    for _ in range(KEPT_CAP + 2):
        await slot.stop("A")
        require(await slot.tick() == "recovered" and slot.journal() == {"infraStreak": 0}, f"a stopped worker counted {slot.journal()}")
        require(slot.issue(stopped) == ("todo", "answer"), f"a stopped worker ended its ask: {slot.claims(stopped)}")
    await slot.stop("A")
    require(await slot.tick() == "recovered" and slot.issue(stopped) == ("backlog", "answer"), f"an ask that keeps ending its worker never ended: {slot.claims(stopped)}")
    print("PASS a worker stopped mid-run costs its ask and itself nothing, and an ask under which it always stops still ends")

    await prove_crash_loop_parks(scratch, repo, head, cut)

    slot = Slot(scratch, "unclaimed crash", {"A": cut})
    first = slot.file("A")
    slot.state.mkdir(parents=True, mode=0o700)
    write_journal(slot.state / "journal.json", {"infraStreak": 1, "run": {"requestId": "lost", "stage": "answer"}})
    require(await slot.tick() == "recovered" and slot.journal() == {"infraStreak": 1}, f"journal {slot.journal()}")
    require(slot.issue(first) == ("todo", "answer") and slot.claims(first)[-1][:2] == ("released", "retry"),
            f"the replayed claim was not released: {slot.claims(first)}")
    print("PASS recovering a run that held no claim leaves the streak unchanged, even when its replay claimed an issue")

    slot = Slot(scratch, "settle crash", {"A": cut})
    slot.file("A")
    slot.broken.fail = {"release"}
    require("token" in (await slot.crash())["run"], "the crash did not leave a claimed run")
    slot.broken.fail = set()
    require(await slot.tick() == "recovered" and slot.journal()["infraStreak"] == 0, f"journal {slot.journal()}")
    print("PASS a crash between a failed run's decision and its release adds no strike")

    slot = Slot(scratch, "lost journal", {"A": cut})
    identifier = slot.file("A")
    require([await slot.tick() for _ in range(2)] == ["retry", "retry"], "A did not retry twice")
    slot.scripts["A"] = citing(repo, head, 1)
    slot.broken.lose = {"complete"}
    require("token" in (await slot.crash()).get("run", {}), "the lost journal write did not leave the run journaled")
    slot.broken.lose = set()
    require(await slot.tick() == "recovered", "the journaled run was not recovered")
    journal = slot.journal()
    require(journal["infraStreak"] == 2 and "paused" not in journal, f"recovery struck a completed claim: {journal}")
    require(slot.claims(identifier)[-1][0] == "completed", f"claims {slot.claims(identifier)}")
    print("PASS a success whose journal write was lost is recovered with the streak unchanged and the claim completed")


async def prove_memberless_router_keeps_run(scratch):
    """A claimed build run left journaled, whose process group cannot be proven gone, stays journaled and claimed when the project
    no longer has a delivering member; once no group is recorded the same recovery releases it."""
    slot = Slot(scratch, "memberless", {})
    identifier = slot.queue.file("LAT", stage="build", title="Leaf", description="A leaf whose run was journaled")
    router = MemberRouter("build", {}, {}, False, "LAT", slot.root, slot.root / "runs", agent_in(slot.root))
    slot.broken.fail = {"runs"}
    try:
        await slot.tick(router)
    except QueueTransportError:
        pass
    slot.broken.fail = set()
    request_id = slot.journal()["run"]["requestId"]
    record = slot.state / f"oracle-process-{request_id}.json"
    record.write_text("{")  # it names no group that could be proven gone
    record.chmod(0o600)
    try:
        await slot.tick(router)
    except WorkerCleanupError:
        require(slot.journal()["run"]["requestId"] == request_id and slot.claims(identifier)[-1][0] == "active",
                f"journal {slot.journal()}, claims {slot.claims(identifier)}")
    else:
        raise AssertionError("a memberless router released a run whose process group it never proved gone")
    record.unlink()
    require(await slot.tick(router) == "recovered" and slot.claims(identifier)[-1][0] == "released", "the run was not recovered once no group was recorded")
    print("PASS a build run journaled under a project that now has no delivering member is kept until its process group is proven gone")


class NoOutcomeStage(AnswerStage):
    """A stage with a defect: it returns something that is not an Outcome."""

    async def run(self, attempt):
        return None

    async def cleanup(self, state, request_id):
        return None


async def prove_machine_trouble(scratch):
    """A full disk, a busy database or too many open files, met inside a stage or as it starts git, holds the claim with no strike and
    pauses until it is over."""
    def no_git():
        with patch("subprocess.Popen", side_effect=OSError(errno.EMFILE, "Too many open files")):
            require_git(scratch, Controller(scratch, scratch / "gh", scratch, scratch, agent_in(scratch)))

    def raising(trouble):
        raise trouble

    for name, meet in (("full disk", partial(raising, OSError(errno.ENOSPC, "No space left on device"))), ("busy", partial(raising, QueueBusy("busy"))),
                       ("open files", no_git)):
        async def session(state, request_id, meet=meet):
            meet()

        slot = Slot(scratch, name, {"A": session})
        identifier = slot.file("A")
        require(await slot.tick() == "held" and slot.claims(identifier)[-1][:2] == ("released", "usage"), f"{name}: {slot.claims(identifier)}")
        require(recovery_for(slot.journal().get("pauseReason")) == "infra" and slot.journal()["infraStreak"] == 0, f"{name}: {slot.journal()}")
    print("PASS a full disk and a busy database inside a stage are waited out, not taken for a defect")


async def prove_defect_pauses(scratch):
    slot = Slot(scratch, "defect", {})
    identifier = slot.file("A")
    try:
        await slot.tick(NoOutcomeStage(None))
    except TypeError:
        pass
    else:
        raise AssertionError("a stage that returned no Outcome did not raise")
    require(slot.journal().get("pauseReason") == ticking.WORKER_DEFECT and "run" in slot.journal(), f"{slot.journal()}")
    require(slot.claims(identifier)[-1][0] == "active", "the defect released the claim")
    require(await slot.tick() == "recovered" and slot.claims(identifier)[-1][:2] == ("released", "retry"), "not recovered")
    require(await slot.tick() == "paused", "the slot was not paused after the defect")
    print("PASS a stage defect pauses the slot with its run journaled; recovery releases the claim, then it stays paused")


def installed(scratch):
    require(Path(ticking.__file__).is_relative_to(sys.prefix), "tick did not import from installed wheel")
    asyncio.run(prove_recordings(scratch))
    (scratch / "ladder").mkdir()
    asyncio.run(prove_ladder(scratch))
    (scratch / "recovery").mkdir()
    asyncio.run(prove_recovery_counts_strikes(scratch))
    asyncio.run(prove_defect_pauses(scratch))
    asyncio.run(prove_machine_trouble(scratch))
    asyncio.run(prove_memberless_router_keeps_run(scratch))


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--installed":
        installed(Path(sys.argv[2]))
    else:
        uv = shutil.which("uv")
        require(uv is not None, "uv is required to build the wheel proof")
        with TemporaryDirectory(prefix="lattice-claude-") as directory:
            scratch = Path(directory).resolve()
            python = install_wheel(uv, scratch)
            env = {"PATH": os.defpath, "HOME": directory, "TMPDIR": directory}
            subprocess.run([python, "-B", SCRIPT, "--installed", scratch], cwd=scratch, env=env, check=True)
