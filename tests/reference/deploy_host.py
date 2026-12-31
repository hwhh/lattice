"""Prove `deploy` refuses before the swap when the new build cannot load the root's host.json, a project file or the profile the service selects, through the real entry point.

Only `uv` is a stand-in: its venv is a launcher for this proof's own Python, which has the code under test."""

import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from http_oracle import require

from lattice.cli.service import label_for, plist_for

UV = f"""#!{sys.executable}
import sys
from pathlib import Path

argv = sys.argv[1:]
match [part for part in argv if not part.startswith("-")][0]:
    case "export":
        Path(argv[argv.index("--output-file") + 1]).write_text("")
    case "build":
        wheels = Path(argv[argv.index("--out-dir") + 1])
        wheels.mkdir()
        broken = Path("unimportable")  # a commit holding it names the module the built environment cannot import
        (wheels / "lattice-0-py3-none-any.whl").write_text(broken.read_text() if broken.exists() else "")
    case "venv":
        python = Path(argv[-1]) / "bin/python"
        python.parent.mkdir(parents=True)
        python.write_text("#!/bin/sh\\nexec {sys.executable} -B \\"$@\\"\\n")
        python.chmod(0o700)
    case "pip" if "--no-deps" in argv and (module := Path(argv[-1]).read_text().strip()):
        python = Path(argv[argv.index("--python") + 1])
        python.write_text(f"#!{{sys.executable}}\\nimport sys\\nsys.modules[{{module!r}}] = None\\n"
                          "code, sys.argv = sys.argv[sys.argv.index('-c') + 1], ['-c', *sys.argv[sys.argv.index('-c') + 2:]]\\nexec(code)\\n")
"""


def git(*argv, cwd):
    subprocess.run(["git", *argv], cwd=cwd, check=True, capture_output=True)


def deploy(root, repository, tools):
    env = {**os.environ, "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}", "HOME": str(tools.parent / "home")}
    return subprocess.run([sys.executable, "-m", "lattice", "--root", root, "deploy", repository, "HEAD"],
                          env=env, capture_output=True, text=True, check=False)


def service_install(root, home):
    """`service install --repo` validates what the worker loads before it writes anything: a project of two members that deliver passes,
    and so does one that cannot deliver, which the worker serves for read-only work. With the plist already there, a passing install stops at "already has one"
    (or, off macOS, at "needs macOS") before launchctl, so the proof loads no job."""
    def install(name):
        return subprocess.run([sys.executable, "-m", "lattice", "--root", root, "service", "install", "--repo", name],
                              env={**os.environ, "HOME": str(home)}, capture_output=True, text=True, check=False)
    for name in ("bare", "duo"):
        result = install(name)
        require(result.returncode == 2 and "not served" not in result.stderr and ("already has one" in result.stderr or "needs macOS" in result.stderr),
                f"the project {name} must pass validation: {result.returncode} {result.stderr}")


def projects(scratch, root, repository, tools):
    """A project file or the service's selection the new build refuses stops the deploy; an empty repos folder does not."""
    (root / "repos").mkdir(mode=0o700)
    result = deploy(root, repository, tools)
    require(result.returncode == 0, f"an empty repos folder must deploy: {result.stderr}")
    before = os.readlink(root / "env/current")
    (repository / "file").write_text("z")
    git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-am", "e", cwd=repository)

    def profile(name, text):
        path = root / "repos" / f"{name}.json"
        path.write_text(text)
        path.chmod(0o600)
        return path

    broken = profile("broken", "{")
    result = deploy(root, repository, tools)
    require(result.returncode == 2 and "error: deploy:" in result.stderr and "broken" in result.stderr, f"a broken profile must refuse naming it: {result.returncode} {result.stderr}")
    require(os.readlink(root / "env/current") == before and not (root / "env/current.new").exists(), "a deploy refused for a profile must leave env/current unchanged")
    broken.unlink()

    member = {"local": "/x/lattice", "baseBranch": "main", "installCmd": "true", "pathPrepend": []}
    old_form = profile("lattice", json.dumps({**member, "branchPrefix": "w/", "project": "LAT"}))
    result = deploy(root, repository, tools)
    require(result.returncode == 2 and "lattice.json" in result.stderr and "members" in result.stderr, f"an old-form file must refuse naming it: {result.returncode} {result.stderr}")
    require(os.readlink(root / "env/current") == before, "a deploy refused for an old-form file must leave env/current unchanged")
    old_form.unlink()

    project = {"project": "LAT", "branchPrefix": "w/", "members": {"lattice": member}}
    profile("lattice", json.dumps(project))
    other = profile("other", json.dumps({**member, "github": "o/other", "branchPrefix": "w/", "project": "OTH"}))
    result = deploy(root, repository, tools)
    require(result.returncode == 2 and "other.json" in result.stderr, f"an old-form file beside a converted one must refuse naming it: {result.returncode} {result.stderr}")
    require(os.readlink(root / "env/current") == before, "a deploy refused for the file beside must leave env/current unchanged")
    other.unlink()

    two = {name: {**member, "local": f"/x/{name}"} for name in ("alpha", "beta")}
    profile("duo", json.dumps({"project": "DUO", "branchPrefix": "w/", "members": two}))
    bare = {name: {"local": f"/x/{name}", "baseBranch": "main"} for name in ("gamma", "delta")}
    profile("bare", json.dumps({"project": "BARE", "branchPrefix": "w/", "members": bare}))
    plist = scratch / "home/Library/LaunchAgents" / f"{label_for(root)}.plist"
    plist.parent.mkdir(parents=True)
    def select(name):
        plist.write_bytes(plistlib.dumps({"ProgramArguments": [str(root / "env/current/bin/python"), "-m", "lattice", "worker", "--repo", name, "--service"]}))
    select("missing")
    result = deploy(root, repository, tools)
    require(result.returncode == 2 and "missing" in result.stderr and os.readlink(root / "env/current") == before,
            f"a service selecting a missing project must refuse naming it and leave env/current unchanged: {result.returncode} {result.stderr}")
    # The worker serves every project, so the service selecting one that cannot deliver, or one of several members, deploys.
    for selected in ("bare", "duo"):
        select(selected)
        result = deploy(root, repository, tools)
        require(result.returncode == 0 and os.readlink(root / "env/current") != before, f"a service selecting {selected} must deploy: {result.returncode} {result.stderr}")
        before = os.readlink(root / "env/current")
        (repository / "file").write_text(selected)
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-am", selected, cwd=repository)
    service_install(root, scratch / "home")
    plist.unlink()
    result = deploy(root, repository, tools)
    require(result.returncode == 0 and os.readlink(root / "env/current") != before, f"with the faults removed it must activate: {result.stderr}")


def unimportable(root, repository, tools, host):
    """A build whose server or command line cannot be imported is refused: run through env/current, it could not even deploy the old one."""
    before = os.readlink(root / "env/current")
    (root / "host.json").write_text(json.dumps(host))
    for module in ("uvicorn", "lattice.cli.worker"):
        (repository / "unimportable").write_text(module)
        git("add", "unimportable", cwd=repository)
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "broken", cwd=repository)
        result = deploy(root, repository, tools)
        require(result.returncode == 2 and module in result.stderr and os.readlink(root / "env/current") == before,
                f"a build whose {module} cannot be imported must refuse: {result.returncode} {result.stderr}")
    git("rm", "-q", "unimportable", cwd=repository)
    git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "fixed", cwd=repository)


def upgrade(new_root, repository, tools, good):
    root = new_root("no-host", None)
    result = deploy(root, repository, tools)
    require(result.returncode == 0 and (root / "env/current").is_symlink(), f"no host.json must deploy: {result.stderr}")

    legacy = good | {"agentUser": "old", "agentHome": "/old", "sudoBin": "/old/sudo", "claudeConfigDir": "/old/.claude"}
    root = new_root("legacy", legacy)
    result = deploy(root, repository, tools)
    require(result.returncode == 0 and (root / "runs").is_dir(), "a legacy host must deploy with owner-private runs")
    require(json.loads((root / "host.json").read_bytes()) == legacy, "deploy rewrote host settings")
    profiles = {"CLAUDE_CONFIG_DIR": str(root / "claude"), "CODEX_HOME": str(root / "codex"), "GH_CONFIG_DIR": str(root / "gh")}
    with patch.dict(os.environ, profiles | {"GH_TOKEN": "test-only"}):
        env = plist_for(root, None)["EnvironmentVariables"]
    require(profiles.items() <= env.items() and env["PATH"] == os.environ["PATH"], "service lost PATH or owner profiles")
    require(env.keys() <= {"HOME", "PATH", "USER", *profiles}, "service copied unrelated environment")


def main():
    with TemporaryDirectory() as raw:
        scratch = Path(raw).resolve()
        tools, repository, config = scratch / "tools", scratch / "repository", scratch / "config"
        for folder in (tools, repository, config, scratch / "home"):
            folder.mkdir()
        runs = scratch / "runs"
        runs.mkdir(mode=0o700)
        uv = tools / "uv"
        uv.write_text(UV)
        uv.chmod(0o700)
        (repository / "file").write_text("x")
        git("init", "-q", cwd=repository)
        git("add", "file", cwd=repository)
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "c", cwd=repository)
        good = {"claudeBin": str(uv), "ghBin": str(uv),
                "controllerGithubConfigDir": str(config), "runsDir": str(runs)}

        def new_root(name, host):
            root = scratch / name
            root.mkdir(mode=0o700)
            if host is not None:
                (root / "host.json").write_text(json.dumps(host))
            return root

        upgrade(new_root, repository, tools, good)
        root = new_root("valid", good)
        result = deploy(root, repository, tools)
        require(result.returncode == 0 and (root / "env/current").is_symlink(), f"a loadable host.json must deploy: {result.stderr}")
        before = os.readlink(root / "env/current")

        (root / "host.json").write_text(json.dumps(good | {"bogus": 1}))
        (repository / "file").write_text("y")
        git("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "-am", "d", cwd=repository)
        result = deploy(root, repository, tools)
        require(result.returncode != 0 and "bogus" in result.stderr, f"an unknown key must refuse naming it: {result.returncode} {result.stderr}")
        require(os.readlink(root / "env/current") == before, "a refused deploy must leave env/current unchanged")
        require(not (root / "env/current.new").exists(), "a refused deploy must leave no staged link")

        unimportable(root, repository, tools, good)

        for key in ("mixedAsk", "decide", "pm", "audit"):  # keys this build removed, one at a time: the error line is capped
            (root / "host.json").write_text(json.dumps(good | {key: True}))
            result = deploy(root, repository, tools)
            require(result.returncode != 0 and f"host.json: {key}" in result.stderr, f"a removed key must refuse naming it: {result.returncode} {result.stderr}")
            require(os.readlink(root / "env/current") == before, "a deploy refused for a removed key must leave env/current unchanged")

        app = {"appId": 5973442, "installationId": 77, "login": "hwhh-lattice[bot]"}
        # not an App login, a string id, an unknown key, plain http off loopback
        for bad in (app | {"login": "hwhh-lattice"}, app | {"appId": "5973442"}, app | {"key": "x"}, app | {"apiUrl": "http://api.example.com"}):
            (root / "host.json").write_text(json.dumps(good | {"githubApp": bad}))
            result = deploy(root, repository, tools)
            require(result.returncode != 0 and "githubApp" in result.stderr, f"a bad githubApp block must refuse naming it: {result.returncode} {result.stderr}")
            require(os.readlink(root / "env/current") == before, "a deploy refused for a githubApp block must leave env/current unchanged")
        (root / "host.json").write_text(json.dumps(good | {"githubApp": app}))
        result = deploy(root, repository, tools)
        require(result.returncode == 0, f"a good githubApp block must deploy: {result.stderr}")

        projects(scratch, new_root("projects", good), repository, tools)

        root = new_root("first-bad", good | {"bogus": 1})
        result = deploy(root, repository, tools)
        require(result.returncode != 0 and not (root / "env/current").exists(), "a refused first deploy must create no env/current")


if __name__ == "__main__":
    main()
