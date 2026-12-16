"""Prove that a project file naming two plain git folders delivers a split ask as one branch in each, through the real API-free worker with the stand-in
model CLI: each folder gets only its own branch of the ask, the parent's live check reads both branches, and an owner who has the branch checked out in one
folder stops that part alone. A folder with its own gate is still refused among several."""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from folder_delivery import PM, answer, as_left, branch_of, controller_of, names_at, require_parked_last, results, SCOPED, sessions, tip, worked_in
from folder_projects import commit, require_parked, session_world
from http_oracle import require
from member_plan import member_plan
from parent_verify import block
from support.published import publish
from support.worker_world import Root, git, project_file, require_exit
from worker_scope import query
from worker_verify import finding, report, row

from lattice.runner.askbranch import deliver
from lattice.runner.rundir import composite_head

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
    """A parent's check that finds a defect parks the owner naming each folder with its own commit."""
    world, root, folders = two_folders(scratch, "failed")
    (alpha, alpha_check), (beta, beta_check) = BUILDS
    found = {"commands": ["true"], "output": {**report("rework", findings=[finding("it says one line", lines=[("a/alpha.txt", 1)])]), "head": "@COMPOSITE"}}
    sessions(world, alpha, alpha_check, beta, beta_check, found, PARENT, PM)
    branch = branch_of(root, "LAT-1")
    require_exit(root.worker(), 0, "the worker")
    ((code, result),) = query(root, "SELECT code, result FROM claims WHERE kind = 'owner'")
    asked = json.loads(result)["questions"][0]["q"]
    tips = {key: tip(world, folder, branch) for key, folder in folders.items()}
    require(code == "needs-input" and f"{branch} in app at {tips['a']}" in asked and f"{branch} in web at {tips['b']}" in asked and "it says one line" in asked,
            f"parked {code}: {asked!r}")
    for key, folder in folders.items():  # the owner commits the fix on each folder's ask branch, as the park asked
        tree = world.scratch / f"fixing-{key}"
        git(world.home, folder, "worktree", "add", "-q", str(tree), branch)
        commit(world, tree, f"fixed {key}")
        git(world.home, folder, "worktree", "remove", "--force", str(tree))
    fixed = {key: tip(world, folder, branch) for key, folder in folders.items()}
    answer(root, "LAT-1")
    result = root.worker()
    require_exit(result, 0, "the worker after the fix")
    require("done LAT-1 verify" in result.stdout.splitlines(), f"the fixed branches were not accepted: {result.stdout!r} {result.stderr!r}")
    controller = controller_of(world, root)
    for key, folder in folders.items():  # what is delivered next stands on the fix that was checked: without the record it reads as a foreign commit
        later = git(world.home, folder, "commit-tree", "-p", fixed[key], "-m", "later", f"{fixed[key]}^{{tree}}")
        git(world.home, folder, "branch", "later", later)  # a ref, so that the controller's clone fetches it
        left = deliver(root.path, controller, str(folder), branch, later)
        require(left.state == "holds" and left.tip == later, f"a commit after the owner's fix in {key} was {left}")
    print("PASS a parent's failed check over two folders parks the owner naming each folder's branch and its own commit, and once the owner's fix in each is checked what is delivered next stands on it")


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


PROOFS = (prove_delivers_each, prove_failed_check, prove_rewritten_branch, prove_one_checked_out, prove_gated_refused)

if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-folder-members-") as scratch:
        for number, prove in enumerate(PROOFS):
            prove(Path(scratch).resolve() / str(number))
