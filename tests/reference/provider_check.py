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
from support import stand_in_cli, stand_in_session

from lattice.cli.worker import SLOT
from lattice.runner.check import CANARY_FILE, FACT, FACT_FILE, WRITTEN
from lattice.runner.guarded import TOOLS
from lattice.state.executors import read_executor_tiers, write_quota_cache
from lattice.worker.control import locked_state
from worker_answer import REAL

HEAD = "@HEAD"


def install(path, module, sessions, **config):
    data = json.dumps({"sessions": sessions, **config})
    path.write_text(f"#!{sys.executable}\n{Path(module.__file__).read_text()}")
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


def make_root(scratch, name, *, claude=None, codex=None, unconfigured=(), **sandbox):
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
    config = {"ghBin": str(gh), "claudeConfigDir": str(host / "agent-home/.claude"), "controllerGithubConfigDir": str(host / "controller-gh"), "runsDir": str(runs), **host_keys(host)}
    install(host / "claude", stand_in_session, claude if claude is not None else claude_sessions(root))
    install(host / "codex", stand_in_cli, codex if codex is not None else codex_sessions(), **sandbox)
    agy = host / "agy"
    agy.write_text('#!/bin/sh\n[ "$*" = --version ] || exit 1\necho 1.5.21\n')
    agy.chmod(0o700)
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
    expected = {"claude": {"read": "pass", "write": "pass"}, "codex": {"read": "pass", "write": "pass"}, "antigravity": {"version": "pass"}}
    for provider, levels in expected.items():
        whole = json.loads((root / "check" / f"{provider}.json").read_text())
        require(verdicts(whole["levels"]) == levels, f"{provider}: {done.stdout}")
        require(whole["version"] and whole["executable"].endswith(provider if provider != "antigravity" else "agy") and whole["checked_at"].endswith("+00:00"),
                f"{provider}: the record lacks its executable, version or UTC time")
        require(all(c["reason"] for found in whole["levels"].values() for c in found["controls"]), f"{provider}: a control has no reason")
    require(controls(record(root, "codex"), "read")["a write under /var/tmp is refused"]["verdict"] == "pass", f"Codex's /var/tmp control was not recorded as passing: {done.stdout}")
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
    (root / "host/agy").write_text("#!/bin/sh\nexit 1\n")
    done = check(scratch, root, "antigravity")
    require(done.returncode == 1 and verdicts(record(root, "antigravity")) == {"version": "fail"}, "a failed version check passed")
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


def main(scratch):
    for case in (prove_conforming, prove_worker_drift, prove_skipped_step, prove_login_drops_quota, prove_canary_leak, prove_git_failure, prove_usage_limit, prove_mentions,
                 prove_malformed_events, prove_effects_on_success, prove_probe_evidence, prove_refusals):
        case(scratch)


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-check-") as directory:
        main(Path(directory).resolve())
