"""Prove that a publish part survives a kill at any step and stops, alone, where only the owner can help, through the real API and worker with the stand-in model CLI and
gh, the remotes local bare repositories behind an insteadOf. Killed after the push, after opening the pull request or after the merge, a restart ends with one pull request
merged once. The next repo waits for the checks on the earlier repo's merge commit, whatever they find. The verifier's rows and `evidence/verified` are posted once, and only at a
commit a verify checked. A branch that is gone or rewritten, an archived repo, a refused push, no login, a review a person must give, a closed pull request, checks that never
register and GitHub not answering three times each stop that part with the cause in words and merge nothing; a press clears it, refreshes the commit it merges, and is refused while a
part really runs or waits for GitHub."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from folder_delivery import BUILD, CHECK, PM, SCOPED, require_parked_last, results, sessions, tip
from folder_start import LIVE
from http_oracle import require
from lattice.team.reply import reply_prompt
from project_files import FolderApi
from support.folder_publishing import GITHUB, SECOND, approve, gh_state, merged, one_repo, part_claims, parts, run, say, set_state, settle_state, two_repos
from support.worker_world import git, require_exit
from worker_scope import query

FAILING = {"ci / gate": {"status": "completed", "conclusion": "failure"}}
MAIN_RED = {"main_check_fields": FAILING}


def worked(root, case):
    """One run of the worker that leaves no pause behind: GitHub failing is never the worker's own."""
    result = root.worker()
    require_exit(result, 0, case)
    require("paused" not in result.stdout and not root.journal().get("paused"), f"{case}: the worker paused: {result.stdout!r}")
    return result


def heads(root):
    return [head for head, in query(root, "SELECT publish_head FROM issues WHERE publish_for IS NOT NULL AND status NOT IN ('done', 'canceled') ORDER BY number")]


def evidence_at(world, repo, head):
    """(comments holding the verdict line for the head, evidence statuses on it): what GitHub was told of the verifier's rows."""
    state = gh_state(world, repo)
    comments = [comment for comment in state.get("comments", []) if f"verdict: verified @ {head}" in comment["body"]]
    return len(comments), len([status for status in state.get("statuses", []) if status["sha"] == head and status["context"] == "evidence/verified"])


def prove_next_repo_waits(scratch):
    """B starts only when the checks on A's merge commit have settled, and a red one there stops no one; a stopped A is cleared by a press that refreshes the commits of all the parts
    behind it, and is refused while A is queued or waiting."""
    world, root, folders, branch = two_repos(scratch, "order", {"main_checks": []})
    approved = {key: tip(world, folder, branch) for key, folder in folders.items()}
    set_state(world, closed={GITHUB: "true true true"})
    api = FolderApi(root)
    with api.running():
        first, second = say(api, "LAT-1")["parts"]
    worked(root, "the worker with the first repo archived")
    require_parked_last(root, first, "archived", "merged nothing")
    require(part_claims(root, second) == [] and not merged(world, GITHUB)[0] and not merged(world, SECOND)[0], "the second repo ran behind a stopped first")
    live = heads(root)
    with closing(sqlite3.connect(root.path / "db/lattice.sqlite")) as db, db:
        db.execute("UPDATE issues SET publish_head = ? WHERE publish_for IS NOT NULL", ("0" * 40,))
    with api.running():
        require(approve(api)["parts"] == [first, second], "the press on the stopped part did not name the parts behind it")
        require(heads(root) == live and query(root, f"SELECT status FROM issues WHERE number = {first.split('-')[1]}") == [("todo",)], f"the press left {heads(root)}")
        require("being published" in say(api, "LAT-1", 409)["error"]["message"], "a press on a part that is queued was not refused")
    set_state(world, closed={})
    worked(root, "the worker with the first repo open")
    require(part_claims(root, first)[-1][2] == "publish-checks" and len(merged(world, GITHUB)[0]) == 1, f"the first part did not merge and wait: {part_claims(root, first)} {results(root, first)}")
    require(part_claims(root, second) == [] and not merged(world, SECOND)[0], "the second repo started before the first repo's main checks registered")
    require(evidence_at(world, GITHUB, approved["a"]) == (1, 1), f"the verifier's rows: {evidence_at(world, GITHUB, approved['a'])}")
    with api.running():
        require("being published" in say(api, "LAT-1", 409)["error"]["message"], "a press on a part that waits for GitHub was not refused")
    settle_state(world, MAIN_RED)
    worked(root, "the worker with main's checks red")
    require([status for _, status, _ in parts(root)] == ["done", "done"] and merged(world, SECOND)[1] == [approved["b"]], f"the second repo did not follow a red main: {parts(root)}")
    ((_, _, result),) = results(root, first)[-1:]
    require("ci / gate" in " ".join(result["mainChecks"]), f"the red check on main is not in the first part's result: {result}")
    require(evidence_at(world, SECOND, approved["b"]) == (1, 1), "the second repo's evidence")
    print("PASS the next repo does not start while the checks on the earlier repo's merge commit have registered none, and does once they finish red, which the earlier part's result tells; a part stopped on "
          "an archived repo with a part behind it is cleared by a press that gives both the approved commits, while one that is queued or waiting for GitHub is refused; each repo has one comment of rows and one status")


def killed(root, world, ready, case):
    """A worker started on the part and killed once `ready` of what GitHub holds says it got that far."""
    proc = subprocess.Popen(root.command("worker", "--repo", "lattice", "--until-idle"), cwd=world.scratch, env=root.env(), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    deadline = monotonic() + 90
    while not ready(gh_state(world)):
        require(monotonic() < deadline, f"{case}: GitHub never got that far")
        sleep(0.1)
    proc.kill()
    proc.wait()


def final_checks(world, root, api, part):
    """Only this merge's green push run can release the final part, including across worker restarts."""
    head = gh_state(world)["prs"][0]["merge_oid"]
    settle_state(world, {"main_check_fields": {"ci / gate": {"status": "in_progress", "conclusion": None}}})
    worked(root, "pending final main checks")
    with api.running():
        asks = api.send("GET", "/api/work", 200)["asks"]
        trace = api.send("GET", "/api/issues/LAT-1/trace", 200)
        repo, = trace["publish"]["repos"]
    prompt = reply_prompt(head, trace, [], [], {"id": "status", "body": "Is it live?"}, {}, {})
    require(head[:7] in (repo["reason"] or "") and repo["reason"] in prompt and '"in_progress": true' in prompt,
            "the owner or PM lacks the outstanding main check")
    require(repo["state"] == "checks" and repo["pr"]["number"] == 1 and not asks["done"]
            and [(ask["identifier"], ask["state"]) for ask in asks["open"]] == [("LAT-1", "queued")], f"premature delivery: {repo} {asks}")

    settle_state(world, MAIN_RED)
    worked(root, "failed final main check")
    with api.running():
        repo, = api.send("GET", "/api/issues/LAT-1/trace", 200)["publish"]["repos"]
        decision, = api.send("GET", "/api/decisions", 200)["summary"]
        say(api, "LAT-1", 409)
    require(repo["state"] == "checks" and head[:7] in repo["reason"] and decision["priority"] == "P0", f"red main was not escalated: {repo} {decision}")
    claims = part_claims(root, part)
    for case, runs in [
        ("red", [run(head, 3, conclusion="failure")]),
        ("cancelled", [run(head, 4, conclusion="cancelled")]),
        ("rerun pending", [run(head, 5, status="in_progress", conclusion=None)]),
    ]:
        settle_state(world, {"main_runs": runs})
        worked(root, case)
        require(part_claims(root, part) == claims, f"reclaimed while main was {case}")
    settle_state(world, {"main_runs": [run(head, 6)]})
    print("PASS pending final CI leaves the ask open, red alerts once and cancelled and pending reruns cause no repeat claim")


def prove_killed(scratch):
    """A kill after the push, after opening the pull request and after the merge each ends with one pull request merged once."""
    world, root, folder, branch = one_repo(scratch, "killed", SCOPED, BUILD, CHECK, LIVE, PM, state={"hold_create": True, "hold": True})
    head = tip(world, folder, branch)
    git(world.home, folder, "push", "-q", f"https://github.com/{GITHUB}.git", f"{head}:refs/heads/{branch}")  # a worker killed right after its push
    api = FolderApi(root)
    with api.running():
        part = say(api, "LAT-1")["parts"][0]
    killed(root, world, lambda state: state["prs"], "the pull request was never opened")
    Path(f"{world.gh}.release-create").touch()
    require(len(gh_state(world)["prs"]) == 1 and not merged(world, GITHUB)[0], "the pull request was not left open by the killed worker")
    killed(root, world, lambda state: state.get("merges"), "the merge never landed")
    Path(f"{world.gh}.release").touch()
    require(len(merged(world, GITHUB)[0]) == 1 and query(root, f"SELECT status FROM issues WHERE number = {part.split('-')[1]}") != [("done",)], "the merge was not left landed with the part unsettled")
    final_checks(world, root, api, part)
    result = worked(root, "the worker after the kill")
    state = gh_state(world)
    require(f"done {part} merge" in result.stdout.splitlines() and len(state["prs"]) == 1 and len(state["creates"]) == 1 and len(merged(world, GITHUB)[0]) == 1,
            f"{result.stdout!r}: {len(state['prs'])} pull requests, merged {merged(world, GITHUB)}")
    require(len(state["attempts"]) == 1 and merged(world, GITHUB)[1] == [head] and evidence_at(world, GITHUB, head) == (1, 1), f"merged at {merged(world, GITHUB)[1]}; the evidence {evidence_at(world, GITHUB, head)}")
    ((_, _, done),) = results(root, part)[-1:]
    require(done["head"] == head and done["pr"] == 1 and query(root, "SELECT status FROM issues WHERE number = 1") == [("done",)], f"the part ended {done}")
    print("PASS a worker killed after its push, after opening the pull request and after the merge landed, and restarted each time, ends with one pull request merged once at the approved commit, "
          "one comment of the verifier's rows and its status, and the ask untouched")


def fixed(world, root, api, part, why, *words, pull=None):
    """The press that clears a stop, the run that meets the next one, and the stop it names, linking pull request `pull` where one is given."""
    with api.running():
        approve(api)
    worked(root, why)
    require_parked_last(root, part, *words, pull=pull)
    require(not merged(world, GITHUB)[1], f"{why}: the worker merged something")


STATE_STOPS = (
    ("with no login", ("not signed in",), {"signed_out": True}, {}),
    ("with the repo archived", ("archived",), {}, {GITHUB: "true true true"}),
    ("with no right to push", ("cannot push",), {}, {GITHUB: "false false true"}),
)


def unverified(world, root, api, part, folder, branch, approved):
    """Checks that have not registered yet are waited for; then the owner's own commit, which no verify checked, is merged with no rows posted."""
    set_state(world, merge={"checks": [], "pr_age": 0}, closed={})
    with api.running():
        approve(api)
    worked(root, "the worker with no check registered yet")
    require(part_claims(root, part)[-1][2] == "publish-checks", f"a repo whose checks have not registered yet did not wait: {part_claims(root, part)}")
    git(world.home, folder, "checkout", "-q", branch)
    (folder / "late.txt").write_text("not verified\n")
    git(world.home, folder, "add", ".")
    git(world.home, folder, "-c", "user.name=owner", "-c", "user.email=owner@example.test", "commit", "-q", "-m", "late")
    late = git(world.home, folder, "rev-parse", "HEAD")
    with closing(sqlite3.connect(root.path / "db/lattice.sqlite")) as db, db:
        db.execute("UPDATE issues SET publish_head = ? WHERE publish_for IS NOT NULL", (late,))
    set_state(world, merge={})
    result = worked(root, "the worker with the checks finished")
    require(f"done {part} merge" in result.stdout.splitlines() and merged(world, GITHUB)[1] == [late], f"{result.stdout!r}: merged {merged(world, GITHUB)}")
    require(evidence_at(world, GITHUB, late) == (0, 0) and evidence_at(world, GITHUB, approved) == (1, 1), "rows were posted at a commit no verify checked, or the verified commit's were posted twice")


def without_integration(world, root, api, part, later):
    path = root.path / "host.json"
    original = path.read_text()
    path.write_text(json.dumps({k: v for k, v in json.loads(original).items() if k not in ("ghBin", "controllerGithubConfigDir")}))
    result = worked(root, "the worker without a GitHub integration")
    require_parked_last(root, part, "ghBin", "controllerGithubConfigDir")
    require(f"done {later} verify" in result.stdout.splitlines() and not merged(world, GITHUB)[0], "missing integration affected local delivery")
    path.write_text(original)
    with api.running():
        approve(api)


def prove_stops(scratch):
    """Each cause only the owner can help stops the part alone, with a reason that names it, and the next press carries on; the last part merges a commit no verify checked, with no rows posted."""
    world, root, folder, branch = one_repo(scratch, "stops", SCOPED, BUILD, CHECK, LIVE, PM)
    approved = tip(world, folder, branch)
    sessions(world, SCOPED, BUILD, CHECK, LIVE, PM)
    api = FolderApi(root)
    with api.running():
        part = say(api, "LAT-1")["parts"][0]
        project = api.listed()["LAT"]["id"]
        later = api.send("POST", "/api/issues", 201, {"projectId": project, "title": "Add a second file", "description": "Add it", "stage": "plan"})["issue"]["identifier"]
    without_integration(world, root, api, part, later)
    set_state(world, merge={"unreachable": True})
    result = worked(root, "the worker with GitHub down")
    require_parked_last(root, part, "did not answer 3 times")
    require([kind for _, kind, _ in part_claims(root, part)] == ["owner", "retry", "retry", "owner"],
            f"GitHub down: {part_claims(root, part)}, {result.stdout!r}")
    with closing(sqlite3.connect(root.path / "db/lattice.sqlite")) as db, db:
        db.execute("UPDATE issues SET publish_head = ? WHERE publish_for IS NOT NULL", ("0" * 40,))
    for case, words, merge, closed in STATE_STOPS:
        set_state(world, merge=merge, closed=closed)
        fixed(world, root, api, part, f"the worker {case}", *words)
        require(heads(root) == [approved], f"the press gave {heads(root)}, not the approved {approved}")
    set_state(world, merge={}, closed={})
    hook = world.origin / "hooks/pre-receive"
    hook.write_text("#!/bin/sh\necho 'declined by a rule of the repo' >&2\nexit 1\n")
    hook.chmod(0o755)
    fixed(world, root, api, part, "the worker with the push refused", "refused the push")
    hook.write_text("#!/bin/sh\necho \"refusing to allow a GitHub App to create or update workflow \\`.github/workflows/ci.yml\\` without \\`workflows\\` permission\" >&2\nexit 1\n")
    fixed(world, root, api, part, "the worker with a workflow file refused", ".github/workflows/ci.yml", "workflow files")
    hook.unlink()
    set_state(world, merge={"review_decision": "REVIEW_REQUIRED"})
    fixed(world, root, api, part, "the worker with a review required", "needs a person's review", pull=1)
    require(len(gh_state(world)["prs"]) == 1, "another pull request was opened")
    prs = gh_state(world)["prs"]
    for status, target, reason in (("CLOSED", "main", "was closed"), ("OPEN", "elsewhere", "targets elsewhere"), ("MERGED", "elsewhere", "elsewhere")):
        prs[0].update(state=status, base=target)
        set_state(world, prs=prs)
        fixed(world, root, api, part, f"{status} against {target}", reason, pull=1)
    prs[0].update(state="OPEN", base="main")
    set_state(world, prs=prs)
    git(world.home, folder, "update-ref", f"refs/heads/{branch}", f"{approved}~1")
    fixed(world, root, api, part, "the worker with the branch rewritten", "was rewritten")
    git(world.home, folder, "update-ref", "-d", f"refs/heads/{branch}")
    fixed(world, root, api, part, "the worker with the branch deleted", "was deleted")
    git(world.home, folder, "update-ref", f"refs/heads/{branch}", approved)
    set_state(world, merge={"checks": [], "pr_age": 3600})
    fixed(world, root, api, part, "the worker with no check ever registered", "No check registered")
    require(evidence_at(world, GITHUB, approved) == (1, 1), f"the rows were not posted once at the verified commit: {evidence_at(world, GITHUB, approved)}")
    unverified(world, root, api, part, folder, branch, approved)
    print("PASS GitHub not answering three times, no login, an archived repo, no right to push, a refused push, a push that edits a workflow file, a review a person must give, a closed pull request, a branch rewritten, a branch deleted "
          "and checks that never register each stop only that part with the cause in words and merge nothing, never pausing the worker, and a press carries on with the approved commit; "
          "checks that have not registered yet are waited for; a commit no verify checked is merged with no rows posted, and the verified one has one comment and one status")


PROOFS = (prove_next_repo_waits, prove_killed, prove_stops)

if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-folder-publish-stops-") as scratch:
        for number, prove in enumerate(PROOFS):
            prove(Path(scratch).resolve() / str(number))
