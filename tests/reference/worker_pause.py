"""Prove a build that stops part way is paused, not lost, through the installed worker: its files are kept, its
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
RESUME = "Resume the interrupted work"  # a folder build keeps its files and claim, never its conversation
CARRIED = ["test \"$(cat loose.txt)\" = loose", "git log --format=%s -1 -- half.txt | grep -q change", *FIRST]


def argv(world, index):
    return Path(f"{world.claude}.argv-{index}").read_text().splitlines()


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
    """Three crashes in one build, more than the three failures that pause a worker or the two that stop an ask."""
    held = {"commands": HALF, "hold": True, "output": OPENED}
    again = {"commands": ["test -f loose.txt"], "hold": True, "output": OPENED}
    world, root = case(scratch, "killed", [held, again, again, {"commands": CARRIED, "output": OPENED}])
    for index in (1, 2, 3):
        killed_mid_build(world, root, index)
    require(root.ticks(2) == [f"recovered {root.identifier} build", f"advance {root.identifier} build"], f"the fourth run did not deliver: {root.claims()}")
    require([claim[0] for claim in root.claims()[1:5]] == ["released"] * 3 + ["completed"], f"the claims are {root.claims()}")
    journal = root.journal()
    require(not journal.get("paused") and journal["infraStreak"] == 0, f"interruptions struck the worker: {journal}")
    require(all(RESUME in prompt(world, index) for index in (2, 3, 4)) and RESUME not in prompt(world, 1), "a resumed build was not told, or the first was")
    require(not list((root.state / "kept").iterdir()), "a delivered build's files are still kept")
    root.require_clean("killed")
    print("PASS a build whose worker is killed three times carries on each time in its own files, told to resume, loses neither its commit nor an "
          "uncommitted file, counts no failure, and delivers")


def prove_limit_and_refused(scratch):
    """A usage limit, then a result the controller refuses: both carry on, though the session removed folders Lattice can make again. A resumed conversation that then fails is replaced, its files kept."""
    wrong = {**OPENED, "head": "0" * 40}
    world, root = case(scratch, "limit", [
        {"commands": [*HALF, "rm -rf ../brief ../gh"], "usage_limit": True}, {"commands": ["test -f loose.txt"], "output": wrong}, {"commands": CARRIED, "output": OPENED}])
    require(root.ticks(2) == [f"advance {root.identifier} plan", f"usage {root.identifier} build"], f"the limit was not a hold: {root.claims()}")
    require(len(list(root.runs.iterdir())) == 1, "the held build's files are gone")
    require(root.ticks(2) == [f"retry {root.identifier} build", f"advance {root.identifier} build"], f"the build did not carry on: {root.claims()}")
    require(all(RESUME in prompt(world, index) for index in (2, 3)) and RESUME not in prompt(world, 1), "a carried-on build was not told, or the first was")
    require("build check failed" in prompt(world, 3), "the next session was not told why the last was refused")
    root.require_clean("limit")
    print("PASS a build stopped by a usage limit carries on; one whose resumed session then fails is carried on in the same files")


def prove_let_go(scratch):
    """A canceled ask's files are deleted, and a kept record nobody can read keeps nothing."""
    world, root = case(scratch, "let-go", [{"commands": HALF, "usage_limit": True}])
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
    world, root = case(scratch, "replaced", [{"commands": HALF, "usage_limit": True}, {"commands": FIRST, "output": OPENED}])
    root.ticks(2)
    old, = root.runs.iterdir()
    old.rename(scratch / "original")
    sentinel = old / "pictures" / "foreign"
    sentinel.parent.mkdir(parents=True)
    sentinel.write_text("keep")
    require(root.ticks(1) == [f"advance {root.identifier} build"], f"the new build did not start: {root.claims()}")
    require(sentinel.read_text() == "keep", "the worker reused another directory")
    require(RESUME not in prompt(world, 2), "the worker resumed inside a replacement")
    print("PASS a replacement directory and its files are untouched and the builder starts fresh")


def prove_redirected(scratch):
    """New directions are scoped afresh: the next build starts from the base, not in the old files."""
    world, root = case(scratch, "redirected", [{"commands": HALF, "usage_limit": True}])
    root.ticks(2)
    sidecar = Path(f"{world.claude}.json")
    entries = json.loads(sidecar.read_text())["sessions"]
    sidecar.write_text(json.dumps({"sessions": [*entries, entries[0], {**entries[1], "usage_limit": False, "commands": ["test ! -e loose.txt", *FIRST], "output": OPENED}]}))
    require_exit(root.run("redirect", root.identifier, "Do it the other way"), 0, "redirect")
    require(root.ticks(2) == [f"advance {root.identifier} plan", f"advance {root.identifier} build"], f"the redirected ask did not build: {root.claims()}")
    require(RESUME not in prompt(world, 3), "the redirected build was told to resume the old files")
    root.require_clean("redirected")
    print("PASS a redirected ask builds afresh and its old files are deleted")


def prove_unusable(scratch):
    """The session broke its own directory before it stopped: no other session could start in it, or work there."""
    outside = scratch / "outside"
    outside.mkdir()
    (outside / "sentinel").write_text("keep")
    ran = scratch / "planted-ran"
    planted = f"printf '#!/bin/sh\\ntouch {ran}\\n' > ../build.git/hooks/post-checkout && chmod +x ../build.git/hooks/post-checkout"
    for name, broken in {
        "no-checkout": "cd .. && rm -rf repo", "linked-checkout": f"cd .. && rm -rf repo && ln -s {outside} repo",
        "linked-cache": f"rm -rf ../cache && ln -s {outside} ../cache", "own-repository": "rm .git && git init -q .", "no-repository": "rm -rf ../build.git",
    }.items():
        world, root = case(scratch, name, [{"commands": ["mkdir -p ../build.git/hooks", planted, broken], "usage_limit": True}, {"commands": FIRST, "output": OPENED}])
        root.ticks(2)
        require(root.ticks(1) == [f"advance {root.identifier} build"], f"{name}: the next build did not start: {root.claims()}")
        require(RESUME not in prompt(world, 2), f"{name}: the next build was told to resume")
        require([path.name for path in outside.iterdir()] == ["sentinel"] and not ran.exists(), f"{name}: a link was followed, or a planted hook ran")
        root.require_clean(name)
    print("PASS a build that broke its own directory is let go, no link in it followed and nothing in it run, and the next build starts fresh")


def installed(scratch):
    require(Path(cli_worker.__file__).is_relative_to(sys.prefix), "not the installed wheel")
    for prove in (prove_killed, prove_limit_and_refused, prove_let_go, prove_unusable, prove_replaced, prove_redirected):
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
