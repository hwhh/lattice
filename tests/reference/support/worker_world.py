"""The scaffolding every worker proof shares: a local bare origin standing in for GitHub through an insteadOf entry in a
scratch home, the host's tools, one stand-in Claude whose sidecar each case sets, and a private root to run in."""

from contextlib import closing
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import subprocess
import sys
import threading

from http_oracle import require
from joserfc.jwk import RSAKey
from process_adapter import group_alive

from lattice.worker.journal import read_journal, update
from support.agent_host import host_keys
from support.fake_app import FakeApp

STAND_IN = Path(__file__).resolve().parent / "stand_in_claude.py"
IMPECCABLE = Path(__file__).resolve().parent / "fake_impeccable.py"
GITHUB = "example-owner/lattice"
QUESTION = "Which function opens the issue database?"
PROFILE = {  # the one member of the project file
    "github": GITHUB, "baseBranch": "main", "installCmd": "true", "gateCheck": "ci / gate",
    "reviewerCheck": "ci / review", "mainWorkflow": ".github/workflows/main.yml", "mainJob": "main",
    "pathPrepend": [],
}


def project_file(member=PROFILE, *, key="LAT", name="lattice"):
    """The project file of one member: {project, branchPrefix, members: {<name>: member}}."""
    return {"project": key, "branchPrefix": "work/", "members": {name: member}}


def amend_member(root, **fields):
    """Set fields of `lattice.json`'s one member, as an owner editing the private file would."""
    path = root.path / "repos/lattice.json"
    data = json.loads(path.read_text())
    data["members"]["lattice"].update(fields)
    path.write_text(json.dumps(data))
# GitHub refuses an App without the `workflows` permission any push that brings a workflow file in, with this message. A token's permissions are
# fixed when it is minted: git's environment (the hook inherits it on a local push) names the login it used, and only a token the stand-in minted
# with `workflows: write` (its name ends `_w`) is let through.
WORKFLOW_REFUSAL = """#!/bin/sh
grep -q 'oauth_token: "ghs_fake_[0-9]*_w"' "$GH_CONFIG_DIR/hosts.yml" 2>/dev/null && exit 0
while read old new ref; do
  [ "$new" = 0000000000000000000000000000000000000000 ] && continue
  path=$(git log --name-only --format= "$new" --not --all | grep '^\\.github/workflows/' | head -n 1)
  if [ -n "$path" ]; then
    echo "refusing to allow a GitHub App to create or update workflow \\`$path\\` without \\`workflows\\` permission" >&2
    exit 1
  fi
done
"""
# The files the real recording cites, long enough for every cited line.
SEEDED = {"src/server/db.ts": 360, "lattice/state/database.py": 30}
EXIT_USAGE = 4


def git(home, cwd, *args):
    result = subprocess.run(
        ("git", "-c", "user.name=proof", "-c", "user.email=proof@example.test", *args), cwd=cwd,
        env={"PATH": os.defpath, "HOME": str(home)}, capture_output=True, text=True, check=True,
    )
    return result.stdout.strip()


class World:
    """The origin standing in for GitHub, the host's tools and one stand-in Claude whose sidecar each case sets."""

    def __init__(self, scratch):
        self.scratch, self.home = scratch, scratch / "home"
        origin, work = scratch / f"github/{GITHUB}.git", scratch / "work"
        self.home.mkdir(mode=0o700)  # the owner's home, closed as the start-up check requires
        work.mkdir()
        self.instead_of = f'[url "{scratch / "github"}/"]\n\tinsteadOf = https://github.com/\n'
        (self.home / ".gitconfig").write_text(self.instead_of)
        git(self.home, scratch, "init", "--bare", "-b", "main", str(origin))
        git(self.home, work, "init", "-b", "main")
        git(self.home, work, "remote", "add", "origin", f"https://github.com/{GITHUB}.git")
        for name, lines in SEEDED.items():
            (work / name).parent.mkdir(parents=True, exist_ok=True)
            (work / name).write_text("".join(f"line {number}\n" for number in range(1, lines + 1)))
        (work / PROFILE["mainWorkflow"]).parent.mkdir(parents=True)  # the repo declares its CI: the base holds the main workflow
        (work / PROFILE["mainWorkflow"]).write_text("name: main\n")
        git(self.home, work, "add", ".")
        git(self.home, work, "commit", "-m", "seed")
        git(self.home, work, "push", "origin", "main")
        self.origin, self.head = origin, git(self.home, work, "rev-parse", "HEAD")
        self.folder = scratch / "folder"  # the shared project: a plain folder on the seeded commit, with no remote (a project on GitHub reaches `origin`)
        git(self.home, scratch, "clone", "-q", str(work), str(self.folder))
        git(self.home, self.folder, "remote", "remove", "origin")
        hook = origin / "hooks/pre-receive"
        hook.write_text(WORKFLOW_REFUSAL)
        hook.chmod(0o700)
        self.gh_calls = scratch / "gh-calls"
        self.host = scratch / "host"
        self.host.mkdir()
        self.claude, self.gh, self.impeccable = self.host / "claude", self.host / "gh", self.host / "impeccable"
        self.claude.write_text(f"#!{sys.executable}\n{STAND_IN.read_text()}")
        self.shut_gh()
        self.impeccable.write_text(f"#!{sys.executable}\n{IMPECCABLE.read_text()}")
        for tool in (self.claude, self.gh, self.impeccable):
            tool.chmod(0o700)
        (self.host / "controller-gh").mkdir()
        self.agent = host_keys(self.host)
        (Path(self.agent["agentHome"]) / ".gitconfig").write_text(self.instead_of)  # the agent's own, as the origin's stand-in for GitHub
        (Path(self.agent["agentHome"]) / ".claude").mkdir()
        self.seen = 0

    def shut_gh(self):
        """A folder project never reaches GitHub: every call to `gh` fails, and is recorded."""
        self.gh.write_text(f'#!/bin/sh\necho "$@" >> {self.gh_calls}\nexit 1\n')

    def open_gh(self):
        """The stand-in `gh` of a project on GitHub: every repository is open to this login. A test's own stand-in is kept."""
        if self.gh.read_text().endswith("exit 1\n"):
            self.gh.write_text(f'#!/bin/sh\necho "$@" >> {self.gh_calls}\ncase "$*" in *.archived*) echo "false true true";; esac\n')

    def stand_in(self, recording, **config):
        """The next stand-in runs replay this recording, record where they ran (named by return), and may hold."""
        self.seen += 1
        seen = self.scratch / f"seen-{self.seen}.json"
        sidecar = {"recording": str(recording), "head": self.head, "model": "claude-opus-5-5", "record": str(seen), **config}
        Path(f"{self.claude}.json").write_text(json.dumps(sidecar))
        return seen


class Root:
    """One private root with its own database, initialised, with one ask filed (a question unless told otherwise; none for
    kind None)."""

    def __init__(self, world, name, kind="question", text=QUESTION, *, github=False):
        self.world, self.path = world, world.scratch / name
        self.state = self.path / "state"
        (self.path / "repos").mkdir(parents=True)
        # Controller git reads only this HOME's .gitconfig: the same insteadOf as the host's, which a session may edit.
        self.state.mkdir(mode=0o700)
        (self.state / "controller-home").mkdir(mode=0o700)
        self.runs = world.scratch / f"{name}-runs"  # beside the root, as the owner places it: nothing may assume <root>/runs
        self.runs.mkdir(mode=0o700)
        (self.state / "controller-home/.gitconfig").write_text(world.instead_of)
        host = {
            "claudeBin": str(world.claude), "ghBin": str(world.gh), "impeccableBin": str(world.impeccable), "claudeConfigDir": str(Path(world.agent["agentHome"]) / ".claude"), **world.agent,
            "controllerGithubConfigDir": str(world.host / "controller-gh"),
            "runsDir": str(self.runs),
        }
        (self.path / "host.json").write_text(json.dumps(host))
        member = PROFILE if github else {"local": str(world.folder)}  # a test of the GitHub route names its project
        if github:
            world.open_gh()
        (self.path / "repos/lattice.json").write_text(json.dumps(project_file(member)))
        (self.path / "repos/lattice.json").chmod(0o600)
        self.path.chmod(0o700)
        require(self.run("init", "--repo", "lattice").returncode == 0, "init failed")
        self.identifier = self.run(kind, "--repo", "lattice", text).stdout.strip() if kind else None

    def enable_app(self, *, key_pem=None, mode=0o600, expires_in=(3600,), serves=None, fail_after=None, permissions=None):
        """Make the controller the GitHub App: a throwaway key as `app.pem` in the controller's gh dir (`key_pem` instead of it, at `mode`), a `githubApp` block
        in host.json and a stand-in for the App endpoint that accepts `serves` (default: the key's public half). Returns the stand-in; the caller closes it."""
        key = RSAKey.generate_key(2048)
        pem = key_pem or key.as_pem(private=True)
        app = FakeApp((serves or key).as_pem(private=False).decode(), 5973442, 77, expires_in, fail_after, permissions)
        directory = self.world.host / "controller-gh"
        (directory / "app.pem").write_bytes(pem)
        (directory / "app.pem").chmod(mode)
        host = json.loads((self.path / "host.json").read_text())
        block = {"appId": 5973442, "installationId": 77, "login": "hwhh-lattice[bot]", "apiUrl": app.url}
        (self.path / "host.json").write_text(json.dumps({**host, "githubApp": block}))
        return app

    @property
    def app_hosts(self):
        """Where the controller as the App keeps its minted login: its own home, not the owner's controller gh dir."""
        return self.state / "controller-home/app-gh/77/hosts.yml"

    def command(self, *argv):
        return [sys.executable, "-I", "-B", "-m", "lattice", "--root", str(self.path), *argv]

    def env(self):
        return {"PATH": str(Path(sys.executable).parent), "HOME": str(self.world.home), "TMPDIR": str(self.world.scratch)}

    def run(self, *argv, timeout=120):
        return subprocess.run(self.command(*argv), cwd=self.world.scratch, env=self.env(), stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=timeout)

    def run_printed(self, printed):
        """A command line the worker printed for the owner, run as printed through a shell's word splitting, from a directory with a decoy `lattice` package."""
        argv = shlex.split(printed)
        require(argv[:4] == [sys.executable, "-I", "-m", "lattice"], f"the command is {printed!r}")
        decoy = self.world.scratch / "decoy"
        (decoy / "lattice").mkdir(parents=True, exist_ok=True)
        (decoy / "lattice/__init__.py").write_text('raise SystemExit("decoy")\n')
        # Unchanged argv, from a directory holding another `lattice`: only `-I` keeps it off the import path.
        return subprocess.run(argv, cwd=decoy, env=self.env(), stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=120)

    def worker(self):
        return self.run("worker", "--repo", "lattice", "--until-idle")

    def ticks(self, count, stderr=None):
        """Start the worker and stop it right after its `count`th tick, before its wait: the words printed so far (its stderr to `stderr`)."""
        worker = subprocess.Popen(self.command("worker", "--repo", "lattice"), cwd=self.world.scratch, env=self.env(),
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=stderr, text=True)
        guard = threading.Timer(120, worker.kill)  # a worker that never prints must not hang the proof
        guard.start()
        try:
            return [line.strip() for line in (worker.stdout.readline() for _ in range(count))]
        finally:
            guard.cancel()
            worker.terminate()
            worker.wait(timeout=10)
            worker.stdout.close()
            # The kill can land in the next step's claim attempt, after it journaled its run and before the empty claim cleared it.
            # That run held no claim and ran nothing: left, the next worker's first line would be `recovered`, not its next tick.
            journal = self.journal()
            if "run" in journal and "token" not in journal["run"]:
                update(self.state / "journal.json", run=None)

    def show(self):
        return self.run("show", self.identifier).stdout

    def one_block(self):
        """The ask's plan may hold one block, so a build that cannot finish is not planned again into smaller parts: it closes."""
        with closing(sqlite3.connect(self.path / "db/lattice.sqlite")) as db, db:
            db.execute("UPDATE issues SET execution_settings = ? WHERE number = 1", (json.dumps({"maxBlocks": 1}),))

    def claims(self):
        """Each claim's (state, kind, code, end_reason), oldest first."""
        with closing(sqlite3.connect((self.path / "db/lattice.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute("SELECT state, kind, code, end_reason FROM claims ORDER BY claimed_at, rowid").fetchall()

    def journal(self):
        return read_journal(self.state / "journal.json")

    def require_clean(self, case, *seen_paths):
        kept = {path.stem for path in (self.state / "kept").glob("*.json")}  # a stopped build's, for its next run
        require({path.name for path in self.runs.iterdir()} <= kept, f"{case}: a run directory remains")
        require(not list(self.state.glob("oracle-process-*")), f"{case}: a process record remains")
        for path in seen_paths:
            require(not group_alive(json.loads(path.read_text())["pgid"]), f"{case}: a stand-in process is alive")


def require_exit(result, code, case):
    require(result.returncode == code, f"{case}: exit {result.returncode}, not {code}: {result.stdout} {result.stderr}")
    require("Traceback" not in result.stderr, f"{case}: a traceback: {result.stderr}")


def add_repo(world, root):
    """A second served repo, `other` (project OTH), on its own origin."""
    bare = world.scratch / "github/example-owner/other.git"
    git(world.home, world.scratch, "clone", "--bare", str(world.origin), str(bare))
    (root.path / "repos/other.json").write_text(json.dumps(project_file({**PROFILE, "github": "example-owner/other"}, key="OTH", name="other")))
    (root.path / "repos/other.json").chmod(0o600)
    require(root.run("init", "--repo", "other").returncode == 0, "slots: init other failed")


def require_no_import(proofs, gone):
    """After a removal recipe deleted the proof files named `gone` (stems), no proof file under `proofs` that is left imports one."""
    pattern = re.compile(rf"^\s*(?:from|import)\s+(?:{'|'.join(gone)})\b", re.MULTILINE)
    left = [path.name for path in sorted(proofs.rglob("*.py")) if path.stem not in gone and pattern.search(path.read_text())]
    require(not left, f"removed: the recipe leaves {left} importing a proof it deletes")
