"""Prove a build that stops part way is paused, not lost, through the installed worker: its files and its conversation are kept, its
next run carries on in them, and an interruption is no failure. A redirect or a cancel lets the files go."""

from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

from http_oracle import require
import lattice.cli.worker as cli_worker
from support.project_http import install_wheel
from support.worker_world import require_exit
from worker_build import COMMIT, FIRST, OPENED, case

SCRIPT = Path(__file__).resolve()
HALF = ["printf 'half\\n' > half.txt", "git add -- half.txt", COMMIT, "printf 'loose\\n' > loose.txt"]  # one commit, one file not committed
CARRIED = ["test \"$(cat loose.txt)\" = loose", "git log --format=%s -1 -- half.txt | grep -q change", *FIRST]


def argv(world, index):
    return Path(f"{world.claude}.argv-{index}").read_text().splitlines()


def conversation(world, index):
    """How session `index` was started: the flag and the conversation's id."""
    given = argv(world, index)
    return next((flag, given[given.index(flag) + 1]) for flag in ("--resume", "--session-id") if flag in given)


def prompt(world, index):
    return Path(f"{world.claude}.prompt-{index}").read_text()


def killed_mid_build(world, root, index):
    """Run the worker until session `index` holds, then kill it as a crash or a restart does."""
    worker = subprocess.Popen(root.command("worker", "--repo", "lattice"), cwd=world.scratch, env=root.env(), stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    held, until = Path(f"{world.claude}.held-{index}-0"), time.monotonic() + 60
    while not held.exists():
        require(time.monotonic() < until and worker.poll() is None, f"session {index} never held")
        time.sleep(0.05)
    worker.send_signal(signal.SIGKILL)
    worker.wait(timeout=10)


def prove_killed(scratch):
    """Three crashes in one build, more than the three failures that pause a worker or the two that close an ask."""
    held = {"commands": HALF, "hold": True, "output": OPENED}
    again = {"commands": ["test -f loose.txt"], "hold": True, "output": OPENED}
    world, root = case(scratch, "killed", [held, again, again, {"commands": CARRIED, "output": OPENED}], github=True)
    for index in (1, 2, 3):
        killed_mid_build(world, root, index)
    require(root.ticks(2) == [f"recovered {root.identifier} build", f"advance {root.identifier} build"], f"the fourth run did not deliver: {root.claims()}")
    require([claim[0] for claim in root.claims()[1:5]] == ["released"] * 3 + ["completed"], f"the claims are {root.claims()}")
    journal = root.journal()
    require(not journal.get("paused") and journal["infraStreak"] == 0, f"interruptions struck the worker: {journal}")
    flag, key = conversation(world, 1)
    require(flag == "--session-id" and [conversation(world, index) for index in (2, 3, 4)] == [("--resume", key)] * 3,
            f"the conversation was {[conversation(world, index) for index in (1, 2, 3, 4)]}")
    require("this is the same session" in prompt(world, 4) and "this is the same session" not in prompt(world, 1), "the resumed session was not told")
    require(not list((root.state / "kept").iterdir()), "a delivered build's files are still kept")
    root.require_clean("killed")
    print("PASS a build whose worker is killed three times carries on each time in its own files and conversation, loses neither its commit nor an "
          "uncommitted file, counts no failure, and delivers")


def prove_limit_and_refused(scratch):
    """A usage limit, then a result the controller refuses: both carry on. A resumed conversation that then fails is replaced, its files kept."""
    wrong = {**OPENED, "head": "0" * 40}
    world, root = case(scratch, "limit", [
        {"commands": HALF, "usage_limit": True}, {"commands": ["test -f loose.txt"], "output": wrong}, {"commands": CARRIED, "output": OPENED}], github=True)
    require(root.ticks(2) == [f"advance {root.identifier} plan", f"usage {root.identifier} build"], f"the limit was not a hold: {root.claims()}")
    require(len(list(root.runs.iterdir())) == 1, "the held build's files are gone")
    require(root.ticks(2) == [f"retry {root.identifier} build", f"advance {root.identifier} build"], f"the build did not carry on: {root.claims()}")
    first, second, third = (conversation(world, index) for index in (1, 2, 3))
    require(second == ("--resume", first[1]) and third[0] == "--session-id" and third[1] != first[1], f"the conversations were {first, second, third}")
    require("you take over" in prompt(world, 3) and "build check failed" in prompt(world, 3), "the new session was not told what it takes over or why")
    root.require_clean("limit")
    print("PASS a build stopped by a usage limit carries on; one whose resumed session then fails is taken over by a new conversation in the same files")


def prove_let_go(scratch):
    """A canceled ask's files are deleted, and a kept record nobody can read keeps nothing."""
    world, root = case(scratch, "let-go", [{"commands": HALF, "usage_limit": True}], github=True)
    root.ticks(2)
    (kept,) = (root.state / "kept").iterdir()
    bad = kept.with_name("run-0123456789abcdef.json")
    bad.write_text("{not json")
    with closing(sqlite3.connect(root.path / "db/lattice.sqlite")) as db, db:
        db.execute("UPDATE issues SET status = 'canceled' WHERE number = 1")  # as the page cancels it
    require_exit(root.worker(), 0, "let-go")
    require(not kept.exists() and not bad.exists(), "a canceled ask's build is still kept")
    require(not list(root.runs.iterdir()), "a canceled ask's files remain")
    print("PASS canceling an ask deletes the files kept for its build; an unreadable record is dropped")


def prove_replaced(scratch):
    """Another run directory has the same name. It belongs to someone else."""
    world, root = case(scratch, "replaced", [{"commands": HALF, "usage_limit": True}, {"commands": FIRST, "output": OPENED}], github=True)
    root.ticks(2)
    old, = root.runs.iterdir()
    old.rename(scratch / "original")
    sentinel = old / "pictures" / "foreign"
    sentinel.parent.mkdir(parents=True)
    sentinel.write_text("keep")
    require(root.ticks(1) == [f"advance {root.identifier} build"], f"the new build did not start: {root.claims()}")
    require(sentinel.read_text() == "keep", "the worker reused another directory")
    require(conversation(world, 2)[0] == "--session-id", "the worker resumed inside a replacement")
    print("PASS a replacement directory and its files are untouched and the builder starts fresh")


def prove_redirected(scratch):
    """New directions are scoped afresh: the next build starts from the base, not in the old files."""
    world, root = case(scratch, "redirected", [{"commands": HALF, "usage_limit": True}], github=True)
    root.ticks(2)
    sidecar = Path(f"{world.claude}.json")
    entries = json.loads(sidecar.read_text())["sessions"]
    sidecar.write_text(json.dumps({"sessions": [*entries, entries[0], {**entries[1], "usage_limit": False, "commands": ["test ! -e loose.txt", *FIRST], "output": OPENED}]}))
    require_exit(root.run("redirect", root.identifier, "Do it the other way"), 0, "redirect")
    require(root.ticks(2) == [f"advance {root.identifier} plan", f"advance {root.identifier} build"], f"the redirected ask did not build: {root.claims()}")
    require(conversation(world, 3)[0] == "--session-id" and conversation(world, 3) != conversation(world, 1), "the redirected build resumed the old conversation")
    root.require_clean("redirected")
    print("PASS a redirected ask builds afresh and its old files are deleted")


def installed(scratch):
    require(Path(cli_worker.__file__).is_relative_to(sys.prefix), "not the installed wheel")
    for prove in (prove_killed, prove_limit_and_refused, prove_let_go, prove_replaced, prove_redirected):
        prove(scratch)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--installed":
        installed(Path(sys.argv[2]))
    else:
        uv = shutil.which("uv")
        require(uv is not None, "uv is required to build the wheel proof")
        with TemporaryDirectory(prefix="lattice-pause-") as directory:
            scratch = Path(directory).resolve()
            python = install_wheel(uv, scratch)
            env = {"PATH": os.defpath, "HOME": directory, "TMPDIR": directory}
            subprocess.run([python, "-B", SCRIPT, "--installed", scratch], cwd=scratch, env=env, check=True)
