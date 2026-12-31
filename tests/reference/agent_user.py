"""Prove installed workers launch as their owner on a current and a legacy host."""

import json
import os
from pathlib import Path
from shlex import quote
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from http_oracle import require
from support.project_http import install_wheel
from worker_build import FIRST, INFRA, OPENED, case
from support.worker_world import require_exit

from lattice.cli import worker
from lattice.cli.host import load_host


def prove_launch(scratch, legacy):
    name = "upgrade" if legacy else "native"
    home = scratch / name / "home"
    observe = f'test "$(id -u)" = {os.geteuid()} && test "$HOME" = {quote(str(home))} && test -z "$GH_CONFIG_DIR" && git config --get user.name | grep -qx Owner'
    world, root = case(scratch, name, [{"commands": FIRST, "output": OPENED, "observe": observe}, {"output": INFRA, "observe": observe}])
    home.chmod(0o750)
    with (home / ".gitconfig").open("a") as config:
        config.write("[user]\nname = Owner\n")
    path = root.path / "host.json"
    if legacy:
        data = json.loads(path.read_bytes())
        data.update(agentUser="retired", agentHome="/retired", sudoBin="/retired/sudo", claudeConfigDir="/retired/.claude", providerProbe=True)
        path.write_text(json.dumps(data))
        (root.runs / "retained").write_text("keep")
    before = path.read_bytes()
    host = load_host(root.path)
    require(host.providerProbe == legacy and host.controllerGithubConfigDir == str(world.host / "controller-gh"), "host settings lost")
    runs = root.path / "runs" if legacy else root.runs
    require(Path(host.runsDir) == runs and runs.stat().st_mode & 0o777 == 0o700, "wrong run location or mode")
    lat = root.identifier
    require(root.ticks(3) == [f"advance {lat} plan", f"advance {lat} build", f"retry {lat} verify"], "the worker did not scope, build and verify")
    require(path.read_bytes() == before and (not legacy or (root.runs / "retained").read_text() == "keep"), "upgrade rewrote the host or old run")
    print(f"PASS {name} worker uses the owner's HOME and Git config without controller settings")


def prove_refused(scratch):
    world, root = case(scratch, "refused", [{"commands": FIRST, "output": OPENED}])
    root.runs.chmod(0o500)
    done = root.worker()
    require_exit(done, 2, "read-only runs directory")
    require("runsDir" in done.stderr and not root.claims() and not Path(f"{world.claude}.argv-1").exists(), "bad run storage allowed a claim")
    if sys.platform == "darwin":
        root.runs.chmod(0o700)
        subprocess.run(["/bin/chmod", "+a", "everyone deny add_subdirectory", root.runs], check=True)
        require(root.runs.stat().st_mode & 0o777 == 0o700, "the ACL changed the directory mode")
        done = root.worker()
        require_exit(done, 2, "creation denied by ACL")
        require("runsDir" in done.stderr and not root.claims(), "the worker claimed before checking run creation")
    print("PASS the worker refuses read-only run storage before claiming")


def prove_unremovable_run(scratch):
    if sys.platform != "darwin":
        return
    _, root = case(scratch, "unremovable", [{"commands": FIRST, "output": OPENED}])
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
        require("pm-1" in done.stderr and "kept" in done.stderr and run.exists() and note.exists(), "unremovable run lost")
    finally:
        if run.exists():
            subprocess.run(["/usr/bin/chflags", "-R", "nouchg", str(run)], check=False)


def main(scratch):
    require(Path(worker.__file__).is_relative_to(sys.prefix), "not the installed wheel")
    prove_refused(scratch)
    prove_launch(scratch, legacy=False)
    prove_launch(scratch, legacy=True)
    prove_unremovable_run(scratch)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--installed":
        main(Path(sys.argv[2]))
    else:
        uv = shutil.which("uv")
        require(uv is not None, "uv is required to build the wheel proof")
        with TemporaryDirectory(prefix="lattice-owner-") as directory:
            scratch = Path(directory).resolve()
            python = install_wheel(uv, scratch)
            env = {"PATH": os.defpath, "HOME": directory, "TMPDIR": directory}
            subprocess.run([python, "-B", Path(__file__).resolve(), "--installed", scratch], cwd=scratch, env=env, check=True)
