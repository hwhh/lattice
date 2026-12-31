"""Run the installed worker from ask to reviewed dependencies, read-only answer, or an owner stop.
Only the external sessions are scripted. This proves routing and limits, not a model's judgement."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory

from folder_delivery import PM as NO_PROPOSALS, branch_of, names_at, sessions
from folder_projects import session_world
from http_oracle import require
from north_star_v2 import _asgi_client, ended_with, launched, post_messages, quick_worker, reply_script, replying, tries, wait_for
from parent_verify import AUDIT as MILESTONE, PM, api_block, block, edit, parent, shared_with
from support.plan_world import PAGE, chunk, independent_api, plan, review
from support.project_http import install_wheel, run_installed
from support.published import BUILD, VERIFY
from support.worker_world import Root, require_exit
from worker_build import asking_about, decided_state
from worker_owner_answer import merging, owner, pause_stages, settled
from worker_plan import DECIDE, building, deciding, local_queue, planning, prompt, scripted, taken
from worker_scope import SCOPE, SCOPE_MODEL, query
from worker_verify import report, row

from lattice.cli import worker as cli_worker
from lattice.localqueue.queue import LOCAL_AGENT
from lattice.state.attachments import add_attachment
from lattice.state.errors import DomainError
from lattice.state.issues import update_issue
from lattice.state.park import answer_park
from lattice.state.pause import set_paused
from lattice.team.decide import replays
from lattice.team.supervisor import DELIVERY, INFORMATION, PLAN_ONLY
from lattice.worker.oracle import ORACLE_TOOLS

ASK = "Review recent runs and implement the insights API and page. Include tests."
CONSTRAINT = "Leave the database schema unchanged."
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


def missing_dependency():
    bad = independent_api()
    bad["plan"]["chunks"][-1]["depends"] = []
    fix = review("fix", ("P1", "page", "Missing API prerequisite", "page depends on api", [PAGE]))
    return bad, fix


def prove_delivery(world):
    root = Root(world, "delivery", "ask", ASK)
    bad, fix = missing_dependency()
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
    title = "Plan an insights page. No implementation."
    root = Root(world, "plan-only", "ask", title)
    owner(root, update_issue, root.identifier, {"description": ""})
    scripted(world, AUDIT, deciding(PLAN_ONLY, 0.9), answering(world))
    result = root.worker()
    require_exit(result, 0, "title-only plan")
    require(result.stdout.splitlines() == ["advance LAT-1 plan", "done LAT-1 answer", "idle"], f"plan not answered: {root.claims()}")
    require(f'"question": "{title}"' in prompt(world, 2), "the title was not passed as the question")
    ((plan,), (answer,)) = query(root, "SELECT result FROM claims ORDER BY rowid")
    require(json.loads(plan)["planOnly"] and json.loads(answer)["answers"][0]["answer"] == ANSWER and READING not in prompt(world, 2)
            and query(root, "SELECT status FROM issues") == [("done",)] and taken(world) == 3, "plan-only request lost or work started")
    root.require_clean("plan-only")
    print("PASS title-only plan request returned cited delivery steps without a build, a child or the original audit assumption")


def parked(root):
    require(root.worker().stdout.splitlines() == ["park LAT-1 plan", "idle"], f"no owner stop: {root.claims()}")
    ((claim, verdict, result),) = query(root, "SELECT id, oracle_verdict, result FROM claims")
    require(verdict == "owner-only" and json.loads(result)["questions"][0]["options"] == [INFORMATION, PLAN_ONLY, DELIVERY],
            "the owner cannot choose a route")
    root.require_clean("conflict")
    return claim


def constrain(world, root):
    require_exit(root.run("answer", root.identifier, CONSTRAINT), 0, "restrict the change")
    scripted(world, AUDIT, deciding(DELIVERY, 0.79))
    require(root.ticks(1) == ["park LAT-1 plan"] and decided_state(world, 1)["ownerAnswersNewestFirst"][0][1] == CONSTRAINT,
            "the supervisor missed the restriction or inferred a route from it")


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
    constrain(world, root)
    require_exit(root.run("answer", root.identifier, DELIVERY), 0, "choose delivery")
    (world.folder / ".git").rename(world.scratch / "away")
    scripted(world, CHANGE)
    require(root.ticks(1) == ["park LAT-1 plan"], "a folder without Git did not park")
    (world.scratch / "away").rename(world.folder / ".git")
    require_exit(root.run("answer", root.identifier, "Ready"), 0, "confirm setup")
    scripted(world, CHANGE, planning(independent_api()), planning(review("pass")))
    reviewed(root)
    require(taken(world) == 3 and all(DELIVERY in prompt(world, n) for n in range(3)), "owner choice missing from scope or review")
    require(all(CONSTRAINT in prompt(world, n) for n in range(3)), "choosing delivery erased the restriction in scope, planning or critique")
    question = asking_about("Which format?", ["JSON", "CSV"], "JSON")
    scripted(world, building({"output": question}), deciding("JSON", 0.9), *(building(item) for item in block("api.txt")))
    ticks = root.ticks(3)
    require(ticks[-1].endswith(" verify") and taken(world) == 4, f"the child did not reach verification: {ticks}")
    recent = [item["answer"] for item in decided_state(world, 1)["otherParts"]]
    require(CONSTRAINT in recent and DELIVERY not in recent, "the child's decision lost the restriction or inherited the route")
    for n in (0, 2, 3):
        said = "\n".join(shared_with(prompt(world, n))["owner said"])
        require(CONSTRAINT in said and DELIVERY not in said, "the child's brief lost the restriction or inherited the route")
    root.require_clean("constrained")
    print("PASS reviewed delivery keeps owner restrictions through another intent question, setup, child build and verification. Stale reply refused")


def edited(world, name, ask):
    root = Root(world, name, "ask", "Plan an insights page.")
    scripted(world, AUDIT, deciding(PLAN_ONLY, 0.79))
    parked(root)
    constrain(world, root)
    require_exit(root.run("answer", root.identifier, PLAN_ONLY), 0, "choose plan")
    owner(root, set_paused, root.identifier, True)
    owner(root, update_issue, root.identifier, {"description": ask})
    owner(root, set_paused, root.identifier, False)
    return root


def obsolete(text):
    return f"Answer: {PLAN_ONLY}" in text or CONSTRAINT in text


def prove_edit(world):
    root = edited(world, "edit", ASK)
    scripted(world, AUDIT, deciding(DELIVERY, 0.9), CHANGE, planning(independent_api()), planning(review("pass")))
    reviewed(root)
    require(not decided_state(world, 1)["ownerAnswersNewestFirst"] and all(not obsolete(prompt(world, n)) for n in (0, 2, 3, 4)),
            "the edited ask inherited an obsolete choice")
    question = asking_about("Which format?", ["JSON", "CSV"], "JSON")
    parts = [building(session) for name in ("api.txt", "contract.txt", "page.txt") for session in block(name)]
    scripted(world, building({"output": question}), deciding("JSON", 0.9), *parts, building(block("page.txt")[1]), MILESTONE, PM)
    result = root.worker()
    require("done LAT-1 verify" in result.stdout and taken(world) == 11, f"the edited ask did not reach its audit: {root.claims()}")
    require(not decided_state(world, 1).get("otherParts"), "a child's decision inherited the obsolete route")
    require(all("owner said" not in shared_with(prompt(world, n)) for n in (0, *range(2, 8))), "a child inherited the obsolete route")
    require(all(not obsolete(prompt(world, n)) for n in (8, 9)), "parent verification or audit inherited the obsolete route")
    root.require_clean("reviewed edit")

    root = edited(world, "direct", "Create a nonempty change.txt.")
    direct = {**SCOPE, "goal": "Create change.txt", "scope": "change.txt", "done_when": ["change.txt exists", "change.txt is nonempty"]}
    scripted(world, planning(direct), building(BUILD), building(VERIFY))
    require(root.ticks(3) == ["advance LAT-1 plan", "advance LAT-1 build", "advance LAT-1 verify"], f"direct change failed: {root.claims()}")
    stale = [stage for n, stage in enumerate(("scope", "build", "verify")) if obsolete(prompt(world, n))]
    require(not stale, f"the edited ask inherited an obsolete choice in {stale}")
    root.require_clean("direct")
    print("PASS editing the paused ask supersedes its plan-only choice in scope, supervision, reviewed planning, child and direct work, and audit")


def prove_resume(world):
    root = Root(world, "resume", "ask", ASK)
    bad, fix = missing_dependency()
    scripted(world, AUDIT, deciding(DELIVERY, 0.9), CHANGE, planning(bad), planning(fix), planning(bad),
             planning(independent_api()), planning(review("pass")))
    require(root.ticks(1) == ["park LAT-1 plan"], "unresolved plan did not park")
    reviewed(root)
    ((posted,),) = query(root, "SELECT body FROM issue_comments WHERE body LIKE 'Assumed: %'")
    require(READING not in posted and taken(world) == 8, "the plan did not resume with its correction")
    print("PASS a resumed plan posts the supervisor intervention once")


def prove_refusal(world):
    root = Root(world, "denial", "ask", ASK)
    denial = {"type": "result", "subtype": "error_during_execution", "is_error": True, "terminal_reason": "permission_denied"}
    scripted(world, AUDIT, {**DECIDE, "raw": [denial], "die": True}, CHANGE)
    require(root.worker().stdout.splitlines() == ["park LAT-1 plan", "idle"] and taken(world) == 2 and "permission" in root.run("list").stdout,
            f"permission denial was not preserved: {root.claims()}")
    root.require_clean("denial")
    print("PASS terminal permission refusal stops the claim without correction, another provider, or build")


FIX = "Fix the reported issues in severity order."
START = {key: value for key, value in replying("Proposed.", "continue").items() if key != "match"}


def answered(world, name):
    root = Root(world, name, "ask", "Audit the missing exports.")
    owner(root, update_issue, root.identifier, {"executionSettings": {"skill": "audit"}})
    owner(root, add_attachment, root.identifier, {"name": "layout.png", "contentType": "image/png", "data": b"\x89PNG\r\n\x1a\nlayout"})
    report = answering(world)
    report["output"]["followup"] = FIX
    report["output"]["answers"][0]["answer"] = "P0 missing contract.txt." + (" Details." * 1900) + " P1 missing api.txt."
    scripted(world, report)
    require(root.worker().stdout.splitlines() == ["advance LAT-1 plan", "done LAT-1 answer", "idle"] and taken(world) == 1,
            f"the forced audit did not finish: {root.claims()}")
    return root


def recommendation(root, expected=201, **changes):
    queue = local_queue(root)
    body = {"projectId": queue.show("LAT-1")["projectId"], "title": FIX, "description": FIX, "status": "todo",
            "stage": "plan", "submissionId": "card", "sourceAnswerId": queue.trace("LAT-1")["latestRunId"], **changes}

    async def send():
        client, _ = _asgi_client(root.path, root.path / "db/lattice.sqlite")
        async with client:
            return await client.post("/api/issues", json=body)

    response = asyncio.run(send())
    require(response.status_code == expected, f"recommendation returned {response.status_code}, expected {expected}")
    return response.json()


def prove_continue(world):
    root = answered(world, "continue")
    queue = local_queue(root)
    pause_stages(root)
    queue.comment("LAT-1", "Keep the exports local.", author_role="builder")
    first, duplicate, later = asyncio.run(post_messages(root, "LAT-1", FIX, FIX, "Is it live yet?"))
    require({r.status_code for r in (first, duplicate, later)} == {201}, "the chat POST failed")
    scripted(world, START, deciding(DELIVERY, 0.99), START, deciding(DELIVERY, 0.99), {**START, "output": {"reply": "Still planning."}})
    require_exit(root.worker(), 0, "start from chat")
    require(taken(world) == 5 and "Is it live yet?" not in prompt(world, 0) and decided_state(world, 1) == {"ownerMessage": FIX},
            "a later message, PM or report could authorize work, or an ordinary reply required a decision")
    require([row["followup"] for row in queue.comments("LAT-1") if row["replyTo"]] == ["LAT-2", "LAT-2", None],
            "duplicate posts did not link to the same follow-up")
    require(queue.reply(first.json()["comment"]["id"], "again", author_role="pm", answer_id=queue.trace("LAT-1")["latestRunId"]) is None,
            "replay wrote another reply")
    require(query(root, "SELECT status, stage, parent_id, description FROM issues ORDER BY number") ==
            [("done", None, None, "Audit the missing exports."), ("todo", "plan", None, FIX)]
            and query(root, "SELECT count(*) FROM attachments") == [(2,)] and not query(root, "SELECT * FROM discovery_reports"),
            "continuation moved the source, lost a picture, mixed evidence into the request or took a discovery ordinal")
    recommendation(root, 409, description="Expand the scope.")
    deliver(world, root)
    recommendation(root, 409, description="Extend the new api.txt.")
    queue.comment("LAT-2", "Extend the new api.txt.")
    scripted(world, START)
    require_exit(root.worker(), 0, "unpublished work")
    blocked = queue.comments("LAT-2")[-1]
    require(not blocked["followup"] and "Publish" in blocked["body"] and query(root, "SELECT count(*) FROM issues") == [(4,)],
            "missing prior branch silently assumed or published")
    root.require_clean("continue")
    print("PASS installed audit → duplicate chat posts → one reviewed plan → dependency-ordered delivery and combined verification. Unpublished extension held")


def deliver(world, root):
    edit(root, "UPDATE stages SET paused = 0")
    candidate = plan(chunk("api", ["api.txt"], ["contract"]), chunk("contract", ["contract.txt"]))
    candidate["plan"]["criteria"][0]["runtime"] = True  # include the contract integration check
    candidate["plan"]["done_when"] = ["Both exports exist"]
    combined = parent("verified")
    combined["output"] = report("verified", [row(f"d{n}", check) for n, check in enumerate(combined["commands"], 1)])
    sessions(world, CHANGE, planning(candidate), planning(review("pass")), *block("contract.txt"), *api_block(), combined, MILESTONE, NO_PROPOSALS)
    result = root.worker()
    require_exit(result, 0, "continue to verification")
    require("done LAT-2 verify" in result.stdout and result.stdout.index("done LAT-4 merge") < result.stdout.index("advance LAT-3 build"),
            f"the reviewed change did not finish in dependency order: {result.stdout} {root.claims()}")
    require(all(all(word in prompt(world, at) for word in (FIX, "Audit the missing exports.", "P0 missing", "P1 missing", "Keep the exports local.",
                f"lattice/state/database.py:15@{world.head}")) and "Is it live yet?" not in prompt(world, at) for at in range(3)),
            "scope, planner or critic lost the goal, prior messages, late findings or evidence")
    require({"contract.txt", "api.txt"} <= names_at(world, world.folder, branch_of(root, "LAT-2"))
            and not (world.folder / "api.txt").exists(), "missing files on the follow-up branch, or an automatic publication")


def prove_recommendation(world):
    root = answered(world, "card")
    queue = local_queue(root)
    pause_stages(root)
    queue.comment("LAT-1", "Keep the exports local.", author_role="builder")
    recommendation(root, 409, projectId="different")
    recommendation(root, 400, stage="build")
    recommendation(root, 400, description="  ")
    issue = recommendation(root)["issue"]
    require(issue["identifier"] == "LAT-2" and recommendation(root)["issue"]["id"] == issue["id"], "card replay")
    require(recommendation(root, 409, sourceAnswerId="different")["error"]["code"] == "submission_conflict", "source omitted from receipt")
    queue.comment("LAT-1", FIX)
    for at in (0, 1):
        reply_script(world, replying("Proposed.", "continue", hold=at == 0), {"match": "ownerMessage", **deciding(DELIVERY, 0.99), "hold": at == 1})
        worker = quick_worker(root, "--until-idle")
        wait_for(launched(world, at, "held", "-0").exists, "last reply never held")
        wait_for(lambda: query(root, "SELECT state FROM dispatcher_status ORDER BY seen_at DESC LIMIT 1") == [("idle",)], "stages not idle")
        require_exit(root.run("pause"), 0, "pause last reply")
        launched(world, at, "release", "-0").touch()
        ended_with(worker, 3, "pause during proposal or confirmation")
        require(not launched(world, at + 1).exists() and tries(root) == [(FIX, 0)] and not any(c["replyTo"] for c in queue.comments("LAT-1")),
                "paused worker launched a session, settled an action or kept a try")
        require_exit(root.run("resume"), 0, "resume after pause")
    scripted(world, START, deciding(DELIVERY, 0.99))
    require_exit(root.worker(), 0, "resume duplicate")
    require(queue.comments("LAT-1")[-1]["followup"] == "LAT-2" and query(root, "SELECT count(*) FROM issues") == [(2,)], "duplicate card and chat")
    deliver(world, root)
    queue.comment("LAT-1", "Extend the new api.txt.")
    scripted(world, START, deciding(DELIVERY, 0.99))
    require_exit(root.worker(), 0, "unpublished extension")
    blocked = queue.comments("LAT-1")[-1]
    require(not blocked["followup"] and "LAT-2" in blocked["body"] and "Publish" in blocked["body"]
            and query(root, "SELECT count(*) FROM issues") == [(4,)], "unpublished card was missed")
    root.require_clean("card")
    print("PASS paused proposals and confirmations defer without spending a try. Card and chat share one change, unpublished extension held")

    root = answered(world, "edited-card")
    question = "What was the first finding? Do not make changes."
    recommendation(root, title=question, description=question)
    scripted(world, AUDIT, deciding(INFORMATION, 0.99), answering(world))
    require(root.worker().stdout.splitlines() == ["advance LAT-2 plan", "done LAT-2 answer", "idle"]
            and "P1 missing" in prompt(world, 2) and question in prompt(world, 2), "a question on the card authorized work or lost its context")
    print("PASS editing the recommendation into a question preserves the cited context without authorizing work")

    root = answered(world, "mixed-card")
    request = "First tell me whether refunds are omitted, then fix them if so."
    recommendation(root, title=request, description=request)
    scripted(world, planning({**QUESTION, "kind": "mixed", "change": "Include refunds in exports."}))
    require(root.ticks(1) == ["park LAT-2 plan"] and query(root, "SELECT count(*) FROM issues") == [(2,)],
            f"mixed card left planning without an owner decision: {root.claims()}")
    require_exit(root.run("answer", "LAT-2", DELIVERY), 0, "choose implementation")
    scripted(world, CHANGE, planning(plan(chunk("refunds", ["exports.py"]))), planning(review("pass")))
    require(root.ticks(1) == ["advance LAT-2 plan"] and taken(world) == 3
            and query(root, "SELECT stage FROM issues WHERE number = 2") == [("close",)], "small card change skipped review")
    print("PASS a mixed recommendation waits for the owner, then reviews even a small change on the linked ask")


def prove_no_authority(world):
    root = answered(world, "discussion")
    queue = local_queue(root)
    other = queue.comment("LAT-1", FIX, author_role="builder")
    answer = queue.trace("LAT-1")["latestRunId"]
    require(queue.reply(other["id"], "start", author_role="pm", answer_id=answer) is None, "a non-owner started work")
    asyncio.run(post_messages(root, "LAT-1", "Did they say 'fix everything'?", "Maybe do it", "Publish it."))
    denial = {"type": "result", "subtype": "error_during_execution", "is_error": True, "terminal_reason": "permission_denied"}
    scripted(world, START, deciding(INFORMATION, 0.99), START, deciding(DELIVERY, 0.6), START, {**DECIDE, "raw": [denial], "die": True})
    require_exit(root.worker(), 0, "refused continuation")
    replies = [c for c in queue.comments("LAT-1") if c["replyTo"]]
    require(len(replies) == 3 and all(not c["followup"] for c in replies) and replies[-1]["authorRole"] == "system"
            and query(root, "SELECT count(*) FROM issues") == [(1,)], "a quote, uncertainty or refusal authorized work")
    message = queue.comment("LAT-1", FIX)
    with ThreadPoolExecutor(2) as pool:
        written = list(pool.map(lambda _: queue.reply(message["id"], "start", author_role="pm", answer_id=answer), range(2)))
    require(sum(c is not None for c in written) == 1 and query(root, "SELECT count(*) FROM issues") == [(2,)], "double settlement")
    scripted(world, AUDIT)
    require(root.worker().stdout.splitlines() == ["park LAT-2 plan", "idle"] and taken(world) == 1, "a second audit silently ended a change")
    root.require_clean("discussion")
    print("PASS non-owner, quotes, low confidence and permission denial refused. Concurrent settlement once. Ambiguous scope stopped at planning")


def prove_stop(world):
    root = answered(world, "stop")
    queue = local_queue(root)
    pause_stages(root)
    first, duplicate = asyncio.run(post_messages(root, "LAT-1", FIX, FIX))
    answer = queue.trace("LAT-1")["latestRunId"]
    reply = queue.reply(first.json()["comment"]["id"], "Proposed.", author_role="pm", answer_id=answer)
    owner(root, update_issue, reply["followup"], {"status": "canceled"})
    retry = queue.try_again(reply["followup"], "")
    during_retry = queue.comment("LAT-1", FIX)
    owner(root, update_issue, retry, {"description": "Just fix the first finding.", "status": "canceled"})
    fresh = queue.comment("LAT-1", FIX)
    scripted(world, *((START, deciding(DELIVERY, 0.99)) * 3))
    require_exit(root.worker(), 0, "settle across owner stops")
    links = {c["replyTo"]: c["followup"] for c in queue.comments("LAT-1") if c["authorRole"] == "pm"}
    require([links[m["id"]] for m in (duplicate.json()["comment"], during_retry, fresh)] == [None, None, "LAT-4"]
            and query(root, "SELECT status FROM issues ORDER BY number") == [("done",), ("canceled",), ("canceled",), ("todo",)],
            f"queued messages restarted stopped work or a fresh request was refused: {links}")
    owner(root, update_issue, "LAT-4", {"status": "canceled"})
    require(recommendation(root)["issue"]["identifier"] == "LAT-5", "a fresh card after the stop was refused")
    print("PASS queued messages cannot undo an owner stop. Fresh chat, card and retry requests still work")


def prove_retry(world):
    root = Root(world, "retry-audits", "ask", "Audit exports.")
    queue = local_queue(root)
    for number in (1, 3):
        if number == 3:
            require_exit(root.run("ask", "--repo", "lattice", "Audit imports."), 0, "second audit")
        source = f"LAT-{number}"
        settled(root, queue, number, "answer", {"verdict": "answered", "answers": [{"answer": f"Missing file {number}.", "evidence": [f"app.py:{number}"]}]})
        message = queue.comment(source, FIX)
        reply = queue.reply(message["id"], "Proposed.", author_role="pm", answer_id=queue.trace(source)["latestRunId"])
        owner(root, update_issue, reply["followup"], {"status": "canceled"})

    require([queue.try_again(ref, "") for ref in ("LAT-2", "LAT-4", "LAT-2")] == ["LAT-5", "LAT-6", "LAT-5"],
            "retry conflated two audits or duplicated the same one")
    recommendation(root, 409, description="Another change.")
    for number in (1, 3):
        source = f"LAT-{number}"
        retry = queue.comments(source)[-1]["followup"]
        claim = asyncio.run(queue.claim("plan", LOCAL_AGENT, 90, source, repo="lattice"))
        issue = claim.job.issue
        require(retry == issue.identifier and not issue.confirmedChange and json.loads(issue.continuation)["answers"] ==
                [{"answer": f"Missing file {number}.", "evidence": [f"app.py:{number}"]}], "retry lost its link, mixed the quotes or granted authority")
        owner(root, update_issue, retry, {"status": "canceled"})
    print("PASS retries with identical owner words keep separate cited findings and links, without inheriting authorization")


def prove_park_race(world):
    for action in ("park", "answer", "redirect"):
        root = Root(world, f"{action}-race", "ask", ASK)
        queue = local_queue(root)
        claim = asyncio.run(queue.claim("plan", LOCAL_AGENT, 90, "park-race", repo="lattice"))
        pause_stages(root)
        queue.comment("LAT-1", "Export CSV.")
        reply_script(world, replying("Proposed.", {"part": "LAT-1"}, hold=action == "park"),
                     {"match": "ownerMessage", **deciding(DELIVERY, 0.99), "hold": action != "park"})
        worker = quick_worker(root, "--until-idle")
        at = 0 if action == "park" else 1
        wait_for(launched(world, at, "held", "-0").exists, "reply never held")
        if action != "redirect":
            asyncio.run(queue.release(claim.job.issue.id, claim.claim.token, {"kind": "owner", "code": "needs-input", "reason": "Choose",
                "questions": [{"q": "Which format?", "options": ["PDF", "CSV"], "recommendation": "PDF", "blocking": True}]}))
        if action != "park":
            require_exit(root.run(action, "LAT-1", "Export PDF."), 0, action)
            fresh = merging(root, queue, "fresh")
        launched(world, at, "release", "-0").touch()
        ended_with(worker, 0, f"{action} while replying")
        reply = queue.comments("LAT-1")[-1]
        require(not reply["change"], f"the PM overrode an intervening {action}")
        if action == "park":
            require("question" in reply["body"] and queue.trace("LAT-1")["parkClaimId"] == claim.claim.id
                    and query(root, "SELECT json_extract(result, '$.answers') FROM claims") == [(None,)], "the PM answered an intervening owner park")
        else:
            require(queue.show("LAT-1")["claim"]["id"] == fresh.claim.id, f"the older message revoked work after the owner's {action}")
    print("PASS an intervening owner question stays unanswered, and a direct answer or redirect keeps the new claim")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--installed":
        require(Path(cli_worker.__file__).is_relative_to(sys.prefix), "not the installed wheel")
        world = session_world(Path(sys.argv[2]) / "world")
        for proof in (prove_delivery, prove_plan_only, prove_owner, prove_edit, prove_resume, prove_refusal,
                      prove_continue, prove_no_authority, prove_stop, prove_retry, prove_park_race):
            proof(world)
        prove_recommendation(session_world(Path(sys.argv[2]) / "recommendation"))
    else:
        with TemporaryDirectory(prefix="lattice-supervisor-") as directory:
            scratch = Path(directory).resolve()
            python = install_wheel(shutil.which("uv"), scratch)
            run_installed(python, Path(__file__).resolve(), scratch, {"PATH": os.defpath, "HOME": directory, "TMPDIR": directory}, 1)
