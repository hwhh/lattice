"""Prove that a project file naming two plain git folders delivers a split ask as one branch in each, through the real API-free worker with the stand-in
model CLI: each folder gets only its own branch of the ask, the parent's live check reads both branches, and an owner who has the branch checked out in one
folder stops that part alone. A folder with its own gate is still refused among several."""

import asyncio
from contextlib import closing
import json
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from folder_delivery import BUILD, CHECK, PM, SCOPED, answer, as_left, branch_of, held_up, names_at, require_parked_last, require_words, results, sessions, tip, verified, worked_in
from folder_projects import commit, repository, require_no_paths, session_world
from folder_start import asked
from http_oracle import require
from member_plan import member_plan
from parent_verify import AUDIT, api_block, block
from support.plan_world import CONTRACT, chunk, plan, review
from worker_plan import planning, scope
from project_files import FolderApi, write
from support.published import PLAN, publish, two
from support.worker_world import Root, git, project_file, require_exit
from worker_scope import SCOPE_TOOLS, query
from worker_verify import finding, report, row, scenarios

from lattice.runner.rundir import composite_head
from lattice.stages.outcome import Attempt
from lattice.state.comments import NOT_CHANGED, TOO_LATE
from lattice.state.database import open_db
from lattice.state.publish import unpublished

BUILDS = (block("alpha.txt"), block("beta.txt"))
LIVE = ["test -f a/alpha.txt", "test -f b/beta.txt"]
PARENT = {"commands": LIVE, "output": {**report("verified", [row("d1", LIVE[0])]), "head": "@COMPOSITE"}}


def two_folders(scratch, name, ordered=False):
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
    if ordered:  # beta cannot exercise alpha in its own checkout, even after alpha lands
        plan["plan"]["chunks"][1]["depends"] = ["alpha"]
        plan["plan"]["criteria"][1]["runtime"] = True
    require(asyncio.run(publish(root, plan["plan"])) == "advance", "the plan was not published")
    return world, root, folders


def prove_delivers_each(scratch):
    world, root, folders = two_folders(scratch, "both", ordered=True)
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
    require_no_paths(root, ["LAT-1", "LAT-4"])
    print("PASS a parent's failed check over two folders files one repair for the ask, which no member can read a path in, with no question to the owner")


def rewind_repair(world, root, folder, branch, original):
    """Lose just the repair before the ask's final check, then restore it and answer."""
    fixed = tip(world, folder, branch)
    taken = Path(f"{world.claude}.taken")
    before = taken.read_text()
    git(world.home, folder, "branch", "-f", branch, original)
    require_words(root.worker(), "park LAT-1 verify", "idle")
    require_parked_last(root, "LAT-1", original, fixed)
    require(taken.read_text() == before and tip(world, folder, branch) == original, "a session ran or the branch moved")
    git(world.home, folder, "branch", "-f", branch, fixed)
    answer(root, "LAT-1")


def prove_split_repair_audit(scratch):
    """The repair of a failed live check that splits is built on the ask's branch, and the milestone audit of it reads that branch. What that audit
    finds is repaired beneath it and must be proved before the repair is done: the ask's own check does not look for it."""
    found = {"commands": ["true"], "output": report("rework", findings=[finding("it says one line", lines=[("change.txt", 1)])])}
    world, root, folder = asked(scratch, "splitfix", SCOPED, BUILD, CHECK, found)
    branch = branch_of(root, "LAT-1")
    held_up(world, root, folder)
    require(root.ticks(1)[-1] == "repair LAT-1 verify", f"no repair: {root.claims()}")
    original = tip(world, folder, branch)
    require(asyncio.run(publish(root, two(PLAN))) == "advance", "the repair's plan was not published")
    (first, first_check), (second, second_check) = block("contract.txt"), api_block()
    second["commands"].insert(0, "test -f contract.txt")
    seen = scratch / "audit-head"
    missing = {"claim": "Nothing checks the contract", "part": "black-box", "correctness": True, "evidence": [{"path": "api.txt", "line": 1}]}
    again = verified("contract.txt", "api.txt")
    again["commands"].append("test -f deeper.txt")
    again["output"]["evidence"].extend(scenarios(row("d2", "test -f deeper.txt")))
    sessions(world, first, first_check, second, second_check, verified("contract.txt", "api.txt"),
             {**AUDIT, "output": {"findings": [missing]}, "observe": f"git rev-parse HEAD > {seen}"}, SCOPED, block("deeper.txt")[0], verified("deeper.txt"), again, CHECK)
    said = root.ticks(13)
    require("repair LAT-2 verify" in said and "done LAT-5 verify" in said and said[-1] == "done LAT-2 verify", f"the split repair did not finish: {said} {root.claims()}")
    require(missing["claim"] in Path(f"{world.claude}.prompt-9").read_text(), "the repair is not checked for what its audit found")
    rewind_repair(world, root, folder, branch, original)
    result = root.worker()
    require_exit(result, 0, "the worker")
    require(result.stdout.splitlines()[-1] == "idle" and "done LAT-1 verify" in result.stdout and not any(line.startswith(("park", "closed", "retry")) for line in result.stdout.splitlines()),
            f"{result.stdout!r} {result.stderr!r} {root.claims()}")
    require({"change.txt", "contract.txt", "api.txt", "deeper.txt"} <= names_at(world, folder, branch), "the repair is not on the ask's branch")
    require(git(world.home, folder, "for-each-ref", "--format=%(refname:short)", "refs/heads/lattice") == branch, "the repair made a branch of its own")
    require(seen.exists() and {"contract.txt", "api.txt"} <= names_at(world, folder, seen.read_text().strip()), f"the audit of the repair did not read the ask's branch: {result.stdout!r}")
    print("PASS the audit reads the split repair on the ask's branch, what it finds is repaired and proved before the repair is done, and losing the repair parks the final check until restored")


def prove_repair_two_folders(scratch):
    """The repair of a failed check over two folders is a change in one of them: it builds and lands on the ask's branch there, the parent is checked again with the
    repair's file in its checkout and ends done, and the press of the ask publishes each folder once, the repaired commit in that one, though the other folder landed between the two."""
    world, root, folders = two_folders(scratch, "mended")
    (alpha, alpha_check), (beta, beta_check) = BUILDS
    found = {"commands": ["true"], "output": {**report("rework", findings=[finding("it says one line", lines=[("a/alpha.txt", 1)])]), "head": "@COMPOSITE"}}
    sessions(world, alpha, alpha_check, beta, beta_check, found)
    branch = branch_of(root, "LAT-1")
    require(root.ticks(7)[-1] == "repair LAT-1 verify", f"no repair: {root.claims()}")
    first = {key: tip(world, folder, branch) for key, folder in folders.items()}
    fix, fix_check = block("fix.txt")
    require(asyncio.run(publish(root, member_plan(("fix", "a", ["fix.txt"]), repos=("a", "b"))["plan"])) == "advance", "the repair's plan was not published")
    seen = world.scratch / "seen.txt"
    again = {"commands": ["test -f a/alpha.txt", "test -f b/beta.txt", f"cp a/fix.txt {seen}"],
             "output": {**report("verified", [row("d1", "test -f a/alpha.txt")]), "head": "@COMPOSITE"}}
    mended = {"commands": ["test -f fix.txt"], "output": {**report("verified", [row("d1", "test -f fix.txt")]), "head": "@HEAD"}}
    sessions(world, fix, fix_check, mended, PM, again, PM)
    require("done LAT-4 verify" in root.ticks(6), f"the repair did not finish: {root.claims()}")
    rewind_repair(world, root, folders["a"], branch, first["a"])
    result = root.worker()
    require_exit(result, 0, "the worker after the repair was planned")
    said = result.stdout.splitlines()
    require("done LAT-1 verify" in said and not any(line.startswith(("park", "closed", "retry")) for line in said), f"{result.stdout!r} {result.stderr!r} {root.claims()}")
    require(seen.exists() and query(root, "SELECT status FROM issues WHERE number = 1") == [("done",)], "the second check had no repair in its checkout, or the ask is not done")
    last = {key: tip(world, folder, branch) for key, folder in folders.items()}
    require(last["b"] == first["b"] and last["a"] != first["a"] and "fix.txt" in names_at(world, folders["a"], branch), f"the repair did not land on a's branch: {first} {last}")
    require(git(world.home, folders["a"], "for-each-ref", "--format=%(refname:short)", "refs/heads/lattice") == branch, "the repair made a branch of its own")
    api = FolderApi(root)
    with api.running():
        api.send("POST", "/api/issues/LAT-1/publish", 200)
    heads = query(root, "SELECT (SELECT a.github FROM leaf_assignments a WHERE a.leaf = i.id), i.publish_head FROM issues i WHERE i.publish_for IS NOT NULL ORDER BY i.number")
    require(heads == [(str(folders[key]), last[key]) for key in ("a", "b")], f"the press publishes {heads}, not {last} once each")  # b landed between a's change and its repair
    print("PASS a repair of a failed check over two folders lands on the ask's branch in its folder, the parent is checked again with the repair in its checkout and ends done, "
          "and the press publishes the repaired commit")


def repaired(scratch, name, *entries):
    """An ask in one folder, built, verified and landed, whose live check comes next and fails: the sessions left are that one, then `entries`."""
    found = {"commands": ["true"], "output": report("rework", findings=[finding("it says one line", lines=[("change.txt", 1)])])}
    world, root, folder = asked(scratch, name, SCOPED, BUILD, CHECK, found, *entries)
    held_up(world, root, folder)
    return world, root, folder, branch_of(root, "LAT-1")


def prove_repair(scratch):
    """The one repair of a failed live check builds on the ask's branch and lands there; then the ask is checked again. A repair that fails its own check is given up, and its ask is checked again."""
    fix = block("fix.txt")[0]
    world, root, folder, branch = repaired(scratch, "repair", SCOPED, fix, verified("fix.txt"), CHECK)
    left = as_left(folder, branch)
    result = root.worker()
    require_exit(result, 0, "the worker")
    said = result.stdout.splitlines()
    require(said[-3:] == ["done LAT-2 verify", "done LAT-1 verify", "idle"], f"{result.stdout!r} {result.stderr!r}")
    require("repair LAT-1 verify" in said and not any(line.startswith(("park", "closed")) for line in said), f"{result.stdout!r}")
    require({"change.txt", "fix.txt"} <= names_at(world, folder, branch), f"the branch holds {names_at(world, folder, branch)}")
    require(git(world.home, folder, "for-each-ref", "--format=%(refname:short)", "refs/heads/lattice") == branch, "the repair made a branch of its own")
    require(query(root, "SELECT status FROM issues ORDER BY number") == [("done",), ("done",)] and as_left(folder, branch) == left, "the asks did not both end done, or something else moved")
    require(len(query(root, "SELECT 1 FROM claims WHERE kind = 'owner'")) == 1, "the owner was asked about the defect")

    repair, parent = (results(root, issue)[-1][2] for issue in ("LAT-2", "LAT-1"))
    require(repair["head"] == parent["head"] == tip(world, folder, branch) and repair["branch"] == branch
            and repair["output"]["evidence"][:-1] == verified("fix.txt")["output"]["evidence"] and parent["output"]["evidence"] == CHECK["output"]["evidence"],
            "the landed repair did not keep its own proof and get an independent parent check")
    print("PASS the unchanged local repair uses one verifier and its parent checks the whole ask again")

    world, root, folder, branch = repaired(scratch / "lost", "lost", SCOPED, fix, verified("fix.txt"), CHECK)
    write(root, "lattice", {"project": "LAT", "branchPrefix": "lattice", "paths": [str(folder.parent)]})
    require(root.ticks(1)[-1] == "repair LAT-1 verify", f"no repair: {root.claims()}")
    original = tip(world, folder, branch)
    require(root.ticks(5)[-1] == "done LAT-2 verify", f"the repair did not finish: {root.claims()}")
    rewind_repair(world, root, folder, branch, original)
    require_words(root.worker(), "done LAT-1 verify", "idle")
    print("PASS losing only the repair parks the final check without a session, and restoring it lets the ask finish")

    found = {"commands": ["true"], "output": report("rework", findings=[finding("still wrong", lines=[("fix.txt", 1)])])}
    for name, damage in (("changed", None), ("missing", "json_remove(result, '$.output.evidence')"),
                         ("invalid", "json_set(result, '$.output.gate.exit', 1)"), ("scope", "json_set(result, '$.doneWhen[0]', 'different')")):
        world, root, folder, branch = repaired(scratch / name, name, SCOPED, fix, verified("fix.txt"), found, found if name == "scope" else CHECK)
        require(root.ticks(5)[-1] == "advance LAT-2 merge", f"the repair did not land: {root.claims()}")
        if damage:
            with closing(sqlite3.connect(root.path / "db/lattice.sqlite")) as db, db:
                db.execute(f"UPDATE claims SET result = {damage} WHERE next_stage = 'merge' AND issue_id = (SELECT id FROM issues WHERE number = 2)")
        else:
            head = tip(world, folder, branch)
            moved = git(world.home, folder, "commit-tree", "-p", head, "-m", "owner change", f"{head}^{{tree}}")
            git(world.home, folder, "branch", "-f", branch, moved)
        if name == "scope":
            require(root.ticks(2) == ["closed LAT-2 verify", "repair LAT-1 verify"], f"no second repair: {root.claims()}")
            ((told,),) = query(root, "SELECT description FROM issues WHERE number = 3")
            require("were given up" in told and told.count("still wrong") == 2, f"the second repair is not told of the first: {told}")
            continue
        result = root.worker()
        require(result.stdout.splitlines() == ["closed LAT-2 verify", "done LAT-1 verify", "idle"], f"{name}: {result.stdout!r} {result.stderr!r}")
        require(query(root, "SELECT status FROM issues ORDER BY number") == [("done",), ("canceled",)]
                and "still wrong" in str(query(root, "SELECT body FROM issue_comments WHERE kind = 'closure'")), f"the repair's failure held up its ask, or was not explained: {root.claims()}")
    print("PASS a changed commit, missing evidence, failed gate or changed scope forces a fresh check whose failure gives up the repair alone: its ask is checked again, and the next repair is told why the first was given up")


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
    combined = "test -f app/alpha.txt && test -f web/beta.txt"
    parent = {"commands": [combined], "output": {**report("verified", [row("d1", combined)]), "head": "@COMPOSITE"}}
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


def require_goal_rule():
    """Which North Star a build is told: its assignment's, even none; else its own latest completed plan's, even none (the owner removed it); else only a published leaf's description's. Only a whole goal counts."""
    old, new = ({"path": "goal.md", "commit": c * 40, "available": True} for c in "ab")
    done = lambda goal, state="completed": {"stage": "plan", "state": state, "result": {} if goal is None else {"projectGoal": goal}}  # noqa: E731
    carrying = json.dumps({"projectGoal": old})
    for what, goal, assignment, runs, description in (
            ("the latest plan's goal wins", new, None, [done(old), done(new)], ""),
            ("a plan that did not complete counts for nothing", old, None, [done(old), done(new, "failed")], ""),
            ("a replan with no goal is no goal: the owner removed it", None, None, [done(old), done(None)], carrying),
            ("an assignment with no goal is no goal", None, SimpleNamespace(goal=None), [done(old)], carrying),
            ("a re-scoped leaf's own plan beats the carried goal", new, None, [done(new)], carrying),
            ("a re-scoped leaf's own plan with no goal beats the carried goal", None, None, [done(None)], carrying),
            ("an assignment's goal wins", new, SimpleNamespace(goal=new), [done(old)], ""),
            ("a published leaf has only its description's", old, None, [], carrying),
            ("a goal with no commit is no goal", None, None, [done({"path": "goal.md", "available": True})], ""),
            ("a goal with a string for available is no goal", None, None, [done({**old, "available": "yes"})], ""),
            ("a goal with no path is no goal", None, None, [done({"commit": "a" * 40, "available": True})], ""),
            ("a malformed carried goal is no goal", None, None, [], json.dumps({"projectGoal": {"path": 1, "commit": "c", "available": True}}))):
        found = Attempt.goal.fget(SimpleNamespace(assignment=assignment, runs=runs, job=SimpleNamespace(issue=SimpleNamespace(description=description))))
        require(found == goal, f"{what}: the goal was {found}")


def prove_goal_file(scratch):
    """A folder's goal file is read at the commit a plan starts from: a plan is made against it when it is there, and told plainly when it is missing from that commit or
    is a link there, however the working copy stands; only a path that leaves the folder is refused, by name, at load."""
    world = session_world(scratch)
    root = Root(world, "root", kind=None)
    folder = repository(world, "goal")
    (folder / "goal.md").write_text("Make it fast.\n")
    (folder / "link.md").symlink_to("goal.md")
    head = commit(world, folder, "goal").rpartition("@")[2]
    (folder / "goal.md").unlink()  # gone from the working copy, still in the commit the plan starts from
    for goal in ("../outside.md", str(world.scratch / "outside.md")):
        write(root, "goal", {"project": "GOAL", "branchPrefix": "lattice", "members": {"app": {"local": str(folder), "goalFile": goal}}})
        result = root.run("init", "--repo", "goal")
        require(result.returncode == 2 and "goalFile" in result.stderr, f"{goal} was not refused by name: {result.returncode} {result.stderr!r}")
    (root.path / "repos/goal.json").unlink()
    for number, (goal, available, told) in enumerate((("goal.md", True, "Read this file"), ("nothing.md", False, "missing at this commit"), ("link.md", False, "a link there"))):
        root, name = Root(world, f"root{number}", kind=None), "goal"  # a root of its own: the plan's build, with no session left, pauses a worker
        write(root, name, {"project": "GOAL", "branchPrefix": "lattice", "members": {"app": {"local": str(folder), "goalFile": goal}}})
        require_exit(root.run("init", "--repo", name), 0, f"init with the goal file {goal}")
        issue = root.run("change", "--repo", name, "Add it").stdout.strip()
        sessions(world, SCOPED, BUILD)
        ran = root.run("worker", "--repo", name, "--until-idle")
        require(results(root, issue), f"{goal}: no plan was made: {ran.stdout!r} {ran.stderr!r}")
        scoped = results(root, issue)[0][2]
        require(scoped["projectGoal"] == {"path": goal, "commit": head, "available": available}, f"{goal}: the plan was made against {scoped.get('projectGoal')}")
        require(told in Path(f"{world.claude}.prompt-0").read_text(), f"{goal}: the planner was not told {told!r}")
        north_star = f"Owner-nominated project North Star: {goal}@{head} ({'available' if available else 'unavailable'})"
        build = Path(f"{world.claude}.prompt-1").read_text()
        require(north_star in build, f"{goal}: the build was not told {north_star!r}: {'North Star' in build}")
    forged = {"path": "FORGED.md", "commit": "f" * 40, "available": True}
    for number, (goal, extra, told) in enumerate((("goal.md", {}, True), (None, {"projectGoal": forged}, False))):  # a planner's own `projectGoal` is never the owner's
        root = Root(world, f"rootsplit{number}", kind=None)  # an ask split into leaves: each leaf is published at stage build, so only its parent's plan holds the goal
        write(root, "lattice", {"project": "GOAL", "branchPrefix": "lattice", "members": {"app": {"local": str(folder), **({"goalFile": goal} if goal else {})}}})
        require_exit(root.run("init", "--repo", "lattice"), 0, "init for the split ask")
        root.run("change", "--repo", "lattice", "Add it")
        Path(f"{world.claude}.prompt-3").unlink(missing_ok=True)
        first = {**chunk("contract", CONTRACT), **extra}
        sessions(world, scope(), planning(plan(first, chunk("api", ["lattice/api/insights.py"], ["contract"]))), planning(review("pass")), block("contract.txt")[0])
        root.run("worker", "--repo", "lattice", "--until-idle")
        leaf = Path(f"{world.claude}.prompt-3").read_text()
        require("Block contract" in leaf and ("Owner-nominated project North Star" in leaf) is told and ("FORGED" in leaf) is False, f"the leaf build of a split ask (goal {goal}) was told {leaf[:300]!r}")
        require(not told or f"Owner-nominated project North Star: goal.md@{head} (available)" in leaf, f"a split ask's leaf build was not told the North Star: {leaf[:300]!r}")
    require_goal_rule()
    print("PASS a folder's goal file is read at the commit the plan starts from, and the planner is told plainly when it is missing there or is a link; "
          "a goal file that leaves the folder is refused by name")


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
    require(said[0].startswith("park LAT-") and not any(line.startswith(("advance", "done")) for line in said), f"{result.stdout!r} {result.stderr!r}")
    require(not Path(f"{world.claude}.taken").exists() or Path(f"{world.claude}.taken").read_text() == "0", "a session ran")
    told = str(query(root, "SELECT result FROM claims WHERE code = 'stuck'"))
    require("ask for it again in the same folder" in told and "example-owner/gone" in told, f"the owner is told {told}")
    require(all(not tip(world, folder, branch_of(root, "LAT-1")) for folder in folders.values()), "a folder got a branch")

    world, root, folder = asked(scratch / "finished", "finished", SCOPED, BUILD, CHECK)
    require("done LAT-1 verify" in root.worker().stdout.splitlines(), f"the ask did not finish: {root.claims()}")
    with closing(open_db(root.path / "db/lattice.sqlite")) as db_:
        ((project,),) = db_.execute("SELECT id FROM projects").fetchall()
        require([issue["identifier"] for issue in unpublished(db_, project)] == ["LAT-1"], "a finished folder ask is not unpublished")
        db_.execute("UPDATE claims SET result = json_remove(result, '$.branch') WHERE stage = 'merge'")
        require(unpublished(db_, project) == [], "a finished ask that went to GitHub is called not published")
    require(query(root, "SELECT status FROM issues") == [("done",)], "the finished ask changed")
    print("PASS a leaf bound to a GitHub repository that is no longer a member is stuck, told what became of it, and runs no session, "
          "and a finished ask that went to GitHub stays done and is not counted as unpublished")


GONE = "example-owner/gone"
REPLYING = {"model": "claude-opus-5-5", "tools": list(SCOPE_TOOLS), "output": {"reply": "It added two files."}}


def rebind(root, where="1 = 1"):
    """Leaves bound to a GitHub repository, as an ask that merged there before the project worked from folders."""
    with closing(sqlite3.connect(root.path / "db/lattice.sqlite")) as writing:
        writing.execute(f"UPDATE leaf_assignments SET github = ? WHERE {where}", (GONE,))
        writing.commit()


def prove_old_asks(scratch):
    """The routes that start an old GitHub ask again once the project works from folders: a reply on a finished ask is answered and a change to its merged part is
    refused as too late; trying a canceled ask again files a new ask that is planned against the folders and runs there; answering a parked leaf still bound to the GitHub
    repository leaves it stuck with a plain account of what was not done, and runs nothing."""
    world, root, folders = two_folders(scratch, "old")
    (alpha, alpha_check), (beta, beta_check) = BUILDS
    sessions(world, alpha, alpha_check, beta, beta_check, PARENT, PM)
    require("done LAT-1 verify" in root.worker().stdout.splitlines(), f"the ask did not finish: {root.claims()}")
    rebind(root)
    offered = {**REPLYING, "output": {"reply": "Changing LAT-2 now.", "change": {"part": "LAT-2", "direction": "Do it another way."}}}
    sessions(world, REPLYING, offered)
    for text in ("What changed?", "Do it another way."):
        require_exit(root.run("comment", "LAT-1", text), 0, "comment")
    require_exit(root.worker(), 0, "the replies")
    said = [body for body, in query(root, "SELECT body FROM issue_comments WHERE reply_to IS NOT NULL ORDER BY rowid")]
    require(said[0] == "It added two files." and said[1].startswith("Changing LAT-2 now.") and said[1].endswith((NOT_CHANGED, TOO_LATE)), f"the replies were {said}")
    require(query(root, "SELECT status FROM issues WHERE number <= 3") == [("done",)] * 3, "the finished ask was reopened")

    ask = root.run("change", "--repo", "lattice", "Add more").stdout.strip()
    require(asyncio.run(publish(root, member_plan(("alpha", "a", ["more.txt"]), repos=("a", "b"))["plan"])) == "advance", "the second plan was not published")
    rebind(root, "github <> 'x'")
    api = FolderApi(root)
    with api.running():
        api.send("PATCH", f"/api/issues/{ask}", 200, {"status": "canceled"})
        again = api.send("POST", f"/api/issues/{ask}/retry", 200, {})["issue"]["identifier"]
    require(asyncio.run(publish(root, member_plan(("more", "a", ["more.txt"]), repos=("a", "b"))["plan"])) == "advance", "the tried-again ask was not planned")
    more, more_check = block("more.txt")
    sessions(world, more, more_check, {"commands": ["test -f more.txt"], "output": {**report("verified", [row("d1", "test -f more.txt")]), "head": "@HEAD"}}, PM)
    result = root.worker()
    require(f"done {again} verify" in result.stdout.splitlines() and "closed" not in result.stdout, f"{result.stdout!r} {result.stderr!r}")
    require(query(root, f"SELECT a.github FROM leaf_assignments a JOIN issues i ON i.id = a.leaf WHERE i.parent_id = (SELECT id FROM issues WHERE number = {again.split('-')[1]})") == [(str(folders["a"]),)]
            and "more.txt" in names_at(world, folders["a"], branch_of(root, again)), "the tried-again ask was not bound to, and run in, the folder")

    world, root, folders = two_folders(scratch / "parked", "parked")
    sessions(world, alpha, alpha_check, beta, beta_check, PM)
    branch = branch_of(root, "LAT-1")
    git(world.home, folders["b"], "checkout", "-q", "-b", branch)
    require_exit(root.worker(), 0, "the worker")
    require_parked_last(root, "LAT-3", f"web already has a branch {branch}")
    rebind(root, "leaf = (SELECT id FROM issues WHERE number = 3)")
    taken = Path(f"{world.claude}.taken").read_text()
    require_exit(root.run("answer", "LAT-3", "Go on."), 0, "answer")
    result = root.worker()
    require(result.stdout.splitlines()[0].startswith("park LAT-3") and Path(f"{world.claude}.taken").read_text() == taken, f"{result.stdout!r} {result.stderr!r}")
    said = str(query(root, "SELECT result FROM claims WHERE code = 'stuck'"))
    require(f"It was set up for the GitHub repository {GONE}" in said and "ask for it again in the same folder" in said, f"the owner is told {said}")
    print("PASS an old GitHub ask is answered, and refused as too late for its merged part; tried again it is planned against and run in the folder; a parked leaf still bound to the "
          "GitHub repository is stuck with a plain account and runs nothing")


def prove_settings(scratch):
    """The installCmd and pathPrepend a paths project sets on a discovered folder reach its build and verify sessions: the first in their prompts, the second in their PATH."""
    world = session_world(scratch)
    root = Root(world, "root", kind=None)
    suite = suite_of(world, "suite")
    for child in ("web", "empty"):
        shutil.rmtree(suite / child)
    file = project_file({"local": str(suite)})
    file["members"] = {"app": {"installCmd": "make setup-xyz", "pathPrepend": ["/opt/tool/bin"]}}
    file["paths"] = [str(suite)]
    write(root, "lattice", file)
    require_exit(root.run("init", "--repo", "lattice"), 0, "init")
    root.run("change", "--repo", "lattice", "Add the change file")
    sessions(world, SCOPED, BUILD, CHECK)
    require_exit(root.worker(), 0, "the worker")
    for number, role in ((1, "build"), (2, "verify")):
        prompt = Path(f"{world.claude}.prompt-{number}").read_text()
        env = json.loads(Path(f"{world.claude}.env-{number}").read_text())
        require("make setup-xyz" in prompt and "/opt/tool/bin" in env["PATH"].split(":"), f"the {role} session was given PATH {env['PATH']} and a prompt without the install command")
    print("PASS installCmd and pathPrepend set on a discovered folder reach its build and verify sessions")


PROOFS = (prove_delivers_each, prove_failed_check, prove_repair, prove_repair_two_folders, prove_split_repair_audit, prove_no_github, prove_goal_file, prove_gone_github_ask, prove_old_asks, prove_settings, prove_rewritten_branch, prove_one_checked_out)

if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-folder-members-") as scratch:
        for number, prove in enumerate(PROOFS):
            prove(Path(scratch).resolve() / str(number))
