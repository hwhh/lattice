"""Prove that a project file naming two plain git folders delivers a split ask as one branch in each, through the real API-free worker with the stand-in
model CLI: each folder gets only its own branch of the ask, the parent's live check reads both branches, and an owner who has the branch checked out in one
folder stops that part alone. A folder with its own gate is still refused among several."""

import asyncio
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from folder_delivery import BUILD, CHECK, PM, SCOPED, as_left, branch_of, names_at, require_parked_last, results, sessions, tip, verified, worked_in
from folder_projects import commit, repository, require_parked, session_world
from folder_start import asked
from http_oracle import require
from member_plan import member_plan
from parent_verify import block
from project_files import write
from support.published import publish
from support.worker_world import Root, git, project_file, require_exit
from worker_scope import query
from worker_verify import finding, report, row

from lattice.runner.rundir import composite_head
from lattice.state.database import open_db
from lattice.state.publish import unpublished

BUILDS = (block("alpha.txt"), block("beta.txt"))
LIVE = ["test -f a/alpha.txt", "test -f b/beta.txt"]
PARENT = {"commands": LIVE, "output": {**report("verified", [row("d1", LIVE[0])]), "head": "@COMPOSITE"}}


def two_folders(scratch, name):
    """Two folders mid-work named by one project file, and an ask split into one part for each, planned and published."""
    world = session_world(scratch)
    root = Root(world, "root", kind=None)
    folders = {key: worked_in(world, f"{name}-{key}") for key in ("a", "b")}
    folders["b"] = folders["b"].rename(folders["b"].with_name("web"))  # the two are told apart by name
    file = project_file({"local": str(folders["a"])})
    file["members"] = {key: {"local": str(folder)} for key, folder in folders.items()}
    (root.path / "repos/lattice.json").write_text(json.dumps(file))
    root.identifier = root.run("change", "--repo", "lattice", "Add the change files").stdout.strip()
    plan = member_plan(("alpha", "a", ["alpha.txt"]), ("beta", "b", ["beta.txt"]), repos=("a", "b"))
    require(asyncio.run(publish(root, plan["plan"])) == "advance", "the plan was not published")
    return world, root, folders


def prove_delivers_each(scratch):
    world, root, folders = two_folders(scratch, "both")
    (alpha, alpha_check), (beta, beta_check) = BUILDS
    sessions(world, alpha, alpha_check, beta, beta_check, PARENT, PM)
    branch = branch_of(root, "LAT-1")
    left = {key: as_left(folder, branch) for key, folder in folders.items()}
    result = root.worker()
    require_exit(result, 0, "the worker")
    said = result.stdout.splitlines()
    require(said.count("done LAT-1 verify") == 1 and not any(line.startswith(("park", "retry", "closed")) for line in said), f"{result.stdout!r} {result.stderr!r}")
    tips = {key: tip(world, folder, branch) for key, folder in folders.items()}
    for key, name in (("a", "alpha.txt"), ("b", "beta.txt")):
        require(names_at(world, folders[key], branch) == {"note.txt", name}, f"{key} holds {names_at(world, folders[key], branch)}")
        require(as_left(folders[key], branch) == left[key], f"something else moved in {key}")
        require(git(world.home, folders[key], "for-each-ref", "--format=%(refname)", "refs/heads/lattice") == f"refs/heads/{branch}", f"{key} has more than one branch")
    last = results(root, "LAT-1")[-1][2]
    require(last["head"] == composite_head(tips) and {key: part["live"] for key, part in last["live"].items()} == {key: f"default-branch@{head}" for key, head in tips.items()},
            f"the parent was not checked on both ask branches: {last}")
    said = last["output"]["summary"]
    require(f"on the branch {branch} in app at {tips['a']}" in said and f"on the branch {branch} in web at {tips['b']}" in said, f"the owner is told {said!r}")
    root.require_clean("both folders")
    print("PASS a project of two plain folders delivers a split ask as one branch in each, the parent's live check reads both, and nothing else in either folder moves")


def prove_one_checked_out(scratch):
    world, root, folders = two_folders(scratch, "held")
    (alpha, alpha_check), (beta, beta_check) = BUILDS
    sessions(world, alpha, alpha_check, beta, beta_check, PM)
    branch = branch_of(root, "LAT-1")
    git(world.home, folders["b"], "checkout", "-q", "-b", branch)
    left = as_left(folders["b"], branch)
    result = root.worker()
    require_exit(result, 0, "the worker")
    require("done LAT-2 merge" in result.stdout or "done LAT-3 merge" in result.stdout, f"neither part landed: {result.stdout!r}")
    require_parked_last(root, "LAT-3", f"web already has a branch {branch}", f"git branch -m {branch}")
    require(tip(world, folders["a"], branch) and names_at(world, folders["a"], branch) == {"note.txt", "alpha.txt"}, "the other folder did not land")
    require(as_left(folders["b"], branch) == left, "the checked-out folder was touched")
    print("PASS a folder that has the ask branch checked out stops its part and says so, and the other folder lands")


def prove_failed_check(scratch):
    """A parent's check that finds a defect over two folders files one repair, and asks the owner nothing."""
    world, root, folders = two_folders(scratch, "failed")
    (alpha, alpha_check), (beta, beta_check) = BUILDS
    found = {"commands": ["true"], "output": {**report("rework", findings=[finding("it says one line", lines=[("a/alpha.txt", 1)])]), "head": "@COMPOSITE"}}
    sessions(world, alpha, alpha_check, beta, beta_check, found)
    branch = branch_of(root, "LAT-1")
    left = {key: as_left(folder, branch) for key, folder in folders.items()}
    said = root.ticks(7)
    require(said[-1] == "repair LAT-1 verify", f"no repair: {said} {root.claims()}")
    ((title, description),) = query(root, "SELECT title, description FROM issues WHERE number = 4")
    require(title.startswith("Fix forward") and "it says one line" in description, f"the repair is {title!r}: {description!r}")
    require(not query(root, "SELECT 1 FROM claims WHERE kind = 'owner'") and all(as_left(folder, branch) == left[key] for key, folder in folders.items()), "the owner was asked, or something moved")
    print("PASS a parent's failed check over two folders files one repair for the ask, with no question to the owner")


def repaired(scratch, name, *entries):
    """An ask in one folder, built and verified, whose live check fails: the sessions are SCOPED, BUILD, CHECK, then `entries`."""
    found = {"commands": ["true"], "output": report("rework", findings=[finding("it says one line", lines=[("change.txt", 1)])])}
    world, root, folder = asked(scratch, name, SCOPED, BUILD, CHECK, found, *entries)
    return world, root, folder, branch_of(root, "LAT-1")


def prove_repair(scratch):
    """The one repair of a failed live check builds on the ask's branch and lands there; then the ask is checked again. A repair that fails its own check closes."""
    fix = block("fix.txt")[0]
    world, root, folder, branch = repaired(scratch, "repair", SCOPED, fix, verified("fix.txt"), verified("fix.txt"), CHECK)
    left = as_left(folder, branch)
    result = root.worker()
    require_exit(result, 0, "the worker")
    said = result.stdout.splitlines()
    require(said[-3:] == ["done LAT-2 verify", "done LAT-1 verify", "idle"], f"{result.stdout!r} {result.stderr!r}")
    require("repair LAT-1 verify" in said and not any(line.startswith(("park", "closed")) for line in said), f"{result.stdout!r}")
    require({"change.txt", "fix.txt"} <= names_at(world, folder, branch), f"the branch holds {names_at(world, folder, branch)}")
    require(git(world.home, folder, "for-each-ref", "--format=%(refname:short)", "refs/heads/lattice") == branch, "the repair made a branch of its own")
    require(query(root, "SELECT status FROM issues ORDER BY number") == [("done",), ("done",)] and as_left(folder, branch) == left, "the asks did not both end done, or something else moved")
    require(not query(root, "SELECT 1 FROM claims WHERE kind = 'owner'"), "the owner was asked")

    found = {"commands": ["true"], "output": report("rework", findings=[finding("still wrong", lines=[("fix.txt", 1)])])}
    world, root, folder, branch = repaired(scratch / "again", "again", SCOPED, fix, verified("fix.txt"), found)
    result = root.worker()
    said = result.stdout.splitlines()
    require("closed LAT-2 verify" in said, f"{result.stdout!r} {result.stderr!r}")
    require(query(root, "SELECT count(*) FROM issues") == [(2,)] and "filed no other" in str(query(root, "SELECT body FROM issue_comments")),
            f"a second repair was filed, or the close was not explained: {query(root, 'SELECT number, status FROM issues')} {query(root, 'SELECT body FROM issue_comments')} {result.stdout!r}")
    print("PASS a failed live check files one repair that builds on and lands on the ask's branch, after which the ask is checked again; a repair that fails its own check closes with no second repair")


def prove_rewritten_branch(scratch):
    """The ask branch of one folder is rewritten after its part landed: the parent's check parks naming that folder, before any session."""
    world, root, folders = two_folders(scratch, "rewritten")
    (alpha, alpha_check), (beta, beta_check) = BUILDS
    sessions(world, alpha, alpha_check, beta, beta_check, PARENT, PM)
    branch = branch_of(root, "LAT-1")
    require(root.ticks(6)[-1] == "done LAT-3 merge", f"the parts did not land: {root.claims()}")
    landed = tip(world, folders["b"], branch)
    git(world.home, folders["b"], "branch", "-f", branch, git(world.home, folders["b"], "commit-tree", "-m", "unrelated", git(world.home, folders["b"], "rev-parse", "HEAD^{tree}")))
    left = as_left(folders["a"], branch)
    require_exit(root.worker(), 0, "the worker")
    require_parked_last(root, "LAT-1", f"{branch} in web is at", f"Lattice left it at {landed}")
    require(as_left(folders["a"], branch) == left and Path(f"{world.claude}.taken").read_text() == "4", "the other folder moved or a session ran")
    print("PASS an ask branch rewritten in one folder after its part landed parks the parent's check naming that folder, with no session")


def prove_gated_refused(scratch):
    world = session_world(scratch)
    root = Root(world, "root", kind=None)
    a, b = worked_in(world, "gated-a"), worked_in(world, "gated-b")
    gated = {"local": str(b), "baseBranch": "main", "installCmd": "true", "gateCmd": "true", "pathPrepend": []}
    file = project_file({"local": str(a)})
    file["members"] = {"a": {"local": str(a)}, "b": gated}
    (root.path / "repos/lattice.json").write_text(json.dumps(file))
    result = root.run("init", "--repo", "lattice")
    require_exit(result, 0, "init")
    reason = "a folder with its own gate in a multi-member project"
    require(result.stdout.splitlines() == [f"a  {a}  HEAD  can deliver: yes", f"b  {b}  main  can deliver: no ({reason})"],
            f"init listed {result.stdout!r}")
    file["members"] = {"a": {**gated, "local": str(a)}, "b": gated}  # every folder has its own gate: none can deliver, so the ask stops with each reason
    (root.path / "repos/lattice.json").write_text(json.dumps(file))
    asked = root.run("change", "--repo", "lattice", "Add the change files").stdout.strip()
    sessions(world, SCOPED)
    result = root.run("worker", "--repo", "lattice", "--until-idle")
    require(result.stdout.splitlines() == [f"park {asked} plan", "idle"], f"the worker printed {result.stdout!r} {result.stderr!r}")
    require_parked(root, asked, "none of the several repositories here", f"a: {reason}", f"b: {reason}")
    print("PASS a folder with its own gate among several is refused by name while the plain folder beside it delivers, and several that each have one stop the ask with each reason")


def suite_of(world, name):
    """A folder of three git folders: app on a GitHub remote, web on another host's, and a third with no commit yet."""
    suite = world.scratch / name
    for child, remote in (("app", "https://github.com/example-owner/app.git"), ("web", "https://git.example.test/web.git"), ("empty", None)):
        (suite / child).mkdir(parents=True)
        git(world.home, suite / child, "init", "-q", "-b", "main")
        if remote:
            commit(world, suite / child, child)
            git(world.home, suite / child, "remote", "add", "origin", remote)
    return suite


def prove_no_github(scratch):
    """Every git folder of a parent is a member whatever its remote, and a split ask over two of them ends as a branch in each with every GitHub call
    failing and the App unable to mint a token. Opened alone, a folder is the same member."""
    world = session_world(scratch)
    root = Root(world, "root", kind=None)
    world.gh.write_text("#!/bin/sh\nexit 1\n")
    suite = suite_of(world, "suite")
    file = project_file({"local": str(suite)})
    file.pop("members")
    file["paths"] = [str(suite)]
    write(root, "lattice", file)
    result = root.run("init", "--repo", "lattice")
    require_exit(result, 0, "init")
    listed = [line.split()[:2] for line in result.stdout.splitlines()]
    require(listed == [["app", str(suite / "app")], ["web", str(suite / "web")]] and "empty" in result.stdout + result.stderr and "no commit yet" in result.stdout + result.stderr,
            f"init listed {result.stdout!r} {result.stderr!r}")
    write(root, "alone", {"project": "ALN", "branchPrefix": "work/", "members": {"app": {"local": str(suite / "app")}}})
    alone = root.run("init", "--repo", "alone")
    require_exit(alone, 0, "init alone")
    require(alone.stdout.split()[:3] == result.stdout.splitlines()[0].split()[:3], f"alone listed {alone.stdout!r}, in the parent {result.stdout!r}")
    root.identifier = root.run("change", "--repo", "lattice", "Add the change files").stdout.strip()
    plan = member_plan(("alpha", "app", ["alpha.txt"]), ("beta", "web", ["beta.txt"]), repos=("app", "web"))
    require(asyncio.run(publish(root, plan["plan"])) == "advance", "the plan was not published")
    (alpha, alpha_check), (beta, beta_check) = BUILDS
    parent = {**PARENT, "commands": ["test -f app/alpha.txt", "test -f web/beta.txt"]}
    sessions(world, alpha, alpha_check, beta, beta_check, parent, PM)
    branch = branch_of(root, "LAT-1")
    app = root.enable_app(expires_in=(600,), fail_after=0)
    try:
        result = root.worker()
        require_exit(result, 0, "the worker with GitHub down")
        said = result.stdout.splitlines()
        require(said.count("done LAT-1 verify") == 1 and not any(line.startswith(("park", "retry", "closed", "paused")) for line in said), f"{result.stdout!r} {result.stderr!r}")
    finally:
        app.close()
    for child, name in (("app", "alpha.txt"), ("web", "beta.txt")):
        require(name in names_at(world, suite / child, branch), f"{child} did not get its branch")
    print("PASS every git folder of a parent is a member whatever its remote, one with no commit is left out by name, a folder opened alone is the same member, "
          "and a split ask over two ends as a branch in each with GitHub failing and no token to be had")


def prove_goal_file(scratch):
    """A folder's goal file is what a plan is made against; one the folder lacks, or that leads out of it, is refused by name."""
    world = session_world(scratch)
    root = Root(world, "root", kind=None)
    folder = repository(world, "goal")
    (folder / "goal.md").write_text("Make it fast.\n")
    head = commit(world, folder, "goal").rpartition("@")[2]
    outside = world.scratch / "outside.md"
    outside.write_text("elsewhere\n")
    (folder / "escape.md").symlink_to(outside)
    for goal, named in (("goal.md", None), ("nothing.md", "is not a file in the folder"), ("escape.md", "leads outside the folder"), ("../outside.md", "goalFile"), (str(outside), "goalFile")):
        write(root, "goal", {"project": "GOAL", "branchPrefix": "lattice", "members": {"app": {"local": str(folder), "goalFile": goal}}})
        result = root.run("init", "--repo", "goal")
        if named is None:
            require_exit(result, 0, "init with a goal file")
            continue
        require(result.returncode == 2 and "goalFile" in result.stderr and named in result.stderr, f"{goal} was not refused by name: {result.returncode} {result.stderr!r}")
    write(root, "goal", {"project": "GOAL", "branchPrefix": "lattice", "members": {"app": {"local": str(folder), "goalFile": "goal.md"}}})
    issue = root.run("change", "--repo", "goal", "Add it").stdout.strip()
    sessions(world, SCOPED)
    root.run("worker", "--repo", "goal", "--until-idle")
    scoped = results(root, issue)[0][2]
    require(scoped["projectGoal"] == {"path": "goal.md", "commit": head, "available": True}, f"the plan was made against {scoped.get('projectGoal')}")
    print("PASS a folder with a goal file is scoped against it; a goal file the folder lacks, one that leads outside it and a path out of it are refused by name")


def prove_gone_github_ask(scratch):
    """A leaf bound to a GitHub repository the project no longer delivers to is closed with what became of it, never run on a folder; an ask Lattice had
    finished there stays finished, is not counted as unpublished, and shows."""
    world, root, folders = two_folders(scratch, "gone")
    (alpha, alpha_check), (beta, beta_check) = BUILDS
    sessions(world, alpha, alpha_check, beta, beta_check, PARENT, PM)
    db = root.path / "db/lattice.sqlite"
    with closing(sqlite3.connect(db)) as writing:
        writing.execute("UPDATE leaf_assignments SET github = 'example-owner/gone' WHERE github IS NOT NULL")
        writing.commit()
    result = root.worker()
    said = result.stdout.splitlines()
    require(said[0].startswith("closed LAT-") and not any(line.startswith(("advance", "done")) for line in said), f"{result.stdout!r} {result.stderr!r}")
    require(not Path(f"{world.claude}.taken").exists() or Path(f"{world.claude}.taken").read_text() == "0", "a session ran")
    comments = str(query(root, "SELECT body FROM issue_comments"))
    require("reaches GitHub only when you press Publish" in comments and "example-owner/gone" in comments, f"closed with {comments}")
    require(all(not tip(world, folder, branch_of(root, "LAT-1")) for folder in folders.values()), "a folder got a branch")

    world, root, folder = asked(scratch / "finished", "finished", SCOPED, BUILD, CHECK, CHECK)
    require("done LAT-1 verify" in root.worker().stdout.splitlines(), f"the ask did not finish: {root.claims()}")
    with closing(open_db(root.path / "db/lattice.sqlite")) as db_:
        ((project,),) = db_.execute("SELECT id FROM projects").fetchall()
        require([issue["identifier"] for issue in unpublished(db_, project)] == ["LAT-1"], "a finished folder ask is not unpublished")
        db_.execute("UPDATE claims SET result = json_remove(result, '$.branch') WHERE stage = 'merge'")
        require(unpublished(db_, project) == [], "a finished ask that went to GitHub is called not published")
    require(query(root, "SELECT status FROM issues") == [("done",)], "the finished ask changed")
    print("PASS a leaf bound to a GitHub repository that is no longer a member is closed with what became of it and runs no session, "
          "and a finished ask that went to GitHub stays done and is not counted as unpublished")


PROOFS = (prove_delivers_each, prove_failed_check, prove_repair, prove_no_github, prove_goal_file, prove_gone_github_ask, prove_rewritten_branch, prove_one_checked_out, prove_gated_refused)

if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-folder-members-") as scratch:
        for number, prove in enumerate(PROOFS):
            prove(Path(scratch).resolve() / str(number))
