"""Prove that the owner's one press on a finished ask publishes each git folder it changed, one repo after another, through the real API and worker with
the stand-in model CLI and gh, the remotes local bare repositories behind an insteadOf: a publish part per repo pushes the ask's branch, opens its pull request,
waits for the checks without holding the merge slot, and squash-merges the commit the press approved. The ask stays done, nothing in either folder moves, and
what cannot be published is refused or parked with a reason and merges nothing."""

import asyncio
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from folder_delivery import BUILD, CHECK, PM, SCOPED, as_left, branch_of, results, sessions, tip, verified
from folder_delivery import require_parked_last
from folder_start import LIVE, asked, card_of, started_notes
from http_oracle import require
from parent_verify import block
from project_files import FolderApi
from support.folder_publishing import PENDING, SECOND, approve, bare_files, merged, one_repo, part_claims, parts, say, served, settle_state, two_repos
from support.published import PLAN, publish, two
from support.worker_world import GITHUB, git, require_exit
from worker_scope import query

def prove_two_repos(scratch):
    world, root, folders, branch = two_repos(scratch, "one/web", PENDING, ahead={"a": ["Local a"], "b": ["Local b"]})
    left = {key: as_left(folder, branch) for key, folder in folders.items()}
    heads = {key: tip(world, folder, branch) for key, folder in folders.items()}
    claims = query(root, "SELECT count(*) FROM claims WHERE issue_id = (SELECT id FROM issues WHERE number = 1)")
    api = FolderApi(root)
    with api.running():
        cards = api.send("GET", "/api/issues/LAT-1/trace", 200)["publish"]["repos"]
        require([(card["name"], card["commits"]) for card in cards] == [("web (a)", ["Local a"]), ("web (b)", ["Local b"])], f"same-named folders show {cards}")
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
    settle_state(world, {"main_checks": [], "pr_age": 3600})  # no workflow of A runs on main: none registered in ten minutes is settled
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
          "unclaimed and both folders as they were, and a press while the parts run, or after, files nothing; B waits while A's checks run, but not for checks that never register on A's main, and cancelling A cancels B, which merges nothing, "
          "so the next press files both again")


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
        db.execute("UPDATE claims SET result = json_set(result, '$.head', ?) WHERE json_extract(result, '$.pr') IS NOT NULL", ("0" * 40,))
    with api.running():
        require(len(say(api, "LAT-1")["parts"]) == 1, "a merge of an older commit was taken as the publication of the newer one")
    print("PASS a press is refused for an ask that is canceled, one that is no ask, a non-owner and a cross-origin page, for a part and for try-again on a part, naming the ask, and files nothing; "
          "the ask's own press merges the approved head, and a newer commit the ask delivered afterwards is not taken as published")


def refused_merge(world, root, part):
    """Where GitHub refuses a merge that skips no rule, the part never retries it as an administrator, and merges nothing: it stops for the owner with GitHub's reason, and the ask stays done."""
    settle_state(world, {"restricted": True})
    require_exit(root.worker(), 0, "the worker where the owner's branch rules refuse the merge")
    attempts = json.loads(Path(f"{world.gh}.json").read_text())["attempts"]
    require(any("merge" in argv for _, argv in attempts) and not any("--admin" in argv for _, argv in attempts) and not merged(world, GITHUB)[0],
            f"a publish merge went around the branch rules: {attempts} {part_claims(root, part)}")
    require_parked_last(root, part, "refused to merge", "prohibits the merge", pull=1)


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
    settle_state(world, {**PENDING, "workflows_fail": True})
    result = root.worker()
    require_exit(result, 0, "the worker with a failing read of GitHub")
    require(f"probe failed: {part}" in result.stdout and part_claims(root, part)[-1][:2] == ("released", "owner") and not merged(world, GITHUB)[0], f"{result.stdout!r} {part_claims(root, part)}")
    refused_merge(world, root, part)
    with api.running():
        part = approve(api)["parts"][0]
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
          "is not claimed; a failing read of GitHub leaves it waiting with the worker running; a merge GitHub's branch rules refuse is never retried with `--admin` and stops the part with GitHub's reason; once the checks finish it merges, "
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


def prove_reopened(scratch):
    """Three commits of the owner's go out with the first publish. An ask that then delivers a newer commit is not published, and its card lists none of the three."""
    world, root, folder = asked(scratch, "reopened", SCOPED, BUILD, CHECK, LIVE, PM)
    for subject in ("one", "two", "three"):
        (folder / f"{subject}.txt").write_text(f"{subject}\n")
        git(world.home, folder, "add", ".")
        git(world.home, folder, "commit", "-q", "-m", subject)
    served(world, root, state={"main_checks": [], "pr_age": 3600})
    require("done LAT-1 verify" in root.worker().stdout.splitlines(), f"the ask did not finish: {root.claims()}")
    first = card_of(root)
    require(first["state"] == "unpublished" and first["commits"] == ["three", "two", "one"], f"the card before publishing says {first}")
    api = FolderApi(root)
    with api.running():
        say(api, "LAT-1")
    require_exit(root.worker(), 0, "the worker publishing the first delivery")
    require(len(merged(world, GITHUB)[0]) == 1 and card_of(root)["state"] == "published", f"the first delivery was not published: {card_of(root)}")
    with closing(sqlite3.connect(root.path / "db/lattice.sqlite")) as db, db:  # the ask delivered a newer commit to its branch: no owner route reopens a merged leaf
        db.execute("UPDATE claims SET result = json_set(result, '$.merge', ?) WHERE issue_id = (SELECT id FROM issues WHERE number = 1) AND stage = 'merge' AND state = 'completed'", ("1" * 40,))
    again = card_of(root)
    require(again["state"] == "unpublished" and again["commits"] == [] and again["moreCommits"] == 0 and again["commitsUnknown"] is False, f"the card after the newer delivery says {again}")
    print("PASS an ask published with three commits of the owner's and then delivering a newer commit reads as not published, and its card no longer lists the three that the first publish sent")


PROOFS = (prove_two_repos, prove_refusals, prove_waiting, prove_split_in_one_folder, prove_moved_branch, prove_head_moved, prove_moved_after_checks, prove_no_remote, prove_replanned, prove_reopened)

if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-folder-publish-") as scratch:
        for number, prove in enumerate(PROOFS):
            prove(Path(scratch).resolve() / str(number))
