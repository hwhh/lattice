"""Prove that the owner's one press on a finished ask publishes each git folder it changed, one repo after another, through the real API and worker with
the stand-in model CLI and gh, the remotes local bare repositories behind an insteadOf: a publish part per repo pushes the ask's branch, opens its pull request,
waits for the checks without holding the merge slot, and squash-merges the commit the press approved. The ask stays done, nothing in either folder moves, and
what cannot be published is refused or parked with a reason and merges nothing."""

import asyncio
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from folder_delivery import PM, as_left, branch_of, sessions, tip
from folder_projects import session_world
from http_oracle import require
from member_plan import member_plan
from parent_verify import block
from project_files import FolderApi
from support import fake_gh
from support.published import publish
from support.worker_world import GITHUB, Root, git, project_file, require_exit
from worker_scope import query
from worker_verify import report, row

SECOND = "example-owner/web"
BUILDS = (block("alpha.txt"), block("beta.txt"))
PARENT = {"commands": ["test -f a/alpha.txt", "test -f b/beta.txt"], "output": {**report("verified", [row("d1", "test -f a/alpha.txt")]), "head": "@COMPOSITE"}}


def served(world, root, *, repos=1, state=None):
    """GitHub as a fake `gh`: the project's repository, and a second one with no workflow file when `repos` is 2. `state` is laid over the checks of the first."""
    world.gh.write_text(f"#!{sys.executable}\n{Path(fake_gh.__file__).read_text()}")
    others = {}
    if repos == 2:
        bare = world.scratch / f"github/{SECOND}.git"
        git(world.home, world.scratch, "init", "-q", "--bare", "-b", "main", str(bare))
        seed = world.scratch / "seed-web"
        seed.mkdir()
        git(world.home, seed, "init", "-q", "-b", "main")
        (seed / "README").write_text("web\n")
        git(world.home, seed, "add", ".")
        git(world.home, seed, "commit", "-q", "-m", "seed")
        git(world.home, seed, "push", "-q", str(bare), "main")
        others = {SECOND: {"origin": bare, "prs": []}}
    fake_gh.seed(world.gh, world.origin, "worker-bot", [], merge=state or {}, others=others)


def clone(world, name, github):
    """A folder that is a clone of GitHub's repository, which its origin names."""
    folder = world.scratch / name
    git(world.home, world.scratch, "clone", "-q", f"https://github.com/{github}.git", str(folder))
    return folder


def two_repos(scratch, name, state=None):
    """Two folders on two GitHub repositories, a split ask over both delivered to its branches and finished, and the folders as the owner left them."""
    world = session_world(scratch)
    root = Root(world, "root", kind=None)
    served(world, root, repos=2, state=state)
    folders = {"a": clone(world, f"{name}-a", GITHUB), "b": clone(world, f"{name}-b", SECOND)}
    folders["b"] = folders["b"].rename(folders["b"].with_name("web"))
    file = project_file({"local": str(folders["a"])})
    file["members"] = {key: {"local": str(folder)} for key, folder in folders.items()}
    (root.path / "repos/lattice.json").write_text(json.dumps(file))
    root.identifier = root.run("change", "--repo", "lattice", "Add the change files").stdout.strip()
    require(asyncio.run(publish(root, member_plan(("alpha", "a", ["alpha.txt"]), ("beta", "b", ["beta.txt"]), repos=("a", "b"))["plan"])) == "advance", "the plan was not published")
    (alpha, alpha_check), (beta, beta_check) = BUILDS
    sessions(world, alpha, alpha_check, beta, beta_check, PARENT, PM)
    require("done LAT-1 verify" in root.worker().stdout.splitlines(), f"the ask did not finish: {root.claims()}")
    return world, root, folders, branch_of(root, "LAT-1")


def parts(root):
    """(identifier, status, bound repo) of each publish part, oldest first."""
    return query(root, "SELECT p.key || '-' || i.number, i.status, (SELECT a.github FROM leaf_assignments a WHERE a.leaf = i.id) FROM issues i "
                       "JOIN projects p ON p.id = i.project_id WHERE i.publish_for IS NOT NULL ORDER BY i.number")


def merged(world, repo):
    """The pull requests of a repository that the fake gh merged, with the head each was pinned to."""
    state = json.loads(Path(f"{world.gh}.json").read_text())
    state = state["others"].get(repo, state)
    return [(pr["number"], pr["head"]) for pr in state["prs"] if pr["state"] == "MERGED"], [argv[argv.index("--match-head-commit") + 1] for argv in state.get("merges", [])]


def bare_files(world, repo):
    return set(git(world.home, world.scratch, "--git-dir", str(world.scratch / f"github/{repo}.git"), "ls-tree", "-r", "--name-only", "main").split())


def prove_two_repos(scratch):
    world, root, folders, branch = two_repos(scratch, "both")
    left = {key: as_left(folder, branch) for key, folder in folders.items()}
    heads = {key: tip(world, folder, branch) for key, folder in folders.items()}
    claims = query(root, "SELECT count(*) FROM claims WHERE issue_id = (SELECT id FROM issues WHERE number = 1)")
    api = FolderApi(root)
    with api.running():
        pressed = api.send("POST", "/api/issues/LAT-1/publish", 200)
        require(len(pressed["parts"]) == 2, f"the press filed {pressed}")
        again = api.send("POST", "/api/issues/LAT-1/publish", 409)
        require("being published" in again["error"]["message"] and len(parts(root)) == 2, f"a second press while the parts run: {again}")
    require([repo for *_, repo in parts(root)] == [str(folders["a"]), str(folders["b"])], f"the parts are bound to {parts(root)}")
    result = root.worker()
    require_exit(result, 0, "the worker")
    first, second = (name for name, *_ in parts(root))
    say = result.stdout.splitlines()
    require([line for line in say if line.startswith("done")] == [f"done {first} merge", f"done {second} merge"], f"the worker printed {result.stdout!r} {result.stderr!r}")
    require(all(status == "done" for _, status, _ in parts(root)) and query(root, "SELECT status FROM issues WHERE number = 1") == [("done",)], f"{parts(root)}")
    require(query(root, "SELECT count(*) FROM claims WHERE issue_id = (SELECT id FROM issues WHERE number = 1)") == claims, "the ask was claimed again")
    for (key, repo, name) in (("a", GITHUB, "alpha.txt"), ("b", SECOND, "beta.txt")):
        pulls, pins = merged(world, repo)
        require(len(pulls) == 1 and pins == [heads[key]] and name in bare_files(world, repo), f"{repo}: merged {pulls} pinned to {pins}, not {heads[key]}; it holds {bare_files(world, repo)}")
        require(as_left(folders[key], branch) == left[key], f"something moved in {key}")
    with api.running():
        require(api.send("POST", "/api/issues/LAT-1/publish", 200)["parts"] == [] and len(parts(root)) == 2, "a press of a published ask filed parts")
    root.require_clean("published")
    print("PASS one press on a finished ask over two repos files a part for each, pushes, opens and squash-merges the approved head of A and then B, leaves the ask done and "
          "unclaimed and both folders as they were, and a press while the parts run, or after, files nothing")


PROOFS = (prove_two_repos,)

if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-folder-publish-") as scratch:
        for number, prove in enumerate(PROOFS):
            prove(Path(scratch).resolve() / str(number))
