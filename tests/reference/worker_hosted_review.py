"""Run enrolled native scope/build/verify/merge with a late review, then replay the gate on corrupt job identities."""

import asyncio
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from http_oracle import require
from support.agent_host import agent_in
from support.plan_world import nominate
from support.project_http import install_wheel
from support.worker_world import git, require_exit
from worker_merge import case, ended
from worker_plan import enroll, local_queue
from worker_verify import HONEST, TRACKED, merged_runs as completed, near_limit

from lattice.gate.merge import MergeStage
from lattice.runner.hosted_check import HostedCheck
from lattice.runner.session import Controller
from lattice.state.result_json import MAX_RESULT_BYTES, result_size
from lattice.stages.outcome import Advance, Attempt, Closed
from lattice.cli.host import load_repo
from lattice.worker.queue_models import Job
from lattice.worker.skills import require_pinned_skills

SCRIPT = Path(__file__).resolve()


def landed(outcome, why):
    """An issue with no parent that merges goes on to its live check, still holding the merge commit."""
    require(isinstance(outcome, Advance) and outcome.next_stage == "verify" and outcome.result.get("merge"), f"{why}: {outcome}")


async def refuse_conflict(stage, attempt, path, state):
    conflict = {**state, "merge": {**state["merge"], "merge_states": ["DIRTY"]},
                "hosted_fixture": {"run": {"status": "in_progress"}}}
    path.write_text(json.dumps(conflict))
    outcome = await stage.run(attempt)
    require(isinstance(outcome, Advance) and outcome.next_stage == "build", f"a pending review held a conflicting PR at merge: {outcome}")
    after = json.loads(path.read_text())
    require(after["attempts"] == state["attempts"] and "updates" not in after, "the conflicting PR attempted a merge or update")


async def move_while_read(world, stage, attempt, path, state):
    """A head pushed while the merge stage reads the hosted review goes back to verify at that head, and nothing merges."""
    branch = f"refs/heads/{state['prs'][0]['head']}"
    before = git(world.home, world.origin, "rev-parse", branch)
    path.write_text(json.dumps({**state, "attempt": 1, "hosted_fixture": {"moved": True}, "moved_at_view": state["views"] + 2}))
    outcome = await stage.run(attempt)
    pushed = git(world.home, world.origin, "rev-parse", branch)
    require(isinstance(outcome, Advance) and outcome.reason == f"moved@{pushed}" and pushed != before,
            f"a head pushed while the review was read was not sent back to verify: {outcome}")
    require(json.loads(path.read_text())["merges"] == state["merges"], "a head pushed while the review was read was merged")
    git(world.home, world.origin, "update-ref", branch, before)


async def land_now():
    return True


async def refuse(world, root, base):
    require_pinned_skills()  # worker startup checks the installed readiness script before using it
    queue = local_queue(root)
    issue = queue.show(root.identifier)
    # The merge stage as it was claimed: after the verify, before the merge and the live check the worker has since run.
    runs = tuple(run for run in await queue.runs(issue["id"]) if run["stage"] in ("plan", "build", "verify"))[:3]
    source = await queue.assignment(issue["id"], "merge", runs)
    claimed = {key: issue[key] for key in ("id", "identifier", "title", "description", "projectId")}
    job = Job.model_validate({"issue": {**claimed, "stage": "merge"}, "ancestors": [], "children": []})
    # The stage is driven here without a claim, so the queue's landing gate (proven in worker_owner_answer) always says land.
    attempt = Attempt(job, "hosted-proof", root.state, "proof", runs, assignment=source, begin_landing=land_now)
    controller = Controller(root.state / "controller-home", world.gh, world.host / "controller-gh", root.runs, agent_in(world.host))
    stage = MergeStage(controller, load_repo(root.path, "lattice"), pause_seconds=0.01, deadline_seconds=10)
    path = Path(f"{world.gh}.json")
    state = json.loads(path.read_text())
    require(state["attempt"] == 2 and state["woken_jobs"] == [801] and len(state["merges"]) == 1, "the early job was not rerun exactly once")
    landed(await stage.run(attempt), "restart could not adopt a merge with a consumed receipt")
    verified = next(run for run in runs if run["stage"] == "verify" and run["state"] == "completed")
    repo = {"id": stage.profile.hosted_review_repo_id}
    other = {"number": 2, "head": {"sha": verified["result"]["head"], "repo": repo}, "base": {"ref": stage.profile.base_branch, "repo": repo}}
    path.write_text(json.dumps({**state, "hosted_fixture": {"run": {"pull_requests": [other]}}}))
    require(isinstance(await stage.run(attempt), Closed), "restart adopted a run associated with a different PR")
    refused = {"job": {"steps": []}}
    path.write_text(json.dumps({**state, "hosted_fixture": refused}))
    external = await stage.run(attempt)
    require(isinstance(external, Closed) and "was merged" in external.reply, f"an unreviewed external merge was adopted, or its reply hides that it merged: {external}")
    state["prs"][0]["state"] = "OPEN"
    git(world.home, world.origin, "update-ref", "refs/heads/main", base)
    digest = verified["result"]["hostedReview"]["digest"]
    path.write_text(json.dumps({**state, "hosted_fixture": {"queue_next": True}}))
    check = HostedCheck.model_validate(verified["result"]["hostedReview"])
    decision = check.inspect(controller, stage.profile, 1, verified["result"]["head"], wake=False)
    after = json.loads(path.read_text())
    require(decision == "wait" and after["attempt"] == 3 and after["woken_jobs"] == state["woken_jobs"],
            f"newly queued review attempt should be awaited, got {decision}")
    for bad in (
        refused, {"run": {"event": "pull_request"}}, {"run": {"path": ".github/workflows/pr.yml"}},
        {"run": {"pull_requests": []}}, {"run": {"head_sha": "0" * 40}},
        {"run": {"repository": {"id": 917, "full_name": "example-owner/lattice", "private": True}}},
        {"job": {"head_sha": "1" * 40}}, {"job": {"run_id": 22}}, {"job": {"run_attempt": 1}},
        {"job": {"name": "product CI"}},
        {"job": {"steps": [{"name": f"Lattice assignment {digest}", "status": "completed", "conclusion": "skipped"}]}},
        {"job": {"steps": [{"name": f"Lattice assignment {'0' * 64}", "status": "completed", "conclusion": "success"}]}},
    ):
        path.write_text(json.dumps({**state, "hosted_fixture": bad}))
        outcome = await stage.run(attempt)
        require(isinstance(outcome, Closed), f"bad protected review was not refused: {outcome}")
        after = json.loads(path.read_text())
        require(after["merges"] == state["merges"] and after["woken_jobs"] == [801], "misdirected merge or second rerun")
    await refuse_conflict(stage, attempt, path, state)
    product = {"id": 982, "run_id": 81, "run_attempt": 1, "name": "product CI", "head_sha": verified["result"]["head"],
               "status": "completed", "conclusion": "success", "steps": []}
    path.write_text(json.dumps({**state, "attempt": 1, "hosted_fixture": {"other_jobs": [product]}}))
    require(isinstance(await stage.run(attempt), Closed) and json.loads(path.read_text())["woken_jobs"] == [801],
            "an early review in a mixed workflow was allowed to wake product CI")
    path.write_text(json.dumps({**state, "attempt": 1, "hosted_fixture": {"moved": True}}))
    require(isinstance(await stage.run(attempt), Closed) and json.loads(path.read_text())["woken_jobs"] == [801],
            "a PR whose head changed before rerun woke the stale job")
    await move_while_read(world, stage, attempt, path, state)
    older = [{**run, "result": {k: v for k, v in run["result"].items() if k != "hostedReview"}} if run is verified else run for run in runs]
    redo = await stage.run(replace(attempt, runs=tuple(older)))
    require(isinstance(redo, Advance) and redo.next_stage == "verify" and not redo.result.get("merge"), f"enrollment let a pre-enrollment verify merge: {redo}")
    path.write_text(json.dumps(state))
    landed(await stage.run(attempt), "already-consumed review could not merge")
    require(json.loads(path.read_text())["woken_jobs"] == [801], "already-consumed review triggered another job")


def merged(scratch, name, **kwargs):
    """An enrolled repository whose fake GitHub runs the protected review, worked through to done: its world, root and the base commit."""
    world, root = case(scratch, name, **kwargs)
    nominate(root, TRACKED)
    enroll(root)
    base = git(world.home, world.origin, "rev-parse", "refs/heads/main")
    library = str(SCRIPT.parent / "support")
    world.gh.write_text(f"#!{sys.executable} -B\nimport sys\nsys.path.insert(0, {library!r})\nfrom hosted_check_gh import main\nsys.exit(main(sys.argv[1:]))\n")
    result = root.worker()
    require_exit(result, 0, name)
    require(result.stdout == ended(root, "done"), f"native worker did not merge: {result.stdout!r} {root.show()!r}")
    return world, root, base


def full(scratch):
    """A verify that fills the queue's cap once the hosted review is on its result still merges, with the review and without the Done
    when: the Done when is measured against the whole result, the review included."""
    receipt = {"digest": "0" * 64, "submitted_at": "2000-01-01T00:00:00+00:00"}
    _, root, _ = merged(scratch, "hosted-full", verify={**HONEST, "output": near_limit(HONEST["output"], pr=1, head="@HEAD", hostedReview=receipt)})
    passed = next(row for row in completed(root) if row[:2] == ("verify", "merge"))[2]
    require("hostedReview" in passed and "doneWhen" not in passed and result_size(passed) <= MAX_RESULT_BYTES,
            f"the near-limit verify settled with keys {sorted(passed)}, {result_size(passed)} bytes")


def installed(scratch):
    world, root, base = merged(scratch, "hosted")
    asyncio.run(refuse(world, root, base))
    full(scratch)
    print("PASS enrolled worker wakes the early protected job once and merges its signed assignment. A matching job is reused, "
          "including on restart. Wrong workflow, event, repository, PR, head, job, and skipped or superseded receipts cannot merge.")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--installed":
        installed(Path(sys.argv[2]))
    else:
        uv = shutil.which("uv")
        require(uv is not None, "uv is required to build the wheel proof")
        with TemporaryDirectory(prefix="lattice-hosted-review-") as directory:
            scratch = Path(directory).resolve()
            python = install_wheel(uv, scratch)
            env = {"PATH": os.defpath, "HOME": directory, "TMPDIR": directory}
            subprocess.run([python, "-B", SCRIPT, "--installed", scratch], cwd=scratch, env=env, check=True)
