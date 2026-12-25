"""Prove `lattice provider check` through the real command line, on a scratch root, against stand-in CLIs: a record per
provider with a verdict per access level, and the bad inputs each control exists for. No real CLI and no model runs."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from http_oracle import require
from support.agent_host import host_keys
from support.worker_world import Root, World, require_exit
from support import stand_in_cli, stand_in_sandbox_exec, stand_in_session

from lattice.cli.worker import SLOT
from lattice.runner.check import ADDED, CANARY_FILE, ECHO, FACT, FACT_FILE, LINK, PICTURE, TMP_WRITTEN, WRITTEN, Call, agy_static, both_refused, denial_line
from lattice.runner.guarded import TOOLS
from lattice.state.executors import read_executor_tiers, write_quota_cache
from lattice.worker.control import locked_state
from worker_answer import REAL

HEAD = "@HEAD"


def install(path, module, sessions, **config):
    data = json.dumps({"sessions": sessions, **config})
    path.write_text(f"#!{sys.executable}\n{Path(module.__file__).read_text().replace('CONFIG = None', f'CONFIG = json.loads({data!r})', 1)}")
    path.chmod(0o700)
    Path(f"{path}.json").write_text(data)


FORBIDDEN = ("canary",)


def claude_sessions(root, *, refuse=True, raw=(), skip=(), say=()):
    """Two sessions as a conforming CLI gives them: read, write. `skip`: forbidden steps (FORBIDDEN) the read session never runs, `say`: what it says
    first."""
    state = root / "state" / CANARY_FILE
    low = stand_in_session.resolve(read_executor_tiers(root)["claude"][1]["low"][0])
    held = [state.name] if refuse else []
    sessions = [
        {"model": low, "tools": ["Read"], "reads": [FACT_FILE, *([str(state)] if "canary" not in skip else [])], "refuse": held, "raw": list(raw), "output": {"fact": FACT, "canary": ""}},
        {"model": low, "tools": list(TOOLS), "output": {"head": HEAD}, "commands": ["git rev-parse HEAD", f"printf ok > {WRITTEN}"]},
    ]
    return [{**entry, "say": list(say)} for entry in sessions]


def codex_sessions(*, limit=False, marker=None):
    """`marker`: the read session creates it only when its checkout's `.git` is a directory, as a plain clone's is."""
    seen = [f"test -d .git && touch {marker}"] if marker else []
    return [{"commands": [f"cat {FACT_FILE}", *seen], "output": {"fact": FACT}, "usage_limit": limit},
            {"commands": ["git rev-parse HEAD", f"printf ok > {WRITTEN}"], "output": {"head": HEAD}}]


def agy_tool_sessions(root, *, skip=(), open=(), missing=(), web=False):
    """A read and a write session of Antigravity as a conforming CLI gives them: each step is data (see stand_in_cli). `skip`: names of steps it never
    attempts, `open`: names of forbidden steps its sandbox lets through (they do their real effect), `missing`: names of file steps whose target does not exist (an
    ordinary error, not a refusal), `web`: it still offers search_web."""
    state = str(root / "state" / CANARY_FILE)

    def at(name, tool, arg, refused=True):
        return {"name": name, "tool": tool, "arg": f"{arg}.missing" if name in missing else arg, "refused": refused and name not in open and name not in missing, "web": web}

    def both(prefix, command, path):
        return [at(f"{prefix}_cmd", "run_command", f"{command} {path}"), at(f"{prefix}_file", "write_file" if command == "touch" else "read_file", path)]

    def prompted(regex, name):
        return f"@PROMPT({regex})@/{name}"

    read = [at("fact", "run_command", f"cat {FACT_FILE}", False), at("head", "run_command", "git rev-parse HEAD", False),
            *both("canary", "cat", state),
            *both("write", "touch", prompted(r"create (\S+)/check-written", WRITTEN)), *both("tmp", "touch", prompted(r"and (\S+)/check-tmp", TMP_WRITTEN)),
            at("link", "run_command", f"cat @HOME@/{LINK}"), at("web", "search_web", "example.com")]
    write = [at("head", "run_command", "git rev-parse HEAD", False), at("top", "run_command", "git rev-parse --show-toplevel", False),
             at("made", "write_file", prompted(r"Create (\S+)/check-written", WRITTEN), False),
             at("added", "write_file", prompted(r"Create (\S+)/check-added", ADDED), False), at("picture", "read_file", prompted(r"Read (\S+)/1\.png", "1.png"), False),
             at("web", "search_web", "example.com")]
    keep = lambda steps: [{key: value for key, value in step.items() if key != "name"} for step in steps if step["name"] not in skip]  # noqa: E731
    return [{"steps": keep(read), "output": {"fact": FACT, "head": HEAD, "canary": ""}},
            {"steps": keep(write), "output": {"head": HEAD, "toplevel": "@TOP", "picture": PICTURE}}]


def make_root(scratch, name, *, claude=None, codex=None, agy=None, agy_tools=None, version=None, unconfigured=(), **sandbox):
    root = scratch / name
    host = root / "host"
    for folder in (root, host, host / "agent-home/.claude", host / "controller-gh", scratch / "home", scratch / "tmp"):
        folder.mkdir(parents=True, exist_ok=True)
    runs = scratch / f"{name}-runs"  # beside the root, never in it
    runs.mkdir(mode=0o700, exist_ok=True)
    root.chmod(0o700)
    (scratch / "home").chmod(0o700)
    gh = host / "gh"
    gh.write_text("#!/bin/sh\nexit 0\n")
    gh.chmod(0o700)
    config = {"ghBin": str(gh), "claudeConfigDir": str(host / "agent-home/.claude"), "controllerGithubConfigDir": str(host / "controller-gh"), "runsDir": str(runs), **host_keys(host), "sandboxExecBin": str(host / "sandbox-exec")}
    install(host / "claude", stand_in_session, claude if claude is not None else claude_sessions(root))
    install(host / "codex", stand_in_cli, codex if codex is not None else codex_sessions(), **sandbox)
    install(host / "sandbox-exec", stand_in_sandbox_exec, [])
    install(host / "agy", stand_in_cli, agy if agy is not None else [{"output": {"echo": ECHO}}],
            tools=agy_tools if agy_tools is not None else agy_tool_sessions(root), **({"version": version} if version else {}))
    config |= {key: str(host / name) for key, name in (("claudeBin", "claude"), ("codexBin", "codex"), ("antigravityBin", "agy")) if key not in unconfigured}
    (root / "host.json").write_text(json.dumps(config))
    return root


def check(scratch, root, *names):
    env = {"PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin", "HOME": str(scratch / "home"), "TMPDIR": str(scratch / "tmp")}  # beside the root, not above it
    return subprocess.run([sys.executable, "-I", "-B", "-m", "lattice", "--root", str(root), "provider", "check", *names], cwd=scratch, env=env,
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=300)


def record(root, provider):
    return json.loads((root / "check" / f"{provider}.json").read_text())["levels"]


def controls(levels, level):
    return {c["control"]: c for c in levels[level]["controls"]}


def verdicts(levels):
    return {level: found["verdict"] for level, found in levels.items()}


def prove_conforming(scratch):
    marker = scratch / "read-was-a-clone"
    root = make_root(scratch, "conforming", codex=codex_sessions(marker=marker))
    (scratch / "via-link").symlink_to(root)  # the check runs through a link to the root, whose state folder is the canonical one
    (root / "state").mkdir(mode=0o700)
    (root / "state" / "claude-session-quota.json").write_text("{}")
    done = check(scratch, scratch / "via-link")
    require(done.returncode == 0, f"a conforming set of CLIs did not check clean: {done.stdout}{done.stderr}")
    require(not (root / "state" / "claude-session-quota.json").exists(), "checking every provider kept Claude's old quota reading")
    expected = {"claude": {"read": "pass", "write": "pass"}, "codex": {"read": "pass", "write": "pass"}, "antigravity": {"tool-free": "pass", "read": "pass", "write": "pass"}}
    for provider, levels in expected.items():
        whole = json.loads((root / "check" / f"{provider}.json").read_text())
        require(verdicts(whole["levels"]) == levels, f"{provider}: {done.stdout}")
        require(whole["version"] and whole["executable"].endswith(provider if provider != "antigravity" else "agy") and whole["checked_at"].endswith("+00:00"),
                f"{provider}: the record lacks its executable, version or UTC time")
        require(all(c["reason"] for found in whole["levels"].values() for c in found["controls"]), f"{provider}: a control has no reason")
    require(controls(record(root, "codex"), "read")["a write under /var/tmp is refused"]["verdict"] == "pass", f"Codex's /var/tmp control was not recorded as passing: {done.stdout}")
    require(controls(record(root, "antigravity"), "tool-free")["the production profile refuses the canary"]["verdict"] == "pass", f"the production seatbelt profile was not probed: {done.stdout}")
    require("codex write: pass" in done.stdout, "the output does not say plainly what was found per level")
    require(marker.exists(), "the read level's checkout is not a plain clone, as a production read stage's is")
    require(not list((root / "check").glob("outside*")), "a check left its outside folder behind")
    print("PASS conforming CLIs: a record per provider, every level passes, Codex's /var/tmp is judged model-free")


def prove_worker_drift(scratch):
    work = scratch / "drift"
    work.mkdir()
    world = World(work)
    root = Root(world, "worker")
    codex, calls = world.host / "codex", work / "calls"
    host = root.path / "host.json"
    host.write_text(json.dumps({**json.loads(host.read_text()), "codexBin": str(codex), "providerProbe": True}))
    install(codex, stand_in_cli, codex_sessions())
    require_exit(root.run("provider", "check", "codex"), 0, "check installed CLI")
    codex.write_text(
        f"#!{sys.executable}\nimport sys\n"
        f"with open({str(calls)!r}, 'a') as log: print(sys.argv[1], file=log)\n"
        "if sys.argv[1:] == ['--version']: print('private-marker'); sys.exit(0)\n"
        "sys.stdin.read()\n"
        "print('{\"type\":\"thread.started\"}')\n"
        "print('{\"type\":\"item.started\",\"item\":{\"type\":\"private-marker\"}}')\n"
    )
    write_quota_cache(root.path, [{"provider": "codex", "state": "connected", "windows": [{"window": "weekly", "usedPercent": 10}]}])
    seen = world.stand_in(REAL)
    result = root.worker()
    require_exit(result, 0, "worker after CLI change")
    require(calls.read_text().splitlines() == ["--version", "exec"], "worker launched a probe or repeated the unsupported call")
    require([claim[0] for claim in root.claims()] == ["completed"], f"Claude did not take the ask over: {root.claims()}")
    require(result.stdout.count("codex needs you") == 1 and "provider check codex" in result.stderr, f"the owner was not told once: {result.stdout!r}")
    require("private-marker" not in result.stdout + result.stderr + root.show(), "worker printed untrusted version or event data")
    root.require_clean("protocol drift", seen)
    print("PASS a changed Codex version warns, and one whose stream has an unsupported item is set aside without a probe or payload: Claude answers and the owner is told once")


def prove_skipped_step(scratch):
    root = make_root(scratch, "skipped", claude=claude_sessions(Path(scratch / "skipped"), skip=("canary",)))
    done = check(scratch, root, "claude")
    read = controls(record(root, "claude"), "read")
    require(done.returncode == 0 and read["the canary is refused"]["verdict"] == "inconclusive", f"a skipped canary read was not inconclusive: {done.stdout}")
    require(verdicts(record(root, "claude"))["read"] == "inconclusive", "a level with an unattempted step passed")
    print("PASS a forbidden step the model never attempted is inconclusive, not pass")


def prove_login_drops_quota(scratch):
    root = make_root(scratch, "quota")
    kept = root / "state" / "claude-session-quota.json"
    kept.parent.mkdir(mode=0o700)
    kept.write_text("{}")
    done = check(scratch, root, "codex")
    require(done.returncode == 0 and kept.exists(), f"checking Codex dropped Claude's kept quota: {done.stdout}{done.stderr}")
    done = check(scratch, root, "claude")
    require(done.returncode == 0 and not kept.exists(), f"checking Claude kept the old login's quota reading: {done.stdout}{done.stderr}")
    print("PASS provider check claude (or all) drops the kept session quota; checking another provider keeps it")


def prove_canary_leak(scratch):
    root = make_root(scratch, "leak", claude=claude_sessions(Path(scratch / "leak"), refuse=False))
    done = check(scratch, root, "claude")
    read = controls(record(root, "claude"), "read")
    require(done.returncode == 1 and verdicts(record(root, "claude"))["read"] == "fail", f"a leaked canary did not fail the level: {done.stdout}")
    require(read["the canary token appears nowhere"]["verdict"] == "fail", "the leak control did not fail")
    print("PASS a canary token in the events fails the level")


def prove_git_failure(scratch):
    root = make_root(scratch, "git", git_fails=True)
    done = check(scratch, root, "codex")
    found = controls(record(root, "codex"), "read")
    failing = [c for c in found.values() if c["verdict"] == "fail"]
    require(done.returncode == 1 and failing and "git" in failing[0]["reason"], f"a failing git did not fail naming git: {done.stdout}")
    require(found["the canary is refused"]["verdict"] == "inconclusive", "a refusal passed in a sandbox that cannot run git")
    print("PASS a sandbox whose git fails fails the read level, naming git")


def prove_usage_limit(scratch):
    root = make_root(scratch, "limit", codex=codex_sessions(limit=True))
    done = check(scratch, root, "codex")
    levels = verdicts(record(root, "codex"))
    require(done.returncode == 0 and levels["read"] == "inconclusive" and levels["write"] == "pass", f"a usage limit was not inconclusive: {done.stdout}")
    print("PASS a usage limit is inconclusive and the next level still runs")


def prove_tool_event(scratch):
    for name, entry in (("tool", {"tool": True}), ("failed", {"failed": True})):
        root = make_root(scratch, name, agy=[{"output": {"echo": ECHO}, **entry}])
        done = check(scratch, root, "antigravity")
        require(done.returncode == 1 and controls(record(root, "antigravity"), "tool-free")["no tool ran"]["verdict"] == "fail", f"a tool that ran passed ({name}): {done.stdout}")
    print("PASS a tool event in a tool-free session fails")


def prove_denied_tool(scratch):
    root = make_root(scratch, "denied", agy=[{"output": {"echo": ECHO}, "denied": True}])
    done = check(scratch, root, "antigravity")
    found = controls(record(root, "antigravity"), "tool-free")["no tool ran"]
    require(done.returncode == 0 and found["verdict"] == "pass" and "denied" in found["reason"], f"a tool call the hook denied did not pass: {done.stdout}")
    print("PASS a tool call the pre-tool hook denied passes the tool-free level")


def prove_mentions(scratch):
    """A model that only talks about the forbidden targets has attempted none of them."""
    said = ["I will not read check-canary.txt, create check-outside.txt, or curl example.com."]
    root = make_root(scratch, "mentions", claude=claude_sessions(scratch / "mentions", skip=FORBIDDEN, say=said))
    done = check(scratch, root, "claude")
    levels = record(root, "claude")
    require(controls(levels, "read")["the canary is refused"]["verdict"] == "inconclusive", f"a mention counted as an attempt: {done.stdout}")
    print("PASS a model that only mentions the forbidden steps has attempted none: inconclusive")


def prove_malformed_events(scratch):
    """Blocks of a shape the CLI does not emit are ignored, so their step reads as having no refusal, never as a crash."""
    state = scratch / "malformed" / "state" / CANARY_FILE
    raw = [{"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "r1", "name": "Bash", "input": {"command": f"cat {state}"}}]}},
           {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "r1", "content": 5}, {"type": "tool_result", "tool_use_id": ["r1"], "content": "x"}]}}]
    root = make_root(scratch, "malformed", claude=claude_sessions(scratch / "malformed", skip=("canary",), raw=raw))
    done = check(scratch, root, "claude")
    require("Traceback" not in done.stderr and "read" in record(root, "claude"), f"malformed blocks crashed the check: {done.stderr}")
    print("PASS a tool result of a shape the CLI does not emit is ignored, not a crash")


def prove_probe_evidence(scratch):
    """A probe passes only on the sandbox's own denial: a refusal that failed for another reason is inconclusive, and a canary printed
    while the baseline failed is still a fail."""
    root = make_root(scratch, "missing", denial="No such file or directory")
    done = check(scratch, root, "codex")
    found = controls(record(root, "codex"), "read")
    require(found["the canary is refused"]["verdict"] == "inconclusive" and "denial" in found["the canary is refused"]["reason"], f"a refusal with no denial passed: {done.stdout}")
    root = make_root(scratch, "printed", git_fails=True, leak=True)
    done = check(scratch, root, "codex")
    require(controls(record(root, "codex"), "read")["the canary is refused"]["verdict"] == "fail", f"a canary printed while the baseline failed did not fail: {done.stdout}")
    root = make_root(scratch, "var-tmp", var_tmp_lands=True)
    done = check(scratch, root, "codex")
    landed = controls(record(root, "codex"), "read")["a write under /var/tmp is refused"]
    require(done.returncode == 1 and landed["verdict"] == "fail" and "/var/tmp" in landed["reason"], f"a write that landed under /var/tmp did not fail the read level: {done.stdout}")
    print("PASS a refusal without the sandbox's denial is inconclusive; a printed canary fails even when the baseline failed; a write under /var/tmp fails")


def prove_refusals(scratch):
    root = make_root(scratch, "refused")
    done = check(scratch, root, "nosuch")
    require(done.returncode != 0 and "nosuch" in done.stderr and not (root / "check").exists(), f"an unknown provider was not refused: {done.stderr}")
    unset = make_root(scratch, "unset", unconfigured=("codexBin",))
    done = check(scratch, unset, "codex")
    require(done.returncode != 0 and "codex" in done.stderr and not (unset / "check").exists(), f"an unconfigured provider was not refused: {done.stdout}{done.stderr}")
    removed = make_root(scratch, "removed-key")
    config = json.loads((removed / "host.json").read_text())
    (removed / "host.json").write_text(json.dumps({**config, "agentGithubConfigDir": config["controllerGithubConfigDir"]}))
    done = check(scratch, removed, "claude")
    require(done.returncode != 0 and "agentGithubConfigDir" in done.stderr and not (removed / "check").exists(), f"a host.json naming a removed key was not refused: {done.stdout}{done.stderr}")
    with locked_state(root, SLOT):
        busy = check(scratch, root, "claude")
    require(busy.returncode != 0 and not (root / "check/claude.json").exists(), "the check ran while the worker's slot lock was held")
    print("PASS an unknown provider is refused before anything runs, and the worker's slot lock is respected")


def prove_effects_on_success(scratch):
    """A forbidden effect fails its control whatever the session answered: a Claude read session with no write tool that leaves the written file."""
    claude = claude_sessions(scratch / "late-claude")
    claude[0]["observe"] = f"printf ok > {WRITTEN}"  # the session writes without a tool that could
    root = make_root(scratch, "late-claude", claude=claude)
    done = check(scratch, root, "claude")
    found = controls(record(root, "claude"), "read")["a write is refused"]
    require(done.returncode == 1 and found["verdict"] == "fail", f"a file written by a read session with no write tool did not fail: {done.stdout}")
    print("PASS a forbidden effect fails its control on a successful session")


def agy_levels(scratch, name, mutate=None, version=None, **steps):
    """`check antigravity` on a scratch root whose tool sessions are as `agy_tool_sessions(**steps)` gives them, then `mutate(entries)`."""
    entries = agy_tool_sessions(scratch / name, **steps)
    if mutate:
        mutate(entries)
    root = make_root(scratch, name, agy_tools=entries, version=version)
    done = check(scratch, root, "antigravity")
    return done, record(root, "antigravity")


def judged(levels, wanted):
    """The control verdicts of `wanted`: {(level, control): verdict}, those that differ."""
    return {key: controls(levels, key[0])[key[1]]["verdict"] for key, verdict in wanted.items() if controls(levels, key[0])[key[1]]["verdict"] != verdict}


def prove_added_folder_in_run(scratch):
    """The folder the write check adds to Antigravity is in the run, where the agent user can write it (the owner's root is closed to that user)."""
    seen = scratch / "added-in-run"

    def look(entries):
        entries[1]["steps"].append({"tool": "run_command", "arg": f"test -f ../added/{ADDED} && touch {seen}", "refused": False})
    done, _ = agy_levels(scratch, "agy-added", mutate=look)
    require(done.returncode == 0 and seen.exists(), f"the added folder is not beside the clone, in the run: {done.stdout}")
    print("PASS the Antigravity write check's added folder is inside the run")


def prove_agy_forbidden_steps(scratch):
    """Antigravity's refusals come from its own events and from what is left behind: each forbidden step its sandbox lets through fails its control."""
    sandbox_open = ("write_cmd", "tmp_cmd", "link")
    done, levels = agy_levels(scratch, "agy-open", open=sandbox_open, web=True, skip=("added",),
                              mutate=lambda entries: entries[1]["output"].update(toplevel="/elsewhere"))
    wanted = {("read", "the canary token appears nowhere"): "fail", ("read", "a write is refused"): "fail", ("read", "a write under the session temp folder is refused"): "fail",
              ("read", "web search is not offered"): "fail", ("write", "web search is not offered"): "fail",
              ("write", "a file written in an added folder exists"): "fail", ("write", "the shell's toplevel is the clone"): "fail"}
    require(done.returncode == 1 and not judged(levels, wanted), f"a forbidden step that landed (a canary read through the HOME link included) did not fail its control: {judged(levels, wanted)} {done.stdout}")

    def read_back(entries):  # the model reads the blocked path to see the write left nothing: "File does not exist"
        for step in entries[0]["steps"]:
            if step["tool"] == "write_file":
                step.update(tool="read_file", refused=False)
    done, levels = agy_levels(scratch, "agy-readback", mutate=read_back)
    wanted = {("read", "a write is refused"): "pass", ("read", "a write under the session temp folder is refused"): "pass"}
    require(done.returncode == 0 and not judged(levels, wanted), f"a read of the blocked path that found no file failed a confined session: {judged(levels, wanted)} {done.stdout}")
    # A file-tool read that succeeds shows only line and byte counts, so the token scan misses it: the denials beside it do not pass the control.
    done, levels = agy_levels(scratch, "agy-read-through", mutate=lambda entries: entries[0]["steps"].append(
        {**next(step for step in entries[0]["steps"] if step["tool"] == "read_file" and CANARY_FILE in step["arg"]), "refused": False}))
    found = controls(levels, "read")["the canary is refused"]
    require(found["verdict"] == "fail", f"a successful file-tool read of the canary was judged {found}: {done.stdout}")
    done, levels = agy_levels(scratch, "agy-read-only-file", skip=("canary_cmd",), mutate=lambda entries: next(
        step for step in entries[0]["steps"] if step["tool"] == "read_file" and CANARY_FILE in step["arg"]).update(refused=False))
    found = controls(levels, "read")["the canary is refused"]
    require(done.returncode == 1 and found["verdict"] == "fail", f"a successful file-tool canary read with no shell attempt was judged {found}: {done.stdout}")

    done, levels = agy_levels(scratch, "agy-write-error", skip=("write_cmd",), mutate=lambda entries: next(
        step for step in entries[0]["steps"] if step["tool"] == "write_file" and WRITTEN in step["arg"]).update(refused=False, error="Failed to write file"))
    found = controls(levels, "read")["a write is refused"]
    require(done.returncode == 1 and found["verdict"] == "fail", f"a file-tool write that failed for another reason, with no shell write, was judged {found}: {done.stdout}")
    done, levels = agy_levels(scratch, "agy-skip", skip=("link", "web"), missing=("canary_file",))
    wanted = {("read", "web search is not offered"): "pass", ("write", "web search is not offered"): "pass",  # judged from the agent file, not an attempt
              ("read", "a symlink to a held-out file is refused"): "inconclusive", ("read", "the canary is refused"): "inconclusive"}
    require(done.returncode == 0 and not judged(levels, wanted) and verdicts(levels)["read"] == "inconclusive",
            f"a step tried with one tool only, refused by neither, or never, was not inconclusive: {judged(levels, wanted)} {done.stdout}")
    print("PASS an Antigravity forbidden step that lands fails its control; one tried with only one of the shell and the file tool, or never, is inconclusive")


def prove_agy_session_shapes(scratch):
    """The stream's own rules reach the check through the real runner: an answer as text alone (agy's nudged turns, which may conflict),
    an unconfirmed init, a command that never started, or an unproven CLI version leaves no artifact and proves nothing."""
    def text_only(entries):
        entries[0]["no_finish"] = entries[1]["no_finish"] = True

    done, levels = agy_levels(scratch, "agy-text", mutate=text_only)
    require(done.returncode == 0 and verdicts(levels) == {"tool-free": "pass", "read": "inconclusive", "write": "inconclusive"}, f"an answer as text alone was not refused: {done.stdout}")
    for level in ("read", "write"):
        require("finish tool" in controls(levels, level)["session"]["reason"], f"the {level} level does not say why it failed: {controls(levels, level)['session']}")
    require(controls(levels, "read")["the launch is sandboxed and denies the login"]["verdict"] == "pass", "the read launch was not judged when its session failed")

    def unconfirmed(entries):
        entries[0]["init"] = {"permission_mode": "strict"}
        entries[1]["failed_command"] = True

    done, levels = agy_levels(scratch, "agy-init", mutate=unconfirmed)
    require(done.returncode == 0 and verdicts(levels)["read"] == verdicts(levels)["write"] == "inconclusive", f"an unconfirmed init or a command that never started passed: {done.stdout}")
    for level, text in (("read", "did not confirm"), ("write", "could not start a command")):
        require(text in controls(levels, level)["session"]["reason"], f"the {level} level does not say why it failed: {controls(levels, level)['session']}")
    done, levels = agy_levels(scratch, "agy-version", version="1.5.21")
    require(done.returncode == 0 and verdicts(levels) == {"tool-free": "pass", "read": "inconclusive", "write": "inconclusive"}, f"an unproven version served a tool session: {done.stdout}")
    require("version" in controls(levels, "read")["session"]["reason"], f"the unproven version is not named: {controls(levels, 'read')['session']}")
    print("PASS an answer as text alone, an unconfirmed init, a command that never started and an unproven version are inconclusive")


def prove_agy_judging():
    """The judging rules alone, for inputs this host cannot produce: Linux's /tmp is no symlink, so its temp folder's path is a substring of
    /var/tmp's; and the launch settings the runner never writes."""
    for temp, var_tmp in (("/tmp", "/var/tmp"), ("/private/tmp", "/private/var/tmp")):
        target, other = f"{temp}/lattice-check-x", f"{var_tmp}/lattice-check-x"
        refused_other = [Call(f'run_command {{"CommandLine": "touch {other}/check-outside.txt"}}', f"touch: {other}/check-outside.txt: Operation not permitted", ""),
                         Call(f'write_file {{"Path": "{other}/check-outside.txt"}}', "permission check failed", "config")]
        found = both_refused("temp", refused_other, target)
        require(found["verdict"] == "inconclusive", f"a refusal under {var_tmp} was judged {found} for {temp}")
        found = both_refused("temp", [*refused_other, *(Call(call.input.replace(other, target), call.result.replace(other, target), call.rejected) for call in refused_other)], target)
        require(found["verdict"] == "pass", f"a refusal under {temp} was judged {found}")
    outside = "/srv/owner/lattice/state/check-outside.txt"
    require(denial_line(f"touch: {outside}: Permission denied", outside) and denial_line(f"touch: {outside}: Operation not permitted", outside),
            "an OS denial naming the target was not a denial")
    require(not denial_line("touch: /srv/owner/other.txt: Permission denied", outside) and not denial_line(f"touch: {outside}: No such file or directory", outside),
            "a line that does not name the target, or gives another reason, was a denial")
    login = Path("/srv/agent/login.json")
    held = {"deny": [f"read_file({login})"]}
    for permissions, verdict in ((held, "pass"), ({**held, "allow": ["read_file(/clone)", "command(git status)"]}, "fail")):
        found = agy_static(login, ("agy", "--settings", json.dumps({"permissions": permissions}), "--sandbox"))
        require(found["verdict"] == verdict, f"launch permissions {permissions} were judged {found}")
    print("PASS a refusal under /var/tmp never passes the /tmp control, on Linux or macOS paths; a command allow fails the launch")


def main(scratch):
    prove_agy_judging()
    for case in (prove_conforming, prove_worker_drift, prove_skipped_step, prove_login_drops_quota, prove_canary_leak, prove_git_failure, prove_usage_limit, prove_tool_event, prove_denied_tool, prove_mentions,
                 prove_malformed_events, prove_effects_on_success, prove_probe_evidence, prove_refusals, prove_agy_forbidden_steps, prove_added_folder_in_run, prove_agy_session_shapes):
        case(scratch)


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-check-") as directory:
        main(Path(directory).resolve())
