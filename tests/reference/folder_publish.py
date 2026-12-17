"""Prove that the owner's one press on a finished ask publishes each git folder it changed, one repo after another, through the real API and worker with
the stand-in model CLI and gh, the remotes local bare repositories behind an insteadOf: a publish part per repo pushes the ask's branch, opens its pull request,
waits for the checks without holding the merge slot, and squash-merges the commit the press approved. The ask stays done, nothing in either folder moves, and
what cannot be published is refused or parked with a reason and merges nothing."""

import asyncio
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory

from folder_delivery import BUILD, CHECK, PM, SCOPED, as_left, branch_of, results, sessions, tip, verified
from folder_delivery import require_parked_last
from folder_projects import session_world
from folder_start import LIVE, asked, started_notes
from http_oracle import require
from member_plan import member_plan
from parent_verify import block
from project_files import FolderApi
from support import fake_gh
from support.published import PLAN, publish, two
from support.worker_world import GITHUB, Root, git, project_file, require_exit
from worker_scope import query
from worker_verify import report, row

SECOND = "example-owner/web"
BUILDS = (block("alpha.txt"), block("beta.txt"))
PARENT = {"commands": ["test -f a/alpha.txt", "test -f b/beta.txt"], "output": {**report("verified", [row("d1", "test -f a/alpha.txt")]), "head": "@COMPOSITE"}}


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
        others = {SECOND: {"origin": bare, "prs": []}}
    fake_gh.seed(world.gh, world.origin, "worker-bot", [], moved_at_view=moved, merge=state or {}, others=others)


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
    world, root, folders, branch = two_repos(scratch, "both", PENDING)
    left = {key: as_left(folder, branch) for key, folder in folders.items()}
    heads = {key: tip(world, folder, branch) for key, folder in folders.items()}
    claims = query(root, "SELECT count(*) FROM claims WHERE issue_id = (SELECT id FROM issues WHERE number = 1)")
    api = FolderApi(root)
    with api.running():
        pressed = api.send("POST", "/api/issues/LAT-1/publish", 200)
        require(len(pressed["parts"]) == 2, f"the press filed {pressed}")
        again = api.send("POST", "/api/issues/LAT-1/publish", 409)
        require("being published" in again["error"]["message"] and len(parts(root)) == 2, f"a second press while the parts run: {again}")
        asks = [row["identifier"] for rows in api.send("GET", "/api/work", 200)["asks"].values() for row in rows]
        require(asks == ["LAT-1"], f"the work list asks are {asks}: a publish part is no ask")
    require([repo for *_, repo in parts(root)] == [str(folders["a"]), str(folders["b"])], f"the parts are bound to {parts(root)}")
    first, second = (name for name, *_ in parts(root))
    require_exit(root.worker(), 0, "the worker while A's checks run")
    require(part_claims(root, first)[-1][2] == "publish-checks" and part_claims(root, second) == [] and not merged(world, SECOND)[0] and not merged(world, GITHUB)[0],
            f"B ran or merged before A: {part_claims(root, first)} {part_claims(root, second)}")
    with api.running():
        api.send("PATCH", f"/api/issues/{first}", 200, {"status": "canceled"})
        board = {item["identifier"]: item for item in api.send("GET", "/api/projects/LAT/board", 200)["issues"]}
    require([status for _, status, _ in parts(root)] == ["canceled", "canceled"] and query(root, "SELECT status FROM issues WHERE number = 1") == [("done",)],
            f"cancelling the first part left {parts(root)}")
    require(board[first]["closed"] is None and board[second]["closed"] is None, f"a cancelled part reads as a closed ask: {board[first]['closed']}")
    require_exit(root.worker(), 0, "the worker after the first part was cancelled")
    require(not merged(world, SECOND)[0] and not merged(world, GITHUB)[0], "the second repo merged though the first never did")
    with api.running():
        require(len(api.send("POST", "/api/issues/LAT-1/publish", 200)["parts"]) == 2, "the next press did not file parts again for what is not published")
    first, second = (name for name, status, _ in parts(root) if status != "canceled")
    settle_state(world, {})
    result = root.worker()
    require_exit(result, 0, "the worker")
    say = result.stdout.splitlines()
    require([line for line in say if line.startswith("done")] == [f"done {first} merge", f"done {second} merge"], f"the worker printed {result.stdout!r} {result.stderr!r}")
    require([status for _, status, _ in parts(root)] == ["canceled", "canceled", "done", "done"] and query(root, "SELECT status FROM issues WHERE number = 1") == [("done",)], f"{parts(root)}")
    require(query(root, "SELECT count(*) FROM claims WHERE issue_id = (SELECT id FROM issues WHERE number = 1)") == claims, "the ask was claimed again")
    for (key, repo, name) in (("a", GITHUB, "alpha.txt"), ("b", SECOND, "beta.txt")):
        pulls, pins = merged(world, repo)
        require(len(pulls) == 1 and pins == [heads[key]] and name in bare_files(world, repo), f"{repo}: merged {pulls} pinned to {pins}, not {heads[key]}; it holds {bare_files(world, repo)}")
        require(as_left(folders[key], branch) == left[key], f"something moved in {key}")
    with api.running():
        require(api.send("POST", "/api/issues/LAT-1/publish", 200)["parts"] == [] and len(parts(root)) == 4, "a press of a published ask filed parts")
    root.require_clean("published")
    print("PASS one press on a finished ask over two repos files a part for each, pushes, opens and squash-merges the approved head of A and then B, leaves the ask done and "
          "unclaimed and both folders as they were, and a press while the parts run, or after, files nothing; B waits while A's checks run, and cancelling A cancels B, which merges nothing, "
          "so the next press files both again")


def one_repo(scratch, name, *entries, state=None, moved=None):
    """A project of one folder on GitHub's repository, one change filed, its sessions, and the change run to its end."""
    world, root, folder = asked(scratch, name, *entries)
    served(world, root, state=state, moved=moved)
    require("done LAT-1 verify" in root.worker().stdout.splitlines(), f"the ask did not finish: {root.claims()}")
    return world, root, folder, branch_of(root, "LAT-1")


def say(api, ref, status=200, **options):
    return api.send("POST", f"/api/issues/{ref}/publish", status, **options)


def prove_refusals(scratch):
    world, root, folder, branch = one_repo(scratch, "refused", SCOPED, BUILD, CHECK, LIVE, PM)
    left, head = as_left(folder, branch), tip(world, folder, branch)
    root.run("change", "--repo", "lattice", "Another change")
    root.run("change", "--repo", "lattice", "An unfinished change")
    api = FolderApi(root)
    with api.running():
        api.send("PATCH", "/api/issues/LAT-2", 200, {"status": "canceled"})
        api.send("PATCH", "/api/issues/LAT-3", 200, {"paused": True})  # the worker leaves it unrun, as an ask not finished
        require("LAT-3 is todo" in say(api, "LAT-3", 409)["error"]["message"], "an ask that was not run was published")
        say(api, "LAT-999", 404)
        require("only a finished ask" in say(api, "LAT-2", 409)["error"]["message"], "a canceled ask was published")
        say(api, "LAT-1", 403, who=api.member())
        say(api, "LAT-1", 403, origin="https://elsewhere.example")
        require(not parts(root), f"a refused press filed {parts(root)}")
        part = say(api, "LAT-1")["parts"][0]
        message = say(api, part, 409)["error"]["message"]
        require("LAT-1" in message and "publish LAT-1" in message, f"a press on a part said {message!r}")
        retry = api.send("POST", f"/api/issues/{part}/retry", 409, {})["error"]["message"]
        require("LAT-1" in retry, f"try again on a part said {retry!r}")
    require_exit(root.worker(), 0, "the worker")
    pulls, pins = merged(world, GITHUB)
    require(len(pulls) == 1 and pins == [head] and as_left(folder, branch) == left, f"merged {pulls} {pins}")
    with closing(sqlite3.connect(root.path / "db/lattice.sqlite")) as db, db:  # the ask was reopened since and delivered a newer commit than the one the part merged
        db.execute("UPDATE issues SET publish_head = ? WHERE publish_for IS NOT NULL", ("0" * 40,))
    with api.running():
        require(len(say(api, "LAT-1")["parts"]) == 1, "a merge of an older commit was taken as the publication of the newer one")
    print("PASS a press is refused for an ask that is canceled, one that is no ask, a non-owner and a cross-origin page, for a part and for try-again on a part, naming the ask, and files nothing; "
          "the ask's own press merges the approved head, and a newer commit the ask delivered afterwards is not taken as published")


PENDING = {"check_fields": {"ci / gate": {"status": "in_progress", "conclusion": None}}}


def settle_state(world, merge):
    """Replace what the fake GitHub answers between two runs of the worker."""
    path = Path(f"{world.gh}.json")
    state = json.loads(path.read_text())
    path.write_text(json.dumps({**state, "merge": merge}))


def part_claims(root, part):
    return query(root, "SELECT c.state, c.kind, c.code FROM claims c JOIN issues i ON i.id = c.issue_id JOIN projects p ON p.id = i.project_id "
                       f"WHERE p.key || '-' || i.number = '{part}' ORDER BY c.rowid")


def red_check(world, root, part):
    """A red check stops the part with the check named and merges nothing; the owner's answer sends it back to wait."""
    settle_state(world, {"check_fields": {"ci / gate": {"status": "completed", "conclusion": "failure"}}})
    result = root.worker()
    require_exit(result, 0, "the worker with a red check")
    require(f"done {part} merge" not in result.stdout.splitlines() and not merged(world, GITHUB)[0], f"a red check merged: {result.stdout!r}")
    require_parked_last(root, part, "failed", "merged nothing")
    settle_state(world, PENDING)
    require_exit(root.run("answer", part, "Go on."), 0, "answer")
    require(f"park {part} merge" in root.worker().stdout.splitlines(), "the part did not wait again")


def refused_merge(world, root, part):
    """Where GitHub refuses a merge that skips no rule, the part never retries it as an administrator, and merges nothing: it ends canceled, and the ask stays done."""
    settle_state(world, {"restricted": True})
    require_exit(root.worker(), 0, "the worker where the owner's branch rules refuse the merge")
    attempts = json.loads(Path(f"{world.gh}.json").read_text())["attempts"]
    require(any("merge" in argv for _, argv in attempts) and not any("--admin" in argv for _, argv in attempts) and not merged(world, GITHUB)[0],
            f"a publish merge went around the branch rules: {attempts} {part_claims(root, part)}")
    require(query(root, f"SELECT status FROM issues WHERE number = {part.split('-')[1]}") == [("canceled",)], f"the refused part is not cancelled: {part_claims(root, part)}")


def prove_waiting(scratch):
    """A part waits on pending checks without holding the merge slot: a paused one is not claimed, a later ask is delivered meanwhile, a failing read of GitHub leaves the part waiting
    with the worker running, and the checks finishing is all the part needs."""
    world, root, folder, branch = one_repo(scratch, "waiting", SCOPED, BUILD, CHECK, LIVE, PM, state=PENDING)
    api = FolderApi(root)
    with api.running():
        part = say(api, "LAT-1")["parts"][0]
        api.send("PATCH", f"/api/issues/{part}", 200, {"paused": True})
    require_exit(root.worker(), 0, "the worker with a paused part")
    require(part_claims(root, part) == [], f"a paused part was claimed: {part_claims(root, part)}")
    with api.running():
        api.send("PATCH", f"/api/issues/{part}", 200, {"paused": False})
    result = root.worker()
    require_exit(result, 0, "the worker with pending checks")
    require(f"park {part} merge" in result.stdout.splitlines() and part_claims(root, part)[-1][2] == "publish-checks", f"{result.stdout!r} {part_claims(root, part)}")
    require(not merged(world, GITHUB)[0], "a pull request merged with its checks pending")
    sessions(world, SCOPED, BUILD, CHECK, LIVE, PM)
    with api.running():
        project = api.listed()["LAT"]["id"]
        later = api.send("POST", "/api/issues", 201, {"projectId": project, "title": "Add a second file", "description": "Add it", "stage": "plan"})["issue"]["identifier"]
        api.send("POST", f"/api/issues/{later}/dependencies", 201, {"dependsOn": "LAT-1"})
    result = root.worker()
    require_exit(result, 0, "the worker with a later ask")
    require(f"done {later} verify" in result.stdout.splitlines() and not merged(world, GITHUB)[0], f"{result.stdout!r}: the later ask was not delivered while the part waited")
    ((_, note),) = started_notes(root)[-1:]
    require("not published from Lattice" in note and 'LAT-1 "Add the change file"' in note, f"the later ask starts with {note!r}")
    red_check(world, root, part)
    settle_state(world, {**PENDING, "workflows_fail": True})
    result = root.worker()
    require_exit(result, 0, "the worker with a failing read of GitHub")
    require(f"probe failed: {part}" in result.stdout and part_claims(root, part)[-1][:2] == ("released", "owner") and not merged(world, GITHUB)[0], f"{result.stdout!r} {part_claims(root, part)}")
    refused_merge(world, root, part)
    with api.running():
        part = say(api, "LAT-1")["parts"][0]
    settle_state(world, {})
    result = root.worker()
    require_exit(result, 0, "the worker with finished checks")
    require(f"done {part} merge" in result.stdout.splitlines() and len(merged(world, GITHUB)[0]) == 1, f"{result.stdout!r} {part_claims(root, part)}")
    sessions(world, SCOPED, BUILD, CHECK, LIVE, PM)
    with api.running():
        last = api.send("POST", "/api/issues", 201, {"projectId": project, "title": "Add a third file", "description": "Add it", "stage": "plan"})["issue"]["identifier"]
    require_exit(root.worker(), 0, "the worker with a third ask")
    notes = [text for name, text in started_notes(root) if name == last]
    require(len(notes) == 1 and "not published from Lattice" in notes[0] and 'LAT-1 "' not in notes[0] and later in notes[0], f"the third ask starts with {notes}")
    print("PASS a part waiting for pending checks holds no merge slot, so the ask that depends on its ask is delivered meanwhile and its start comment names the unpublished change; a paused part "
          "is not claimed; a failing read of GitHub leaves it waiting with the worker running; a red check stops it and merges nothing, and the answer sends it back to wait; a merge GitHub's branch rules refuse is never retried with `--admin`; once the checks finish it merges, "
          "and the next start comment stops naming it")


def prove_split_in_one_folder(scratch):
    """A split ask with a prerequisite in a one-folder project is published as one part, from the ask and not from its prerequisite."""
    (first, first_check), (second, second_check) = block("contract.txt"), block("api.txt")
    missing = {"kind": "blocker", "title": "The change file is missing", "done_when": "change.txt exists",
               "evidence": [{"kind": "command", "command": "test -f change.txt", "result": "exit 1"}]}
    blocked = {"commands": ["test -f contract.txt"], "output": {"status": "blocked", "pr": None, "head": None, "questions": [], "discovered": [missing]}}
    second["commands"].insert(0, "test -f contract.txt && test -f change.txt")
    world, root, folder = asked(scratch, "split", first, first_check, blocked, {**SCOPED, "observe": "test -f contract.txt"}, BUILD, CHECK, CHECK, second, second_check,
                                verified("contract.txt", "api.txt", "change.txt"), PM)
    served(world, root)
    require(asyncio.run(publish(root, two(PLAN))) == "advance", "the plan was not published")
    require_exit(root.worker(), 0, "the split ask")
    require(query(root, "SELECT status FROM issues WHERE number = 1") == [("done",)], f"the ask did not finish: {root.claims()}")
    branch = branch_of(root, "LAT-1")
    head = tip(world, folder, branch)
    api = FolderApi(root)
    with api.running():
        message = say(api, "LAT-4", 409)["error"]["message"]
        require("LAT-1" in message and "publish LAT-1" in message, f"a press on the prerequisite said {message!r}")
        require(len(say(api, "LAT-1")["parts"]) == 1, "the ask was not published as one part")
    require_exit(root.worker(), 0, "the part")
    pulls, pins = merged(world, GITHUB)
    require(len(pulls) == 1 and pins == [head] and {"contract.txt", "api.txt", "change.txt"} <= bare_files(world, GITHUB), f"{pulls} {pins} {bare_files(world, GITHUB)}")
    print("PASS a split ask with a prerequisite in a one-folder project is published as one part carrying all its leaves, merged at the approved head, and its prerequisite cannot be pressed")


def prove_moved_branch(scratch):
    """GitHub already holds the ask's branch with a commit the press did not approve: the part pushes nothing over it, merges nothing and says why."""
    world, root, folder, branch = one_repo(scratch, "moved", SCOPED, BUILD, CHECK, LIVE, PM)
    side = world.scratch / "side"
    git(world.home, world.scratch, "clone", "-q", "-b", branch, str(folder), str(side))
    (side / "extra.txt").write_text("not approved\n")
    git(world.home, side, "add", ".")
    git(world.home, side, "commit", "-q", "-m", "extra")
    git(world.home, side, "push", "-q", f"https://github.com/{GITHUB}.git", f"HEAD:refs/heads/{branch}")
    api = FolderApi(root)
    with api.running():
        part = say(api, "LAT-1")["parts"][0]
    result = root.worker()
    require_exit(result, 0, "the worker")
    require_parked_last(root, part, f"GitHub already has a branch {branch}", "merged nothing")
    require(not merged(world, GITHUB)[0] and "extra.txt" not in bare_files(world, GITHUB), "something merged")
    print("PASS a branch GitHub already holds with a commit the press did not approve parks the part with that reason, and nothing is merged")


def prove_head_moved(scratch):
    """GitHub's branch gains a commit after the pull request is opened: the part merges nothing, whatever the checks say, and says why."""
    world, root, folder, branch = one_repo(scratch, "head", SCOPED, BUILD, CHECK, LIVE, PM, moved=1)
    api = FolderApi(root)
    with api.running():
        part = say(api, "LAT-1")["parts"][0]
    require_exit(root.worker(), 0, "the worker")
    require_parked_last(root, part, "not open at", "merged nothing")
    require(not merged(world, GITHUB)[0], "a head that was not approved merged")
    print("PASS a branch that gains a commit after its pull request is opened parks the part with that reason, and the commit nobody approved is not merged")


def prove_moved_after_checks(scratch):
    """GitHub's branch gains a commit between the read of the checks and the merge call: the merge is pinned to the approved commit, so GitHub refuses it and nothing is merged."""
    world, root, folder, branch = one_repo(scratch, "late", SCOPED, BUILD, CHECK, LIVE, PM, state={"push_after_checks": True})
    api = FolderApi(root)
    with api.running():
        part = say(api, "LAT-1")["parts"][0]
    require_exit(root.worker(), 0, "the worker")
    attempts = json.loads(Path(f"{world.gh}.json").read_text())["attempts"]
    require(any("merge" in argv for _, argv in attempts) and not merged(world, GITHUB)[0], f"a head that moved after the checks merged, or nothing tried: {merged(world, GITHUB)} {part_claims(root, part)}")
    print("PASS a branch that gains a commit after its checks were read is not merged: the merge call is pinned to the approved commit and GitHub refuses it")


def prove_no_remote(scratch):
    """A folder with no GitHub remote is named as kept on its branch: the part ends done with no push, no pull request and no merge, and does not count as published:
    once the owner gives the folder its remote the next press publishes."""
    world, root, folder, branch = one_repo(scratch, "kept", SCOPED, BUILD, CHECK, LIVE, PM)
    head = tip(world, folder, branch)
    git(world.home, folder, "remote", "remove", "origin")
    left = as_left(folder, branch)
    api = FolderApi(root)
    with api.running():
        part = say(api, "LAT-1")["parts"][0]
    require_exit(root.worker(), 0, "the worker")
    ((_, _, last),) = results(root, part)[-1:]
    require(query(root, "SELECT status FROM issues WHERE number = 2") == [("done",)] and "no GitHub remote" in last["kept"] and branch in last["kept"], f"the part ended {last}")
    require(not json.loads(Path(f"{world.gh}.json").read_text())["prs"] and as_left(folder, branch) == left, "a pull request was opened, or something moved")
    git(world.home, folder, "remote", "add", "origin", f"https://github.com/{GITHUB}.git")
    with api.running():
        again = say(api, "LAT-1")["parts"]
    require(len(again) == 1, f"a change kept on its branch was taken as published: {again}")
    require_exit(root.worker(), 0, "the worker with a remote")
    pulls, pins = merged(world, GITHUB)
    require(len(pulls) == 1 and pins == [head], f"merged {pulls} {pins}")
    print("PASS a folder with no GitHub remote is published as a part that ends done naming that the change is kept on its branch there, with no pull request and nothing moved; "
          "that part is not a publication, so once the folder has its remote the next press merges the change")


def prove_replanned(scratch):
    """An ask planned a second time after another ask finished still has one start comment, though the note on unpublished changes has changed since."""
    world, root, folder, branch = one_repo(scratch, "replanned", SCOPED, BUILD, CHECK, LIVE, PM)
    sessions(world, SCOPED, SCOPED, BUILD, CHECK, LIVE, PM)
    api = FolderApi(root)
    with api.running():
        project = api.listed()["LAT"]["id"]
        later = api.send("POST", "/api/issues", 201, {"projectId": project, "title": "Add a second file", "description": "Add it", "stage": "plan"})["issue"]["identifier"]
    require(root.ticks(1) == [f"advance {later} plan"], f"not planned: {root.claims()}")
    with api.running():
        api.send("PATCH", f"/api/issues/{later}", 200, {"paused": True})
        say(api, "LAT-1")
    require_exit(root.worker(), 0, "the worker publishing the first ask")
    with closing(sqlite3.connect(root.path / "db/lattice.sqlite")) as db, db:
        db.execute("UPDATE issues SET stage = 'plan' WHERE number = 2 OR title = 'Add a second file'")
    with api.running():
        api.send("PATCH", f"/api/issues/{later}", 200, {"paused": False})
    require_exit(root.worker(), 0, "the worker with the ask planned again")
    notes = [text for name, text in started_notes(root) if name == later]
    require(len(notes) == 1 and "not published from Lattice" in notes[0], f"the ask has {notes}")
    print("PASS an ask planned a second time after another ask was published has one start comment, not one for each note")


PROOFS = (prove_two_repos, prove_refusals, prove_waiting, prove_split_in_one_folder, prove_moved_branch, prove_head_moved, prove_moved_after_checks, prove_no_remote, prove_replanned)

if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-folder-publish-") as scratch:
        for number, prove in enumerate(PROOFS):
            prove(Path(scratch).resolve() / str(number))
