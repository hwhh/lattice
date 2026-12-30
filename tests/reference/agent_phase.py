"""Prove one read-only phase runs in a throwaway clone with a clean environment and leaves nothing, from an installed wheel.

A local bare repository stands in for GitHub through an insteadOf entry in a scratch home. No Node tool is on PATH and
no real model runs: the Claude binary is the stand-in replaying a recording.
"""

import asyncio
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import threading
from tempfile import TemporaryDirectory

from http_oracle import require
from process_adapter import group_alive
from support.agent_host import agent_in
from support.project_http import install_wheel
from support.stand_in_claude import RECORDED_HEAD
from support import worker_world

from lattice.runner import phase, rundir
from lattice.runner.phase import SessionRunner, SessionSpec, cleanup_phase
from lattice.runner.session import Controller, Host, controller_env, git_config_env, session_env
from lattice.worker.oracle import ORACLE_OUTPUT_SCHEMA, ORACLE_TOOLS
from lattice.worker.oracle_process import OracleCleanupError
from lattice.worker.routing import Route

SCRIPT = Path(__file__).resolve()
STAND_IN = SCRIPT.parent / "support/stand_in_claude.py"
RECORDING = SCRIPT.parent / "fixtures/stand-in/answer-real.jsonl"
GITHUB = "example-owner/lattice"
ROUTE = Route("claude", "claude-sonnet-5-5", "medium")
DEADLINE_MS = 60_000
SESSION_KEYS = {
    "HOME", "USER", "PATH", "CLAUDE_CONFIG_DIR", "GH_CONFIG_DIR", "GH_PROMPT_DISABLED", "GIT_TERMINAL_PROMPT",
    "GIT_CONFIG_COUNT", *(f"GIT_CONFIG_{part}_{index}" for part in ("KEY", "VALUE") for index in range(9)),
    "DISABLE_UPDATES", "DISABLE_AUTOUPDATER", "PYTHONDONTWRITEBYTECODE",
    "NODE_USE_ENV_PROXY", "GIT_TEST_ASSUME_DIFFERENT_OWNER",  # the last is the stand-in sudo's, not the session's
}


@dataclass(frozen=True)
class World:
    scratch: Path
    root: Path
    state: Path
    home: Path
    work: Path
    host: Host
    controller: Controller


def git(home, cwd, *args):
    result = subprocess.run(
        ("git", "-c", "user.name=proof", "-c", "user.email=proof@example.test", *args), cwd=cwd,
        env={"PATH": os.defpath, "HOME": str(home)}, capture_output=True, text=True, check=True,
    )
    return result.stdout.strip()


def commit(world, text):
    """Add a commit to the repository standing in for GitHub; return its sha."""
    (world.work / "file.txt").write_text(text)
    git(world.home, world.work, "add", "file.txt")
    git(world.home, world.work, "commit", "-m", text)
    git(world.home, world.work, "push", "origin", "main")
    return git(world.home, world.work, "rev-parse", "HEAD")


def make_world(scratch):
    github, home, work = scratch / "github", scratch / "home", scratch / "work"
    for folder in (home, work):
        folder.mkdir()
    (home / ".gitconfig").write_text(f'[url "{github}/"]\n\tinsteadOf = https://github.com/\n')
    git(home, scratch, "init", "--bare", "-b", "main", str(github / f"{GITHUB}.git"))
    git(home, work, "init", "-b", "main")
    git(home, work, "remote", "add", "origin", rundir.github_url(GITHUB))
    root, state, claude = scratch / "root", scratch / "root/state", scratch / "claude-config"
    for folder in (root, state, claude, root / "runs"):
        folder.mkdir(mode=0o700)
    host = Host(home=home, user="agent", claude_config=claude, path_prepend=(str(scratch / "tools"),))
    controller = Controller(home=home, gh_bin=scratch / "tools/gh", gh_config=scratch / "controller-gh", runs=root / "runs", agent=agent_in(scratch))
    return World(scratch, root, state, home, work, host, controller)


def install_stand_in(world, name, **config):
    """The stand-in executable: this file's code under a shebang for the installed Python, with its sidecar."""
    executable = world.scratch / name
    executable.write_text(f"#!{sys.executable}\n{STAND_IN.read_text()}")
    executable.chmod(0o700)
    (world.scratch / f"{name}.json").write_text(json.dumps({"recording": str(RECORDING), **config}))
    return executable


def session_of(root, host, controller, run, executable):
    """The runner of the stand-in executable, and the spec of one read-only session in the run."""
    return (SessionRunner(root, host, controller, executable),
            SessionSpec(run, "prompt", ORACLE_OUTPUT_SCHEMA, ORACLE_TOOLS, ROUTE, 200, DEADLINE_MS))


def helpers(env):
    """The values of the credential.helper entries in a git environment, in order."""
    count = int(env["GIT_CONFIG_COUNT"])
    return [env[f"GIT_CONFIG_VALUE_{index}"] for index in range(count) if env[f"GIT_CONFIG_KEY_{index}"] == "credential.helper"]


def check_environment(world, run, seen):
    env = seen["env"]
    require(set(env) == SESSION_KEYS, f"session environment keys differ: {sorted(set(env) ^ SESSION_KEYS)}")
    require(env["CLAUDE_CONFIG_DIR"] == str(world.host.claude_config), "CLAUDE_CONFIG_DIR is not the login directory")
    require(env["GH_CONFIG_DIR"] == str(run.gh) and not any(run.gh.iterdir()), "GH_CONFIG_DIR is not the empty directory")
    require(env["GIT_TERMINAL_PROMPT"] == "0", "git prompts were not disabled")
    require(env["GIT_CONFIG_KEY_0"] == "credential.helper" and env["GIT_CONFIG_VALUE_0"] == "", "helper not reset")
    require(helpers(env) == [""], f"the session has a credential helper beyond the reset: {helpers(env)}")
    tools = world.scratch / "tools"
    require(env["PATH"] == f"{tools}:{tools}:/usr/bin:/bin", "the session did not get the profile entry, the gh directory, then the system")
    # In this world both are one directory, so the order is checked with a gh binary somewhere else.
    other = world.scratch / "gh-elsewhere"
    path = session_env(world.host, run.gh, gh_bin=other / "gh")["PATH"]
    require(path == f"{tools}:{other}:/usr/bin:/bin", "PATH is not the profile entries, the gh directory, then the system")
    require(seen["cwd"] == str(run.repo), "the session did not run in the run directory's clone")


def check_clone(world, run, head):
    require(git(world.home, run.repo, "config", "--get", "remote.origin.url") == rundir.github_url(GITHUB), "origin is not GitHub")
    require(git(world.home, run.repo, "rev-parse", "HEAD") == head, "the clone is not at the asked commit")
    require(subprocess.run(("git", "symbolic-ref", "-q", "HEAD"), cwd=run.repo, capture_output=True).returncode == 1,
            "the clone is not detached")
    dot_git = run.repo / ".git"
    require(dot_git.is_dir() and not dot_git.is_symlink(), "the clone's .git is not a directory of its own")
    common = git(world.home, run.repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    require(common == str(dot_git), f"the clone's repository is not its own: {common}")
    require(not (run.repo / ".git/objects/info/alternates").exists(), "the clone borrows the controller's objects")
    linked = [path for path in (run.repo / ".git/objects").rglob("*") if path.is_file() and path.stat().st_nlink > 1]
    require(not linked, f"the clone hardlinks into the controller clone: {linked[:1]}")


def check_gone(world, run, seen):
    require(not run.path.exists(), "the run directory was left")
    require(not (world.state / f"oracle-process-{run.path.name}.json").exists(), "the process record was left")
    require(not group_alive(seen["pgid"]), "a process of the session's group is alive")


async def prove_phase(world, head):
    rundir.refresh_clone(world.root, world.controller, GITHUB)
    run = rundir.prepare(world.root, world.controller, GITHUB, "phase-1", head)
    seen_path = world.scratch / "seen-phase.json"
    executable = install_stand_in(world, "claude-phase", head=head, record=str(seen_path))
    sessions = []
    runner, spec = session_of(world.root, world.host, world.controller, run, executable)
    artifact = await runner.run(spec, world.state, sessions)
    require([session.usage.model for session in sessions] == [ROUTE.model], f"the phase recorded {sessions}")
    require(artifact.model == ROUTE.model and head.encode() in artifact.output
            and RECORDED_HEAD not in artifact.output, "the artifact is not the recording's answer at the head")
    seen = json.loads(seen_path.read_text())
    check_environment(world, run, seen)
    check_clone(world, run, head)
    await cleanup_phase(run, world.state, world.controller.agent)
    check_gone(world, run, seen)
    await cleanup_phase(run, world.state, world.controller.agent)
    await cleanup_phase(rundir.run_at(world.root, world.controller.runs, "never-made-1"), world.state, world.controller.agent)
    print("PASS one read-only phase: clone detached at the head, sharing nothing with the controller clone, exact "
          "environment with no token, artifact returned, then run directory and process group gone; cleanup then repeats, and succeeds for a run never made")


async def seen_by(path):
    async with asyncio.timeout(15):
        while not path.exists():
            await asyncio.sleep(0.02)
    return json.loads(path.read_text())


async def crash(world, request_id, head, *, freeze=False, **plant):
    """A worker that dies mid-phase: its stand-in holds, the worker is killed, the run is left behind.
    Frozen, its guardian is stopped first, so it cannot end the group when the worker dies: the group stays alive."""
    run = rundir.prepare(world.root, world.controller, GITHUB, request_id, head)
    seen_path = world.scratch / f"seen-{request_id}.json"
    executable = install_stand_in(world, f"claude-{request_id}", hold=True, record=str(seen_path), **plant)
    spec = world.scratch / f"{request_id}.spec.json"
    spec.write_text(json.dumps({
        "root": str(world.root), "state": str(world.state), "id": request_id, "executable": str(executable),
        "home": str(world.home), "claude": str(world.host.claude_config), "prepend": world.host.path_prepend,
        "gh_bin": str(world.controller.gh_bin), "gh_config": str(world.controller.gh_config),
        "runs": str(world.controller.runs),
    }))
    worker = subprocess.Popen((sys.executable, "-B", str(SCRIPT), "--worker", str(spec)), cwd=world.scratch,
                              env={"PATH": os.defpath, "HOME": str(world.home)}, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        seen = await seen_by(seen_path)
        if freeze:
            os.kill(seen["pgid"], signal.SIGSTOP)
        return run, seen
    finally:
        worker.kill()
        worker.wait(timeout=5)


async def prove_planted_link(world, head):
    outside = world.scratch / "outside.txt"
    outside.write_text("keep")
    run, seen = await crash(world, "planted-1", head, plant={"link": "planted", "target": str(outside)})
    require((run.repo / "planted").is_symlink(), "the stand-in did not plant its link")
    await cleanup_phase(run, world.state, world.controller.agent)
    require(outside.read_text() == "keep", "removing the run directory followed a symlink out of it")
    check_gone(world, run, seen)
    print("PASS a planted symlink and a TERM-ignoring process: run directory removed, link target intact, group gone")


async def prove_cleanup_waits_for_the_group(world, head):
    run, seen = await crash(world, "frozen-1", head, freeze=True)
    try:
        require(group_alive(seen["pgid"]), "the proof's group is not alive")
        try:  # a `sudo` that kills nothing, as when the agent user's group could not be signalled
            await cleanup_phase(run, world.state, replace(world.controller.agent, sudo=Path("/usr/bin/false")))
        except OracleCleanupError:
            pass
        else:
            raise AssertionError("cleanup succeeded while the recorded group was alive")
        require(run.path.exists(), "the run directory was removed before the group was proven gone")
    finally:
        os.kill(seen["pgid"], signal.SIGCONT)
    await cleanup_phase(run, world.state, world.controller.agent)
    check_gone(world, run, seen)
    print("PASS cleanup keeps the run directory while the recorded group is alive, then succeeds once it is gone")


async def prove_sweep(world, head):
    (world.root / "runs/.DS_Store").write_text("stray")
    kept = rundir.prepare(world.root, world.controller, GITHUB, "keep-1", head)
    run, seen = await crash(world, "crashed-1", head)
    await rundir.sweep(world.root, world.controller.runs, world.controller.agent, world.state, kept.path.name, 0)
    require(kept.path.exists(), "the sweep removed the run it was told to keep")
    check_gone(world, run, seen)
    print("PASS the sweep proves a crashed worker's group gone and removes its run, keeping the live one")
    bad = rundir.prepare(world.root, world.controller, GITHUB, "malformed-1", head)
    record = world.state / "oracle-process-malformed-1.json"
    record.write_text("{not json")
    record.chmod(0o600)
    try:
        await rundir.sweep(world.root, world.controller.runs, world.controller.agent, world.state, kept.path.name, 0)
    except OracleCleanupError as error:
        require(str(bad.path) in str(error), f"the refusal does not name the directory: {error}")
    else:
        raise AssertionError("the sweep removed a run whose process record is malformed")
    require(bad.path.exists() and record.exists(), "the refused run directory or its record was removed")
    print("PASS a leftover with a malformed process record is refused, named and kept; a stray plain file is ignored")


async def prove_late_writer(world, head):
    """A process still writing into the run directory while it is removed leaves the directory not empty at the last step:
    its note must stay, so the sweep removes it once the writer is gone, and never a directory with nothing pointing at it."""
    run = rundir.prepare(world.root, world.controller, GITHUB, "late-1", head)
    (run.path / "bulk").mkdir()
    for at in range(200):
        (run.path / "bulk" / f"f{at}").write_text("x")
    stop = threading.Event()

    def write():
        at = 0
        while not stop.is_set():
            (run.path / f"late{at}").write_text("x")
            at += 1

    writer = threading.Thread(target=write)
    writer.start()
    try:
        rundir.remove(run, world.controller.agent)
        require(not run.path.exists() or (world.root / "state" / "runs" / run.path.name).exists(),
                "a run directory the removal could not empty was left with no note")
    finally:
        stop.set()
        writer.join()
    await rundir.sweep(world.root, world.controller.runs, world.controller.agent, world.state, None, 0)
    require(not run.path.exists(), "the sweep left the run directory a late writer had filled")
    print("PASS a writer still filling the run directory at its removal leaves its note, and the sweep then removes it")


async def refused_sweep(world, runs, expect):
    try:
        await rundir.sweep(world.root, runs, world.controller.agent, world.state, None, 0)
    except rundir.RunDirError as error:
        require(expect in str(error), f"the refusal does not name {expect}: {error}")
    else:
        raise AssertionError(f"the sweep accepted {expect}")


async def prove_untrusted_runs(world, head):
    outside = world.scratch / "outside-runs"
    (outside / "leftover-1").mkdir(parents=True)
    linked = world.scratch / "runs-linked"
    linked.symlink_to(outside)
    await refused_sweep(world, linked, "runs-linked")
    require((outside / "leftover-1").is_dir(), "the sweep followed a symlinked runs directory")
    stray = rundir.prepare(world.root, world.controller, GITHUB, "stray-1", head)
    runs = world.controller.runs
    runs.chmod(0o755)
    try:
        await refused_sweep(world, runs, "runs")
        require(stray.path.exists(), "the sweep removed a run from a runs directory open to others")
    finally:
        runs.chmod(0o700)
    print("PASS a symlinked runs directory and a runs directory open to others are refused, nothing removed")


async def prove_repositories(world, head):
    fresh = world.scratch / "root-refused"
    fresh.mkdir(mode=0o700)
    for call in (lambda: rundir.refresh_clone(fresh, world.controller, "../a"),
                 lambda: rundir.prepare(fresh, world.controller, "../a", "bad-1", head)):
        try:
            call()
        except rundir.RunDirError:
            pass
        else:
            raise AssertionError("a refused repository was accepted")
    require(not any(fresh.iterdir()), "a refused repository still made a path")
    mine = rundir.refresh_clone(world.root, world.controller, GITHUB)
    git(world.home, mine, "remote", "set-url", "origin", rundir.github_url("other-owner/lattice"))
    try:
        rundir.refresh_clone(world.root, world.controller, GITHUB)
    except rundir.RunDirError as error:
        require("origin" in str(error), f"the refusal does not name the origin: {error}")
    else:
        raise AssertionError("a clone with another repository's origin was refreshed")
    git(world.home, mine, "remote", "set-url", "origin", rundir.github_url(GITHUB))
    print("PASS owner/name is validated before any path or git call; a clone with the wrong origin is refused")


def credential_fill(env, cwd):
    return subprocess.run(("git", "credential", "fill"), cwd=cwd, env=env, input="protocol=https\nhost=github.com\n\n",
                          capture_output=True, text=True)


def fill_credential(world):
    """git asks for a GitHub credential: the controller gets gh's, from a path with a space; the session gets none."""
    home, tools = world.scratch / "credential-home", world.scratch / "tools with space"
    for folder in (home, tools):
        folder.mkdir()
    (home / ".gitconfig").write_text('[credential]\n\thelper = "!f() { echo username=owner; echo password=owner-login; }; f"\n')
    gh = tools / "gh"
    gh.write_text('#!/bin/sh\n[ "$*" = "auth git-credential get" ] && printf "username=stand-in\\npassword=stand-in\\n"\n')
    gh.chmod(0o700)
    controller = Controller(home=home, gh_bin=gh, gh_config=world.scratch / "controller-gh", runs=world.controller.runs, agent=world.controller.agent)
    got = credential_fill(controller_env(controller), world.scratch)
    require("password=stand-in" in got.stdout and "owner" not in got.stdout,
            f"the controller did not get gh's credential, only: {got.stdout!r} {got.stderr!r}")
    session = {**git_config_env(), "HOME": str(home), "PATH": "/usr/bin:/bin", "GIT_TERMINAL_PROMPT": "0"}
    got = credential_fill(session, world.scratch)
    require(got.returncode != 0 and "password=" not in got.stdout, f"the session got a credential: {got.stdout!r}")


def refuse_ssh(env, home, canary):
    """Real git against a GitHub URL the home config rewrites to ssh, and against another host over ssh, with an ssh
    command that would leave the canary: git refuses the transport and never runs the command."""
    for url in ("https://github.com/example-owner/lattice.git", "ssh://git@example.test/example-owner/lattice.git"):
        got = subprocess.run(("git", "ls-remote", url), cwd=home, env={**env, "HOME": str(home)}, capture_output=True, text=True)
        require(got.returncode != 0 and "ssh" in got.stderr and "not allowed" in got.stderr,
                f"git did not refuse the ssh transport for {url}: {got.returncode} {got.stderr!r}")
        require(not canary.exists(), f"git started the ssh command for {url}")


def check_ssh_refused(world):
    home, canary = world.scratch / "ssh-home", world.scratch / "ssh-started"
    home.mkdir()
    (home / ".gitconfig").write_text(
        f'[url "ssh://git@github.com/"]\n\tinsteadOf = https://github.com/\n[core]\n\tsshCommand = touch {canary}; false\n')
    refuse_ssh(controller_env(Controller(home=home, gh_bin=world.scratch / "tools/gh", gh_config=world.scratch / "controller-gh", runs=world.controller.runs, agent=world.controller.agent)),
               home, canary)
    refuse_ssh({**git_config_env(), "PATH": "/usr/bin:/bin", "GIT_TERMINAL_PROMPT": "0"}, home, canary)


def check_fetch_launches_no_maintenance(world):
    """A default fetch would start `git maintenance run --auto --detach`, which escapes the process group."""
    clone = rundir.clone_path(world.root, GITHUB)
    trace = world.scratch / "fetch-trace.json"
    env = {**controller_env(world.controller), "GIT_TRACE2_EVENT": str(trace)}
    subprocess.run(("git", f"--git-dir={clone}", "fetch", "origin"), cwd=world.scratch, env=env, capture_output=True, check=True)
    require(trace.read_text() and "maintenance" not in trace.read_text(), "a fetch launched git maintenance")


def prove_controller_environment(world):
    env = controller_env(world.controller)
    require(env["GH_CONFIG_DIR"] == str(world.controller.gh_config) and env["PATH"] == "/usr/bin:/bin",
            "the controller environment is not its identity's directory and the system path")
    fill_credential(world)
    check_ssh_refused(world)
    check_fetch_launches_no_maintenance(world)
    print("PASS the controller git environment names its identity's directory; git credential fill gives the controller gh's "
          "credential (path with a space, owner helper reset) and the session none; git refuses the ssh transport in both, "
          "whether rewritten from a GitHub URL or direct, and never starts the owner's ssh command; a fetch launches no maintenance")


async def installed_proof(scratch):
    world = make_world(scratch)
    commit(world, "first")
    clone = rundir.refresh_clone(world.root, world.controller, GITHUB)
    head = commit(world, "second")
    rundir.refresh_clone(world.root, world.controller, GITHUB)
    require(rundir.base_head(clone, world.controller, "main") == head, "a refresh did not move the base head")
    prove_controller_environment(world)
    await prove_repositories(world, head)
    await prove_phase(world, head)
    await prove_planted_link(world, head)
    await prove_cleanup_waits_for_the_group(world, head)
    await prove_late_writer(world, head)
    await prove_sweep(world, head)
    await prove_untrusted_runs(world, head)


def prove_continuation(scratch):
    folder = scratch / "resume"
    folder.mkdir()
    world = worker_world.World(folder)
    root = worker_world.Root(world, "root", kind=None)
    codex = world.host / "codex"
    host = root.path / "host.json"
    host.write_text(json.dumps({**json.loads(host.read_text()), "codexBin": str(codex)}))
    codex.write_text(f"#!{sys.executable}\n" + r"""
import json, re, subprocess, sys
from pathlib import Path
session = "ad5f21b1-a303-4521-b38a-c2f5d68abecb"
memory = Path(__file__).with_name(session)
prompt = sys.stdin.read()
assert "/usr/bin/touch" not in prompt
if "resume" in sys.argv:
    assert session in sys.argv and memory.read_text() not in prompt
    answer = "" if Path(__file__).with_name("forget").exists() else memory.read_text()
    tracked = subprocess.check_output(["git", "ls-files"], text=True).strip()
    assert tracked in prompt
    Path(tracked).write_text("resumed")
else:
    memory.write_text(re.search(r"\b[a-f0-9]{32}\b", prompt)[0])
    answer = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
print(json.dumps({"type": "thread.started", "thread_id": session}))
print(json.dumps({"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": json.dumps({"answer": answer})}}))
print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 7, "cached_input_tokens": 0, "output_tokens": 3}}))
""")
    codex.chmod(0o700)
    command = [sys.executable, "-I", "-B", SCRIPT.parents[2] / "scripts/prove_continuation.py",
               "--root", root.path, "--repo", "lattice", "--provider", "codex", "--tools"]
    for forget in (False, True):
        if forget:
            (world.host / "forget").touch()
        result = subprocess.run(command, cwd=folder, env=root.env(), capture_output=True, text=True, timeout=60)
        require(result.returncode == int(forget) and (not forget or "did not recall" in result.stderr), result.stderr)
        require(not list(root.runs.iterdir()), "continuation left its scratch run behind")
    print("PASS two-process continuation edits the tracked file and rejects lost recall on the same native session")


def installed(scratch):
    require(Path(phase.__file__).is_relative_to(sys.prefix), "the runner did not come from the installed wheel")
    require(shutil.which("node", path=str(Path(sys.executable).parent)) is None, "a Node tool is on PATH")
    asyncio.run(installed_proof(scratch))
    prove_continuation(scratch)


def worker(spec):
    """The dying worker: run one phase and never finish it."""
    spec = json.loads(Path(spec).read_text())
    host = Host(home=Path(spec["home"]), user="agent", claude_config=Path(spec["claude"]), path_prepend=spec["prepend"])
    controller = Controller(Path(spec["home"]), Path(spec["gh_bin"]), Path(spec["gh_config"]), Path(spec["runs"]), agent_in(Path(spec["root"]).parent))
    root = Path(spec["root"])
    runner, session = session_of(root, host, controller, rundir.run_at(root, controller.runs, spec["id"]),
                                 Path(spec["executable"]))
    asyncio.run(runner.run(session, Path(spec["state"]), []))


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--installed":
        installed(Path(sys.argv[2]).resolve())
    elif len(sys.argv) == 3 and sys.argv[1] == "--worker":
        worker(sys.argv[2])
    else:
        uv = shutil.which("uv")
        require(uv is not None, "uv is required to build the wheel proof")
        with TemporaryDirectory(prefix="lattice-phase-") as directory:
            scratch = Path(directory).resolve()
            python = install_wheel(uv, scratch)
            env = {"PATH": os.defpath, "HOME": directory, "TMPDIR": directory}
            subprocess.run([python, "-B", SCRIPT, "--installed", scratch], cwd=scratch, env=env, check=True)
