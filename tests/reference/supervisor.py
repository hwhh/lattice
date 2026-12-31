"""Run the installed worker from ask to reviewed dependencies, read-only answer, or an owner stop.
Only the external sessions are scripted. This proves routing and limits, not a model's judgement."""

import json
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory

from folder_projects import session_world
from http_oracle import require
from support.plan_world import PAGE, independent_api, review
from support.project_http import install_wheel, run_installed
from support.worker_world import Root, require_exit
from worker_build import decided_state
from worker_owner_answer import owner
from worker_plan import DECIDE, deciding, planning, prompt, scripted, taken
from worker_scope import SCOPE, SCOPE_MODEL, query

from lattice.cli import worker as cli_worker
from lattice.state.errors import DomainError
from lattice.state.park import answer_park
from lattice.team.decide import replays
from lattice.team.supervisor import DELIVERY, INFORMATION, PLAN_ONLY
from lattice.worker.oracle import ORACLE_TOOLS

ASK = "Review recent runs and implement the insights API and page. Include tests."
READING = "Only inspect the database."
QUESTION = {**SCOPE, "kind": "question", "skill": "audit", "done_when": []}
AUDIT = planning({**QUESTION, "assumption": READING})
CHANGE = planning({**SCOPE, "goal": "Build insights", "done_when": ["Recent runs are visible on the page."]})
ANSWER = "1. Add the endpoint and check empty history.\n2. After the endpoint, render runs and test invalid responses. No blockers."


def answering(world):
    answer = {"index": 0, "answer": ANSWER, "evidence": [f"lattice/state/database.py:15@{world.head}"]}
    return {"model": SCOPE_MODEL, "tools": list(ORACLE_TOOLS),
            "output": {"verdict": "answered", "findings": [], "answers": [answer]}}


def reviewed(root):
    require(root.ticks(1) == ["advance LAT-1 plan"], f"expected a reviewed plan, got {root.claims()}")
    ((record,),) = query(root, "SELECT result FROM claims WHERE next_stage = 'close'")
    require(json.loads(record)["rounds"][-1]["verdict"] == "pass", "no accepted review")
    require(query(root, "SELECT number, stage, ready_at IS NOT NULL FROM issues ORDER BY number") ==
            [(1, "close", 0), (2, "build", 1), (3, "build", 1), (4, "build", 0)], "wrong readiness for independent and dependent children")
    require(query(root, "SELECT a.number, b.number FROM dependencies JOIN issues a ON a.id = issue_id JOIN issues b ON b.id = depends_on_id") ==
            [(4, 3)], "unreviewed dependency order")
    root.require_clean("reviewed")


def prove_delivery(world):
    root = Root(world, "delivery", "ask", ASK)
    bad = independent_api()
    bad["plan"]["chunks"][-1]["depends"] = []
    fix = review("fix", ("P1", "page", "Missing API prerequisite", "page depends on api", [PAGE]))
    decision = deciding(DELIVERY, 0.9)
    decision["output"]["reason"] = "private judgement"
    scripted(world, AUDIT, decision, CHANGE, planning(bad), planning(fix), planning(independent_api()), planning(review("pass")))
    reviewed(root)
    require(taken(world) == 7 and all(ASK in prompt(world, n) for n in range(7)), "missing correction, repair, or original ask")
    (log,) = (root.state / "team.jsonl").read_text().splitlines()
    state = decided_state(world, 1)
    require(replays(json.loads(log)) and state["ask"] == ASK and state["proposal"]["reading"] == READING and READING not in prompt(world, 3),
            "the scope proposal was not independently checked or its assumption survived")
    ((posted,),) = query(root, "SELECT body FROM issue_comments WHERE body LIKE 'Assumed: %'")
    require(READING not in posted and decision["output"]["reason"] not in posted, "an obsolete reading or private judgement was posted")
    print("PASS automatic audit corrected once, original ask reviewed, missing dependency repaired, two ready and one blocked")


def prove_plan_only(world):
    root = Root(world, "plan-only", "ask", "Plan an insights page. No implementation.")
    scripted(world, AUDIT, deciding(PLAN_ONLY, 0.9), answering(world))
    require(root.worker().stdout.splitlines() == ["advance LAT-1 plan", "done LAT-1 answer", "idle"], f"plan not answered: {root.claims()}")
    ((plan,), (answer,)) = query(root, "SELECT result FROM claims ORDER BY rowid")
    require(json.loads(plan)["planOnly"] and json.loads(answer)["answers"][0]["answer"] == ANSWER and READING not in prompt(world, 2)
            and query(root, "SELECT status FROM issues") == [("done",)] and taken(world) == 3, "plan-only request lost or work started")
    root.require_clean("plan-only")
    print("PASS plan-only ask returned cited delivery steps without a build, a child or the original audit assumption")


def parked(root):
    require(root.worker().stdout.splitlines() == ["park LAT-1 plan", "idle"], f"no owner stop: {root.claims()}")
    ((claim, verdict, result),) = query(root, "SELECT id, oracle_verdict, result FROM claims")
    require(verdict == "owner-only" and json.loads(result)["questions"][0]["options"] == [INFORMATION, PLAN_ONLY, DELIVERY],
            "the owner cannot choose a route")
    root.require_clean("conflict")
    return claim


def prove_owner(world):
    root = Root(world, "conflict", "ask", ASK)
    scripted(world, planning(QUESTION), deciding(DELIVERY, 0.9), AUDIT)
    claim = parked(root)
    require(taken(world) == 3, "the correction was not bounded")
    require_exit(root.run("answer", root.identifier, INFORMATION), 0, "choose information")
    try:
        owner(root, answer_park, root.identifier, claim, [{"index": 0, "answer": DELIVERY}])
    except DomainError as error:
        require(error.code == "already_answered", f"wrong rejection: {error.code}")
    else:
        raise AssertionError("a stale choice started work")
    scripted(world, answering(world))
    require(root.worker().stdout.splitlines() == ["advance LAT-1 plan", "done LAT-1 answer", "idle"]
            and taken(world) == 1 and INFORMATION in prompt(world, 0), "owner's answer-only choice did not bind")

    root = Root(world, "low-confidence", "ask", ASK)
    scripted(world, AUDIT, deciding(DELIVERY, 0.79))
    parked(root)
    require(taken(world) == 2, "an uncertain decision triggered a correction")
    require_exit(root.run("answer", root.identifier, DELIVERY), 0, "choose delivery")
    scripted(world, CHANGE, planning(independent_api()), planning(review("pass")))
    reviewed(root)
    require(taken(world) == 3 and all(DELIVERY in prompt(world, n) for n in range(3)), "owner choice missing from scope or review")
    print("PASS scope conflict or low confidence waits at plan. Owner can select answer or reviewed delivery. Stale reply refused")


def prove_refusal(world):
    root = Root(world, "denial", "ask", ASK)
    denial = {"type": "result", "subtype": "error_during_execution", "is_error": True, "terminal_reason": "permission_denied"}
    scripted(world, AUDIT, {**DECIDE, "raw": [denial], "die": True}, CHANGE)
    require(root.worker().stdout.splitlines() == ["park LAT-1 plan", "idle"] and taken(world) == 2 and "permission" in root.run("list").stdout,
            f"permission denial was not preserved: {root.claims()}")
    root.require_clean("denial")
    print("PASS terminal permission refusal stops the claim without correction, another provider, or build")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--installed":
        require(Path(cli_worker.__file__).is_relative_to(sys.prefix), "not the installed wheel")
        world = session_world(Path(sys.argv[2]) / "world")
        for proof in (prove_delivery, prove_plan_only, prove_owner, prove_refusal):
            proof(world)
    else:
        with TemporaryDirectory(prefix="lattice-supervisor-") as directory:
            scratch = Path(directory).resolve()
            python = install_wheel(shutil.which("uv"), scratch)
            run_installed(python, Path(__file__).resolve(), scratch, {"PATH": os.defpath, "HOME": directory, "TMPDIR": directory}, 1)
