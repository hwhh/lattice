"""A read-only run holds a plain clone of every member, deliverable or not, detached at its commit, driven through the real
ScopeStage and ReadOnlySession with a stand-in claude that records what the controller left around it at launch. A project of
one member keeps its plain checkout, commit and goal shape; a project of several gets one clone per member at run.repo/<key>, a
composite head over the members' commits, a goal per member origin that has a profile, and a note of each member that is read only.
Each `.git` is a directory of its own, and cleanup leaves no run. Faked: the claude and gh binaries."""

import asyncio
from functools import partial
from hashlib import sha256
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import tomllib

from http_oracle import require
from support.agent_host import agent_in
from support import stand_in_session
from support.worker_world import GITHUB, PROFILE, Root, World, git
from worker_scope import SCOPE, SCOPE_MODEL

from lattice.runner import rundir
from lattice.runner.phase import SessionRunner, SessionSpec
from lattice.runner.session import Controller, Host
from lattice.stages.outcome import Advance
from lattice.stages.readonly import ReadOnlySession, member_targets, placeholder_attempt, solo
from lattice.stages.scope import ScopeStage
from lattice.worker.project import load_projects
from lattice.worker.routing import Route
from lattice.worker.scope import SCOPE_TOOLS, scope_transport_schema
from lattice.worker.skills import require_pinned_skills

GOAL = "lattice/state/database.py"  # a regular file at every head the world makes
OTHER = "example-owner/other"
DOCS = "example-owner/docs"
SCHEMA = {"type": "object", "properties": {"status": {"type": "string"}}, "required": ["status"], "additionalProperties": False}
LOOK = """{ for g in .git api/.git web/.git docs/.git; do
  if [ -f $g ]; then echo "$g file $(cat $g)"; elif [ -d $g ]; then echo "$g dir"; else echo "$g none"; fi; done
  for k in api web docs; do [ -e $k/.git ] && echo "$k head $(git -C $k rev-parse HEAD)"; done; true; } > %s"""


class Fixture:
    """One root and world with two served members and a read-only third, the controller and the runner whose claude is the stand-in
    session. The members are plain folders; with `github` they are repositories on GitHub (c5e deletes that half with the route)."""

    def __init__(self, scratch, github=False):
        self.scratch, self.github = scratch, github
        self.world = World(scratch)
        self.world.claude.write_text(f"#!{sys.executable}\n{Path(stand_in_session.__file__).read_text()}")
        self.root = Root(self.world, "root", None, github=github)
        self.primary, self.other, self.docs = (GITHUB, OTHER, DOCS) if github else (str(self.world.folder), str(scratch / "other"), str(scratch / "docs"))
        self.second = self.add_origin() if github else self.add_folders()
        if github:
            self.add_docs()
        self.controller = Controller(self.root.state / "controller-home", self.world.gh, self.world.host / "controller-gh", self.root.runs, agent_in(self.world.host), protected=())
        host = Host(self.world.home, "agent", self.world.host / "claude-config", ())
        require_pinned_skills()
        self.runner = SessionRunner(self.root.path, host, self.controller, self.world.claude,
                                    codex_bin=self.touch("codex"))
        self.solo = self.project("solo", "SOL", {"lattice": self.member(self.primary)})
        read_only = {"github": DOCS, "gateCheck": "docs / gate"} if github else {"local": self.docs}  # a gate it names only in part, or an install it names not at all
        self.duo = self.project("duo", "DUO", {
            "api": self.member(self.primary), "web": self.member(self.other), "docs": {**read_only, "baseBranch": "main", "goalFile": GOAL},
        })
        self.seen = 0

    def touch(self, name):
        path = self.world.host / name
        path.touch()
        return path

    def add_origin(self):
        """A second repo that has one commit more than the first, so the members' heads differ."""
        world = self.world
        bare, work = world.scratch / f"github/{OTHER}.git", world.scratch / "work-other"
        git(world.home, world.scratch, "clone", "--bare", str(world.origin), str(bare))
        git(world.home, world.scratch, "clone", str(bare), str(work))
        (work / "extra.txt").write_text("extra\n")
        git(world.home, work, "add", ".")
        git(world.home, work, "commit", "-m", "extra")
        git(world.home, work, "push", "origin", "main")
        return git(world.home, work, "rev-parse", "HEAD")

    def add_docs(self):
        """A third repo at the world's head, which the duo project names only part of the gate of."""
        world = self.world
        git(world.home, world.scratch, "clone", "--bare", str(world.origin), str(world.scratch / f"github/{DOCS}.git"))

    def add_folders(self):
        """A second folder with one commit more than the first, so the members' heads differ, and a third at the first's commit."""
        world = self.world
        git(world.home, world.scratch, "clone", "-q", str(world.folder), self.docs)
        git(world.home, world.scratch, "clone", "-q", str(world.folder), self.other)
        (Path(self.other) / "extra.txt").write_text("extra\n")
        git(world.home, Path(self.other), "add", ".")
        git(world.home, Path(self.other), "commit", "-m", "extra")
        return git(world.home, Path(self.other), "rev-parse", "HEAD")

    def member(self, origin):
        return {**PROFILE, "github": origin, "goalFile": GOAL} if self.github else {"local": origin, "goalFile": GOAL}

    def project(self, name, key, members):
        folder = self.scratch / f"projects-{name}"
        folder.mkdir()
        (folder / f"{name}.json").write_text(json.dumps({"project": key, "branchPrefix": "work/", "members": members}))
        (folder / f"{name}.json").chmod(0o600)
        (project,) = load_projects(folder)
        return project

    def stage(self, targets, read_only=()):
        session = ReadOnlySession(root=self.root.path, controller=self.controller, runner=self.runner, targets=targets, role="scope",
                                  difficulty="high", tools=SCOPE_TOOLS, schema=scope_transport_schema(), read_only=read_only)
        return ScopeStage(session, "protocol", None, "lattice")

    def script(self, output=SCOPE):
        """The next stand-in launch answers with a scope (a change unless `output` says otherwise) and records what it saw in `seen-<n>.txt`."""
        self.seen += 1
        record = self.scratch / f"look-{self.seen}.txt"
        Path(f"{self.world.claude}.taken").unlink(missing_ok=True)
        entry = {"model": SCOPE_MODEL, "effort": "high", "tools": list(SCOPE_TOOLS), "output": output, "observe": LOOK % record}
        Path(f"{self.world.claude}.json").write_text(json.dumps({"sessions": [entry]}))
        return record



def looked(record):
    """What the stand-in saw: {path: ("file", gitdir) | ("dir",) | ("none",) | head sha}."""
    seen = {}
    for line in record.read_text().splitlines():
        path, kind, *rest = line.split(" ", 2)
        seen[path] = (kind, *rest) if kind != "head" else rest[0]
    return seen


async def scoped(fixture, stage, name):
    """The stage's run on a claim of its own; the tick's cleanup is the caller's."""
    attempt = placeholder_attempt(fixture.root.state, name)
    outcome = await stage.run(attempt)
    return attempt, outcome


def prove_solo(fixture):
    world = fixture.world
    record = fixture.script()
    stage = fixture.stage(solo(fixture.solo.served, goal=True))
    attempt, outcome = asyncio.run(scoped(fixture, stage, "solo-1"))
    require(isinstance(outcome, Advance) and outcome.next_stage == "build", f"the solo scope did not advance: {outcome}")
    seen = looked(record)
    require(seen[".git"] == ("dir",), f"the solo run's .git is {seen['.git']}")
    require(rundir.run_at(fixture.root.path, fixture.controller.runs, attempt.request_id).path.parent == fixture.root.runs, "the run is not under runsDir")
    result = outcome.result
    require(result["head"] == world.head and "heads" not in result, f"the solo head was {result['head']}, heads {result.get('heads')}")
    require(result["projectGoal"] == {"path": GOAL, "commit": world.head, "available": True}, f"projectGoal {result['projectGoal']}")
    require([path.name for path in fixture.root.runs.iterdir()] == [attempt.request_id], "the solo run is not the one run under runsDir")
    asyncio.run(stage.cleanup(fixture.root.state, attempt.request_id))
    require(not list(fixture.root.runs.iterdir()), "a run outlived its cleanup")
    print("PASS a project of one member: a run under runsDir whose .git is a directory, the head is the plain commit, projectGoal "
          "keeps its shape, and cleanup removes the run")


def prove_duo(fixture):
    world = fixture.world
    record = fixture.script({**SCOPE, "kind": "question", "done_when": []})  # a change in a multi-member project goes to the planner, which this proof does not run
    targets, read_only = member_targets(fixture.duo, goal=True)
    require([target.key for target in targets] == ["api", "web", "docs"] and targets[2].goal_file == GOAL
            and len(read_only) == 1 and read_only[0].startswith("docs: missing "), f"member_targets gave {targets} and {read_only}")
    stage = fixture.stage(targets, read_only)
    attempt, outcome = asyncio.run(scoped(fixture, stage, "duo-1"))
    require(isinstance(outcome, Advance), f"the duo scope did not advance: {outcome}")
    seen = looked(record)
    for key, head in (("api", world.head), ("web", fixture.second), ("docs", world.head)):
        require(seen[f"{key}/.git"] == ("dir",), f"{key}'s .git is {seen[f'{key}/.git']}")
        require(seen.get(key) == head, f"{key} is at {seen.get(key)}, not {head}")
    require(seen[".git"] == ("none",), f"the container has a .git: {seen}")
    expected = sha256(f"api@{world.head}\ndocs@{world.head}\nweb@{fixture.second}\n".encode()).hexdigest()[:40]
    result = outcome.result
    require(result["head"] == expected and result["heads"] == {"api": world.head, "web": fixture.second, "docs": world.head},
            f"the duo head {result['head']} and heads {result.get('heads')}")
    goal = {"path": GOAL, "available": True}
    require(result["projectGoal"] == {fixture.primary: {**goal, "commit": world.head}, fixture.other: {**goal, "commit": fixture.second}, fixture.docs: {**goal, "commit": world.head}},
            f"projectGoal {result['projectGoal']}")
    prompt = Path(f"{world.claude}.prompt-0").read_text()
    shown = lambda origin: origin if fixture.github else Path(origin).name  # noqa: E731  a folder is named by its own name
    require("Read only (Lattice cannot deliver to these, so no chunk may change them): docs: missing" in prompt
            and f"api ({shown(fixture.primary)} at {world.head})" in prompt and f"web ({shown(fixture.other)} at {fixture.second})" in prompt
            and f"docs ({shown(fixture.docs)} at {world.head})" in prompt, "the prompt does not list every member checked out and the read-only one")
    asyncio.run(stage.cleanup(fixture.root.state, attempt.request_id))
    require(not list(fixture.root.runs.iterdir()), "a run directory remains")
    print("PASS a project of two members and one undeliverable: a clone each at run.repo/<key> at the member's commit, the "
          "undeliverable one too, the composite head, each member's commit, projectGoal by origin (the read-only member's goalFile too), the read-only member named "
          "with its reason, and no run left after cleanup")


def prove_codex(fixture):
    """The Codex read launch over a container skips the repository check, and its profile never writes."""
    spec = lambda run: SessionSpec(run, "p", SCHEMA, (), Route("codex", "gpt-5.5", "medium"), 5, 1000, "read")  # noqa: E731
    runs, clone_of = fixture.controller.runs, partial(rundir.clone_path, fixture.root.path)
    both = rundir.prepare_members(fixture.root.path, fixture.controller, "duo-codex", [("api", fixture.primary, clone_of(fixture.primary), fixture.world.head), ("web", fixture.other, clone_of(fixture.other), fixture.second)])
    one = rundir.prepare_members(fixture.root.path, fixture.controller, "solo-codex", [(None, fixture.primary, clone_of(fixture.primary), fixture.world.head)])
    try:
        container = fixture.runner.launch(spec(both))[1]
        plain = fixture.runner.launch(spec(one))[1]
        require("--skip-git-repo-check" in container, f"the Codex container launch lacks --skip-git-repo-check: {container}")
        require("--skip-git-repo-check" not in plain, "a launch over a real repository skips the repository check")
        for run in (both, one):
            argv = fixture.runner.launch(spec(run))[1]
            value = next(arg for arg in argv if arg.startswith("permissions.lattice.filesystem="))
            entries = tomllib.loads("f = " + value.split("=", 1)[1])["f"]
            require("write" not in entries.values(), f"the Codex read profile writes: {entries}")
    finally:
        for run in (both, one):
            rundir.remove(run, fixture.controller.agent)
    require(not list(runs.iterdir()), "a run directory remains")
    print("PASS the Codex read launch over a container carries --skip-git-repo-check and never writes")


def prove_refused_member(fixture):
    """A refused origin as a later member makes no path: no run directory and no clone of the member before it."""
    root = fixture.root.path
    clone = rundir.clone_path(root, fixture.primary)
    try:
        rundir.prepare_members(root, fixture.controller, "refused-1", [("api", fixture.primary, clone, fixture.world.head), ("web", "not an origin", clone, fixture.second)])
    except rundir.RunDirError:
        pass
    else:
        raise AssertionError("a refused origin was prepared")
    require(not list(fixture.root.runs.iterdir()), "a run directory, and so a clone of the first member, was made")
    print("PASS a refused origin as the second member of a checkout makes no run directory and no clone of the first member")


def main(scratch):
    for github in (False, True):  # the project's members are folders, then repositories on GitHub (c5e deletes the second pass with the route)
        (where := scratch / ("github" if github else "folders")).mkdir()
        fixture = Fixture(where, github)
        prove_solo(fixture)
        prove_duo(fixture)
        prove_codex(fixture)
        prove_refused_member(fixture)
    print("member checkouts proved")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-members-") as directory:
        main(Path(directory).resolve())
