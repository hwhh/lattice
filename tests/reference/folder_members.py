"""Prove that a project file naming two plain git folders delivers a split ask as one branch in each, through the real API-free worker with the stand-in
model CLI: each folder gets only its own branch of the ask, the parent's live check reads both branches, and an owner who has the branch checked out in one
folder stops that part alone. A folder with its own gate is still refused among several."""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from folder_delivery import PM, as_left, branch_of, names_at, require_parked_last, results, sessions, tip, worked_in
from folder_projects import session_world
from http_oracle import require
from member_plan import member_plan
from parent_verify import block
from support.published import publish
from support.worker_world import Root, git, project_file, require_exit
from worker_verify import report, row

from lattice.runner.rundir import composite_head

BUILDS = (block("alpha.txt"), block("beta.txt"))
LIVE = ["test -f a/alpha.txt", "test -f b/beta.txt"]
PARENT = {"commands": LIVE, "output": {**report("verified", [row("d1", LIVE[0])]), "head": "@COMPOSITE"}}


def two_folders(scratch, name):
    """Two folders mid-work named by one project file, and an ask split into one part for each, planned and published."""
    world = session_world(scratch)
    root = Root(world, "root", kind=None)
    folders = {key: worked_in(world, f"{name}-{key}") for key in ("a", "b")}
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
    require_parked_last(root, "LAT-3", f"app already has a branch {branch}", f"git branch -m {branch}")
    require(tip(world, folders["a"], branch) and names_at(world, folders["a"], branch) == {"note.txt", "alpha.txt"}, "the other folder did not land")
    require(as_left(folders["b"], branch) == left, "the checked-out folder was touched")
    print("PASS a folder that has the ask branch checked out stops its part and says so, and the other folder lands")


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
    require(result.stdout.splitlines() == [f"a  {a}  HEAD  can deliver: yes", f"b  {b}  main  can deliver: no (a folder with its own gate in a multi-member project)"],
            f"init listed {result.stdout!r}")
    print("PASS a folder with its own gate among several is refused by name while the plain folder beside it delivers")


PROOFS = (prove_delivers_each, prove_one_checked_out, prove_gated_refused)

if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-folder-members-") as scratch:
        for number, prove in enumerate(PROOFS):
            prove(Path(scratch).resolve() / str(number))
