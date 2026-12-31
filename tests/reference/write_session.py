"""Exercise the build and verify parsers and native sessions with a disposable owner environment."""

import asyncio
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from http_oracle import require
from support import stand_in_session
from support.worker_world import GITHUB, World

from lattice.runner import rundir
from lattice.runner.guarded import BUILD_TOOLS, SCHEMAS, TOOLS, transport_schema
from lattice.runner.phase import SessionRunner, SessionSpec, cleanup_phase
from lattice.runner.session import Controller
from lattice.worker.oracle import OracleProtocolError
from lattice.runner.claude import OracleStream
from lattice.worker.routing import Route
from lattice.worker.skills import require_pinned_skills

FIXTURES = Path(__file__).resolve().parent / "fixtures"
RECORDINGS = (FIXTURES / "providers/claude-build-tools.jsonl", FIXTURES / "providers/claude-verify-bash.jsonl")
REAL = FIXTURES / "stand-in/build-real.jsonl"
ROUTE = Route("claude", "claude-sonnet-5-5", "medium")
BRANCH = "work/LAT-1"
OUTPUT = {"status": "needs-input", "questions": []}


async def session(world, root, controller, role):
    """One session of the role through the runner, as a stage would run it: its run, after its result is checked."""
    if role == "build":
        run = rundir.prepare_branch(root, controller, GITHUB, "build-1", BRANCH, world.head)
    else:
        run = rundir.prepare(root, controller, GITHUB, "verify-1", world.head)
    runner = SessionRunner(root, (), controller, world.claude)
    spec = SessionSpec(run, "prompt", transport_schema(SCHEMAS[role]), {"build": BUILD_TOOLS, "verify": TOOLS}[role], ROUTE, 40, 60_000, "write")
    artifact = await runner.run(spec, root / "state", [])
    require(json.loads(artifact.output) == OUTPUT, f"the {role} result is not the session's output")
    await cleanup_phase(run, root / "state")


def parse(text, exit_code=0):
    stream = OracleStream(json.loads(text.splitlines()[0])["model"])
    stream.feed(text.encode(), observed_at=datetime.now(UTC))
    return stream.finish(exit_code)


def refused(text, exit_code, label):
    try:
        parse(text, exit_code)
    except OracleProtocolError:
        return
    raise AssertionError(f"not a failed run: {label}")


def prove_parser():
    build, verify = (path.read_text() for path in RECORDINGS)
    for text in (build, verify, *([REAL.read_text()] if REAL.exists() else [])):
        require(parse(text).output, "a recording did not read to its result")
    failed = json.loads(verify.splitlines()[-1]) | {"is_error": True}
    refused("\n".join([*verify.splitlines()[:-1], json.dumps(failed)]), 1, "a result with is_error true and exit 1")
    print("PASS parser reads the recordings and rejects a failed result with exit 1")


async def main(scratch):
    require_pinned_skills()
    world = World(scratch)
    world.claude.write_text(f"#!{sys.executable}\n{Path(stand_in_session.__file__).read_text()}")
    root = scratch / "root"
    for folder in (root, root / "state", root / "runs"):
        folder.mkdir(mode=0o700)
    controller = Controller(home=world.home, gh_bin=world.gh, gh_config=world.host / "controller-gh", runs=root / "runs")
    rundir.refresh_clone(root, controller, GITHUB)
    observe = 'test "$GH_CONFIG_DIR" = "$HOME/owner-gh" && test -z "$GIT_CONFIG_COUNT" && git rev-parse HEAD >/dev/null'
    Path(f"{world.claude}.json").write_text(json.dumps({"sessions": [
        {"model": ROUTE.model, "tools": TOOLS, "observe": observe, "output": OUTPUT} for role in SCHEMAS]}))
    with patch.dict(os.environ, {"HOME": str(world.home), "PATH": os.defpath, "GH_CONFIG_DIR": str(world.home / "owner-gh")}, clear=True):
        for role in SCHEMAS:
            await session(world, root, controller, role)
    print("PASS build and verify use owner Git settings and return their structured results")
    prove_parser()


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-write-") as directory:
        asyncio.run(main(Path(directory).resolve()))
