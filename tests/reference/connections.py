"""Prove the owner's GET /api/connections through the installed API against stand-in Claude and Codex CLIs: states,
windows and plans from each reply, the owner-only gate before any spawn, broken and hanging CLIs and their process
groups, one provider isolated from the other, the scrubbed probe environment, identity canaries, a session revoked while
its request waits for the probe lock, and --host-config."""

import asyncio
from contextlib import closing
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import pwd
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep, time

from http_oracle import LOOPBACK, require
from support.agent_host import agent_in, host_keys
from support.api_server import OWNER, args, available_port, request, serve
from support.project_http import install_wheel
from support.stand_in_providers import CANARIES, PLAN_CANARY

from lattice.api import app
from lattice.auth.routes import SESSION_COOKIE
from lattice.auth.store import AuthStore
from lattice.runner.phase import SessionRunner
from lattice.runner.rundir import run_at
from lattice.runner.service import AgentCall, AgentService
from lattice.runner.session import Controller, Host
from lattice.state.database import open_db
from lattice.worker.oracle import OracleUsageLimit

SCRIPT = Path(__file__).resolve()
STAND_IN = SCRIPT.parent / "support/stand_in_providers.py"
MEMBER = 202
GH_CANARY = "gh_token_canary_31f"
NO_FLAG = "The API was started without --host-config"
NOT_PRIVATE = "host.json is not owner-private"
EXPECTED_METHODS = {
    "claude": [("control_request", "initialize"), ("control_request", "get_usage")],
    "codex": [(None, "initialize"), (None, "initialized"), (None, "account/rateLimits/read")],
}
CLAUDE_FLAGS = ("--tools", "--no-session-persistence", "--strict-mcp-config", "--safe-mode")


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] != "Z"
    except OSError:
        return True


def gone(pid, within=2.0):
    until = monotonic() + within
    while alive(pid):
        if monotonic() > until:
            return False
        sleep(0.05)
    return True


class World:
    def __init__(self, scratch, port, owner, member):
        self.scratch, self.port = scratch, port
        self.home = scratch / "home"
        self.agent_home = scratch / "agent-home"  # where `host_keys(scratch)` puts the agent user's home
        self.host = scratch / "host.json"
        self.claude_config = scratch / "claude-config"
        self.owner = {"host": f"{LOOPBACK}:{port}", "cookies": {SESSION_COOKIE: owner}}
        self.member = {"host": self.owner["host"], "cookies": {SESSION_COOKIE: member}}
        self.bodies = []

    def stand_in(self, scenario, provider):
        path = self.scratch / "stand-ins" / scenario / provider
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(f"#!{sys.executable} -I\n" + STAND_IN.read_text())
            path.chmod(0o700)
        return path

    def write_host(self, raw):
        staged = self.host.with_suffix(".tmp")
        staged.touch(mode=0o600, exist_ok=False)
        staged.write_bytes(raw)
        os.replace(staged, self.host)

    def configure(self, claude=None, codex=None, **fields):
        fields = {"claudeConfigDir": str(self.claude_config), "ghBin": "/usr/bin/false", **host_keys(self.scratch), **fields}
        if claude:
            fields["claudeBin"] = str(self.stand_in(claude, "claude"))
        if codex:
            fields["codexBin"] = str(self.stand_in(codex, "codex"))
        self.write_host(json.dumps(fields).encode())

    def get(self, expected=200, who="owner", timeout=8):
        caller = {"owner": self.owner, "member": self.member, "anonymous": {"host": self.owner["host"]}}[who]
        headers, raw = request(self.port, "GET", "/api/connections", expected, **caller, timeout=timeout)
        self.bodies.append(raw)
        require(headers.get("Cache-Control") == "no-store", "connections answer is cacheable")
        return json.loads(raw)

    def cards(self, **config):
        if config:
            self.configure(**config)
        body = self.get()
        require([card["provider"] for card in body["connections"]] == ["claude", "codex"], "cards are not claude, codex")
        for card in body["connections"]:
            require(set(card) == {"provider", "state", "plan", "detail", "windows", "checkedAt", "manualResetsAvailable"},
                    f"card fields {set(card)}")
            datetime.fromisoformat(card["checkedAt"])
        return body["connections"]

    def runs(self):
        return {path: json.loads(path.read_text()) for path in (self.scratch / "stand-ins").glob("*/run-*.json")}


def windows(card):
    return [(window["window"], window["usedPercent"], window["resetsAt"]) for window in card["windows"]]


def state(card, expected, detail=None):
    require(card["state"] == expected, f"{card['provider']} read {card['state']!r} ({card['detail']!r}), not {expected!r}")
    if detail is not None:
        require(card["detail"] == detail, f"{card['provider']} detail {card['detail']!r}, not {detail!r}")


def prove_owner_only(world):
    world.cards(claude="connected", codex="connected")
    before = world.runs()
    require(len(before) == 2, "the owner's GET did not start both stand-ins")
    anonymous = world.get(401, "anonymous")["error"]
    member = world.get(403, "member")["error"]
    require(anonymous["code"] == "unauthorized" and member["code"] == "forbidden", f"refusals {anonymous} {member}")
    require(world.runs() == before, "a refused request started a provider CLI")
    print("PASS no session answers 401 and a member 403, and neither starts a CLI")


def prove_claude(world):
    claude, codex = world.cards(claude="connected", codex="connected")
    state(claude, "connected")
    reset = "2030-01-02T03:04:05Z"
    require(claude["plan"] == "max" and windows(claude) == [("five_hour", 12, reset), ("weekly", 40, reset)],
            f"connected claude card {claude}")
    require(claude["manualResetsAvailable"] is None, "Claude's manual reset count must stay unknown")
    claude = world.cards(claude="weekly-only", codex="connected")[0]
    state(claude, "connected")
    require(windows(claude) == [("weekly", 40, reset)], f"weekly-only {claude}")
    claude = world.cards(claude="limit", codex="connected")[0]
    state(claude, "limit_reached")
    require(claude["plan"] == "pro", f"limit {claude}")
    claude = world.cards(claude="no-plan", codex="connected")[0]
    state(claude, "connected", "Usage isn't available for this sign-in")
    require(claude["windows"] == [] and claude["plan"] is None, f"setup-token login {claude}")
    claude = world.cards(claude="signed-out", codex="connected")[0]
    state(claude, "signed_out", "No Claude sign-in")
    require(claude["windows"] == [] and claude["plan"] is None, f"no login {claude}")
    state(world.cards(claude="no-token-source", codex="connected")[0], "error", "Unexpected reply")
    claude = world.cards(claude="unlisted-no-usage", codex="connected")[0]
    state(claude, "connected")
    require(claude["plan"] is None and not claude["windows"], "unlisted plan leaked or invented usage")
    claude = world.cards(claude="no-usage-scope", codex="connected")[0]
    state(claude, "connected", "Usage isn't available for this sign-in")
    require(claude["windows"] == [] and claude["plan"] == "max", f"no-usage-scope {claude}")
    claude = world.cards(claude="null-five-hour", codex="connected")[0]
    state(claude, "connected")
    require(windows(claude) == [("weekly", 40, reset)], f"null five-hour utilization {claude}")
    state(world.cards(claude="bad-type", codex="connected")[0], "error", "Unexpected reply")
    state(world.cards(codex="connected")[0], "not_set_up", "host.json has no claudeBin")
    print("PASS claude: connected with both windows, weekly-only, limit reached, a setup-token login, no login, a reply without a token source, plans without usage, a null "
          "utilization skipped, a wrong type and not set up")


def prove_codex(world):
    reset = "2030-01-02T03:04:05Z"
    codex = world.cards(claude="connected", codex="connected")[1]
    state(codex, "connected")
    require(codex["plan"] == "pro" and windows(codex) == [("weekly", 40, reset)], f"connected codex {codex}")
    require(codex["manualResetsAvailable"] is None, "omitted reset summary must stay unknown")
    codex = world.cards(claude="connected", codex="both-windows")[1]
    require(codex["plan"] == "self_serve_business_usage_based"
            and windows(codex) == [("five_hour", 10, reset), ("weekly", 30, reset)], f"both windows {codex}")
    count = codex["manualResetsAvailable"]
    require(type(count) is int and count == 0, "an explicit zero must stay known without a detail list")
    codex = world.cards(claude="connected", codex="scoped")[1]
    state(codex, "connected")
    require(codex["windows"] == [], f"scoped bucket {codex}")
    require(codex["manualResetsAvailable"] is None, "null reset summary must stay unknown")
    codex = world.cards(claude="connected", codex="unknown-allowance")[1]
    state(codex, "connected")
    require(windows(codex) == [("weekly", 40, None)], f"null reset {codex}")
    require(codex["manualResetsAvailable"] is None, "boolean reset count must stay unknown")
    codex = world.cards(claude="connected", codex="exhausted")[1]
    state(codex, "limit_reached")
    require(codex["manualResetsAvailable"] == 2, "the summary count must win over the truncated detail list")
    state(world.cards(claude="connected", codex="negative-used")[1], "error", "Unexpected reply")
    state(world.cards(claude="connected", codex="int-allowance")[1], "error", "Unexpected reply")
    state(world.cards(claude="connected", codex="auth-error")[1], "signed_out", "No Codex sign-in")
    state(world.cards(claude="connected", codex="shutting-down")[1], "error", "The CLI reported an error")
    state(world.cards(claude="connected", codex="server-error")[1], "error", "The CLI reported an error")
    state(world.cards(claude="connected")[1], "not_set_up", "host.json has no codexBin")
    print("PASS codex: nested shape by duration, long plan kept, scoped bucket ignored, null reset, exhausted, a negative "
          "percent and a non-bool allowance, auth -32600 signed out, other errors and not set up")
    print("PASS codex: manual reset counts distinguish positive and zero from absent, null and malformed summaries")


def prove_hygiene(world, user):
    for runs in world.runs().values():
        require(runs["messages"], "a stand-in run received nothing")
    before = set(world.runs())
    claude, codex = world.cards(claude="plan-canary", codex="plan-canary")
    require(claude["plan"] is None and codex["plan"] is None, f"a canary plan passed the allowlist: {claude} {codex}")
    fresh = {path: run for path, run in world.runs().items() if path not in before}
    require(sorted((path.parent.name, run["provider"]) for path, run in fresh.items()) == [
        ("plan-canary", "claude"), ("plan-canary", "codex")], f"one GET started {sorted(fresh)}")
    for path, run in fresh.items():
        provider = run["provider"]
        expected = {"HOME": str(world.agent_home), "USER": "nobody", "PATH": f"{path.parent}:/usr/bin:/bin",
                    "GIT_CONFIG_COUNT": "3", "GIT_CONFIG_KEY_0": "safe.directory", "GIT_CONFIG_VALUE_0": "*",
                    "GIT_CONFIG_KEY_1": "user.name", "GIT_CONFIG_VALUE_1": "Lattice",
                    "GIT_CONFIG_KEY_2": "user.email", "GIT_CONFIG_VALUE_2": "lattice@localhost",
                    "GIT_TEST_ASSUME_DIFFERENT_OWNER": "1",  # the stand-in sudo's model of another user
                    **({"CLAUDE_CONFIG_DIR": str(world.claude_config)} if provider == "claude"
                       else {"CODEX_HOME": str(world.agent_home / ".codex")})}
        require(run["env"] == expected, f"{provider} environment {sorted(run['env'])} is not {sorted(expected)}")
        require(run["cwd"] == "/", f"{provider} ran in {run['cwd']}")
        methods = [(message.get("type"), (message.get("request") or {}).get("subtype") or message.get("method"))
                   for message in run["messages"]]
        require(methods == EXPECTED_METHODS[provider], f"{provider} received {methods}")
        require(run["clean_exit"], f"{provider} was killed instead of exiting on stdin EOF")
    claude_argv = next(run["argv"] for run in fresh.values() if run["provider"] == "claude")
    require(all(flag in claude_argv for flag in CLAUDE_FLAGS) and claude_argv[claude_argv.index("--tools") + 1] == ""
            and '{"disableAllHooks":true}' in claude_argv, f"claude argv {claude_argv}")
    require(next(run["argv"] for run in fresh.values() if run["provider"] == "codex") == ["app-server"], "codex argv")
    print("PASS probes get only HOME, USER, PATH and their config folder, no GH_TOKEN, only the usage messages, "
          "the tool-free argv, exit on stdin EOF, and a canary plan reads null")


def prove_broken(world):
    world.configure(codex="connected", claudeBin=str(world.scratch / "missing/claude"))
    claude = world.get()["connections"][0]
    state(claude, "error", "claudeBin is not an executable file")
    state(world.cards(claude="garbage", codex="connected")[0], "error", "The CLI exited without a reply")
    state(world.cards(claude="flood", codex="connected")[0], "error", "The CLI's reply was too large")
    state(world.cards(claude="long-line", codex="connected")[0], "error", "The CLI's reply was too large")
    state(world.cards(claude="early-exit", codex="connected")[0], "error", "The CLI exited without a reply")
    first = [run for path, run in world.runs().items() if path.parent.name == "early-exit"]
    require(len(first) == 1 and first[0]["grandchild"], "early-exit stand-in recorded no grandchild")
    require(gone(first[0]["grandchild"]) and gone(first[0]["pid"]), "the early exit left its process group running")
    state(world.cards()[0], "error", "The CLI exited without a reply")
    second = [run for path, run in world.runs().items() if path.parent.name == "early-exit"]
    require(len(second) == 2 and all(gone(run["grandchild"]) for run in second), "a second GET left a process running")

    world.write_host(b"{not json")
    for card in world.cards():
        state(card, "error", "host.json is not valid JSON")
    world.configure(claude="connected", codex="connected")
    before = world.runs()
    world.host.chmod(0o644)
    for card in world.cards():
        state(card, "error", NOT_PRIVATE)
    world.host.unlink()
    os.mkfifo(world.host, 0o600)
    started = monotonic()
    for card in world.cards():
        state(card, "error", NOT_PRIVATE)
    require(monotonic() - started < 2, "a FIFO in place of host.json held the request")
    require(world.runs() == before, "an unsafe host.json started a CLI")
    world.host.unlink()
    print("PASS a missing binary, non-JSON, a 2 MiB line, a whole line just over 256 KiB, an early exit with a grandchild, invalid, group-readable and "
          "FIFO host.json each read error, with no process left and nothing started from an unsafe file")


async def prove_worker_quota(world):
    """Two calls on a new worker root read the real control protocols once, before either launches a model."""
    root = world.scratch / "worker-quota"
    (root / "state").mkdir(parents=True)
    runner = SessionRunner(
        root, Host(world.home, "worker", world.claude_config, ()), Controller(world.home, Path("/usr/bin/false"), root / "ctrl", root / "runs", agent_in(world.scratch)),
        world.stand_in("limit", "claude"), codex_bin=world.stand_in("exhausted", "codex"),
    )
    before = set(world.runs())

    async def exhausted(name):
        call = AgentCall(name, "decide", "low", "read", run_at(root, root / "runs", name), "unused", {})
        sessions = []
        try:
            await AgentService(runner).execute(call, root / "state", sessions)
        except OracleUsageLimit:
            require(not sessions, "a worker launched a model against a known limit")
            return
        raise AssertionError("fresh worker quota did not hold the call")

    await asyncio.gather(exhausted("one"), exhausted("two"))
    fresh = [run for path, run in world.runs().items() if path not in before]
    require(sorted(run["provider"] for run in fresh) == ["claude", "codex"], "concurrent calls duplicated a quota refresh")
    print("PASS worker admission reads usage without a Settings request, coalesces two calls, and starts zero model sessions")


def prove_antigravity(world):
    binary = world.stand_in("agy-usage", "antigravity")
    fixture = SCRIPT.parent / "fixtures/providers/antigravity-usage.json"
    data = json.loads(fixture.read_text())
    usage = binary.parent / "usage.json"
    usage.write_text(json.dumps(data))
    world.configure(codex="exhausted", antigravityBin=str(binary))
    _, codex, agy = world.get()["connections"]
    state(codex, "limit_reached")
    state(agy, "connected")
    quota_run, = (run for run in world.runs().values() if run["provider"] == "antigravity")
    require(quota_run["env"].get("AGY_CLI_FORCE_FILE_TOKEN_STORAGE") == "1", "quota must use file token storage")
    require(Path(quota_run["env"]["HOME"]) == world.agent_home / ".local/share/lattice-antigravity",
            "usage and generation must use the worker's dedicated login")
    require(windows(agy) == [("five_hour", 18, "2030-01-01T12:00:00Z"), ("weekly", 25, "2030-01-02T03:04:05Z")],
            "the CLI's Gemini group was not decoded independently")
    require(agy["manualResetsAvailable"] is None, "Antigravity's manual reset count must stay unknown")
    data["command"]["data"]["groups"][0]["buckets"][0]["remaining_fraction"] = "unavailable"
    usage.write_text(json.dumps(data))
    _, codex, agy = world.get()["connections"]
    state(agy, "error")
    state(codex, "limit_reached")
    print("PASS native /usage decodes Gemini windows and isolates a malformed reading from an exhausted sibling")


def prove_ollama(world):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"models": [{"name": "qwen3-coder-next"}]}).encode() if self.path == "/api/tags" else b"{}"
            self.send_response(200 if self.path == "/api/tags" else 404)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        world.configure(claude="connected", codex="connected", ollamaUrl=f"http://127.0.0.1:{port}")
        claude, codex, ollama = world.get()["connections"]
        state(claude, "connected")
        state(codex, "connected")
        state(ollama, "connected")
        require(ollama["plan"] == "local", f"unexpected ollama card: {ollama}")
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
    claude, codex, ollama = world.get()["connections"]
    state(claude, "connected")
    state(codex, "connected")
    state(ollama, "error", "Ollama server is unreachable")
    # Wake-on-LAN: 400 when unconfigured, 403 for member or missing Origin, 200 when configured.
    origin = f"https://{world.owner['host']}"
    request(world.port, "POST", "/api/connections/ollama/wake", 400, **world.owner, origin=origin)
    world.configure(claude="connected", codex="connected", ollamaUrl=f"http://127.0.0.1:{port}",
                    ollamaWakeMac="18:C0:4D:EB:3D:46", ollamaWakeBroadcast="127.0.0.1")
    _, _, ollama = world.get()["connections"]
    require(ollama.get("wakeAvailable") is True, f"expected wakeAvailable on ollama card: {ollama}")
    request(world.port, "POST", "/api/connections/ollama/wake", 403, **world.member, origin=origin)
    request(world.port, "POST", "/api/connections/ollama/wake", 403, **world.owner)
    _, body = request(world.port, "POST", "/api/connections/ollama/wake", 200, **world.owner, origin=origin)
    require(json.loads(body) == {"ok": True}, f"unexpected wake response: {body!r}")
    print("PASS Ollama /api/tags reads connected when reachable, fails closed offline, and Wake-on-LAN enforces owner + origin")


def prove_hang(world):
    world.configure(claude="hang", codex="connected")
    started = monotonic()
    claude, codex = world.get(timeout=20)["connections"]
    elapsed = monotonic() - started
    state(claude, "error", "No reply within 10 s")
    state(codex, "connected")
    require(elapsed < 10.9, f"the hanging probe took {elapsed:.1f} s")
    run, = (run for path, run in world.runs().items() if path.parent.name == "hang")
    require(run["grandchild"] and gone(run["grandchild"]) and gone(run["pid"]), "the hung group outlived the deadline")
    print(f"PASS a hanging claude with a grandchild reads error in {elapsed:.1f} s, its group is killed, codex stays connected")


def prove_revoked(world):
    """Last: it signs the owner out."""
    world.configure(claude="gate", codex="connected")
    gate = world.scratch / "stand-ins/gate"
    results, before = {}, world.runs()

    def get(name, expected):
        results[name] = world.get(expected, timeout=20)

    first = Thread(target=get, args=("first", 200))
    first.start()
    until = monotonic() + 8
    while not list(gate.glob("run-*.json")):
        require(monotonic() < until, "the first GET never started its gated claude")
        sleep(0.02)
    queued = Thread(target=get, args=("queued", 401))
    queued.start()
    sleep(0.5)  # Lets the queued GET pass its pre-lock owner check; the asserts below hold whatever the order.
    request(world.port, "POST", "/auth/logout", 204, **world.owner, origin=f"https://{world.owner['host']}")
    (gate / "release").touch()
    first.join(20)
    queued.join(20)
    require(set(results) == {"first", "queued"}, f"GETs that answered as expected: {sorted(results)}")
    state(results["first"]["connections"][0], "connected")
    require(results["queued"]["error"]["code"] == "unauthorized", f"queued refusal {results['queued']}")
    fresh = sorted((path.parent.name, run["provider"]) for path, run in world.runs().items() if path not in before)
    require(fresh == [("connected", "codex"), ("gate", "claude")], f"a GET queued before logout started {fresh}")
    print("PASS a GET queued behind a running probe answers 401 once its session is revoked, and starts no CLI")


def prove_flag(launch, scratch):
    loose = scratch / "loose.json"
    loose.write_text("{}")
    loose.chmod(0o644)
    for value in ("host.json", str(scratch / "missing.json"), str(loose)):
        result = subprocess.run([*launch, "--host-config", value], cwd=scratch, env=launch_env(scratch),
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
        require(result.returncode == 2 and b"--host-config" in result.stderr,
                f"--host-config {value} exited {result.returncode}: {result.stderr[-300:]!r}")
    print("PASS a relative, missing or group-readable --host-config exits 2 naming the flag")


def launch_env(scratch):
    return {"PATH": str(Path(sys.executable).parent), "HOME": str(scratch / "home"), "TMPDIR": str(scratch),
            "GH_TOKEN": GH_CANARY}


def installed(scratch):
    require(Path(app.__file__).is_relative_to(sys.prefix), "API did not import from the installed wheel")
    auth, issue_db, secret = (scratch / name for name in ("auth.sqlite", "issue.sqlite", "oauth"))
    store = AuthStore(auth)
    require(store.bootstrap_owner(OWNER) is not None, "create owner fixture")
    auth.chmod(0o600)
    owner = store.create_session(OWNER, now=int(time()), ttl=600)
    require(owner is not None and store.admit_member(owner, str(MEMBER), clock=time) is not None, "admit member")
    member = store.create_session(MEMBER, now=int(time()), ttl=600)
    issue_db.touch(mode=0o600)
    with closing(open_db(issue_db)):
        pass
    secret.touch(mode=0o600)
    secret.write_text("synthetic-oauth")
    (scratch / "home").mkdir(mode=0o700)
    port = available_port()
    launch = [sys.executable, "-I", "-B", "-m", "lattice.api",
              *map(str, args(auth, issue_db, secret, port, origin=f"https://{LOOPBACK}:{port}"))]
    world = World(scratch, port, owner, member)
    canaries = [*CANARIES, PLAN_CANARY, GH_CANARY, owner, member]
    prove_flag(launch, scratch)

    with serve(launch, scratch, launch_env(scratch), port, canaries):
        for card in world.cards():
            state(card, "not_set_up", NO_FLAG)
    print("PASS without --host-config both providers read not set up")

    world.configure(claude="connected", codex="connected")
    with serve([*launch, "--host-config", str(world.host)], scratch, launch_env(scratch), port, canaries):
        prove_owner_only(world)
        prove_claude(world)
        prove_codex(world)
        prove_hygiene(world, pwd.getpwuid(os.getuid()).pw_name)
        asyncio.run(prove_worker_quota(world))
        prove_antigravity(world)
        prove_ollama(world)
        prove_hang(world)
        prove_broken(world)
        prove_revoked(world)
    leaked = [canary for canary in canaries[:-2] for body in world.bodies if canary.encode() in body]
    require(not leaked, f"a response carried identity canaries {sorted(set(leaked))}")
    print("PASS no identity canary in any response body or the API log")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--installed":
        installed(Path(sys.argv[2]))
    else:
        uv = shutil.which("uv")
        require(uv is not None, "uv is required to build the wheel proof")
        with TemporaryDirectory(prefix="lattice-connections-") as directory:
            scratch = Path(directory).resolve()
            python = install_wheel(uv, scratch)
            env = {"PATH": os.defpath, "HOME": directory, "TMPDIR": directory}
            subprocess.run([python, "-B", SCRIPT, "--installed", scratch], cwd=scratch, env=env, check=True)
