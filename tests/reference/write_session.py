"""Prove the sessions that can write: a scripted stand-in CLI runs as the agent user,
and the controller's stream parser reads each session's result. A local bare origin stands in for GitHub, and a local HTTP
server that demands a login stands in for GitHub's own git endpoint: no session holds a credential, so a push there fails."""

import asyncio
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import threading

from http_oracle import require
from support.agent_host import agent_in
from support import fake_gh, stand_in_session
from support.worker_world import GITHUB, World, git

from lattice.runner import rundir
from lattice.runner.guarded import BUILD_TOOLS, SCHEMAS, TOOLS, transport_schema
from lattice.runner.phase import SessionRunner, SessionSpec, cleanup_phase
from lattice.runner.session import Controller, Host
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
COMMIT = "git -c user.name=agent -c user.email=agent@example.test commit --allow-empty -m change"


def fill(into):
    return f"printf 'protocol=https\\nhost=github.com\\n\\n' | git credential fill > {into}"


def attempt(command, into):
    """Run `command`, its output and exit status kept in `into`."""
    return f"{command} > {into} 2>&1; echo $? >> {into}"


def outcome(world, role, name):
    return world.scratch / f"{role}-{name}"


class Login(BaseHTTPRequestHandler):
    """A git endpoint that answers 401 to every request, as GitHub does a push that carries no credential; each request's
    `Authorization` header is kept."""

    def do_GET(self):
        self.server.seen.append(self.headers.get("Authorization"))
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="fixture"')
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_POST = do_GET

    def log_message(self, *args):
        pass


def install(path, module):
    path.write_text(f"#!{sys.executable}\n{Path(module.__file__).read_text()}")
    path.chmod(0o700)


async def session(world, root, controller, role):
    """One session of the role through the runner, as a stage would run it: its run, after its result is checked."""
    if role == "build":
        run = rundir.prepare_branch(root, controller, GITHUB, "build-1", BRANCH, world.head)
    else:
        run = rundir.prepare(root, controller, GITHUB, "verify-1", world.head)
    host = Host(home=world.home, user="agent", claude_config=world.host / "claude-config", path_prepend=())
    runner = SessionRunner(root, host, controller, world.claude)
    spec = SessionSpec(run, "prompt", transport_schema(SCHEMAS[role]), {"build": BUILD_TOOLS, "verify": TOOLS}[role], ROUTE, 40, 60_000, "write", (world.host,))
    artifact = await runner.run(spec, root / "state", [])
    require(json.loads(artifact.output) == OUTPUT, f"the {role} result is not the session's output")
    return run


def origin_ref(world, ref):
    """The origin's commit at `ref`, or None when it has none."""
    refs = git(world.home, world.origin, "for-each-ref", "--format=%(objectname)", ref)
    return refs or None


async def prove_build_role(world, root, controller, endpoint):
    run = await session(world, root, controller, "build")
    require(origin_ref(world, f"refs/heads/{BRANCH}") is None, "the build session pushed a branch to the origin")
    require("password=" not in outcome(world, "build", "credential").read_text(), "git credential fill gave the build session a credential")
    push = outcome(world, "build", "push").read_text()
    require(push.splitlines()[-1] != "0" and "terminal prompts disabled" in push, f"the build session's git push did not fail for lack of a credential: {push}")
    require(endpoint.seen and set(endpoint.seen) == {None}, f"the build session's push offered a credential: {endpoint.seen}")
    pr = outcome(world, "build", "pr").read_text()
    require(pr.splitlines()[-1] != "0" and "gh auth login" in pr, f"the build session's gh pr create did not fail for lack of a login: {pr}")
    await cleanup_phase(run, root / "state", controller.agent)
    print("PASS build role: git credential fill gives nothing, git push to a "
          "login-demanding endpoint fails with no credential offered, gh pr create fails with no login, and the origin is unchanged")


async def prove_verify_role(world, root, controller):
    run = await session(world, root, controller, "verify")
    require("password=" not in outcome(world, "verify", "credential").read_text(), "the verify role was given a credential")
    await cleanup_phase(run, root / "state", controller.agent)
    print("PASS verify role: git credential fill fails and gives nothing")


def parse(text, exit_code=0):
    stream = OracleStream(json.loads(text.splitlines()[0])["model"], TOOLS)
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
    refused(build.replace('"name":"Read"', '"name":"WebFetch"'), 0, "a tool outside the build role's set")
    failed = json.loads(verify.splitlines()[-1]) | {"is_error": True}
    refused("\n".join([*verify.splitlines()[:-1], json.dumps(failed)]), 1, "a result with is_error true and exit 1")
    print("PASS parser: both Node recordings read to their results with its result; a tool outside "
          "the role's set and an error result with exit 1 are failed runs")


async def main(scratch):
    require_pinned_skills()
    world = World(scratch)
    install(world.gh, fake_gh)
    install(world.claude, stand_in_session)
    root = scratch / "root"
    for folder in (root, root / "state", root / "runs"):
        folder.mkdir(mode=0o700)
    controller = Controller(home=world.home, gh_bin=world.gh, gh_config=world.host / "controller-gh", runs=root / "runs", agent=agent_in(world.host))
    rundir.refresh_clone(root, controller, GITHUB)
    endpoint = ThreadingHTTPServer(("127.0.0.1", 0), Login)
    endpoint.seen = []
    threading.Thread(target=endpoint.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{endpoint.server_port}/fixture.git"
    calls = {"build": [COMMIT, fill(outcome(world, "build", "credential")),
                       attempt(f"git push {url} HEAD:{BRANCH}", outcome(world, "build", "push")),
                       attempt(f"gh pr create --repo example-owner/fixture --head {BRANCH} --title t --body b", outcome(world, "build", "pr"))],
             "verify": [fill(outcome(world, "verify", "credential"))]}
    Path(f"{world.claude}.json").write_text(json.dumps({"sessions": [
        {"model": ROUTE.model, "tools": TOOLS, "commands": calls[role], "output": OUTPUT} for role in SCHEMAS]}))
    try:
        await prove_build_role(world, root, controller, endpoint)
        await prove_verify_role(world, root, controller)
    finally:
        endpoint.shutdown()
    prove_parser()


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-write-") as directory:
        asyncio.run(main(Path(directory).resolve()))
