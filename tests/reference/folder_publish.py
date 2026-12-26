"""Prove that the owner's one press on a finished ask publishes each git folder it changed, one repo after another, through the real API and worker with
the stand-in model CLI and gh, the remotes local bare repositories behind an insteadOf: a publish part per delivery pushes its branch, opens its pull request,
waits for the checks without holding the merge slot, and squash-merges the commit the press approved. The ask stays done, nothing in either folder moves, and
what cannot be published is refused or parked with a reason and merges nothing."""

import asyncio
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from folder_delivery import BUILD, CHECK, PM, SCOPED, as_left, branch_of, held_up, results, sessions, tip, verified
from folder_delivery import require_parked_last
from folder_start import LIVE, asked, card_of, started_notes
from folder_rework import MAIN, RED, checked, fix, main_moves, prompt
from http_oracle import require
from lattice.gate.triggers import on_push
from parent_verify import AUDIT, api_block, block
from project_files import FolderApi
from support.folder_publishing import PENDING, SECOND, approve, bare_files, gh_state, merged, one_repo, part_claims, parts, run, say, served, settle_state, two_repos
from support.published import PLAN, publish, two
from support.worker_world import GITHUB, git, project_file, require_exit
from worker_scope import SCOPE_MODEL, query
from worker_verify import finding, report, row


def queued_checks(world, root, first, second):
    """Neither a slow PR nor a slow main releases the next part. A fresh job on an old PR waits quietly."""
    api = FolderApi(root)
    url = f"https://github.com/{GITHUB}/actions/runs/300/job/410"
    untrusted = url.replace("github.com", "g\u0131thub.com")
    check = {"ci / gate": {"status": "queued", "conclusion": None, "details_url": untrusted, "html_url": url}}

    def waiting(priority, merges):
        require_exit(root.worker(), 0, "the worker with queued checks")
        with api.running():
            decision, = (row for row in api.send("GET", "/api/decisions", 200)["summary"] if row["identifier"] == first)
            card, following = api.send("GET", "/api/issues/LAT-1/trace", 200)["publish"]["repos"]
        require(card["state"] == "checks" and decision["priority"] == priority, f"wrong wait: {card} {decision}")
        require(len(merged(world, GITHUB)[0]) == merges and not part_claims(root, second) and following["state"] == "waiting", "advanced past queued checks")
        if priority == "P3":
            require(card["reason"] is None, f"a fresh job raised an alarm: {card}")
            return
        reason = card["reason"]
        require(reason == decision["why"] and url in reason and untrusted not in reason, f"missing or unsafe job link: {card} {decision}")
        claims = part_claims(root, first)
        require_exit(root.worker(), 0, "another probe during the same wait")
        require(part_claims(root, first) == claims, "a repeated probe claimed a stalled part again")
        return reason

    pr = {"pr_age": 3600, "check_fields": check}
    settle_state(world, {**pr, "jobs": {"410": {"age": 30, "runner_id": 0}}})
    waiting("P3", 0)
    settle_state(world, {**pr, "jobs": {"410": {"age": 1200, "runner_id": 0}}})
    message = waiting("P0", 0)
    require("20m" in message and "unassigned" in message, f"wrong job age or assignment: {message}")
    settle_state(world, {"pr_age": 3600, "main_check_fields": check})  # the job read is refused
    message = waiting("P0", 1)
    require("main" in message and message.count("unknown") == 2, f"invented job details: {message}")
    print("PASS a new job waits quietly, each overdue queue alerts once with a trusted link and measured or unknown details, and only settlement releases the part")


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
    queued_checks(world, root, first, second)
    settle_state(world, {})  # the check on main finished green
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
          "unclaimed and both folders as they were, and a press while the parts run, or after, files nothing; B waits for A's checks on the PR and main, and cancelling A cancels B, which merges nothing, "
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


def late_main(world, root, api, part):
    workflow = "on: {push: {branches: [main], paths: ['**.py', '!examples/**.py']}}"
    require(not on_push(workflow, "main", lambda: ["README.md", "examples/nested/sample.py"]), "waited on an excluded path")
    settle_state(world, {"workflow_text": workflow,
                         "files": [["src/app.py"]], "pr_age": 3600, "main_runs": [], "main_checks": ["unrelated"]})
    require_exit(root.worker(), 0, "the final push workflow still absent after its deadline")
    head = gh_state(world)["prs"][0]["merge_oid"]
    claims = part_claims(root, part)
    with api.running():
        repo, = api.send("GET", "/api/issues/LAT-1/trace", 200)["publish"]["repos"]
    require(repo["state"] == "checks" and head[:7] in repo["reason"], f"an unrelated check masked a missing main run: {repo}")
    settle_state(world, {"main_runs": [run(head, 1, event="pull_request"), run(head, 2, branch="other"), run("1" * 40, 3)]})
    require_exit(root.worker(), 0, "other green runs")
    require(part_claims(root, part) == claims, "another branch, event or head released the wait")
    settle_state(world, {"main_runs": [run(head, 4, conclusion="failure")]})
    require_exit(root.worker(), 0, "the late workflow failed")
    with api.running():
        repo, = api.send("GET", "/api/issues/LAT-1/trace", 200)["publish"]["repos"]
    require(repo["state"] == "checks" and "failure" in repo["reason"], f"stale CI alert: {repo}")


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
    late_main(world, root, api, part)
    settle_state(world, {})
    result = root.worker()
    require_exit(result, 0, "the worker with finished checks")
    require(f"done {part} merge" in result.stdout.splitlines() and len(merged(world, GITHUB)[0]) == 1, f"{result.stdout!r} {part_claims(root, part)}")
    sessions(world, SCOPED, BUILD, CHECK, LIVE, PM)
    with api.running():
        last = api.send("POST", "/api/issues", 201, {"projectId": project, "title": "Add a third file", "description": "Add it", "stage": "plan",
                                                         "executionSettings": {"maxBlocks": 1}})["issue"]["identifier"]
    require_exit(root.worker(), 0, "the worker with a third ask")
    notes = [text for name, text in started_notes(root) if name == last]
    require(len(notes) == 1 and "not published from Lattice" in notes[0] and 'LAT-1 "' not in notes[0] and later in notes[0], f"the third ask starts with {notes}")
    print("PASS a part waiting for pending checks holds no merge slot, so the ask that depends on its ask is delivered meanwhile and its start comment names the unpublished change; a paused part "
          "is not claimed; a failing read of GitHub leaves it waiting with the worker running; a merge GitHub's branch rules refuse is never retried with `--admin` and stops the part with GitHub's reason; once the checks finish it merges, "
          "and the next start comment stops naming it")


def missing_evidence(world, root, api, contract, prerequisite, final):
    """An incomplete verifier record must stop the first delivery before a push and hold every later one."""
    with closing(sqlite3.connect(root.path / "db/lattice.sqlite")) as db, db:
        claim, evidence = db.execute("SELECT id, result FROM claims WHERE stage = 'verify' AND next_stage = 'merge' ORDER BY rowid LIMIT 1").fetchone()
        db.execute("UPDATE claims SET result = json_remove(result, '$.output.evidence') WHERE id = ?", (claim,))
    require_exit(root.worker(), 0, "the first part without evidence")
    sent = git(world.home, world.scratch, "--git-dir", str(world.origin), "for-each-ref", "--format=%(refname)", "refs/heads/lattice")
    require(not sent and not gh_state(world)["prs"] and not part_claims(root, prerequisite) and part_claims(root, contract)[-1][2] == "blocked",
            "a part without evidence reached GitHub or let its successor run")
    with closing(sqlite3.connect(root.path / "db/lattice.sqlite")) as db, db:
        db.execute("UPDATE claims SET result = ? WHERE id = ?", (evidence, claim))
    with api.running():
        require(approve(api)["parts"] == [contract, prerequisite, final], "the stopped publications were replaced")


def already_published(root, api, final):
    """A pre-upgrade database has just the aggregate part, with the source only on its first publishHead update."""
    with closing(sqlite3.connect(root.path / "db/lattice.sqlite")) as db, db:
        db.execute("UPDATE issues SET publish_for = NULL WHERE publish_for IS NOT NULL AND number != ?", (final.split("-")[1],))
        db.execute("""UPDATE outbox SET payload = json_set(payload, '$.issue.description', '{"scope":{}}')
                      WHERE type = 'issue.created' AND key IN (SELECT id FROM issues WHERE publish_for IS NOT NULL)""")
    with api.running():
        require(not say(api, "LAT-1")["parts"], "the earlier aggregate merge left its prefix unpublished")


def approve_repair(world, root, folder, branch, api, previous=None):
    ran = root.worker()
    require_exit(ran, 0, "the gate-file repair")
    with api.running():
        cards = api.send("GET", "/api/issues/LAT-1/trace", 200)["publish"]["repos"]
        card = cards[-1 if previous else 0]
        expected = {"contract.txt"} if previous else {"CODEOWNERS", "contract.txt"}
        review = card["branch"]
        require(set(card["gateFiles"]) == expected and review != branch and tip(world, folder, review).startswith(card["head"]), f"unreviewable repair: {card}")
        require(git(world.home, folder, "show", f"{review}:CODEOWNERS") == "* @owner" and len(merged(world, GITHUB)[0]) == (2 if previous else 0), "review branch lacks the pending repair")
        say(api, "LAT-1", 409, body={"parkClaimId": previous} if previous else {})
        approve(api)
        return card["parkClaimId"]


def delivered_parts(scratch):
    (first, first_check), (second, second_check) = block("contract.txt"), api_block()
    missing = {"kind": "blocker", "title": "The change file is missing", "done_when": "change.txt exists",
               "evidence": [{"kind": "command", "command": "test -f change.txt", "result": "exit 1"}]}
    blocked = {"commands": ["test -f contract.txt"], "output": {"status": "blocked", "pr": None, "head": None, "questions": [], "discovered": [missing]}}
    first["commands"][0] = "printf 'one\\n2\\n3\\n4\\n5\\n6\\n7\\n' > contract.txt"
    second["commands"][:0] = ["test -f contract.txt && test -f change.txt", "sed -e 's/^7$/last/' contract.txt > out && mv out contract.txt", "git add contract.txt"]
    world, root, folder = asked(scratch, "split", first, first_check, blocked, {**SCOPED, "observe": "test -f contract.txt"}, BUILD, CHECK, CHECK, second, second_check,
                                verified("contract.txt", "api.txt", "change.txt"), AUDIT, PM)
    (root.path / "repos/lattice.json").write_text(json.dumps(project_file({"local": str(folder), "ownerPaths": ["Contract.txt"]})))
    served(world, root, state={"check_fields": RED, "bad_count": 1})
    require(asyncio.run(publish(root, two(PLAN))) == "advance", "the plan was not published")
    require_exit(root.worker(), 0, "the split ask")
    require(query(root, "SELECT status FROM issues WHERE number = 1") == [("done",)], f"the ask did not finish: {root.claims()}")
    return world, root, folder, first_check


def prove_split_in_one_folder(scratch):
    """Three parts in one folder, including a prerequisite. The first and last edit the same file and both need fixes."""
    world, root, folder, first_check = delivered_parts(scratch)
    branch = branch_of(root, "LAT-1")
    head = tip(world, folder, branch)
    api = FolderApi(root)
    with api.running():
        message = say(api, "LAT-4", 409)["error"]["message"]
        require("LAT-1" in message and "publish LAT-1" in message, f"a press on the prerequisite said {message!r}")
        contract, prerequisite, final = say(api, "LAT-1")["parts"]
        say(api, "LAT-1", 409)
        api.send("PATCH", f"/api/issues/{prerequisite}", 200, {"paused": True})
    missing_evidence(world, root, api, contract, prerequisite, final)
    # A rework of a planned block raises the build and its verifier one model tier.
    sessions(world, {**fix("contract.txt", "fixed\\n2\\n3\\n4\\n5\\n6\\n7", "test ! -f change.txt && test ! -f api.txt",
                          "echo '* @owner' > CODEOWNERS && git add CODEOWNERS"), "model": SCOPE_MODEL},
             {**first_check, "model": SCOPE_MODEL})
    first_stop = approve_repair(world, root, folder, branch, api)
    ran = root.worker()
    require_exit(ran, 0, "the first part")
    pulls, pins = merged(world, GITHUB)
    require(len(pulls) == 1 and not {"change.txt", "api.txt"} & bare_files(world, GITHUB) and not part_claims(root, prerequisite),
            f"later work leaked or first rework failed: {ran.stdout} {ran.stderr} {part_claims(root, contract)}")
    require("the model validates a recorded response" in prompt(world, 1), "first fix lost its own scope")
    with api.running():
        api.send("PATCH", f"/api/issues/{prerequisite}", 200, {"status": "canceled"})
        middle, final = say(api, "LAT-1")["parts"]
        api.send("PATCH", f"/api/issues/{final}", 200, {"description": "changed after filing"})
    broken = report("rework", findings=[finding("the endpoint breaks the contract", lines=[("api.txt", 1)])])
    sessions(world, verified("change.txt", "contract.txt"), {"commands": ["test -f api.txt"], "output": broken},
             {**fix("api.txt", "compatible"), "model": SCOPE_MODEL}, {**checked("api.txt"), "model": SCOPE_MODEL})
    approve_repair(world, root, folder, branch, api, first_stop)
    ran = root.worker()
    require_exit(ran, 0, "the remaining parts")
    pulls, pins = merged(world, GITHUB)
    require(len(pulls) == len(set(branch for _, branch in pulls)) == 3 and len(pins) == 3, f"{pulls} {pins} {ran.stdout} {ran.stderr}")
    require(PLAN["done_when"][0] in prompt(world, 1) and "the endpoint breaks the contract" in prompt(world, 2), "the combined result escaped verification")
    require(tip(world, folder, branch) == head, "publishing moved the combined local branch")
    for part, pin in zip((contract, middle, final), pins, strict=True):
        require(any(stage == "verify" and following == "merge" and result["head"] == pin for stage, following, result in results(root, part)), f"{part} merged unverified")
    for name, content in (("contract.txt", "fixed\n2\n3\n4\n5\n6\nlast"), ("api.txt", "compatible"), ("change.txt", "one")):
        require(git(world.home, world.scratch, "--git-dir", str(world.origin), "show", f"main:{name}") == content, f"wrong {name} after replay")
    with api.running():
        cards = api.send("GET", "/api/issues/LAT-1/trace", 200)["publish"]["repos"]
        require(len({card["name"] for card in cards}) == 3, f"same-folder deliveries are indistinguishable: {cards}")
        require([card["pr"]["url"] for card in cards] == [f"https://github.com/{GITHUB}/pull/{number}" for number, _ in pulls], f"missing PR links: {cards}")
        require(not say(api, "LAT-1")["parts"] and len(gh_state(world)["prs"]) == 3, "repeat publication duplicated a part")
    already_published(root, api, final)
    print("PASS one local branch publishes in three verified PRs, preserves the first fix across overlapping edits, verifies the final fix against the whole ask and resumes only outstanding parts")


def prove_later_conflict(scratch):
    """Main holds another api.txt when the second part's turn comes: it is sent back to build with main's commit. A fix that never merges main stops it, and the next press builds again."""
    (first, first_check), (second, second_check) = block("contract.txt"), api_block()
    world, root, folder = asked(scratch, "conflict", first, first_check, second, second_check, verified("contract.txt", "api.txt"), AUDIT, PM)
    served(world, root)
    require(asyncio.run(publish(root, two(PLAN))) == "advance", "the plan was not published")
    require_exit(root.worker(), 0, "the split ask")
    api = FolderApi(root)
    with api.running():
        _, later = say(api, "LAT-1")["parts"]
        api.send("PATCH", f"/api/issues/{later}", 200, {"paused": True})
    require_exit(root.worker(), 0, "the first part")
    git(world.home, world.scratch / "work", "pull", "-q", "origin", "main")
    news = main_moves(world, "api.txt", "someone else's\n")
    def resume():
        api.send("PATCH", f"/api/issues/{later}", 200, {"paused": False})

    merging = f"git merge -q --no-edit {MAIN} || true"
    for press, *entries in ((resume, fix("aside.txt"), checked("aside.txt")), (lambda: say(api, "LAT-1"), fix("api.txt", "both", merging), checked("api.txt"))):
        sessions(world, *({**entry, "model": SCOPE_MODEL} for entry in entries))
        with api.running():
            press()
        require_exit(root.worker(), 0, "publishing over the conflict")
        require(news in prompt(world, 0), "the build was not told what to merge")
    pulls, pins = merged(world, GITHUB)
    require(len(pulls) == len(pins) == 2, f"{pulls} {pins} {root.claims()}")
    require(git(world.home, world.scratch, "--git-dir", str(world.origin), "show", "main:api.txt") == "both" and "contract.txt" in bare_files(world, GITHUB), "main lacks a part")
    print("PASS a later part that conflicts with main goes back to build with main's commit; a fix that leaves main out stops it, and the next press has it built again and merged")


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
    served(world, root, state={"main_checks": [], "workflow_text": "on: pull_request", "main_runs": []})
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
    print("PASS a PR-only workflow with no checks on main publishes and an ask published with three commits of the owner's and then delivering a newer commit reads as not published, and its card no longer lists the three that the first publish sent")


def prove_audit_replay(scratch):
    """Two findings on the same line. The repair itself splits, but the requested delivery stays in two parts."""
    findings = [{"claim": claim, "part": part, "correctness": part == "black-box", "evidence": [{"path": "api.txt", "line": 1}]}
                for claim, part in (("Reject empty input", "black-box"), ("Report its index", "engineering"))]
    original = verified("contract.txt", "api.txt")
    world, root, folder = asked(scratch, "audit", *block("contract.txt"), *api_block(), original, {**AUDIT, "output": {"findings": findings}})
    served(world, root)
    require(asyncio.run(publish(root, two(PLAN))) == "advance", "the plan was not published")
    require(root.ticks(7)[-1] == "repair LAT-1 verify", f"the audit did not file a repair: {root.claims()}")
    api = FolderApi(root)
    with api.running():
        say(api, "LAT-1", 409)
    require(asyncio.run(publish(root, two(PLAN))) == "advance", "the repair did not split")
    checks = ["test -f contract.txt", "grep -q reject api.txt", "grep -q index api.txt"]
    combined = {"commands": checks, "output": report("verified", [row(f"d{i}", cmd) for i, cmd in enumerate(checks, 1)])}
    _, first_check = block("api.txt")
    _, check = api_block()
    sessions(world, fix("api.txt", "reject", "grep -qx one api.txt"), first_check, fix("api.txt", "reject at index", "grep -qx reject api.txt"), check,
             original, AUDIT, PM, combined, PM)
    ran = root.worker()
    require_exit(ran, 0, "the audit repair")
    require("done LAT-1 verify" in ran.stdout and not parts(root) and not gh_state(world)["prs"], f"{ran.stdout} {ran.stderr} {root.claims()}")
    head = tip(world, folder, branch_of(root, "LAT-1"))
    local = results(root, "LAT-1")[-1][2]
    require(local["head"] == head and all(item["claim"] in str(local["doneWhen"]) for item in findings), f"missing local verification: {local}")
    with api.running():
        first, final = say(api, "LAT-1")["parts"]
    sessions(world, original, combined)  # the first replay verdict omits both audit criteria
    ran = root.worker()
    require_exit(ran, 0, "publication of the repaired ask")
    pulls, pins = merged(world, GITHUB)
    require(len(pulls) == len(pins) == 2 and "retry " + final + " verify" in ran.stdout, f"{pulls} {pins} {ran.stdout} {ran.stderr}")
    replayed = next(result for stage, following, result in results(root, final) if (stage, following) == ("verify", "merge"))
    require(replayed["doneWhen"] == local["doneWhen"] and replayed["head"] == pins[1] and pins[0] == results(root, "LAT-3")[-1][2]["merge"],
            f"publication lost the first boundary or the final proof: {replayed}")
    require(git(world.home, world.origin, "show", "main:api.txt") == "reject at index", "the overlapping repairs did not reach main")
    with api.running():
        require(not say(api, "LAT-1")["parts"] and len(parts(root)) == 2, f"{first} or {final} was published twice")
    print("PASS a split audit repair folds into the second of two ordered PRs and the final replay must prove both findings again")


def prove_repaired(scratch):
    """An ask repaired twice is one delivery: neither the commit nor the first repair that failed its live check is published alone."""
    def broken(name):
        return {"commands": ["true"], "output": report("rework", findings=[finding(f"{name} is wrong", lines=[(name, 1)])])}

    world, root, folder = asked(scratch, "repaired", SCOPED, BUILD, CHECK, broken("change.txt"), SCOPED, block("one.txt")[0], verified("one.txt"),
                                broken("one.txt"), SCOPED, block("two.txt")[0], verified("two.txt"), CHECK, PM)
    served(world, root)
    held_up(world, root, folder)
    ran = root.worker()
    require_exit(ran, 0, "the ask repaired twice")
    require(ran.stdout.count("repair LAT-1 verify") == 2 and ran.stdout.endswith("done LAT-1 verify\nidle\n"), f"{ran.stdout} {ran.stderr}")
    api = FolderApi(root)
    with api.running():
        filed = say(api, "LAT-1")["parts"]
    head = tip(world, folder, branch_of(root, "LAT-1"))
    require(len(filed) == 1 and query(root, "SELECT publish_head FROM issues WHERE publish_for IS NOT NULL") == [(head,)], f"{filed} is not the checked commit alone")
    print("PASS an ask repaired twice files one part, for the commit its last live check passed")


PROOFS = (prove_repaired, prove_two_repos, prove_refusals, prove_waiting, prove_split_in_one_folder, prove_later_conflict, prove_moved_branch, prove_head_moved, prove_moved_after_checks, prove_no_remote, prove_replanned, prove_reopened, prove_audit_replay)

if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-folder-publish-") as scratch:
        for number, prove in enumerate(PROOFS):
            prove(Path(scratch).resolve() / str(number))
