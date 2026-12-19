"""What the publish proofs share: GitHub as the fake `gh` over the project's repository (and a second one), a finished ask over one or two folders, and what the
worker left in GitHub and the database after it."""

import json
from pathlib import Path
import sys

from folder_delivery import PM, branch_of, sessions
from folder_projects import session_world
from folder_start import asked
from http_oracle import require
from member_plan import member_plan
from parent_verify import block
from support import fake_gh
from support.plan_world import review
from support.worker_world import GITHUB, Root, git, project_file
from worker_plan import planning, scope
from worker_scope import query
from worker_verify import report, row

SECOND = "example-owner/web"
JOB = "main"  # the one job of the repo's main workflow
BUILDS = (block("alpha.txt"), block("beta.txt"))
PARENT = {"commands": ["test -f a/alpha.txt", "test -f b/beta.txt"], "output": {**report("verified", [row("d1", "test -f a/alpha.txt")]), "head": "@COMPOSITE"}}


def run(head, number, jobs=((JOB, "success"),), sha=None, branch="main", event="push", status="completed", conclusion="success"):
    """A workflow run of `head` as the fake `gh` lists it, with its jobs."""
    return {"id": number, "head_sha": sha or head, "head_branch": branch, "event": event, "status": status, "conclusion": conclusion,
            "jobs": [{"name": name, "conclusion": result} for name, result in jobs]}


def served(world, root, *, repos=1, state=None, moved=None):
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
        others = {SECOND: {"origin": bare, "prs": [], "merge": {"main_checks": []}}}
    fake_gh.seed(world.gh, world.origin, "worker-bot", [], moved_at_view=moved, merge={"main_check_fields": {}, **(state or {})}, others=others)


def clone(world, name, github):
    """A folder that is a clone of GitHub's repository, which its origin names."""
    folder = world.scratch / name
    git(world.home, world.scratch, "clone", "-q", f"https://github.com/{github}.git", str(folder))
    return folder


def two_repos(scratch, first, state=None, ahead=None):
    """Two folders on two GitHub repositories, a split ask over both planned, delivered to its branches and finished by the worker, and the folders as the owner
    left them. `ahead` are the subjects of commits the owner made in each folder, by its key, that GitHub does not have."""
    world = session_world(scratch)
    root = Root(world, "root", kind=None)
    served(world, root, repos=2, state=state)
    folders = {"a": clone(world, first, GITHUB), "b": clone(world, "web", SECOND)}
    for key, subjects in (ahead or {}).items():
        for number, subject in enumerate(subjects):
            (folders[key] / f"mine{number}.txt").write_text(f"{subject}\n")
            git(world.home, folders[key], "add", ".")
            git(world.home, folders[key], "commit", "-q", "-m", subject)
    file = project_file({"local": str(folders["a"])})
    file["members"] = {key: {"local": str(folder)} for key, folder in folders.items()}
    (root.path / "repos/lattice.json").write_text(json.dumps(file))
    root.identifier = root.run("change", "--repo", "lattice", "Add the change files").stdout.strip()
    (alpha, alpha_check), (beta, beta_check) = BUILDS
    planned = member_plan(("alpha", "a", ["alpha.txt"]), ("beta", "b", ["beta.txt"]), repos=("a", "b"))
    sessions(world, scope(), planning(planned), planning(review("pass")), alpha, alpha_check, beta, beta_check, PARENT, PM)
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


def one_repo(scratch, name, *entries, state=None, moved=None):
    """A project of one folder on GitHub's repository, one change filed, its sessions, and the change run to its end."""
    world, root, folder = asked(scratch, name, *entries)
    served(world, root, state=state, moved=moved)
    require("done LAT-1 verify" in root.worker().stdout.splitlines(), f"the ask did not finish: {root.claims()}")
    return world, root, folder, branch_of(root, "LAT-1")


def say(api, ref, status=200, **options):
    return api.send("POST", f"/api/issues/{ref}/publish", status, **options)


def approve(api):
    """Approve the exact stop shown on the finished ask."""
    repos = api.send("GET", "/api/issues/LAT-1/trace", 200)["publish"]["repos"]
    stopped, = (repo for repo in repos if repo["state"] == "stopped")
    return say(api, "LAT-1", body={"parkClaimId": stopped["parkClaimId"]})


PENDING = {"check_fields": {"ci / gate": {"status": "in_progress", "conclusion": None}}}


def settle_state(world, merge):
    """Replace what the fake GitHub answers between two runs of the worker."""
    path = Path(f"{world.gh}.json")
    state = json.loads(path.read_text())
    path.write_text(json.dumps({**state, "merge": merge}))


def part_claims(root, part):
    return query(root, "SELECT c.state, c.kind, c.code FROM claims c JOIN issues i ON i.id = c.issue_id JOIN projects p ON p.id = i.project_id "
                       f"WHERE p.key || '-' || i.number = '{part}' ORDER BY c.rowid")


def gh_state(world, repo=GITHUB):
    """What the fake GitHub holds of a repository: its pull requests, comments, statuses and merges."""
    state = json.loads(Path(f"{world.gh}.json").read_text())
    return state["others"].get(repo, state)


def set_state(world, **keys):
    """Replace top-level keys of what the fake GitHub answers between two runs of the worker."""
    path = Path(f"{world.gh}.json")
    path.write_text(json.dumps({**json.loads(path.read_text()), **keys}))
