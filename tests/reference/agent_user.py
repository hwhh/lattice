"""Prove every agent CLI the worker starts runs as the agent user, through the real worker and `provider check` entry points, with a
stand-in `sudo` that records each call and runs the command as this same user. A build, a verify and a provider check launch only through
`<sudo> -n -u <agentUser> -- /usr/bin/env -i ...`, with the agent's own HOME and logins and nothing of the owner's home; a finished
session's group is killed as the agent user; and a host that cannot separate the agent from the owner is refused before any session."""

import json
import os
from pathlib import Path
import pwd
from shlex import quote
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from http_oracle import require
from provider_check import check, make_root
from support.agent_host import USER, lets_owner_in, sudo_calls
from support.project_http import install_wheel
from worker_build import FIRST, INFRA, OPENED, case
from support.worker_world import require_exit

from lattice.worker import agent_user
from lattice.worker.agent_user import AgentUser, agent_problem

ENV = ["/usr/bin/env", "-i"]


def is_runs_probe(args):
    return args[9:10] == ["runs-dir-preflight"]


def launches(calls):
    """The provider CLI launches among `calls`: (env, argv after the shell script) of each."""
    found = []
    for args in calls:
        require(args[:3] == ["-n", "-u", USER], f"a call not as {USER}: {args}")
        if args[3] == "--" and not is_runs_probe(args):
            require(args[4:6] == ENV and "/bin/sh" in args[6:], f"a launch is not `-- env -i ... /bin/sh`: {args}")
            split = args.index("/bin/sh")
            found.append(({key: value for key, _, value in (pair.partition("=") for pair in args[6:split])}, args[split + 4:]))
    return found


def require_agent_only(calls, owner_home, agent_home, runs, case_name):
    """Each launch has HOME and the login folders it names under the agent's home (HOME may instead be a folder in the run, as Antigravity's is), and no argument names the owner's home."""
    for args in calls:
        require(not any(str(owner_home) in word for word in args), f"{case_name}: the owner's home is in a call: {args}")
    for env, _ in launches(calls):
        for key in ("CLAUDE_CONFIG_DIR", "CODEX_HOME"):
            if key in env:
                require(Path(env[key]).is_relative_to(agent_home), f"{case_name}: {key} is {env[key]}, not under {agent_home}")
        require(Path(env["HOME"]).is_relative_to(agent_home) or Path(env["HOME"]).is_relative_to(runs), f"{case_name}: a launch has no HOME under {agent_home} or {runs}: {env}")


def prove_build_and_verify(scratch):
    world, root = case(scratch, "launch", [{"commands": FIRST, "output": OPENED, "observe": "test -f .git && git rev-parse HEAD >/dev/null && git var GIT_AUTHOR_IDENT | grep -q '^Lattice <lattice@localhost> '"}, {"output": INFRA}])
    lat = root.identifier
    require(root.ticks(3) == [f"advance {lat} plan", f"advance {lat} build", f"retry {lat} verify"], "the worker did not scope, build and verify")
    calls = sudo_calls(world.host)
    probes = [args for args in calls if is_runs_probe(args)]
    require(len(probes) == 1 and probes[0][3:8] == ["--", *ENV, "/bin/sh", "-c"] and Path(probes[0][-1]).parent == root.runs,
            "worker startup did not check its runsDir through a stripped agent launch")
    found = launches(calls)
    require(len(found) >= 3, f"the scope, build and verify made {len(found)} launches: {calls}")
    require_agent_only(calls, world.home, Path(world.agent["agentHome"]), root.runs, "build")
    kills = [args for args in calls if args[3] == "/bin/kill"]
    require(kills and all(args[4:6] == ["-KILL", "--"] and args[6].startswith("-") and args[6][1:].isdigit() for args in kills), f"no group was killed through sudo: {calls}")
    require(Path(f"{world.claude}.argv-1").exists(), "the stand-in Claude never ran")
    print("PASS a build and a verify launch only as the agent user through `sudo -n -u ... -- /usr/bin/env -i`, with HOME and the logins under "
          "the agent's home, no owner-home path, git commits as Lattice and not as the Mac's host name, and each session's group is killed as the agent user")


def prove_provider_check(scratch):
    root = make_root(scratch, "check")
    host = root / "host"
    done = check(scratch, root)
    require_exit(done, 0, "provider check")
    calls = sudo_calls(host)
    found = launches(calls)
    require(found, "the provider check launched nothing")
    require_agent_only(calls, scratch / "home", host / "agent-home", scratch / "check-runs", "provider check")
    require(any("CODEX_HOME" in env for env, _ in found) and any("CLAUDE_CONFIG_DIR" in env for env, _ in found), "the check did not reach both Codex and Claude")
    print("PASS `provider check` launches every provider CLI as the agent user, with HOME and the logins under the agent's home")


def refused(scratch, name, change, words):
    """A worker started after `change(world, root)` is refused with exit 2 naming `words`, and no session or `sudo` call ran."""
    world, root = case(scratch, name, [{"commands": FIRST, "output": OPENED}])
    change(world, root)
    done = root.worker()
    require(done.returncode == 2 and words in done.stderr and "Traceback" not in done.stderr, f"{name}: exit {done.returncode}, stderr {done.stderr!r}")
    require(not Path(f"{world.claude}.argv-1").exists() and not sudo_calls(world.host), f"{name}: a session started")


def agent_name(name):
    def change(world, root):
        host = json.loads((root.path / "host.json").read_text())
        (root.path / "host.json").write_text(json.dumps({**host, "agentUser": name}))
    return change


def add_acl(world, root):
    subprocess.run(["/bin/chmod", "+a", f"user:{USER} allow read", str(world.home)], check=True)


def prove_bad_hosts(scratch):
    refused(scratch, "home-0750", lambda world, root: world.home.chmod(0o750), "0750")
    print("PASS an owner home of mode 0750 is refused naming the mode, before any session")
    if sys.platform == "darwin":
        refused(scratch, "home-acl", add_acl, "ACL")
        print("PASS an owner home with an ACL entry is refused, before any session")
    else:
        print("SKIP an owner home with an ACL entry: only macOS lists ACLs in `ls -l`")
    refused(scratch, "no-user", agent_name("lattice-no-such-user"), "no user named lattice-no-such-user")
    refused(scratch, "user-is-owner", agent_name(pwd.getpwuid(os.geteuid()).pw_name), "is you")
    refused(scratch, "user-is-root", agent_name("root"), "is root")
    print("PASS an agentUser that does not exist, is the owner, or is root is refused naming the problem, before any session")


def prove_runs_refused(scratch):
    world, root = case(scratch, "runs-refused", [{"commands": FIRST, "output": OPENED}])
    journal = root.state / "journal.json"
    pending = b'{"infraStreak":0,"run":{"requestId":"pending-start","stage":"plan","repo":"lattice"}}\n'
    journal.write_bytes(pending)
    host_file = root.path / "host.json"
    host = json.loads(host_file.read_text())
    sudo = world.host / "refuse-runs-sudo"
    sudo.write_text(f'#!/bin/sh\n[ "${{10}}" = runs-dir-preflight ] && exit 1\nexec {quote(host["sudoBin"])} "$@"\n')
    sudo.chmod(0o700)
    host_file.write_text(json.dumps({**host, "sudoBin": str(sudo)}))

    done = root.worker()
    require_exit(done, 2, "runs access refused")
    require("runsDir" in done.stderr, f"runs access refused without a runsDir diagnostic: {done.stderr!r}")
    require(not root.claims() and not sudo_calls(world.host), "a failed startup probe reached claims or provider sessions")
    require(journal.read_bytes() == pending and not list(root.runs.iterdir()), "the startup probe changed recovery state or left a canary")
    print("PASS an agent that cannot use runsDir is refused before recovery, claims or provider sessions")


def prove_unremovable_run(scratch):
    """A leftover PM run a hostile session made undeletable (`uchg` on a nested folder: the owner's chmod is refused, as for a folder of
    another user) is removed when the agent user can open it up, else reported and kept with its note by the worker's start-up sweep, and the worker carries on to its ticks (a stop code 0, 3 or 4, never a crash)."""
    if sys.platform != "darwin":
        print("SKIP the unremovable-run case: chflags is macOS only")
        return
    for name in ("unremovable", "agent-made"):
        leftover(scratch, name, opened=name == "agent-made")
    print("PASS a run the owner cannot remove is removed by the start-up sweep once the agent user opens it up, else reported and kept with "
          "its note, and the worker carries on")


def leftover(scratch, name, opened):
    world, root = case(scratch, name, [{"commands": FIRST, "output": OPENED}])
    if opened:
        lets_owner_in(root.path)
    run = root.runs / "pm-1"
    (run / "repo/deep").mkdir(parents=True)
    (run / "repo/deep/file").write_text("x")
    info = run.lstat()
    note = root.path / "state/runs/pm-1"
    note.parent.mkdir(parents=True, exist_ok=True)
    note.write_text(f"{info.st_dev}:{info.st_ino}")
    subprocess.run(["/usr/bin/chflags", "uchg", str(run / "repo/deep")], check=True)
    try:
        done = root.worker()
        require(done.returncode in (0, 3, 4) and "Traceback" not in done.stderr, f"the worker exited {done.returncode}: {done.stderr[-300:]!r}")
        require(("pm-1" in done.stderr and "kept" in done.stderr) is not opened, f"{name}: reported wrongly: {done.stderr!r}")
        require([run.exists(), note.exists()] == [not opened] * 2, f"{name}: the run or its note was handled wrongly")
    finally:
        if run.exists():
            subprocess.run(["/usr/bin/chflags", "-R", "nouchg", str(run)], check=False)


def prove_acl_listing_unreadable(scratch):
    """No `ls -lde` listing is no ACL proof: a failed or empty listing refuses the home."""
    if sys.platform != "darwin":
        print("SKIP a home whose ACL listing failed: only macOS lists ACLs")
        return
    home = scratch / "acl-home"
    home.mkdir(mode=0o700)
    for returncode, stdout in ((1, ""), (0, "")):
        with patch("lattice.worker.agent_user.Path.home", return_value=home), patch(
            "lattice.worker.agent_user.subprocess.run", return_value=subprocess.CompletedProcess([], returncode, stdout, "")
        ):
            problem = agent_problem(AgentUser(USER, Path("/"), Path("/usr/bin/sudo")))
        require(problem is not None and "ACL" in problem, f"an ACL listing of exit {returncode} and {stdout!r} passed: {problem}")
    print("PASS a home whose ACL listing failed or is empty is refused")


def main(scratch):
    require(Path(agent_user.__file__).is_relative_to(sys.prefix), "not the installed wheel")
    prove_runs_refused(scratch)
    prove_build_and_verify(scratch)
    prove_provider_check(scratch)
    prove_bad_hosts(scratch)
    prove_acl_listing_unreadable(scratch)
    prove_unremovable_run(scratch)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--installed":
        main(Path(sys.argv[2]))
    else:
        uv = shutil.which("uv")
        require(uv is not None, "uv is required to build the wheel proof")
        with TemporaryDirectory(prefix="lattice-agent-user-") as directory:
            scratch = Path(directory).resolve()
            python = install_wheel(uv, scratch)
            env = {"PATH": os.defpath, "HOME": directory, "TMPDIR": directory}
            subprocess.run([python, "-B", Path(__file__).resolve(), "--installed", scratch], cwd=scratch, env=env, check=True)
