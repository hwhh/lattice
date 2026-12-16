"""Prove the worker launches each session on the owner's model tiers, from an installed wheel with stand-in Claude sessions
(no model runs): an owner's PATCH /api/models is what the next session's argv carries and what its init may report; an alias
route refuses another family's id; a pinned id passes exactly; a damaged table stops the worker at start, and one damaged
after it started launches nothing and pauses the worker as a defect."""

import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from tempfile import TemporaryDirectory

from http_oracle import require
from support import stand_in_session
from support.api_server import api_start, available_port, request, serve
from support.project_http import install_wheel
from support.worker_world import Root, World
from worker_build import FIRST, INFRA, OPENED, case, query
from worker_scope import SCOPE

from lattice.cli import worker as cli_worker
from lattice.worker.oracle import ORACLE_TOOLS

SCRIPT = Path(__file__).resolve()
MEDIUM = {"difficulty": "medium", "maxTurns": 20}
MEDIUM_SCOPE = {**SCOPE, "build": MEDIUM, "verify": MEDIUM}


def patch(world, root, **change):
    """The owner's PATCH /api/models through the installed API on this root's database."""
    port = available_port()
    command, env, owner, session, _ = api_start(root, world.scratch, port)
    with serve(command, world.scratch, env, port, [session]):
        request(port, "PATCH", "/api/models", 200, **owner, origin="https://" + owner["host"], body=change)


def launched(world, number):
    argv = Path(f"{world.claude}.argv-{number}").read_text().splitlines()
    return argv[argv.index("--model") + 1], argv[argv.index("--effort") + 1]


def medium(scratch, name, builds):
    return case(scratch, name, builds, scoped=MEDIUM_SCOPE)


def prove_patched(scratch):
    """A saved medium tier is what the next build and verify launch with, an alias the stand-in resolves as the real CLI does."""
    resolved = {"model": "claude-opus-5-5", "effort": "xhigh"}
    world, root = medium(scratch, "patched", [{"commands": FIRST, "output": OPENED, **resolved}, {"output": INFRA, **resolved}])
    patch(world, root, difficulty="medium", model="opus", effort="xhigh")
    lat = root.identifier
    require(root.ticks(3) == [f"advance {lat} plan", f"advance {lat} build", f"retry {lat} verify"], "the ticks were not scope, build, then verify's retry")
    require(launched(world, 1) == ("opus", "xhigh") and launched(world, 2) == ("opus", "xhigh"), f"argv {launched(world, 1)} {launched(world, 2)}")
    models = query(root, "SELECT c.stage, json_extract(s.attrs, '$.model') FROM run_spans s JOIN claims c ON c.id = s.claim_id "
                         "WHERE s.kind = 'session' ORDER BY c.claimed_at, c.rowid")
    require(models == [(stage, "claude-opus-5-5") for stage in ("plan", "build", "verify")] and root.show().splitlines()[1] == "stage: verify",
            f"spans {models}, show {root.show()!r}")
    print("PASS after an owner's PATCH of medium to opus at xhigh the next build and verify launch --model opus --effort xhigh, the session reports "
          "claude-opus-5-5 and the run advances")


def prove_pinned(scratch):
    """A pinned id is launched as it is and accepted only when the session reports exactly it."""
    pinned = {"model": "claude-opus-5-5", "effort": "high"}
    world, root = medium(scratch, "pinned", [{"commands": FIRST, "output": OPENED, **pinned}, {"output": INFRA, **pinned}])
    patch(world, root, difficulty="medium", model="claude-opus-5-5", effort="high")
    lat = root.identifier
    require(root.ticks(2) == [f"advance {lat} plan", f"advance {lat} build"] and launched(world, 1) == ("claude-opus-5-5", "high"), "a pinned id did not pass")
    print("PASS a pinned claude-opus-5-5 is launched as it is and its session reporting exactly it advances the run")


def prove_wrong_family(scratch):
    """An opus route whose session reports a sonnet id is a protocol error: the claim retries and the run does not advance."""
    world, root = medium(scratch, "wrong-family", [{"commands": FIRST, "output": OPENED, "model": "claude-opus-5-5", "effort": "high",
                                                    "reports": "claude-sonnet-5-5"}])
    patch(world, root, difficulty="medium", model="opus", effort="high")
    lat = root.identifier
    require(root.ticks(2) == [f"advance {lat} plan", f"retry {lat} build"], "the wrong family did not retry")
    reasons = query(root, "SELECT end_reason FROM claims WHERE stage = 'build'")
    require(len(reasons) == 1 and "oracle protocol error" in reasons[0][0] and root.show().splitlines()[1] == "stage: build", f"claims {reasons}")
    print("PASS an opus route whose session reports claude-sonnet-5-5 is retried as an oracle protocol error and the run stays at build")


def prove_oracle_tier(scratch):
    """The oracle session (a question) runs at the high tier: a saved high row is what its next launch carries."""
    (scratch / "oracle").mkdir()
    world = World(scratch / "oracle")
    world.claude.write_text(f"#!{sys.executable}\n{Path(stand_in_session.__file__).read_text()}")
    Path(f"{world.claude}.json").write_text(json.dumps({"sessions": [
        {"model": "claude-haiku-5-5", "effort": "low", "tools": list(ORACLE_TOOLS), "die": True}]}))
    root = Root(world, "root", "question")
    patch(world, root, difficulty="high", model="haiku", effort="low")
    root.ticks(1)
    require(launched(world, 0) == ("haiku", "low"), f"the oracle launched {launched(world, 0)}")
    print("PASS after an owner's PATCH of high to haiku at low the next oracle session launches --model haiku --effort low")


def corrupt(root, statement):
    with closing(sqlite3.connect(root.path / "db/lattice.sqlite")) as db, db:
        db.execute(statement)


def prove_damaged_at_start(scratch):
    """A table the worker cannot launch on stops it before it starts: it names model_tiers and the tier, not the value, and no session starts."""
    for name, statement, named in (("start-row", "UPDATE model_tiers SET model = 'gpt-6' WHERE difficulty = 'medium'", "model_tiers medium"),
                                   ("start-table", "DROP TABLE model_tiers", "model_tiers")):
        world, root = medium(scratch, name, [{"output": INFRA}])
        corrupt(root, statement)
        result = root.worker()
        require(result.returncode == 2 and named in result.stderr and "gpt-6" not in result.stderr and "Traceback" not in result.stderr,
                f"{name}: exit {result.returncode}: {result.stderr}")
        require(not list(world.host.glob("claude.argv-*")), f"{name}: a session was launched")
    print("PASS a model_tiers row outside the grammar or a dropped table refuses to start the worker naming model_tiers and the tier, never the value, and writes no argv")


def while_scope_holds(world, root, during):
    """Run `during` while the worker's scope session is held, then release it; returns the worker's exit code, stdout and stderr once it ends."""
    sidecar = Path(f"{world.claude}.json")
    script = json.loads(sidecar.read_text())
    script["sessions"][0]["hold"] = True
    sidecar.write_text(json.dumps(script))
    worker = subprocess.Popen(root.command("worker", "--repo", "lattice", "--until-idle"), cwd=world.scratch, env=root.env(),
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        held = Path(f"{world.claude}.held-0-0")
        for _ in range(1200):
            if held.exists():
                break
            require(worker.poll() is None, "the worker ended before the scope session held")
            subprocess.run(["/bin/sleep", "0.05"], check=True)
        require(held.exists(), "the scope session never held")
        during()
        Path(f"{world.claude}.release-0-0").touch()
        stdout, stderr = worker.communicate(timeout=60)  # a hang guard
    finally:
        if worker.poll() is None:
            worker.kill()
            worker.wait()
    return worker.returncode, stdout, stderr


def prove_patched_in_flight(scratch):
    """A PATCH made after the worker started, while its scope session runs, is what the next launch in that same process carries."""
    resolved = {"model": "claude-opus-5-5", "effort": "xhigh"}
    world, root = medium(scratch, "patched-flight", [{"commands": FIRST, "output": OPENED, **resolved}, {"output": INFRA, **resolved}])
    code, stdout, stderr = while_scope_holds(world, root, lambda: patch(world, root, difficulty="medium", model="opus", effort="xhigh"))
    # The build's persistent infra failure closes its ask as failed and the worker heals and ends 0; it never stays paused for every issue.
    require(code == 0 and "closed LAT-1 verify" in stdout, f"the worker exited {code}: {stdout!r} {stderr!r}")
    require(launched(world, 1) == ("opus", "xhigh"), f"the build launched {launched(world, 1)} after a PATCH made while the worker ran")
    print("PASS a PATCH of medium to opus at xhigh made while the worker runs is carried by its next launch in the same process")


def prove_damaged_in_flight(scratch):
    """A row damaged after the worker started: the next launch writes no argv and the worker is paused as a defect."""
    world, root = medium(scratch, "flight", [{"commands": FIRST, "output": OPENED}])
    _, _, stderr = while_scope_holds(world, root, lambda: corrupt(root, "UPDATE model_tiers SET model = 'gpt-6' WHERE difficulty = 'medium'"))
    require("model_tiers medium" in stderr and "gpt-6" not in stderr, f"the worker said {stderr!r}")
    require(not Path(f"{world.claude}.argv-1").exists(), "a build session was launched on a damaged row")
    require(root.journal().get("paused") is True and root.journal().get("pauseReason") == "worker-defect", f"journal {root.journal()}")
    print("PASS a tier row damaged after the worker started launches no session and pauses the worker as a defect")


def installed(scratch):
    require(Path(cli_worker.__file__).is_relative_to(sys.prefix), "not the installed wheel")
    for prove in (prove_patched, prove_pinned, prove_wrong_family, prove_oracle_tier, prove_patched_in_flight,
                  prove_damaged_at_start, prove_damaged_in_flight):
        prove(scratch)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--installed":
        installed(Path(sys.argv[2]))
    else:
        uv = shutil.which("uv")
        require(uv is not None, "uv is required to build the wheel proof")
        with TemporaryDirectory(prefix="lattice-models-") as directory:
            scratch = Path(directory).resolve()
            python = install_wheel(uv, scratch)
            env = {"PATH": os.defpath, "HOME": directory, "TMPDIR": directory}
            subprocess.run([python, "-B", SCRIPT, "--installed", scratch], cwd=scratch, env=env, check=True)
