"""Prove the worker merges only onto a base branch head that has a finished green run of the profile's main workflow and job,
from an installed wheel, in the merge proof's world. A newest matching run that failed parks `prerequisites` with no merge
call and the cause clears; the park stays while main is not green and is requeued, then merged pinned to the head, once it is.
A green main job, on the jobs' second page, merges. The live check after the merge has no CI of its own, so it judges main from
main-gate's run at the merged head: with no run there, or a red one, it parks `prerequisites` with no session, and once the run is
green it is requeued and its session is given that run. An idle lane admits cleared parks while another lane's session is held."""

from datetime import UTC, datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from http_oracle import require
from member_citations import EFFORT, MODEL
from support.park import set_gh, stays
from support.project_http import install_wheel
from support.worker_world import PROFILE, git, require_exit
from worker_build import branch_head
from worker_merge import LOOSE, case, drop_ci, ended, gh
from worker_scope import SCOPE, SCOPE_MODEL, query

from lattice.cli import worker as cli_worker
from lattice.cli.push import message
from lattice.worker.oracle import ORACLE_TOOLS
from lattice.worker.scope import SCOPE_TOOLS

SCRIPT = Path(__file__).resolve()
JOB = PROFILE["mainJob"]


def run(head, number, jobs=((JOB, "success"),), sha=None, branch="main", event="push", status="completed", conclusion="success", attempt=2):
    return {"id": number, "head_sha": sha or head, "head_branch": branch, "event": event, "status": status, "conclusion": conclusion,
            "run_attempt": attempt, "jobs": [{"name": name, "conclusion": result} for name, result in jobs]}


SEEDS = {  # the base branch's runs, newest first, each a world where its head has a finished run that is not green
    "failed": lambda head: [run(head, 1, conclusion="failure")],
    "cancelled": lambda head: [run(head, 1, conclusion="cancelled")],
    "job skipped": lambda head: [run(head, 1, jobs=[(JOB, "skipped")])],
    "no such job": lambda head: [run(head, 1, jobs=[("other", "success")])],
    "job twice": lambda head: [run(head, 1, jobs=[(JOB, "success"), ("other", "success"), (JOB, "failure")])],
}
PENDING = {  # worlds where it has none yet, or one still going: main is not red, so the park waits, quietly
    "no run at the head": lambda head: [run(head, 1, sha="1" * 40)],
    "run going": lambda head: [run(head, 1, status="in_progress", conclusion=None)],
}
WAY_OUT = "re-run it, or land the fix outside Lattice"


def prove_not_green(scratch):
    for name, seed in {**PENDING, **SEEDS}.items():
        world, root = case(scratch, name)
        set_gh(world, main_runs=seed(world.head))
        result = root.worker()
        require_exit(result, 0, name)
        require(result.stdout == ended(root, "park"), f"{name}: the worker printed {result.stdout!r}")
        failed = name in SEEDS
        mark = "!" if failed else ""
        require(root.claims()[-1][:4] == ("released", "owner", "prerequisites", f"parked:prerequisites:main-green{mark}") and "merges" not in gh(world), f"{name}: claims {root.claims()}")
        root.require_clean(name)
        require("  remedy: Fix the prerequisites listed (cause-clears)" in root.run("list").stdout.splitlines(), f"{name}: list did not say the cause clears")
        require((pushes(root) is not None) == failed, f"{name}: the owner was {'not ' if failed else ''}notified of a run that is {'red' if failed else 'only pending'}")
        if failed:
            shown = root.show()
            require("main-green (failed)" in shown and "/actions/runs/1" in shown and WAY_OUT in shown, f"{name}: the park does not name the run and the way out: {shown!r}")
    print("PASS a ready PR whose base branch head has a failed, cancelled or doubled/skipped/absent main job run parks prerequisites naming main-green! "
          "(P0, pushed, with the run's address and the way out) and no merge call, and one with no run or a run still going parks main-green, quietly")


def prove_green(scratch):
    world, root = case(scratch, "green-page-two")
    set_gh(world, main_runs=[run(world.head, 1, jobs=[("lint", "success"), ("setup", "success"), (JOB, "success")]), run("@main", 2)])
    result = root.worker()
    require_exit(result, 0, "green-page-two")
    require(result.stdout == ended(root, "done") and len(gh(world)["merges"]) == 1, f"green-page-two: {result.stdout!r}, {gh(world).get('merges')}")
    print("PASS a base head whose main job is green on the jobs' second page merges once")


def prove_requeued(scratch):
    world, root = case(scratch, "recovers")
    set_gh(world, main_runs=SEEDS["failed"](world.head))
    require_exit(root.worker(), 0, "recovers")
    stays(root, "recovers")
    set_gh(world, main_runs=[run(world.head, 3, conclusion="failure"), run(world.head, 1, conclusion="failure")])  # a re-run that goes red again
    stays(root, "recovers: red again")
    answered = root.run("answer", root.identifier, "I re-ran it")  # the owner answers the failed park: it is requeued and judged again
    require_exit(answered, 0, "recovers")
    require(answered.stdout.startswith(f"answered {root.identifier} -> todo"), f"recovers: {answered.stdout!r}")
    result = root.worker()
    require(result.stdout == f"park {root.identifier} merge\nidle\n" and root.claims()[-1][3] == "parked:prerequisites:main-green!" and pushes(root), f"recovers: answered, still red: {result.stdout!r}")
    set_gh(world, main_runs=[run("@main", 2)])
    result = root.worker()
    require_exit(result, 0, "recovers")
    require(result.stdout == f"requeued {root.identifier} merge\nadvance {root.identifier} merge\ndone {root.identifier} verify\nidle\n", f"recovers: {result.stdout!r}")
    (call,) = gh(world)["merges"]
    require(call[call.index("--match-head-commit") + 1] == branch_head(world), f"recovers: the merge was not pinned to the head: {call}")
    print("PASS a main-green! park stays parked while main is red, even after a re-run goes red again, and is requeued then merged once it is green")


def prove_rerun_once(scratch):
    """A first attempt that failed has its failed jobs re-run once and the park waits on it quietly; red again, it parks as failed with
    one push and no second re-run. A cancelled first attempt is not re-run."""
    world, root = case(scratch, "rerun-once")
    lat = root.identifier
    set_gh(world, main_runs=[run(world.head, 1, conclusion="failure", attempt=1)])
    require_exit(root.worker(), 0, "rerun-once")
    require(gh(world).get("reruns") == [1] and root.claims()[-1][3] == "parked:prerequisites:main-green" and not pushes(root),
            f"rerun-once: a red first attempt was not re-run, or the owner was told: {gh(world).get('reruns')}, {root.claims()[-1]}")
    stays(root, "rerun-once: re-run going")
    set_gh(world, main_runs=[run(world.head, 1, conclusion="failure", attempt=1)])  # GitHub still shows the first attempt: asked once is enough
    stays(root, "rerun-once: the new attempt not shown yet")
    require(gh(world)["reruns"] == [1], f"rerun-once: asked to re-run the same run twice: {gh(world)['reruns']}")
    set_gh(world, main_runs=[run(world.head, 1, conclusion="failure", attempt=2)])
    result = root.worker()
    require(result.stdout == f"requeued {lat} merge\npark {lat} merge\nidle\n" and root.claims()[-1][3] == "parked:prerequisites:main-green!" and pushes(root),
            f"rerun-once: red after its re-run: {result.stdout!r}, {root.claims()[-1]}")
    require(gh(world)["reruns"] == [1] and "merges" not in gh(world), f"rerun-once: a second re-run or a merge: {gh(world)['reruns']}")
    world, root = case(scratch, "lost-rerun")  # asked over 10 minutes ago and still shown as the first attempt: failed, and the owner told
    set_gh(world, main_runs=[run(world.head, 1, conclusion="failure", attempt=1)])
    require_exit(root.worker(), 0, "lost-rerun")
    marker = root.path / "state/controller-home/main-reruns/1"
    os.utime(marker, (marker.stat().st_atime, marker.stat().st_mtime - 601))
    set_gh(world, main_runs=[run(world.head, 1, conclusion="failure", attempt=1)])
    result = root.worker()
    require(result.stdout == f"requeued {root.identifier} merge\npark {root.identifier} merge\nidle\n" and root.claims()[-1][3] == "parked:prerequisites:main-green!"
            and pushes(root) and gh(world)["reruns"] == [1], f"lost-rerun: {result.stdout!r}, {root.claims()[-1]}, {gh(world).get('reruns')}")
    world, root = case(scratch, "cancelled-first")
    set_gh(world, main_runs=[run(world.head, 1, conclusion="cancelled", attempt=1)])
    require_exit(root.worker(), 0, "cancelled-first")
    require("reruns" not in gh(world) and root.claims()[-1][3] == "parked:prerequisites:main-green!", f"cancelled-first: {gh(world).get('reruns')}, {root.claims()[-1]}")
    print("PASS a red first attempt of main's run is re-run once and waited on quietly; red again it parks main-green! with a push and no "
          "second re-run, as when the re-run is still not shown 10 minutes after it was asked for; a cancelled first attempt is not re-run")


def prove_turns_red(scratch):
    """A park waiting on a run still going is requeued once when that run finishes red, and parks as failed with one push."""
    world, root = case(scratch, "turns-red")
    lat = root.identifier
    set_gh(world, main_runs=PENDING["run going"](world.head))
    require_exit(root.worker(), 0, "turns-red")
    require(root.claims()[-1][3] == "parked:prerequisites:main-green" and not pushes(root), f"turns-red: claims {root.claims()}")
    stays(root, "turns-red: still going")
    set_gh(world, main_runs=[run(world.head, 1, conclusion="failure")], runs_fail=True)
    stays(root, "turns-red: unreadable")
    set_gh(world, runs_fail=False)
    result = root.worker()
    require_exit(result, 0, "turns-red")
    require(result.stdout == f"requeued {lat} merge\npark {lat} merge\nidle\n", f"turns-red: {result.stdout!r}")
    require(root.claims()[-1][3] == "parked:prerequisites:main-green!" and pushes(root) and "/actions/runs/1" in root.show(), f"turns-red: claims {root.claims()}")
    require(not list(root.path.glob("eval/evidence/parks/probe-*")), "turns-red: the requeue wrote a probe record, which the Parks gate counts as a cleared cause")
    stays(root, "turns-red: still red")
    set_gh(world, main_runs=[run(world.head, 2, status="in_progress", conclusion=None)])  # re-run going: the park stays as failed
    stays(root, "turns-red: re-run going")
    set_gh(world, main_runs=[run(world.head, 2, conclusion="failure")])  # and red again: no second requeue or push
    stays(root, "turns-red: re-run red")
    set_gh(world, main_runs=[run("@main", 3)])
    result = root.worker()
    require_exit(result, 0, "turns-red")
    require(result.stdout.startswith(f"requeued {lat} merge\n") and len(gh(world)["merges"]) == 1, f"turns-red: {result.stdout!r}")
    print("PASS a park waiting on a run that turns red is requeued once with no probe record and parks main-green! with a push; it clears only on green")


def prove_pending_then_red_and_ruleset(scratch):
    """`ruleset,main-green` parked while the run is pending, then the run goes red and the ruleset is fixed: the park names the run, once."""
    world, root = case(scratch, "ruleset-then-red", merge={"rules": [], "main_runs": [run("@main", 1, status="in_progress", conclusion=None)]})
    require_exit(root.worker(), 0, "ruleset-then-red")
    require(root.claims()[-1][3] == "parked:prerequisites:ruleset,main-green" and pushes(root), f"ruleset-then-red: claims {root.claims()}")
    set_gh(world, rules=LOOSE, bypass="pull_requests_only", main_runs=[run("@main", 2, conclusion="failure")])
    result = root.worker()
    require_exit(result, 0, "ruleset-then-red")
    require(result.stdout == f"requeued {root.identifier} merge\npark {root.identifier} merge\nidle\n", f"ruleset-then-red: {result.stdout!r}")
    require(root.claims()[-1][3] == "parked:prerequisites:main-green!" and "/actions/runs/2" in pushes(root), f"ruleset-then-red: claims {root.claims()}")
    set_gh(world, main_runs=[run("@main", 3, conclusion="failure")])  # a newer red run in the same repository: no second requeue or push
    stays(root, "ruleset-then-red: newer red run")
    print("PASS a park naming the ruleset and a pending run is requeued once when the run goes red, and parks naming that run; a newer red run changes nothing")


def prove_ci_then_red_main(scratch):
    """`full-ci-not-green` clears on its own cause, so a main that is red when the gate check turns green is told, with the probe's record."""
    world, root = case(scratch, "ci-then-red")
    require(root.ticks(3)[-1] == f"advance {root.identifier} verify", "ci-then-red: verify did not finish")
    set_gh(world, controller_runs={PROFILE["gateCheck"]: {"conclusion": "failure"}})
    require_exit(root.worker(), 0, "ci-then-red")
    require(root.claims()[-1][2] == "full-ci-not-green", f"ci-then-red: claims {root.claims()}")
    set_gh(world, main_runs=[run("@main", 2, conclusion="failure")])  # the gate check reads green again, and main is red
    result = root.worker()
    require_exit(result, 0, "ci-then-red")
    require(result.stdout == f"requeued {root.identifier} merge\npark {root.identifier} merge\nidle\n" and len(list(root.path.glob("eval/evidence/parks/probe-*"))) == 1,
            f"ci-then-red: {result.stdout!r}")
    require(root.claims()[-1][3] == "parked:prerequisites:main-green!" and "/actions/runs/2" in pushes(root) and "merges" not in gh(world), f"ci-then-red: claims {root.claims()}")
    print("PASS a full-ci-not-green park clears on the gate check alone, with a probe record, and the next claim refuses a red main and tells it")


def pushes(root):
    """The push the park the issue holds sends the owner, built from its stored claim as the tick that parked it would; None when it sends none."""
    names = ("id", "kind", "code", "endReason", "stage", "state", "outcome", "result")
    (row,) = query(root, f"SELECT {', '.join(names[:3] + ('end_reason',) + names[4:])} FROM claims ORDER BY claimed_at DESC, rowid DESC LIMIT 1")
    run = {**dict(zip(names, row)), "result": json.loads(row[-1] or "null")}
    return message({"claimId": run["id"], "identifier": root.identifier}, [run])


def live_parked(world, root, name, result, reason="main-green"):
    """The live check parked `prerequisites` at verify, before its session: three sessions taken (scope, build, verify)."""
    require(root.claims()[-1][:4] == ("released", "owner", "prerequisites", f"parked:prerequisites:{reason}") and "stage: verify" in root.show(),
            f"{name}: printed {result.stdout!r}, claims {root.claims()}")
    require(Path(f"{world.claude}.taken").read_text() == "3", f"{name}: the live check started a session with main not green")


def prove_live_check(scratch):
    world, root = case(scratch, "live-check")
    lat = root.identifier
    set_gh(world, main_runs=[run(world.head, 1)])  # green before the merge, and no run at the head the merge makes
    result = root.worker()
    require_exit(result, 0, "live-check")
    require(result.stdout == ended(root, "done").replace(f"done {lat} verify", f"park {lat} verify"), f"live-check: {result.stdout!r}")
    live_parked(world, root, "live-check: missing", result)
    merged = git(world.home, world.origin, "rev-parse", "refs/heads/main")
    set_gh(world, main_runs=[run(merged, 2, conclusion="failure")])
    result = root.worker()
    require_exit(result, 0, "live-check")
    require("requeued" in result.stdout and "park" in result.stdout, f"live-check: the pending live check did not requeue and re-park when its run turned red: {result.stdout!r}")
    live_parked(world, root, "live-check: red", result, "main-green!")
    require(pushes(root) and "/actions/runs/2" in root.show() and WAY_OUT in root.show(), f"live-check: a red run did not notify the owner: {root.show()!r}")
    set_gh(world, main_runs=[run(merged, 4, conclusion="cancelled")])
    stays_verify = root.worker()
    require("requeued" not in stays_verify.stdout, f"live-check: a cancelled re-run requeued a failed park: {stays_verify.stdout!r}")
    set_gh(world, main_runs=[run(merged, 3)])
    result = root.worker()
    require_exit(result, 0, "live-check")
    require(result.stdout == f"requeued {lat} verify\ndone {lat} verify\nidle\n", f"live-check: {result.stdout!r}")
    prompt = Path(f"{world.claude}.prompt-3").read_text()
    require(f"/actions/runs/3 finished green at {merged}" in prompt, "live-check: the live check's prompt lacks main-gate's green run")
    print("PASS a live check with no main-gate run at the merged head, or a red one, parks prerequisites with no session; once the "
          "run is green it is requeued, given that run as its runtime evidence, and verified")


def prove_live_unreadable(scratch):
    """A refused read of main's runs at the live check parks `prerequisites` naming main-green (could not read) with no new session,
    never the worker-wide retry loop; once the read is allowed the issue is requeued and verified."""
    world, root = case(scratch, "live-unreadable")
    lat = root.identifier
    set_gh(world, main_runs=[run(world.head, 1)])  # green before the merge, and no run at the head the merge makes
    require_exit(root.worker(), 0, "live-unreadable")
    merged = git(world.home, world.origin, "rev-parse", "refs/heads/main")
    reads = json.loads(Path(f"{world.gh}.json").read_text()).get("runs_reads", 0)
    set_gh(world, main_runs=[run(merged, 2)], runs_fail=True, runs_fail_after=reads + 1)  # the probe's read is allowed, the live check's is refused
    result = root.worker()
    require_exit(result, 0, "live-unreadable")
    require(result.stdout == f"requeued {lat} verify\npark {lat} verify\nidle\n" and "infra-streak" not in json.dumps(root.journal()),
            f"live-unreadable: {result.stdout!r}, journal {root.journal()}")
    live_parked(world, root, "live-unreadable", result, "main-green?")
    require("main-green (could not read)" in root.show() and pushes(root), f"live-unreadable: a refused read did not notify the owner: show {root.show()!r}")
    result = root.worker()
    require_exit(result, 0, "live-unreadable")
    require("requeued" not in result.stdout, f"live-unreadable: a refused read requeued the park: {result.stdout!r}")
    set_gh(world, runs_fail=False, main_runs=[run(merged, 3, conclusion="failure")])  # the read recovers, and main is red
    result = root.worker()
    require_exit(result, 0, "live-unreadable")
    require(result.stdout == f"requeued {lat} verify\npark {lat} verify\nidle\n", f"live-unreadable: recovered red: {result.stdout!r}")
    live_parked(world, root, "live-unreadable: red", result, "main-green!")
    require("/actions/runs/3" in pushes(root), "live-unreadable: the red run was not pushed")
    set_gh(world, main_runs=[run(merged, 4)])
    result = root.worker()
    require_exit(result, 0, "live-unreadable")
    require(result.stdout == f"requeued {lat} verify\ndone {lat} verify\nidle\n", f"live-unreadable: {result.stdout!r}")
    print("PASS a refused read of main's runs at the live check parks prerequisites naming main-green (could not read) with no infra retry; once allowed and red it re-parks as failed with a push, and once green it is requeued and verified")


def prove_live_no_ci(scratch):
    """A base that holds no main workflow has no main gate: the live check runs with no main run and is told none exists. It reads the
    workflow from the commit it checks out, so a GitHub that will not answer tree reads neither blocks it nor changes the mode."""
    world, root = case(scratch, "live-no-ci", merge={"checks": [], "rules": [], "main_runs": []})
    drop_ci(world)
    lat = root.identifier
    require(root.ticks(4)[-1] == f"advance {lat} merge", f"live-no-ci: claims {root.claims()}")
    set_gh(world, contents_fail=True, ref_404=True)
    result = root.worker()
    require_exit(result, 0, "live-no-ci")
    require(f"done {lat} verify" in result.stdout and "prerequisites" not in json.dumps(root.claims()), f"live-no-ci: {result.stdout!r}, {root.claims()}")
    prompt = Path(f"{world.claude}.prompt-3").read_text()
    require("this repository has no CI or names no gate check" in prompt and "finished green" not in prompt, "live-no-ci: the live check's prompt does not say no main gate exists")
    print("PASS a live check on a base with no main workflow runs with no main run and is told none exists, reading the workflow from the checked commit")


def wait_for(predicate, deadline):
    while not predicate():
        if monotonic() >= deadline:
            return False
        sleep(0.05)
    return True


def ready_and_claimed(root, number, since):
    return query(root, f"""SELECT e.type, e.created_at FROM outbox e JOIN issues i ON i.id = e.key
                          WHERE i.number = {number} AND e.seq > {since} AND e.type IN ('job.ready', 'job.claimed')
                          ORDER BY e.seq LIMIT 2""")


def active_wake_case(scratch):
    world, root = case(scratch, "active-wake")
    set_gh(world, main_runs=SEEDS["failed"](world.head))
    require_exit(root.worker(), 0, "park red main")
    require(root.claims()[-1][:4] == ("released", "owner", "prerequisites", "parked:prerequisites:main-green!"), "the merge did not park on red main")

    sidecar = Path(f"{world.claude}.json")
    live = json.loads(sidecar.read_text())["sessions"][-1]
    titles = ("Waiting for the owner", "Leave this owner park alone", "Keep this session open")
    owner, untouched = [root.run("ask", "--repo", "lattice", title).stdout.strip() for title in titles[:2]]
    answer = {"model": MODEL, "effort": EFFORT, "tools": list(ORACLE_TOOLS)}
    # The owner parks are real ones: a scope session that finds a rule in AGENTS.md the ask would break.
    scope = {"model": SCOPE_MODEL, "effort": "high", "tools": list(SCOPE_TOOLS)}
    rule = {**SCOPE, "done_when": [], "question": "AGENTS.md: this rule may not be bypassed. Set it aside for this ask?"}
    parked_sessions = [{**scope, "output": rule, "match": title} for title in titles[:2]]
    sidecar.write_text(json.dumps({"sessions": parked_sessions}))
    parked = root.worker()
    require_exit(parked, 0, "park owner questions")
    require(all(f"park {identifier} plan" in parked.stdout for identifier in (owner, untouched)), parked.stdout)
    held = root.run("question", "--repo", "lattice", titles[2]).stdout.strip()

    good = {**answer, "output": {"verdict": "answered", "findings": [], "answers": [
        {"index": 0, "answer": "The state module.", "evidence": [f"lattice/state/database.py:15@{world.head}"]},
    ]}}
    sidecar.write_text(json.dumps({"sessions": [
        *parked_sessions,
        {**good, "match": titles[2], "hold": True}, {**scope, "output": {**SCOPE, "kind": "question", "done_when": []}, "match": titles[0]},
        {**good, "match": titles[0]},
        {**live, "match": "/actions/runs/2 finished green at"},
    ]}))
    host = root.path / "host.json"
    host.write_text(json.dumps({**json.loads(host.read_text()), "slots": 2}))
    return world, root, owner, untouched, held


def prove_wake_while_active(scratch):
    world, root, owner, untouched, held = active_wake_case(scratch)
    ((since,),) = query(root, "SELECT max(seq) FROM outbox")
    boundary = world.scratch / "worker.log"
    gate_log = root.path / "eval/evidence/parks"
    release = Path(f"{world.claude}.release-2-0")
    started = Path(f"{world.claude}.held-2-0")
    with boundary.open("w") as log, subprocess.Popen(
        root.command("worker", "--repo", "lattice", "--until-idle"), cwd=world.scratch, env=root.env(),
        stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
    ) as worker:
        try:
            require(wait_for(lambda: started.exists() and "idle\n" in boundary.read_text(), monotonic() + 15),
                    f"one held and one idle lane never started: {boundary.read_text()}")
            clear_at = datetime.now(UTC)
            clear_deadline = monotonic() + cli_worker.PARK_PROBE_SECONDS + 6
            set_gh(world, main_runs=[run("@main", 2)])
            replied = root.run("answer", owner, "Use the state module.")
            require_exit(replied, 0, "answer the parked question")
            require(replied.stdout.startswith(f"answered {owner} -> todo"), replied.stdout)
            owner_awake = wait_for(lambda: f"done {owner} answer" in boundary.read_text(),
                                   monotonic() + cli_worker.WAIT_SECONDS["idle"] + 3)
            main_awake = wait_for(lambda: f"requeued {root.identifier} merge" in boundary.read_text(), clear_deadline)
            main_claimed = wait_for(lambda: len(ready_and_claimed(root, 1, since)) == 2, clear_deadline)
            trace = ready_and_claimed(root, 1, since)
            observed = [json.loads(path.read_text()) for path in gate_log.glob(f"probe-{root.identifier}-*")]
            owner_trace = ready_and_claimed(root, 2, since)
            print(json.dumps({"fixtureClearedAt": clear_at.isoformat(), "probeEvidence": observed, "mergeQueueEvents": trace,
                              "ownerQueueEvents": owner_trace, "heldBeforeRelease": worker.poll() is None}))
            require(owner_awake and main_awake and main_claimed and worker.poll() is None and f"done {held} answer" not in boundary.read_text(),
                    f"work did not wake beside the held session (owner={owner_awake}, cause={main_awake}): {boundary.read_text()}")
            require(len(observed) == 1 and [event for event, _ in trace] == ["job.ready", "job.claimed"]
                    and [event for event, _ in owner_trace] == ["job.ready", "job.claimed"], "the queue did not record both wakes")
            seen, ready, claimed = map(datetime.fromisoformat, (observed[0]["observedAt"], trace[0][1], trace[1][1]))
            owner_ready, owner_claimed = map(datetime.fromisoformat, (owner_trace[0][1], owner_trace[1][1]))
            require(clear_at <= seen <= ready <= claimed and owner_ready <= owner_claimed,
                    "observation, readiness and claim timestamps are out of order")
        finally:
            release.touch()
            worker.wait(timeout=30)
    lines = boundary.read_text().splitlines()
    require(worker.returncode == 0 and lines[-1] == "idle" and lines.count(f"requeued {root.identifier} merge") == 1
            and lines.count(f"advance {root.identifier} merge") == 1 and lines.count(f"done {owner} answer") == 1
            and len(gh(world)["merges"]) == 1 and untouched in root.run("list", "--parked").stdout,
            f"the worker did not drain once or disturbed the untouched park: {lines}")
    counts = query(root, """SELECT i.number, count(*) FROM claims c JOIN issues i ON i.id = c.issue_id
                           WHERE c.stage IN ('merge', 'answer') GROUP BY i.number ORDER BY i.number""")
    require(counts == [(1, 2), (2, 1), (4, 1)], f"recovery made duplicate claims: {counts}")
    root.require_clean("active-wake")
    print("PASS a cleared park and an owner-answered issue are claimed beside a held session, then both lanes drain")


def prove_final_probe(scratch):
    world, root = case(scratch, "final-probe")
    red = SEEDS["failed"](world.head)
    green = [run("@main", 2)]
    set_gh(world, main_runs=red)
    require_exit(root.worker(), 0, "park before final probe")
    require(root.claims()[-1][:4] == ("released", "owner", "prerequisites", "parked:prerequisites:main-green!"), "the merge did not park on red main")

    source = world.gh.read_text()
    respond = "    code = command(active, argv)\n"
    require(source.count(respond) == 1, "the GH stand-in no longer exposes its response boundary")
    matches = '    if any("/actions/workflows/" in arg and "/runs?" in arg for arg in argv):\n'
    set_gh(world, main_runs=green)
    observed, release = world.scratch / "green-observed", world.scratch / "release-green"
    world.gh.write_text(source.replace(respond, respond + matches +
        f"        Path({str(observed)!r}).touch()\n"
        "        deadline = monotonic() + 10\n"
        f"        while not Path({str(release)!r}).exists() and monotonic() < deadline:\n"
        "            sleep(0.05)\n"))
    with subprocess.Popen(root.command("worker", "--repo", "lattice", "--until-idle"), cwd=world.scratch, env=root.env(),
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) as worker:
        try:
            require(wait_for(observed.exists, monotonic() + 8), "the initial green probe did not reach its response boundary")
            require_exit(root.run("pause"), 0, "owner pauses worker during GH probe")
        finally:
            release.touch()
            stdout, _ = worker.communicate(timeout=20)
    require(worker.returncode == 3 and "requeued" not in stdout and root.identifier in root.run("list", "--parked").stdout
            and "merges" not in gh(world), f"an owner pause allowed queue recovery: {stdout}")
    require_exit(root.run("resume"), 0, "owner resumes worker")

    set_gh(world, main_runs=red)
    world.gh.write_text(source.replace(respond, respond +
        matches + f'        active["merge"]["main_runs"] = {green!r}\n'))
    done = root.worker()
    require_exit(done, 0, "final probe")
    lines = done.stdout.splitlines()
    require(lines == ["idle", f"requeued {root.identifier} merge", f"advance {root.identifier} merge",
                      f"done {root.identifier} verify", "idle"] and len(gh(world)["merges"]) == 1,
            f"the cause cleared after the first probe but the worker did not reopen exactly once: {lines}")
    root.require_clean("final-probe")
    print("PASS owner pause defers recovery, then a main gate that turns green at the first probe's response is recovered before exit")


def installed(scratch):
    require(Path(cli_worker.__file__).is_relative_to(sys.prefix), "not the installed wheel")
    for prove in (prove_not_green, prove_green, prove_requeued, prove_rerun_once, prove_turns_red, prove_pending_then_red_and_ruleset, prove_ci_then_red_main, prove_live_check, prove_live_unreadable, prove_live_no_ci, prove_wake_while_active, prove_final_probe):
        prove(scratch)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--installed":
        installed(Path(sys.argv[2]))
    else:
        uv = shutil.which("uv")
        require(uv is not None, "uv is required to build the wheel proof")
        with TemporaryDirectory(prefix="lattice-main-green-") as directory:
            scratch = Path(directory).resolve()
            python = install_wheel(uv, scratch)
            env = {"PATH": os.defpath, "HOME": directory, "TMPDIR": directory}
            subprocess.run([python, "-B", SCRIPT, "--installed", scratch], cwd=scratch, env=env, check=True)
