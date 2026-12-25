"""Prove the process adapter leaves no process and no run record after any way a run can end."""

import asyncio
from contextlib import suppress
from dataclasses import asdict
import json
import os
from pathlib import Path
import resource
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic

from http_oracle import require

from lattice.runner.claude import OracleStream
from lattice.runner.codex import CodexStream
from lattice.worker import oracle_process
from lattice.worker.oracle_process import (
    OracleCleanupError, OracleProcessError, cleanup_oracle_process, run_readonly_process, supervised_process,
)
from lattice.worker.processes import ProcessError, run_bounded

SOURCE = Path(__file__).resolve()
ENV = {"PATH": os.defpath}
CAP = 4 * 1024 * 1024
# Every fake leaves a grandchild in its group that ignores TERM, so only a group SIGKILL ends it.
FAKE = """
import json, os, signal, subprocess, sys, time
mode, root, name = sys.argv[1:]
if mode == "done":
    sys.exit(0)
quiet = None if mode == "pipe-holder" else subprocess.DEVNULL
grandchild = subprocess.Popen(
    [sys.executable, "-I", "-B", "-c",
     "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"],
    stdin=subprocess.DEVNULL, stdout=quiet, stderr=quiet,
)
with open(os.path.join(root, name + ".started"), "w") as marker:
    marker.write(str(os.getpgrp()))
if mode == "flood":
    while True:
        os.write(1, b"x" * 65536)
if mode == "terminal":
    for event in ({"type": "thread.started"}, {"type": "item.completed", "item": {"type": "agent_message", "text": "{}"}},
                  {"type": "turn.completed", "usage": {}}):
        print(json.dumps(event), flush=True)
    while True:
        print(" ", flush=True)
        time.sleep(0.05)
if mode == "hold":
    time.sleep(60)
"""


def fake(mode, root, name):
    return sys.executable, "-I", "-B", "-c", FAKE, mode, str(root), name


def record(root, name):
    return root / f"oracle-process-{name}.json"


def end_group(pgid):
    """Kill what is left of a process group; one that ended by itself is no error."""
    with suppress(ProcessLookupError, PermissionError):  # macOS refuses to signal a group that holds only zombies
        os.killpg(pgid, signal.SIGKILL)


def group_alive(pgid):
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass  # macOS refuses to signal a group that holds only zombies; the process list says what runs
    rows = subprocess.run(("/bin/ps", "-ax", "-o", "pgid=,stat="), env=ENV, capture_output=True, text=True,
                          timeout=5, check=True).stdout
    # Orphaned zombies can linger in a group on Linux. They execute no code.
    return any(int(row.split()[0]) == pgid and not row.split()[1].startswith("Z") for row in rows.splitlines())


async def started(root, name):
    async with asyncio.timeout(10):
        while True:
            try:
                return int((root / f"{name}.started").read_text())
            except (FileNotFoundError, ValueError):
                await asyncio.sleep(0.02)


async def assert_clean(root, name, case):
    """SIGKILL is asynchronous: allow the group a moment to vanish, never a minute."""
    pgid = await started(root, name)
    deadline = monotonic() + 2
    while group_alive(pgid):
        require(monotonic() < deadline, f"{case}: a process of the group outlived the run")
        await asyncio.sleep(0.02)
    require(not record(root, name).exists(), f"{case}: a run record was left")
    print(f"PASS {case}: no process of the group is alive and no run record is left")


async def run(root, name, mode, deadline_ms):
    return await run_readonly_process(
        root, name, argv=fake(mode, root, name), cwd=root, env=ENV, prompt="prompt",
        deadline_ms=deadline_ms, stream=OracleStream("claude-fake"),
    )


async def prove_deadline(root):
    try:
        # Long enough on a loaded host for the fake to be started and to write its marker: a run killed before the marker
        # leaves no group to check.
        await run(root, "deadline", "hold", 5000)
    except OracleProcessError as error:
        require(str(error) == "Native process exceeded its deadline", f"deadline: failed with {error}")
    else:
        raise AssertionError("deadline: a held run returned")
    await assert_clean(root, "deadline", "deadline kill")


async def prove_held_terminal(root):
    began = monotonic()
    artifact = await run_readonly_process(root, "terminal", argv=fake("terminal", root, "terminal"), cwd=root, env=ENV,
                                          prompt="prompt", deadline_ms=20_000, stream=CodexStream("m", {"type": "object"}))
    require(artifact.output == b"{}" and monotonic() - began < 15, "a completed turn held its full deadline, or lost its result")
    await assert_clean(root, "terminal", "a completed Codex turn that emits blanks and hangs")


async def prove_cancel(root):
    task = asyncio.create_task(run(root, "cancel", "hold", 30_000))
    await started(root, "cancel")
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("cancel: the caller's cancellation did not propagate")
    await assert_clean(root, "cancel", "cancel")


async def prove_term_ignoring_grandchild(root):
    # The helper exits at once; its grandchild ignores TERM and keeps the output pipe open.
    began = monotonic()
    result = await asyncio.to_thread(
        run_bounded, fake("pipe-holder", root, "grandchild"), cwd=root, env=ENV, deadline_ms=1000,
        max_output_bytes=CAP,
    )
    require(result.timed_out and monotonic() - began < 3, f"grandchild: run ended as {result}")
    await assert_clean(root, "grandchild", "a grandchild that ignores TERM")


async def prove_agent_kill_after_owner_refused(root):
    # On a real host the group holds only another user's processes: the owner's killpg is refused and `also_kill` must still run.
    real, called = os.killpg, []

    def refused(pgid, sig):
        raise PermissionError(1, "Operation not permitted")

    def also_kill(pgid):
        called.append(pgid)
        real(pgid, signal.SIGKILL)

    os.killpg = refused
    try:
        result = await asyncio.to_thread(run_bounded, fake("hold", root, "refused"), cwd=root, env=ENV, deadline_ms=500, max_output_bytes=CAP,
                                         also_kill=also_kill)
    finally:
        os.killpg = real
    require(result.timed_out and len(called) == 1, f"refused: the owner's refused kill skipped the agent kill ({called}, {result})")
    await assert_clean(root, "refused", "an owner kill the group's other user refuses")


async def prove_worker_dies(root):
    controller = subprocess.Popen(
        (sys.executable, "-B", str(SOURCE), "--controller", str(root)), cwd=root, env=ENV,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        await started(root, "worker")
        require(record(root, "worker").exists(), "worker: the run was not recorded before the agent started")
    finally:
        controller.kill()
        controller.wait(timeout=5)
    await cleanup_oracle_process(root, "worker")
    await assert_clean(root, "worker", "the worker dying")


def flood(root):
    """Measure in a fresh process so the peak memory is the flood's own."""
    scale = 1 if sys.platform == "darwin" else 1024
    before = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * scale
    began = monotonic()
    try:
        result = run_bounded(fake("flood", root, "flood"), cwd=root, env=ENV, deadline_ms=1500, max_output_bytes=CAP)
        outcome = f"returned {len(result.stdout)} bytes"
    except ProcessError as error:
        outcome = str(error)
    growth = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * scale - before
    print(json.dumps({"outcome": outcome, "seconds": monotonic() - began, "growth": growth}))


async def prove_flood(root):
    # Bad input: a helper that prints without end.
    proof = subprocess.run((sys.executable, "-B", str(SOURCE), "--flood", str(root)), cwd=root, env=ENV,
                           capture_output=True, text=True, timeout=30, check=True)
    report = json.loads(proof.stdout)
    require(report["outcome"] == f"helper output exceeded its cap of {CAP} bytes",
            f"output flood: the run {report['outcome']}")
    require(report["seconds"] < 1.5, f"output flood: ended after {report['seconds']:.2f}s, past its deadline")
    require(report["growth"] < CAP + 16 * 1024 * 1024, f"output flood: memory grew {report['growth']} bytes")
    await assert_clean(root, "flood", "an output flood")


async def prove_killed_guardian(root):
    task = asyncio.create_task(run(root, "guardian", "hold", 3000))
    guardian = await started(root, "guardian")
    require(json.loads(record(root, "guardian").read_text())["pid"] == guardian, "guardian: record names another group")
    os.kill(guardian, signal.SIGKILL)
    try:
        await task
    except OracleProcessError as error:
        require(not isinstance(error, OracleCleanupError), f"guardian: cleanup failed with {error}")
    else:
        raise AssertionError("guardian: a run whose guardian was killed returned")
    await assert_clean(root, "guardian", "a killed guardian")
    await cleanup_oracle_process(root, "guardian")
    async with supervised_process(root, "guardian", argv=fake("done", root, "guardian"), cwd=root, env=ENV,
                                  deadline_ms=5000) as child:
        require(await child.exit_code() == 0, "guardian: the next run did not finish")
    require(not record(root, "guardian").exists(), "guardian: the next run left its record")
    print("PASS the next run in the same slot starts after a killed guardian")


async def prove_reused_number(root):
    # Bad input: a record whose number another program has since a reboot, as the leader of a session or, like a shell's job or
    # another user's daemon, not one Lattice could have started.
    start = "darwin:1:0" if sys.platform == "darwin" else "linux:00000000-0000-0000-0000-000000000000:1"
    for name, own in (("session", {"start_new_session": True}), ("job", {"process_group": 0})):
        other = subprocess.Popen(("/bin/sleep", "60"), **own)
        try:
            path = record(root, name)
            path.write_text(json.dumps({"pid": other.pid, "uid": os.geteuid(), "start": start}))
            path.chmod(0o600)
            await cleanup_oracle_process(root, name)
            require(not path.exists(), f"{name}: a run whose number another program has was not proven gone")
            require(other.poll() is None, f"{name}: another program was signalled")
        finally:
            other.kill()
            other.wait(timeout=5)
    print("PASS a recorded number that another program has now proves the run gone, and that program is not signalled")


async def prove_slow_process_list(root):
    """On a loaded host `ps` takes seconds to answer: a group that ends meanwhile is proven gone, and one that does not is kept."""
    real = oracle_process.run_bounded

    def slow(argv, **options):
        return real(("/bin/sh", "-c", 'sleep 1.2; exec "$@"', "sh", *argv), **options)

    leaders = {name: subprocess.Popen(("/bin/sleep", "60"), start_new_session=True) for name in ("ending", "surviving")}
    oracle_process.run_bounded = slow
    try:
        for name, leader in leaders.items():
            record(root, name).write_text(json.dumps(asdict(oracle_process._process(leader.pid))))
            record(root, name).chmod(0o600)
        cleanups = asyncio.gather(*(cleanup_oracle_process(root, name) for name in leaders), return_exceptions=True)
        await asyncio.sleep(0.3)  # both cleanups have found their group and are waiting for the slow list
        leaders["ending"].kill()
        leaders["ending"].wait(timeout=5)
        ended, survived = await cleanups
        require(ended is None and not record(root, "ending").exists(), f"slow list: the ended group was not proven gone: {ended!r}")
        require(isinstance(survived, OracleCleanupError) and record(root, "surviving").exists() and leaders["surviving"].poll() is None,
                f"slow list: the surviving group was reported gone: {survived!r}")
    finally:
        oracle_process.run_bounded = real
        for leader in leaders.values():
            leader.kill()
            leader.wait(timeout=5)
    print("PASS a process list that takes over a second: a group that ended is proven gone, a surviving one is refused and stays recorded")


async def main():
    with TemporaryDirectory(prefix="lattice-process-adapter-") as directory:
        root = Path(directory).resolve()
        root.chmod(0o700)
        await prove_flood(root)
        await prove_killed_guardian(root)
        await asyncio.gather(prove_deadline(root), prove_held_terminal(root))
        await prove_cancel(root)
        await prove_term_ignoring_grandchild(root)
        await prove_agent_kill_after_owner_refused(root)
        await prove_worker_dies(root)
        await prove_reused_number(root)
        await prove_slow_process_list(root)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--controller":
        asyncio.run(run(Path(sys.argv[2]), "worker", "hold", 30_000))
    elif len(sys.argv) == 3 and sys.argv[1] == "--flood":
        flood(Path(sys.argv[2]))
    else:
        asyncio.run(main())
