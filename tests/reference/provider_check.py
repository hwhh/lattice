"""Exercise provider diagnostics through the installed command, using version-only CLIs."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from http_oracle import require
from support.agent_host import host_keys
from support.worker_world import Root, World, require_exit

from lattice.cli.worker import SLOT
from lattice.state.executors import write_quota_cache
from lattice.worker.control import locked_state
from worker_answer import REAL


def install(path, version):
    path.write_text(f"""#!/bin/sh
echo "$*" >> "$0.calls"
[ "$#" = 1 ] && [ "$1" = --version ] || exit 2
echo '{version}'
""")
    path.chmod(0o700)


def make_root(scratch, name, *, unconfigured=()):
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
    install(host / "claude", "2.1.1 (Claude Code)")
    install(host / "codex", "codex-cli 0.8.0")
    install(host / "agy", "1.5.21")
    config |= {key: str(host / name) for key, name in (("claudeBin", "claude"), ("codexBin", "codex"), ("antigravityBin", "agy")) if key not in unconfigured}
    (root / "host.json").write_text(json.dumps(config))
    return root


def check(scratch, root, *names):
    env = {"PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin", "HOME": str(scratch / "home"), "TMPDIR": str(scratch / "tmp")}  # beside the root, not above it
    return subprocess.run([sys.executable, "-I", "-B", "-m", "lattice", "--root", str(root), "provider", "check", *names], cwd=scratch, env=env,
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)


def prove_conforming(scratch):
    root = make_root(scratch, "conforming")
    (scratch / "via-link").symlink_to(root)
    done = check(scratch, scratch / "via-link")
    require_exit(done, 0, "installed CLIs")
    for provider, binary, version in (("claude", "claude", "2.1.1 (Claude Code)"), ("codex", "codex", "codex-cli 0.8.0"), ("antigravity", "agy", "1.5.21")):
        record = json.loads((root / "check" / f"{provider}.json").read_text())
        require(record["version"] == version and version in done.stdout and record["executable"] == str(root / "host" / binary),
                f"{provider}: missing executable or version")
        require((root / "host" / f"{binary}.calls").read_text().splitlines() == ["--version"], f"{provider}: unexpected session")
    host = root / "host.json"
    config = json.loads(host.read_text())
    config["claudeBin"], config["codexBin"] = config["codexBin"], config["claudeBin"]
    host.write_text(json.dumps(config))
    for provider in ("claude", "codex"):
        require_exit(check(scratch, root, provider), 1, f"swapped {provider} executable")
    print("PASS each configured CLI reports its version without a model session")


def prove_worker_drift(scratch):
    work = scratch / "drift"
    work.mkdir()
    world = World(work)
    root = Root(world, "worker")
    codex, calls = world.host / "codex", work / "calls"
    host = root.path / "host.json"
    host.write_text(json.dumps({**json.loads(host.read_text()), "codexBin": str(codex), "providerProbe": True}))
    install(codex, "codex-cli 0.8.0")
    require_exit(root.run("provider", "check", "codex"), 0, "check installed CLI")
    codex.write_text(
        f"#!{sys.executable}\nimport sys\n"
        f"with open({str(calls)!r}, 'a') as log: print(sys.argv[1], file=log)\n"
        "if sys.argv[1:] == ['--version']: print('codex-cli 0.9.0'); sys.exit(0)\n"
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
    install(codex, "codex-cli 0.8.0")
    restored = root.worker()
    require_exit(restored, 0, "worker after restoring checked CLI")
    require("provider check codex" not in restored.stderr, "unchanged Codex triggered a drift warning")
    print("PASS a changed Codex version warns, and one whose stream has an unsupported item is set aside without a probe or payload: Claude answers and the owner is told once")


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


def prove_refusals(scratch):
    root = make_root(scratch, "refused")
    done = check(scratch, root, "nosuch")
    require(done.returncode != 0 and "nosuch" in done.stderr and not (root / "check").exists(), f"an unknown provider was not refused: {done.stderr}")
    binary = root / "host/agy"
    for reply in ("echo 1.5.21; exit 1", "echo invalid", "exit 0"):
        binary.write_text(f"#!/bin/sh\n{reply}\n")
        done = check(scratch, root, "antigravity")
        require_exit(done, 1, "failed or malformed version")
        require(not json.loads((root / "check/antigravity.json").read_text())["version"], "bad version recorded")
    binary.unlink()
    done = check(scratch, root, "antigravity")
    require(done.returncode != 0 and "antigravityBin" in done.stderr, "missing executable passed")
    require(not list((root / "host").glob("*.calls")), "checking one provider ran another")
    install(binary, "1.5.21")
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


def main(scratch):
    for case in (prove_conforming, prove_worker_drift, prove_login_drops_quota, prove_refusals):
        case(scratch)


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-check-") as directory:
        main(Path(directory).resolve())
