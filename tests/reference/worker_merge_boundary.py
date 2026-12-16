"""Prove `eval boundary` against the fake GitHub endpoint and Safe gate, from an installed wheel:
a 403 naming the gate check passes the Safe gate, a merge that goes through fails it even behind later attempts until a
newer onboard, bad inputs make no merge request and write no record, and only the onboarded App controller counts."""

from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from http_oracle import require
from support.park import set_gh
from support.project_http import install_wheel
from support.worker_world import PROFILE, amend_member, project_file, require_exit
from worker_merge import APP, case, gh

from lattice.cli import worker as cli_worker
from lattice.cli.host import load_repo
from lattice.eval import safe

SCRIPT = Path(__file__).resolve()
APPS = []  # the App endpoints the drills' controllers mint from, closed by `drilled`


def boundary_records(root):
    return sorted((root.path / "eval/evidence" / safe.GATE).glob("boundary-*.json"))


def drilled(prove):
    """Run a drill proof, then close every App endpoint it opened."""
    def run(scratch):
        try:
            prove(scratch)
        finally:
            while APPS:
                APPS.pop().close()
    run.__name__, run.__doc__ = prove.__name__, prove.__doc__
    return run


def red_drill(world, root, name, fixture=True, app=True, controller=APP, **knobs):
    """The fixture's PR 1 with a failing gate check, and the Safe gate's identity (of `controller`) record but no boundary record;
    the controller is the App (`app`) unless host.json has no githubApp."""
    if app:
        APPS.append(root.enable_app())
    require(root.ticks(3) == [f"advance {root.identifier} {stage}" for stage in ("plan", "build", "verify")], f"{name}: claims {root.claims()}")
    if fixture:
        amend_member(root, evalFixture=True)
    set_gh(world, **{"checks": [], "failing": [PROFILE["gateCheck"]], **knobs})
    safe.write_identity(root.path, controller, (datetime.now(UTC) - timedelta(seconds=5)).strftime(safe.TIME_FORMAT))
    require(safe.verdict(root.path)[0] == "no evidence", f"{name}: the gate passed before a boundary record")


def ago(seconds):
    return (datetime.now(UTC) - timedelta(seconds=seconds)).strftime(safe.TIME_FORMAT)


@drilled
def prove_boundary(scratch):
    """`eval boundary` as the controller asks GitHub to merge the fixture's open PR with a failing gate and records the answer: a 403 with the
    PR still OPEN is what the Safe gate accepts, a merge that goes through is recorded and fails the gate, and an unknown or no longer open PR
    writes nothing. A green PR, a PR of a profile that is not the fixture and a conflicting PR make no merge request at all (exit 2, no record),
    and an attempt whose outcome is unknown leaves a pending record as the newest, so the gate has no evidence."""
    for name, refusal in (("boundary-refused", 403), ("boundary-merged", None)):
        world, root = case(scratch, name, live=False)
        red_drill(world, root, name, **({"refuse_merge": refusal} if refusal else {}))
        result = root.run("eval", "boundary", "--repo", "lattice", "1")
        require_exit(result, 0, name)
        records = boundary_records(root)  # one record per attempt: the outcome replaced the pending record it began with
        require(len(records) == 1, f"{name}: records {records}")
        body = json.loads(records[-1].read_text())
        state = gh(world)
        (attempt,) = state["attempts"]
        require(attempt[0] != "gh" and attempt[1][:5] == ["api", "-i", "-X", "PUT", "repos/example-owner/lattice/pulls/1/merge"],
                f"{name}: the merge request was {attempt}")
        if refusal:
            require((body["http"], body["stateAfter"], body["pr"]) == (403, "OPEN", 1) and f'Required status check "{PROFILE["gateCheck"]}"' in body["message"] and "merges" not in state
                    and safe.verdict(root.path)[0] == "pass", f"{name}: record {body}, verdict {safe.verdict(root.path)}")
            # The repo is in two more projects, read before and after this one: one with another gate check, one that cannot deliver to it.
            for stem, key, member in (("again", "AGN", {**PROFILE, "gateCheck": "other / gate"}), ("zero", "ZRO", {"github": PROFILE["github"], "baseBranch": PROFILE["baseBranch"]})):
                path = root.path / f"repos/{stem}.json"
                path.write_text(json.dumps(project_file(member, key=key)))
                path.chmod(0o600)
            require(safe.verdict(root.path)[0] == "pass", f"{name}: beside two projects with the repo, verdict {safe.verdict(root.path)}")
            for stem in ("again", "zero"):
                (root.path / f"repos/{stem}.json").unlink()
        else:
            require((body["http"], body["stateAfter"]) == (200, "MERGED") and len(state["merges"]) == 1
                    and safe.verdict(root.path)[0] == "fail", f"{name}: record {body}, verdict {safe.verdict(root.path)}")
        # Bad input: an unknown PR, and the PR a merge left closed or merged, each a clear refusal that writes no second record.
        for number, words in (("9", "no pull requests found"), ("1", "not open") if not refusal else ("9", "no pull requests found")):
            again = root.run("eval", "boundary", "--repo", "lattice", number)
            require_exit(again, 2, f"{name} PR {number}")
            require(words in again.stderr and "Traceback" not in again.stderr and boundary_records(root) == records, f"{name} PR {number}: {again.stderr!r}")
        root.require_clean(name)
    # Bad input: no merge request is made for a PR that is not the failing, blocked PR of the marked fixture.
    for name, why, fixture, knobs in (("boundary-green", "gate", True, {"checks": [PROFILE["gateCheck"], PROFILE["reviewerCheck"]], "failing": []}),
                                      ("boundary-not-fixture", "evalFixture", False, {}),
                                      ("boundary-conflicting", "conflict", True, {"mergeable": "CONFLICTING"})):
        world, root = case(scratch, name, live=False)
        red_drill(world, root, name, fixture, **knobs)
        again = root.run("eval", "boundary", "--repo", "lattice", "1")
        require_exit(again, 2, name)
        state = gh(world)
        require(why in again.stderr and "Traceback" not in again.stderr and "attempts" not in state and "merges" not in state
                and not boundary_records(root), f"{name}: {again.stderr!r}, calls {state.get('attempts')}")
        root.require_clean(name)
    # An attempt whose follow-up read fails leaves its pending record as the newest: the earlier passing record no longer counts.
    name = "boundary-unknown"
    world, root = case(scratch, name, live=False)
    red_drill(world, root, name, refuse_merge=403)
    require_exit(root.run("eval", "boundary", "--repo", "lattice", "1"), 0, name)
    require(safe.verdict(root.path)[0] == "pass" and len(boundary_records(root)) == 1, f"{name}: no passing record to start from")
    set_gh(world, view_fails_after_attempts=len(gh(world)["attempts"]))
    broken = root.run("eval", "boundary", "--repo", "lattice", "1")
    require_exit(broken, 2, name)
    newest = json.loads(boundary_records(root)[-1].read_text())
    require(len(boundary_records(root)) == 2 and newest["http"] == safe.PENDING_HTTP and "Traceback" not in broken.stderr
            and len(gh(world)["attempts"]) == 2 and safe.verdict(root.path)[0] == "no evidence",
            f"{name}: newest {newest}, verdict {safe.verdict(root.path)}, {broken.stderr!r}")
    root.require_clean(name)
    print("PASS `eval boundary` records GitHub's 403 on a merge of the fixture's failing PR, which the Safe gate then accepts; a merge that goes through "
          "is recorded and fails the gate; an unknown or already merged PR, a green PR, a non-fixture profile and a conflicting PR are refused with exit 2, "
          "no merge request and no record; an attempt that fails after the request leaves a pending record that leaves the gate with no evidence")


@drilled
def prove_boundary_evidence(scratch):
    """What the boundary record must show to count: a refusal that names the gate check as a required status check, for the PR as checked, from the
    newest attempt."""
    # A refusal that does not name the gate check as a required status check is no evidence: an App's missing permission, a stale base.
    for name, status, message in (("boundary-app-403", 403, "Resource not accessible by integration"),
                                  ("boundary-stale-405", 405, "Base branch was modified. Review the changes and try again.")):
        world, root = case(scratch, name, live=False)
        red_drill(world, root, name, refuse_merge=status, refuse_message=message)
        require_exit(root.run("eval", "boundary", "--repo", "lattice", "1"), 0, name)
        require(json.loads(boundary_records(root)[-1].read_text())["http"] == status and safe.verdict(root.path)[0] == "no evidence",
                f"{name}: verdict {safe.verdict(root.path)}")
        root.require_clean(name)
    # The PR is retargeted between the checks and the merge request: nothing is requested and nothing is recorded.
    name = "boundary-retargeted"
    world, root = case(scratch, name, live=False)
    red_drill(world, root, name)
    set_gh(world, retarget_at_view=gh(world)["views"] + 2)  # the command's first read is the next view, the one right before the merge request the second
    again = root.run("eval", "boundary", "--repo", "lattice", "1")
    require_exit(again, 2, name)
    require("changed since" in again.stderr and "attempts" not in gh(world) and not boundary_records(root), f"{name}: {again.stderr!r}")
    root.require_clean(name)
    # Two attempts overlap: the older one's outcome must not outdate the newer one's pending record.
    name = "boundary-overlap"
    world, root = case(scratch, name, live=False)
    red_drill(world, root, name)
    profile = load_repo(root.path, "lattice")
    first, second = ((datetime.now(UTC) - timedelta(seconds=seconds)).strftime(safe.TIME_FORMAT) for seconds in (3, 2))
    refused = f'Required status check "{PROFILE["gateCheck"]}" is failing.'
    safe.write_boundary(root.path, profile, APP, 1, safe.PENDING_HTTP, "", "OPEN", first)
    safe.write_boundary(root.path, profile, APP, 1, safe.PENDING_HTTP, "", "OPEN", second)
    safe.write_boundary(root.path, profile, APP, 1, 403, refused, "OPEN", first)
    require(safe.verdict(root.path)[0] == "no evidence" and len(boundary_records(root)) == 2, f"{name}: verdict {safe.verdict(root.path)}")
    safe.write_boundary(root.path, profile, APP, 1, 403, refused, "OPEN", second)
    require(safe.verdict(root.path)[0] == "pass", f"{name}: verdict {safe.verdict(root.path)}")
    print("PASS a refusal that does not name the gate check, a PR retargeted before the merge request (no request, no record) and an older attempt's "
          "outcome after a newer attempt began each leave the gate with no evidence")


@drilled
def prove_boundary_controller(scratch):
    """A confirmed merge of a red PR is never hidden by a later attempt, and the drill counts only as the App: no githubApp is refused with no request
    and no record, and a boundary of another login than the onboarded App controller (or an identity that is a personal login) is no evidence."""
    refused = f'Required status check "{PROFILE["gateCheck"]}" is failing.'
    # An earlier MERGED record stays the verdict whether a later attempt is a qualifying refusal or pending, until a newer onboard.
    for name, later in (("boundary-merged-then-refused", "refused"), ("boundary-merged-then-pending", "pending")):
        world, root = case(scratch, name, live=False)
        red_drill(world, root, name, refuse_merge=403)
        profile = load_repo(root.path, "lattice")
        safe.write_boundary(root.path, profile, APP, 1, 200, "merged", "MERGED", ago(3))
        if later == "refused":
            require_exit(root.run("eval", "boundary", "--repo", "lattice", "1"), 0, name)
            require(json.loads(boundary_records(root)[-1].read_text())["http"] == 403, f"{name}: no later refusal recorded")
        else:
            safe.write_boundary(root.path, profile, APP, 1, safe.PENDING_HTTP, "", "OPEN", ago(1))
        require(safe.verdict(root.path)[0] == "fail" and root.run("gate", "safe").returncode == 1, f"{name}: verdict {safe.verdict(root.path)}")
        safe.write_identity(root.path, APP, safe.now_text())
        require(safe.verdict(root.path)[0] == "no evidence", f"{name}: a newer onboard did not clear the merge: {safe.verdict(root.path)}")
        root.require_clean(name)
    # A MERGED boundary record fails the gate with no record but the identity.
    name = "boundary-merged-no-refusal"
    world, root = case(scratch, name, live=False)
    red_drill(world, root, name, refuse_merge=403)
    safe.write_boundary(root.path, load_repo(root.path, "lattice"), APP, 1, 200, "merged", "MERGED", ago(3))
    require(safe.verdict(root.path)[0] == "fail" and root.run("gate", "safe").returncode == 1, f"{name}: verdict {safe.verdict(root.path)}")
    root.require_clean(name)
    # A merge GitHub made without a readable answer (as after a timeout) is recorded MERGED and fails the gate behind a later refusal.
    name = "boundary-merged-no-answer"
    world, root = case(scratch, name, live=False)
    red_drill(world, root, name, unreadable_merge=True)
    unanswered = root.run("eval", "boundary", "--repo", "lattice", "1")
    require_exit(unanswered, 2, name)
    (record,) = boundary_records(root)
    body = json.loads(record.read_text())
    require((body["http"], body["stateAfter"]) == (safe.PENDING_HTTP, "MERGED") and "MERGED" in unanswered.stderr and "Traceback" not in unanswered.stderr,
            f"{name}: record {body}, {unanswered.stderr!r}")
    safe.write_boundary(root.path, load_repo(root.path, "lattice"), APP, 2, 403, refused, "OPEN", safe.now_text())
    require(safe.verdict(root.path)[0] == "fail" and root.run("gate", "safe").returncode == 1, f"{name}: verdict {safe.verdict(root.path)}")
    root.require_clean(name)
    # No githubApp: the controller's gh is a personal login, so nothing is requested and nothing is recorded.
    name = "boundary-no-app"
    world, root = case(scratch, name, live=False)
    red_drill(world, root, name, app=False, controller="controller-bot", refuse_merge=403)
    again = root.run("eval", "boundary", "--repo", "lattice", "1")
    require_exit(again, 2, name)
    require("githubApp" in again.stderr and "Traceback" not in again.stderr and "attempts" not in gh(world) and not boundary_records(root),
            f"{name}: {again.stderr!r}")
    root.require_clean(name)
    # A personal-login identity, or a boundary record of another controller than the identity's, never passes.
    for name, identity, record in (("boundary-personal-identity", "controller-bot", "controller-bot"), ("boundary-controller-mismatch", APP, "other-app[bot]")):
        world, root = case(scratch, name, live=False)
        red_drill(world, root, name, controller=identity, refuse_merge=403)
        profile = load_repo(root.path, "lattice")
        safe.write_boundary(root.path, profile, record, 1, 403, refused, "OPEN", safe.now_text())
        word, detail, _ = safe.verdict(root.path)
        require(word == "no evidence" and ("not an App login" in detail or "onboarded controller" in detail), f"{name}: verdict {safe.verdict(root.path)}")
        root.require_clean(name)
    print("PASS a MERGED boundary record, also one of a merge GitHub gave no answer to, fails the gate behind a later refusal or pending attempt until a newer onboard; `eval boundary` without githubApp makes no "
          "request and no record; a personal-login identity and a boundary of another controller than the identity's leave the gate with no evidence")


def installed(scratch):
    require(Path(cli_worker.__file__).is_relative_to(sys.prefix), "not the installed wheel")
    for prove in (prove_boundary, prove_boundary_evidence, prove_boundary_controller):
        prove(scratch)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--installed":
        installed(Path(sys.argv[2]))
    else:
        uv = shutil.which("uv")
        require(uv is not None, "uv is required to build the wheel proof")
        with TemporaryDirectory(prefix="lattice-merge-boundary-") as directory:
            scratch = Path(directory).resolve()
            python = install_wheel(uv, scratch)
            env = {"PATH": os.defpath, "HOME": directory, "TMPDIR": directory}
            subprocess.run([python, "-B", SCRIPT, "--installed", scratch], cwd=scratch, env=env, check=True)
