"""Prove the ask trace over a real issue database: the planner's published plan is readable, a story row carries the time
and the stage of the step it describes, a plan event says where it routed, and the story stays oldest-first."""

from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from http_oracle import require

from lattice.cli.push import message
from lattice.eval.usage import _owner_park
from lattice.dispatch.telemetry import _session_span
from lattice.domain.trace_spans import sessions_of
from lattice.localqueue.queue import LOCAL_AGENT, ONE_SLOT_EACH
from lattice.runner.claude import OracleStream
from lattice.runner.codex import CodexStream
from lattice.runner.guarded import TOOLS
from lattice.stages.publication import published
from lattice.stages.results import Finding, VerifyResult, displayed, park
from lattice.stages.verify import _already_verified, _kept_findings
from lattice.state.completion_inputs import completion_input
from lattice.state.database import open_db
from lattice.state.dependencies import add_dependency
from lattice.state.errors import DomainError
from lattice.state.insights import get_insights
from lattice.state.issues import create_issue, delete_issue, update_issue
from lattice.state.park import answer_current_park, requeue_cleared
from lattice.state.trace_story import proof_of
from lattice.state.events import iso_timestamp
from lattice.domain.waits import milliseconds
from lattice.state.issue_runs import list_runs
from lattice.state.planner import send_to_planner
from lattice.state.projects import create_project
from lattice.state.release_inputs import release_input
from lattice.state.result_json import MAX_RESULT_BYTES, result_size
from lattice.state.landing import begin_landing
from lattice.state.queue import DispatchConfig, QueueScope, claim_next
from lattice.state.settlement import complete_stage_job, release_stage_job
from lattice.state.telemetry import record_telemetry, telemetry_input
from lattice.state.trace import get_trace
from lattice.state.work import get_work
from lattice.state.board import get_board
from lattice.state.ownership import LIVE_CHECK_FAILED
from lattice.state.workflow import Context
from lattice.worker.oracle import Session

MACHINE = (DispatchConfig(ONE_SLOT_EACH, {"LAT": "lattice"}, "lattice"), QueueScope(LOCAL_AGENT, "lattice"))
PLAN = json.loads((Path(__file__).resolve().parent / "fixtures/plans/insights.json").read_text())
# The plan as the plan stage publishes it, cut to its one block that waits on no other.
PUBLISHED = published({**PLAN, "chunks": [chunk for chunk in PLAN["chunks"] if chunk["id"] == "contract"]}, "planned")
PART = {"id": "contract", "title": "Insights response contract"}
CONTRACT = next(chunk for chunk in PLAN["chunks"] if chunk["id"] == "contract")
NO_PROSE = {"prose": None, "proseCut": False, "rounds": []}
FINDING = {"output": {"findings": [{"claim": "The contract test fails."}]}}
MERGE = "0123abc"  # the commit a merge run holds under `merge`
LIVE = "default-branch@0123abc"  # what a live check run holds under `live`
RECORDED = Path(__file__).resolve().parent / "fixtures/providers/claude-verify-bash.jsonl"  # a real Haiku session and what its CLI billed


def file(ctx, title):
    return create_issue(ctx, {"projectId": "LAT", "title": title, "description": title, "stage": "plan"})["identifier"]


def claim(ctx, stage):
    claimed = claim_next(ctx, *MACHINE, stage=stage)
    return claimed["job"]["issue"]["identifier"], claimed["claim"]["token"]


def repaired(ctx, ref, listed):
    """Claim `ref`'s live check and release it as the worker settles a failed one: one repair, listing `listed`, which the ask waits on."""
    identifier, token = claim(ctx, "verify")
    assert identifier == ref, identifier
    repair = {"listed": listed, "omitted": 0, "reply": "The change is merged and fails its live check; to undo it, revert PR #9."}
    release_stage_job(ctx, identifier, release_input({"token": token, "reason": LIVE_CHECK_FAILED, "kind": "repair", "repair": repair}), machine=MACHINE)
    ctx.db.execute("UPDATE issues SET status = 'backlog' WHERE title LIKE 'Fix forward%'")  # the repair waits, so no later claim here takes it
    ctx.db.commit()


def complete(ctx, claimed, then, result, **publication):
    """Settle the claim: advanced to `then`, or done when there is no next stage."""
    identifier, token = claimed
    body = {"token": token, "outcome": "done", "reason": "proof", "result": result, **publication}
    if then is not None:
        body.update(outcome="advanced", nextStage=then)
    complete_stage_job(ctx, identifier, completion_input(body), machine=MACHINE)
    return identifier


def step(ctx, stage, then, result, **publication):
    return complete(ctx, claim(ctx, stage), then, result, **publication)


def live_checked(ctx, merged):
    """An issue with no parent: its merge, then its live check, which alone is done."""
    step(ctx, "merge", "verify", merged)
    return step(ctx, "verify", None, {**merged, "output": {}, "live": LIVE})


def planned(ctx, title, result):
    """A new ask whose plan run publishes `result`: its trace."""
    ask = file(ctx, title)
    step(ctx, "plan", "close", result, **PUBLISHED.publication)
    return get_trace(ctx, ask)


def prove(ctx):
    failures = []

    def check(condition, label):
        if not condition:
            failures.append(label)

    def events(trace, kind):
        return [row for row in trace["story"] if row["kind"] == kind]

    create_project(ctx, {"name": "Trace", "key": "LAT"})
    question = file(ctx, "question")
    step(ctx, "plan", "answer", {"scope": {"goal": "Answer it"}})
    update_issue(ctx, question, {"status": "canceled"})

    trace = planned(ctx, "ask", PUBLISHED.result)
    check(trace["plan"] == {"goal": PLAN["goal"], "runId": trace["runs"][-1]["id"], "doneWhen": PLAN["done_when"], "outOfScope": PLAN["out_of_scope"],
                            "criteria": [{key: row[key] for key in ("id", "check")} for row in PLAN["criteria"]],
                            "chunks": [{**PART, "depends": [], "demo": CONTRACT["demo"], "files": CONTRACT["files"], "size": CONTRACT["size"]}],
                            **NO_PROSE}, f"the published plan is not readable: {trace['plan']}")
    routes = [(row.get("nextStage"), row["parts"]) for row in events(trace, "planned")]
    check(routes == [("close", [PART["title"]])], f"a plan split into parts does not say it routed to close: {routes}")
    trace = get_trace(ctx, question)
    routes = [row.get("nextStage") for row in events(trace, "planned")]
    check(routes == ["answer"], f"a plan routed to an answer does not say so: {routes}")
    check(trace["plan"] == {"scope": {"goal": "Answer it", "doneWhen": [], "outOfScope": []}, "runId": trace["runs"][-1]["id"], **NO_PROSE},
          f"a scope with no plan is no longer read as a scope: {trace['plan']}")

    for _ in range(2):
        step(ctx, "build", "verify", {"pr": 7})
        part = step(ctx, "verify", "build", FINDING)
    trace = get_trace(ctx, part)
    (sent_back,) = events(trace, "attempt")
    check((sent_back["outcome"], sent_back["count"]) == ("sent-back", 2), f"two equal send-backs were not folded: {sent_back}")
    check(sent_back["at"] == trace["runs"][-1]["endedAt"], "folded send-backs do not carry the latest send-back's time")

    step(ctx, "build", "verify", {"pr": 7})
    for stage, then in (("verify", "merge"), ("merge", None)):
        claimed = claim(ctx, stage)
        trace = get_trace(ctx, part)
        attempt = events(trace, "attempt")[-1]
        check((attempt.get("working"), attempt["at"]) == (stage, trace["runs"][-1]["claimedAt"]),
              f"a held {stage} claim on a built part is not marked working from its claim: {attempt}")
        complete(ctx, claimed, then, {"pr": 7, **({"merge": MERGE} if stage == "merge" else {})})
        trace = get_trace(ctx, part)
        settled = events(trace, "attempt")[-1]
        check("working" not in settled and settled["at"] == trace["runs"][-1]["endedAt"],
              f"a settled {stage} step does not leave the attempt at that step's end: {settled}")
    check(settled["outcome"] == "merged", f"the merged attempt is not settled: {settled}")

    # A finished part filed under the ask canceled before it: the cancellation is not the newest row.
    update_issue(ctx, part, {"parentId": question})
    trace = get_trace(ctx, question)
    times = [row["at"] for row in trace["story"]]
    check(trace["issue"]["status"] == "canceled" and events(trace, "canceled") and events(trace, "attempt"),
          f"the canceled ask lost its cancellation or its part: {trace['story']}")
    check(times == sorted(times), f"the canceled ask's story is not oldest-first: {times}")

    def without(key):
        return {name: value for name, value in PUBLISHED.result.items() if name != key}

    trace = planned(ctx, "no goal", without("goal"))
    check(trace["plan"] == {"unreadable": True, "runId": trace["runs"][-1]["id"], **NO_PROSE},
          f"a published plan with no goal is not marked unreadable: {trace['plan']}")
    kept = {"id": "kept", "title": "Kept"}
    malformed = ({**PUBLISHED.result, "chunks": [{"id": "untitled"}, "text", kept]}, {**PUBLISHED.result, "chunks": "text"},
                 without("chunks"))
    for result, expected in zip(malformed, ([kept], [], []), strict=True):
        plan = planned(ctx, "malformed chunks", result)["plan"]
        check(plan is not None and plan.get("goal") == PLAN["goal"] and [{key: row[key] for key in ("id", "title")} for row in plan.get("chunks", [])] == expected,
              f"malformed chunks {result.get('chunks')} were not dropped from a readable plan: {plan}")
    require(not failures, "\n".join(failures))


def talk(ctx, claim_id, *rows):
    """Store a transcript for a claim as the telemetry batch does: a session span, then its rows in order."""
    ctx.db.execute("INSERT INTO run_spans (claim_id, span_id, kind, name, start_ms, end_ms, status) "
                   "VALUES (?, 'session1', 'session', 'worker', 0, 1, 'ok')", (claim_id,))
    ctx.db.executemany("INSERT INTO session_transcript (claim_id, session_id, seq, kind, text) VALUES (?, 'session1', ?, 'assistant', ?)",
                       [(claim_id, seq, text) for seq, text in enumerate(rows, 1)])
    ctx.db.commit()


def prove_said(ctx):
    """Story events say what the agent said about them, from plan, build, verify and answer runs only."""
    failures = []

    def check(condition, label):
        if not condition:
            failures.append(label)

    def said(trace):
        return [(row["kind"], row["said"]) for row in trace["story"]]

    create_project(ctx, {"name": "Trace", "key": "LAT"})
    parent = file(ctx, "parent")
    step(ctx, "plan", "close", {**PUBLISHED.result, "summary": "I split the work into one part."}, **PUBLISHED.publication)
    planned_claim = get_trace(ctx, parent)["runs"][0]["id"]
    # The first build is released for retry: no event names that run.
    identifier, token = claim(ctx, "build")
    release_stage_job(ctx, identifier, release_input({"token": token, "reason": "late", "kind": "retry"}), machine=MACHINE)
    released = get_trace(ctx, identifier)["runs"][0]["id"]
    talk(ctx, released, "I read the file.")
    # The part has no story row yet: its released run is on the parent's planned row, and is read under the part's own reference.
    early = {row["kind"]: [(t["claim"], t["issue"]) for t in row["transcripts"]] for row in get_trace(ctx, parent)["story"]}
    check(early.get("planned") == [(released, identifier)], f"a part's released run is not read under the part: {early}")
    part = step(ctx, "build", "verify", {"pr": 7, "output": {"summary": "I built the contract."}})
    step(ctx, "verify", "merge", {"pr": 7, "output": {"summary": "I checked it works."}})
    step(ctx, "merge", None, {"pr": 7, "merge": MERGE, "output": {"summary": "A copy of the verify words."}})
    step(ctx, "verify", None, {"output": {"summary": "  **Everything   works.**  \n\n**Proof:** \t I checked.  "}})  # the parent's final verify: no build
    verified = next(run["id"] for run in get_trace(ctx, part)["runs"] if run["stage"] == "verify")
    final = next(run["id"] for run in get_trace(ctx, parent)["runs"] if run["stage"] == "verify")
    for claim_id in (verified, final):
        talk(ctx, claim_id, "I read the file.")
    # A legacy `task` row is no agent words: a run with only that has no transcript.
    ctx.db.execute("INSERT INTO run_spans (claim_id, span_id, kind, name, start_ms, end_ms, status) VALUES (?, 'session1', 'session', 'worker', 0, 1, 'ok')", (planned_claim,))
    ctx.db.execute("INSERT INTO session_transcript (claim_id, session_id, seq, kind, text) VALUES (?, 'session1', 1, 'task', 'the prompt')", (planned_claim,))
    ctx.db.commit()
    trace = get_trace(ctx, parent)
    owned = {row["kind"]: [(t["claim"], t["issue"]) for t in row["transcripts"]] for row in trace["story"]}
    check(owned["live-check"] == [(final, parent)] and owned["done"] == [],
          f"the live check row does not carry the parent's final verify transcript under the parent: {owned}")
    check(owned["planned"] == [] and sorted(owned["attempt"]) == sorted([(released, part), (verified, part)]),
          f"transcripts are not the event's runs that have rows, each under its own issue: {owned}")
    check(said(trace) == [("planned", "I split the work into one part."), ("attempt", "I checked it works."),
                          ("live-check", "**Everything works.**\n**Proof:** I checked."), ("done", None)], f"the parent's story does not say what its agents said: {said(trace)}")
    attempt = next(row for row in trace["story"] if row["kind"] == "attempt")
    check(released in attempt["runIds"], f"the build released for retry is not reachable from its part's next event: {attempt}")
    check({row["kind"] for row in get_trace(ctx, part)["story"] if row["transcripts"]} == {"attempt"}, "the part's own trace lost its transcripts")
    check(said(get_trace(ctx, part)) == [("attempt", "I checked it works."), ("done", None)], "the part's own trace does not say it")

    for label, summary in (("a 700-character summary", "x" * 700), ("a numeric summary", 5), ("no summary", None)):
        ask = file(ctx, label)
        step(ctx, "plan", "build", {"scope": {"goal": "Do it"}})
        step(ctx, "build", "verify", {"pr": 8, "output": {} if summary is None else {"summary": summary}})
        step(ctx, "verify", "merge", {"pr": 8})
        live_checked(ctx, {"pr": 8, "merge": MERGE, "output": {"summary": "I merged it."}})
        check({row["said"] for row in get_trace(ctx, ask)["story"]} == {None}, f"{label} was not dropped: {said(get_trace(ctx, ask))}")

    file(ctx, "a blocked build")  # a blocked release stores its summary too, cleaned the same way as a completion's
    step(ctx, "plan", "build", {"scope": {"goal": "Do it"}})
    blocked, token = claim(ctx, "build")
    blocker = {"kind": "blocker", "title": "no network", "done_when": "the network works",
               "evidence": [{"kind": "file", "path": "src/a.py", "line": 1, "observation": "no network"}]}
    raw = {"output": {"summary": "I stopped at the key ghp_" + "a" * 36 + " \u202ebecause the network is down."}}
    release_stage_job(ctx, blocked, release_input({"token": token, "reason": "blocked", "kind": "blocked",
                                                   "blocked": {"discovered": [blocker], "result": raw}}), machine=MACHINE)
    (stored,), = ctx.db.execute("SELECT result FROM claims WHERE stage = 'build' ORDER BY claimed_at DESC LIMIT 1")
    check(json.loads(stored)["blocked"]["output"]["summary"] == "I stopped at the key [hidden] because the network is down.",
          f"the blocked release stored its summary raw: {stored}")
    require(not failures, "\n".join(failures))


def prove_chunk_id(ctx):
    """A part says which chunk of the current plan published it, as the publishing plan's provenance row records it, else none."""
    create_project(ctx, {"name": "Trace", "key": "LAT"})
    parent = file(ctx, "parent")
    step(ctx, "plan", "close", PUBLISHED.result, **PUBLISHED.publication)
    trace = get_trace(ctx, parent)
    before = [row["chunkId"] for row in trace["children"]]
    leaf, project = ctx.db.execute("SELECT i.id, i.project_id FROM issues i WHERE i.parent_id IS NOT NULL").fetchone()
    ctx.db.execute("INSERT INTO leaf_provenance(leaf, plan_claim, project, source_issue, chunk) VALUES (?, ?, ?, (SELECT id FROM issues WHERE parent_id IS NULL), ?)",
                   (leaf, trace["plan"]["runId"], project, CONTRACT["id"]))
    after = [row["chunkId"] for row in get_trace(ctx, parent)["children"]]
    require((before, after) == ([None], [CONTRACT["id"]]), f"a part's chunk is not read from its provenance, or is invented without one: {before} {after}")


def prove_old_playback(ctx):
    """A scope playback recorded while the scope chose a model word and an effort still reads as the scope it showed."""
    file(ctx, "an old playback")
    parked, token = claim(ctx, "plan")
    playback = "\n".join(("Here is what I think you want.", "Goal: Do it", "Done when:", "- it works", "In scope: the module",
                          "Out of scope:", "Constraints held: planned as more than one PR before any build; each build runs "
                          "opus at low effort within 40 turns, each verify sonnet at high effort within 20 turns."))
    release_stage_job(ctx, parked, release_input({"token": token, "reason": "playback", "kind": "owner", "code": "needs-input",
                                                  "questions": [{"q": playback, "options": [], "recommendation": "",
                                                                 "blocking": True}]}), machine=MACHINE)
    kinds = [row["kind"] for row in get_trace(ctx, parked)["story"]]
    require("scoped" in kinds, f"an old scope playback did not read as scoped: {kinds}")


def prove_merged(ctx):
    """A merge run that holds the merge commit is a merge wherever it goes next; one that only updated the branch is not."""
    failures = []

    def check(condition, label):
        if not condition:
            failures.append(label)

    create_project(ctx, {"name": "Trace", "key": "LAT"})

    def merged_part(title, result, then, parent=False):
        file(ctx, title)
        if parent:  # a part of a split ask is done at merge, with or without a merge commit
            step(ctx, "plan", "close", PUBLISHED.result, **PUBLISHED.publication)
        else:
            step(ctx, "plan", "build", {"scope": {"goal": "Do it"}})
        step(ctx, "build", "verify", {"pr": 9})
        step(ctx, "verify", "merge", {"pr": 9})
        if result:  # the head moved once before it landed
            step(ctx, "merge", "verify", {"pr": 9})
            step(ctx, "verify", "merge", {"pr": 9})
        return step(ctx, "merge", then, {"pr": 9, **result})

    history = merged_part("merged at once", {"merge": MERGE}, "verify")
    step(ctx, "verify", None, {"pr": 9, "merge": MERGE, "live": LIVE})
    unkeyed = merged_part("done with no merge commit", {}, None, parent=True)
    step(ctx, "verify", None, {})  # its parent's verify
    updated = merged_part("branch updated", {}, "verify")
    update_issue(ctx, updated, {"status": "canceled"})  # its verify run stays open; cancelled, it is not claimed by the next case
    landed = merged_part("merged, then checked", {"merge": MERGE}, "verify")  # its verify run stays open

    label = {ref: get_trace(ctx, ref)["leaf"]["reason"]["label"] for ref in (history, unkeyed)}
    check(label == {history: "Merged", unkeyed: "Done"}, f"a done issue is merged only when its merge run holds a merge commit: {label}")

    work = get_work(ctx, None, default_repo="lattice", repos={}, capacities=dict.fromkeys(("plan", "build", "verify", "merge", "answer"), 1))
    shipped = {row["identifier"] for row in work["shippedToday"]}
    check(shipped == {history, landed}, f"shipped today is not the issues whose merge run holds a merge commit: {shipped}")
    insights = get_insights(ctx, "24h")
    delivered = {row["identifier"] for row in insights["deliveries"]}
    check(delivered == {history, landed}, f"the insights deliveries are not the issues whose merge run holds a merge commit: {delivered}")
    rework = next(vital["value"] for vital in insights["vitals"] if vital["key"] == "rework")
    check(rework == 0, f"a merge that goes on to verify, landed or with a moved head, counts as a rework in the insights: {rework}")

    story = {ref: [row for row in get_trace(ctx, ref)["story"] if row["kind"] == "attempt"] for ref in (landed, updated)}
    check([row["outcome"] for row in story[landed]] == ["merged"], f"a merge that goes on to verify is not a merge in the story: {story[landed]}")
    check([row["outcome"] for row in story[updated]] == ["open"] and story[updated][0]["verified"] is None, f"a branch update is not an open, unchecked attempt in the story: {story[updated]}")
    check([get_trace(ctx, ref)["leaf"]["reworks"] for ref in (landed, updated)] == [0, 0], "a merge that goes on to verify, landed or updated, counts as a send-back")
    views = [run["view"]["label"] for run in get_trace(ctx, landed)["runs"] if run["stage"] == "merge"]
    check("Merged" in views, f"a merge that goes on to verify is not labelled merged: {views}")

    def pushed(ref, stage):
        """The push for the newest run at `stage`, as the tick that held its claim would send it."""
        runs = [{"id": run["id"], "kind": None, "code": None, "endReason": None, "stage": run["stage"], "state": run["state"],
                 "outcome": run["outcome"], "result": {"pr": 9, "merge": MERGE}} for run in get_trace(ctx, ref)["runs"]]
        held = [run for run in runs if run["stage"] == stage][-1]
        return message({"claimId": held["id"], "identifier": ref}, runs[: runs.index(held) + 1])

    check(pushed(history, "verify") is not None and pushed(history, "verify").startswith(f"{history} done verify"),
          f"an issue done by its live check sent no push: {pushed(history, 'verify')}")
    check(pushed(landed, "merge") is None, f"a merge that goes on to its live check sent a push: {pushed(landed, 'merge')}")
    check(pushed(updated, "merge") is None, f"a branch update sent a push: {pushed(updated, 'merge')}")
    require(not failures, "\n".join(failures))


def prove_moved_head(ctx):
    """A verify that sends to verify (the PR head moved forward) is a moved head: not a proof, a verified attempt or a send-back."""
    failures = []

    def check(condition, label):
        if not condition:
            failures.append(label)

    create_project(ctx, {"name": "Trace", "key": "LAT"})
    again = file(ctx, "head moved at verify")
    step(ctx, "plan", "build", {"scope": {"goal": "Do it"}})
    step(ctx, "build", "verify", {"pr": 9})
    step(ctx, "verify", "verify", {"pr": 9, "head": "b" * 40})  # verify -> verify: the PR head moved forward
    trace = get_trace(ctx, again)
    views = [run["view"]["label"] for run in trace["runs"] if run["stage"] == "verify"]
    check(views == ["Head moved, verifying again"], f"a verify that sent to verify is not labelled as a moved head: {views}")
    check(trace["proof"] is None and trace["leaf"]["reworks"] == 0, f"a moved head's verify is a proof or a send-back: {trace['proof']} {trace['leaf']['reworks']}")
    check(all(row["outcome"] != "verified" for row in trace["story"] if row["kind"] == "attempt"), "a moved head's verify reads as a verified attempt")
    require(not failures, "\n".join(failures))


def prove_prerequisites_push():
    """Only a `prerequisites` park that names a fact the owner must fix is pushed; the wait on main's CI is not."""
    failures = []

    def check(condition, label):
        if not condition:
            failures.append(label)

    def parked_push(stage, reason):
        """The push for an owner park of `prerequisites` with this stored reason, as the tick that held its claim would send it."""
        run = {"id": 1, "kind": "owner", "code": "prerequisites", "endReason": f"parked:prerequisites:{reason}", "stage": stage, "state": "released",
               "outcome": None, "result": None}
        return message({"claimId": 1, "identifier": "LAT-1"}, [run])

    waits = [parked_push(stage, "main-green") for stage in ("merge", "verify")]
    check(waits == [None, None], f"a park waiting only on main's CI sent a push: {waits}")
    needs = {reason: parked_push(stage, reason) is not None for stage in ("merge", "verify")
             for reason in ("ruleset", "workflow-push", "main-green,ruleset", "ruleset,main-green,workflow-push", "main-green?", "main-green!", "bogus!", "main-green,bogus!")}
    check(all(needs.values()), f"a park naming a fact only the owner can fix sent no push: {needs}")
    require(not failures, "\n".join(failures))
    print("PASS a prerequisites park naming only main-green sends no push at merge or verify, and one naming ruleset or workflow-push, or main-green it could not read or whose run failed (or an unknown fact), does")


def merged_leaf(ctx, title):
    file(ctx, title)
    step(ctx, "plan", "build", {"scope": {"goal": "Do it"}})
    step(ctx, "build", "verify", {"pr": 9})
    step(ctx, "verify", "merge", {"pr": 9})
    return step(ctx, "merge", "verify", {"pr": 9, "merge": MERGE})


def prove_live_check_order(ctx):
    """The controller judges the live check over the claims in insertion order, so a clock that stepped back after the merge, or a
    later build the landed merge survived, must not hide it."""
    failures = []
    create_project(ctx, {"name": "Trace", "key": "LAT"})

    def check(condition, label):
        if not condition:
            failures.append(label)

    def lives(ref):
        return [(run["stage"], run["liveCheck"]) for run in get_trace(ctx, ref)["runs"] if run["stage"] in ("verify", "merge")]

    stepped = merged_leaf(ctx, "clock steps back")
    earlier = Context(ctx.db, lambda: datetime(2000, 1, 1, tzinfo=UTC), ctx.actor)
    step(earlier, "verify", None, {"pr": 9, "merge": MERGE, "live": LIVE})
    check(lives(stepped)[-1] == ("verify", True), f"a live check whose clock stepped back before its merge is not marked live: {lives(stepped)}")
    resolved = merged_leaf(ctx, "build after the park")
    asked = claim(ctx, "verify")
    release_stage_job(ctx, asked[0], release_input({"token": asked[1], "reason": "live check failed", "kind": "owner", "code": "needs-input",
                                                    "questions": [{"q": "Live check failed.", "options": [], "recommendation": "", "blocking": True}]}), machine=MACHINE)
    answer_current_park(ctx, resolved, "Fix forward.")
    # The owner's fix-forward is a new build of the same issue; no entry point sets the stage, so set it as the answer would.
    ctx.db.execute("UPDATE issues SET stage = 'build' WHERE number = ?", (int(resolved.rsplit("-", 1)[1]),))
    ctx.db.commit()
    step(ctx, "build", "verify", {"pr": 10})
    step(ctx, "verify", None, {"pr": 9, "merge": MERGE, "live": LIVE})
    check(lives(resolved)[-1] == ("verify", True), f"a live check after a build the landed merge survived is not marked live: {lives(resolved)}")
    require(not failures, "\n".join(failures))


def prove_latest_run(ctx):
    """The trace's latest run is the controller's latest claim, by insertion: after a clock rollback a queued re-plan's latest run
    is the build that sent it back (so Behind the scenes waits), and an active re-plan's is the new plan run."""
    failures = []
    create_project(ctx, {"name": "Trace", "key": "LAT"})
    def earlier():  # a minute back, before the claims just made but inside a lease
        back = ctx.now() - timedelta(minutes=1)
        return Context(ctx.db, lambda: back, ctx.actor)

    def latest(ref):
        trace = get_trace(ctx, ref)
        return next(((run["stage"], run["state"]) for run in trace["runs"] if run["id"] == trace.get("latestRunId")), None)

    queued = file(ctx, "queued re-plan")
    step(ctx, "plan", "build", {"scope": {"goal": "Do it"}})
    step(earlier(), "build", "plan", FINDING)
    if (found := latest(queued)) != ("build", "completed"):
        failures.append(f"a queued re-plan after a clock rollback does not end at the build that sent it back: {found}")
    update_issue(ctx, queued, {"status": "canceled"})  # so the next plan claim takes the second ask
    active = file(ctx, "active re-plan")
    step(ctx, "plan", "build", {"scope": {"goal": "Do it"}})
    step(ctx, "build", "plan", FINDING)
    claim(earlier(), "plan")
    if (found := latest(active)) != ("plan", "active"):
        failures.append(f"an active re-plan after a clock rollback does not end at the new plan run: {found}")
    require(not failures, "\n".join(failures))


def prove_live_check(ctx):
    """An issue with no parent that merges reads as merged, then live-checked: passed, or failed when the live check files its repair
    and waits on it, which is no send-back, no rework and no question for the owner, and never done."""
    failures = []

    def check(condition, label):
        if not condition:
            failures.append(label)

    create_project(ctx, {"name": "Trace", "key": "LAT"})

    passed = merged_leaf(ctx, "live check passes")
    step(ctx, "verify", None, {"pr": 9, "merge": MERGE, "live": LIVE})
    failed = merged_leaf(ctx, "live check fails")
    repaired(ctx, failed, ["[d1] the feature crashes."])

    def kinds(ref):
        return [(row["kind"], row.get("outcome")) for row in get_trace(ctx, ref)["story"]]

    check(kinds(passed) == [("planned", None), ("attempt", "merged"), ("live-check", "passed"), ("done", None)], f"a live-checked issue does not read as merged, then passed: {kinds(passed)}")
    check(kinds(failed) == [("planned", None), ("attempt", "merged"), ("live-check", "failed")], f"a failed live check does not read as failed: {kinds(failed)}")
    trace = get_trace(ctx, failed)
    (row,) = [row for row in trace["story"] if row["kind"] == "live-check"]
    check(row["why"] == "[d1] the feature crashes." and trace["leaf"]["reason"]["label"].startswith("Blocked by") and trace["leaf"]["reason"]["action"] is None
          and trace["leaf"]["reworks"] == 0 and trace["issue"]["status"] != "done",
          f"a failed live check is a send-back, a rework or done: {row}, {trace['leaf']}")
    check([run["view"]["label"] for run in get_trace(ctx, passed)["runs"] if run["stage"] in ("merge", "verify")] == ["Verified", "Merged", "Live check passed"],
          f"the live check run is not labelled: {[run['view']['label'] for run in get_trace(ctx, passed)['runs']]}")
    check([(run["stage"], run["liveCheck"]) for run in get_trace(ctx, passed)["runs"] if run["stage"] in ("verify", "merge")] == [("verify", False), ("merge", False), ("verify", True)],
          f"only the verify after the landed merge is the live check: {[(run['stage'], run['liveCheck']) for run in get_trace(ctx, passed)['runs']]}")
    # Bad input: a merge claim completing an issue with no parent as done is refused by settlement and settles nothing.
    file(ctx, "done at merge")
    step(ctx, "plan", "build", {"scope": {"goal": "Do it"}})
    step(ctx, "build", "verify", {"pr": 9})
    step(ctx, "verify", "merge", {"pr": 9})
    refused = claim(ctx, "merge")
    try:
        complete(ctx, refused, None, {"pr": 9, "merge": MERGE})
    except DomainError as error:
        check("only after its live check" in str(error), f"the refusal does not say why: {error}")
    else:
        check(False, "a merge claim completed an issue with no parent as done")
    check(get_trace(ctx, refused[0])["issue"]["status"] != "done", "a refused completion left the issue done")
    require(not failures, "\n".join(failures))


def prove_file_rule(ctx):
    """With the file rule on, an issue idle or active at verify holds its declared files, so another issue declaring one cannot
    build; but a live check changes no file, so it holds none and the other issue builds while it runs."""
    machine = (DispatchConfig({**ONE_SLOT_EACH, "build": 5, "verify": 5}, {"LAT": "lattice"}, "lattice", file_rule=True), MACHINE[1])
    create_project(ctx, {"name": "Trace", "key": "LAT"})

    def declaring(title, path):
        ref = create_issue(ctx, {"projectId": "LAT", "title": title, "description": json.dumps({"files": [path]}), "stage": "plan"})["identifier"]
        step(ctx, "plan", "build", {"scope": {"goal": "Do it"}})
        return ref

    def build(stage="build"):
        return claim_next(ctx, *machine, stage=stage)

    held = declaring("holds a.py", "a.py")
    claimed = build()
    complete_stage_job(ctx, held, completion_input({"token": claimed["claim"]["token"], "outcome": "advanced", "nextStage": "verify", "reason": "built",
                                                    "result": {"pr": 9}}), machine=machine)
    declaring("wants a.py", "a.py")
    require(build()["job"] is None, "an issue idle at verify did not hold its files")
    for title, description in (("declares no files", "Just do it"), ("declares an absolute path", json.dumps({"files": ["/a.py"]}))):
        loose = create_issue(ctx, {"projectId": "LAT", "title": title, "description": description, "stage": "plan"})["identifier"]
        step(ctx, "plan", "build", {"scope": {"goal": "Do it"}})
        free = build()["job"]
        require(free is not None and free["issue"]["identifier"] == loose, f"an issue that {title} was held off by another's files")
        update_issue(ctx, loose, {"status": "canceled"})
    require(build()["job"] is None, "an issue wanting a.py was claimed while another still holds it")
    update_issue(ctx, held, {"status": "canceled"})
    other = build()
    require(other["job"] is not None, "a canceled holder still held its files")
    complete_stage_job(ctx, other["job"]["issue"]["identifier"], completion_input({"token": other["claim"]["token"], "outcome": "advanced", "nextStage": "verify",
                                                                                   "reason": "built", "result": {"pr": 10}}), machine=machine)
    update_issue(ctx, other["job"]["issue"]["identifier"], {"status": "canceled"})
    landed = declaring("merged, being live checked", "b.py")
    for stage, then, result in (("build", "verify", {"pr": 11}), ("verify", "merge", {"pr": 11}), ("merge", "verify", {"pr": 11, "merge": MERGE})):
        claimed = claim_next(ctx, *machine, stage=stage)
        complete_stage_job(ctx, landed, completion_input({"token": claimed["claim"]["token"], "outcome": "advanced", "nextStage": then, "reason": "proof",
                                                          "result": result}), machine=machine)
    rival = declaring("wants b.py while the live check is due", "b.py")
    require(build()["job"] is not None, "a merged issue idle at verify held the files of the change it will check")
    live = claim_next(ctx, *machine, stage="verify")
    require(live["job"] is not None and live["job"]["issue"]["identifier"] == landed, "the live check was not claimed while another issue held its files")
    update_issue(ctx, rival, {"status": "canceled"})
    declaring("also wants b.py", "b.py")
    require(build()["job"] is not None, "a running live check held the files of the change it checks")


def published_parts(*keys, split=False):
    """The plan stage's outcome publishing these chunks of the fixture plan, none waiting on another."""
    chunks = [{**chunk, "depends": [], **({"split": True} if split else {})} for chunk in PLAN["chunks"] if chunk["id"] in keys]
    return published({**PLAN, "chunks": chunks}, "planned")


def prove_newest_and_nested(ctx):
    """The ask's newest words are the newest run to finish, whatever order its parts merge in; a part with parts of its own
    ends on a row of its own, so its final verify does not replace the planner's words on the planned row."""
    failures = []

    def check(condition, label):
        if not condition:
            failures.append(label)

    create_project(ctx, {"name": "Trace", "key": "LAT"})
    ask = file(ctx, "two parts")
    two = published_parts("api", "contract")
    step(ctx, "plan", "close", {**two.result, "summary": "I split the work in two."}, **two.publication)
    first, second = step(ctx, "build", "verify", {"pr": 1}), step(ctx, "build", "verify", {"pr": 2})
    step(ctx, "verify", "merge", {"pr": 1, "output": {"summary": "I checked the first part."}})
    step(ctx, "verify", "merge", {"pr": 2, "output": {"summary": "I checked the second part."}})
    update_issue(ctx, second, {"priority": 1})  # the second part, checked last, merges first
    step(ctx, "merge", None, {"pr": 2, "merge": MERGE})
    step(ctx, "merge", None, {"pr": 1, "merge": MERGE})
    trace = get_trace(ctx, ask)
    check([row["part"]["identifier"] for row in trace["story"] if row["kind"] == "attempt"] == [second, first],
          "the parts did not merge in the reverse of the order they were checked")
    check(trace["said"] == "I checked the second part.", f"the ask did not say the newest words: {trace['said']}")

    nested = file(ctx, "nested")
    outer = published_parts("api", split=True)
    step(ctx, "plan", "close", {**outer.result, "summary": "I split it into a group."}, **outer.publication)
    group = step(ctx, "plan", "close", {**PUBLISHED.result, "summary": "I split the group in one."}, **PUBLISHED.publication)
    leaf = step(ctx, "build", "verify", {"pr": 3})
    step(ctx, "verify", "merge", {"pr": 3, "output": {"summary": "I checked the leaf."}})
    step(ctx, "merge", None, {"pr": 3, "merge": MERGE})
    step(ctx, "verify", None, {"output": {"summary": "The group works as a whole."}})  # the group's final verify: no build
    final = get_trace(ctx, group)["runs"][-1]["id"]  # the group's final verify
    talk(ctx, final, "I looked at the group.")
    trace = get_trace(ctx, nested)
    check([row["identifier"] for row in trace["children"]] == [group] and trace["ancestors"] == [],
          f"the ask does not list its group, and only it, as a child: {[row['identifier'] for row in trace['children']]}")
    check([row["identifier"] for row in get_trace(ctx, group)["children"]] == [leaf]
          and [row["identifier"] for row in get_trace(ctx, leaf)["ancestors"]] == [nested, group],
          "a leaf's ancestors are not the ask then its group, or the group does not list the leaf")
    live = next(row for row in trace["story"] if row["kind"] == "live-check" and row["part"])
    check([t["claim"] for t in live["transcripts"]] == [final] and live["transcripts"][0]["issue"] == group and live["outcome"] == "passed",
          f"the group's final verify transcript is not on its live check row: {live['transcripts']}")
    rows = [(row["kind"], (row["part"] or {}).get("identifier"), row["said"]) for row in trace["story"]]
    check(("planned", group, "I split the group in one.") in rows, f"the planned row lost the planner's words: {rows}")
    check(("live-check", group, "The group works as a whole.") in rows, f"the group's final verify has no live check row: {rows}")
    update_issue(ctx, group, {"status": "canceled"})  # canceled after its leaf merged: the ask still reaches the shipped leaf
    shown = [(row["identifier"], row["canceled"], row["state"]) for row in get_trace(ctx, nested)["children"]]
    check(shown == [(group, True, "blocked")], f"the ask lost its canceled group, or does not show it canceled: {shown}")
    check([row["identifier"] for row in get_trace(ctx, group)["children"]] == [leaf], "the canceled group lost its shipped leaf")
    odd = file(ctx, "odd summary")  # an old or malformed result: the agent's summary is a number, not words
    step(ctx, "plan", "answer", {"scope": {"goal": "Answer it"}, "summary": 7})
    ctx.db.execute("UPDATE claims SET result=json_set(result, '$.summary', 7) WHERE issue_id=(SELECT id FROM issues WHERE number=?)", (int(odd.rsplit("-", 1)[1]),))
    odd_runs = get_trace(ctx, odd)["runs"]
    check(odd_runs and all(run["said"] is None for run in odd_runs), f"a number was served as what the agent said: {[run['said'] for run in odd_runs]}")
    require(not failures, "\n".join(failures))


def prove_codex_tokens(ctx):
    """The trace reads a Codex session's tokens as `show` does: input counts its cached input (9 in, 4 cached, 2 out is 5 uncached, 4 cache
    read, 2 out, 0 cache write: 11), where a Claude session's counts are read as stored."""
    create_project(ctx, {"name": "Trace", "key": "LAT"})
    parent = file(ctx, "parent")
    identifier, token = claim(ctx, "plan")
    run = get_trace(ctx, parent)["runs"][0]["id"]
    ctx.db.execute("INSERT INTO run_spans (claim_id, span_id, kind, name, start_ms, status) VALUES (?, 'run', 'run', 'plan', 0, 'open')", (run,))
    for name, model, written in (("codex", "gpt-6.1-sol", 0), ("claude", "sonnet", 0)):
        ctx.db.execute("INSERT INTO run_spans (claim_id, span_id, parent_id, kind, name, start_ms, end_ms, status, input_tokens, "
                       "output_tokens, cache_read_tokens, cache_creation_tokens, attrs) VALUES (?, ?, 'run', 'session', 'worker', 0, 1, 'ok', 9, 2, 4, ?, ?)",
                       (run, name, written, json.dumps({"model": model})))
    ctx.db.commit()
    trace = get_trace(ctx, parent)
    got = trace["runs"][0]["tokens"]
    require(got == {"input": 14, "output": 4, "cacheRead": 8, "cacheCreation": 0}, f"the run's tokens are {got}")
    require(trace["effort"]["tokens"] == 26, f"the effort's tokens are {trace['effort']['tokens']}")
    for name, count in (("big", 2**53), ("one", 1)):
        ctx.db.execute("INSERT INTO run_spans (claim_id, span_id, parent_id, kind, name, start_ms, end_ms, status, input_tokens, "
                       "output_tokens, cache_read_tokens, cache_creation_tokens) VALUES (?, ?, 'run', 'session', 'worker', 0, 1, 'ok', ?, 0, 0, 0)",
                       (run, name, count))
    ctx.db.commit()
    got = get_trace(ctx, parent)["runs"][0]["tokens"]["input"]
    require(got == 14 + 2**53 + 1, f"a sum above 2**53 came out {got}, not exact")
    print("PASS the trace counts a Codex session's input without its cached input, as show does, and sums past 2**53 exactly")


def prove_unreadable_model(ctx):
    """A session whose stored model label is not UTF-8 (on the issue and on a part under it) does not break the trace: it is read as
    a session of no known model, its counts as stored."""
    create_project(ctx, {"name": "Trace", "key": "LAT"})
    parent = file(ctx, "parent")
    part = create_issue(ctx, {"projectId": "LAT", "title": "part", "description": "part", "stage": "build"})["identifier"]
    for stage in ("plan", "build"):
        issue, token = claim(ctx, stage)
        run = get_trace(ctx, issue)["runs"][0]["id"]
        ctx.db.execute("INSERT INTO run_spans (claim_id, span_id, kind, name, start_ms, status) VALUES (?, 'run', 'run', 'plan', 0, 'open')", (run,))
        ctx.db.execute("INSERT INTO run_spans (claim_id, span_id, parent_id, kind, name, start_ms, end_ms, status, input_tokens, output_tokens, "
                       "cache_read_tokens, cache_creation_tokens, attrs) VALUES (?, 's', 'run', 'session', 'worker', 0, 1, 'ok', 9, 2, 4, 0, "
                       "CAST(X'7b226d6f64656c223a22ff227d' AS TEXT))", (run,))
    ctx.db.commit()
    update_issue(ctx, part, {"parentId": parent})
    for issue, total in ((parent, 30), (part, 15)):
        trace = get_trace(ctx, issue)
        require(trace["effort"]["tokens"] == total, f"the trace of {issue} with an unreadable model has effort {trace['effort']}, not {total}")
        stored = {"input": 9, "output": 2, "cacheRead": 4, "cacheCreation": 0}
        require(trace["runs"] and all(run["tokens"] == stored for run in trace["runs"]), f"the runs of {issue} are {[r['tokens'] for r in trace['runs']]}")
    print("PASS a session whose stored model is not UTF-8 leaves the trace of its issue and of the issue above it readable")


def prove_scope_words(ctx):
    """A published part's trace shows its own goal and done-when, not the work order's JSON; a hand-made issue's words are untouched."""
    create_project(ctx, {"name": "Trace", "key": "LAT"})
    ask = file(ctx, "scope words")
    one = published_parts("contract")
    step(ctx, "plan", "close", one.result, **one.publication)
    part = get_trace(ctx, ask)["children"][0]["identifier"]
    words = get_trace(ctx, part)["words"]
    chunk = next(item for item in PLAN["chunks"] if item["id"] == "contract")
    require(words.splitlines()[0] == chunk["title"] and "{" not in words and PLAN["goal"] not in words and "Done when: " in words,
            f"a published part's words are not its own goal and done-when: {words!r}")
    plain = create_issue(ctx, {"projectId": "LAT", "title": "by hand", "description": "Make the buttons rounder.\nKeep the colours."})["identifier"]
    require(get_trace(ctx, plain)["words"] == "Make the buttons rounder.\nKeep the colours.", "a plain description's words changed")
    print("PASS a published part's words are its own goal and done-when; a plain description is shown as written")


def prove_skill(ctx):
    """The trace's skill is the route's record: forced or picked, kept when the issue's settings are replaced; a published part reads its
    own carried scope as picked. An old record, an unknown name and an owner ask pasting a published description read as none."""
    create_project(ctx, {"name": "Trace", "key": "LAT"})
    forced = create_issue(ctx, {"projectId": "LAT", "title": "forced", "description": "Fix the crash.", "stage": "plan",
                                "executionSettings": {"skill": "debug"}})["identifier"]
    require(get_trace(ctx, forced)["skill"] is None, "an ask not yet routed has a skill")
    step(ctx, "plan", "build", {"scope": {"goal": "Do it"}, "skill": "debug", "skillForced": True})
    update_issue(ctx, forced, {"executionSettings": {"maxBlocks": 3}})
    require(get_trace(ctx, forced)["skill"] == {"name": "debug", "forced": True}, f"the forced ask's skill is {get_trace(ctx, forced)['skill']}")
    picked = file(ctx, "picked")
    out = published({**PLAN, "chunks": [CONTRACT | {"depends": []}]}, "planned", skill="refactor")
    step(ctx, "plan", "close", {**out.result, "skill": "refactor", "skillForced": False}, **out.publication)
    part = get_trace(ctx, picked)["children"][0]["identifier"]
    shown = [get_trace(ctx, ref)["skill"] for ref in (picked, part)]
    require(shown == [{"name": "refactor", "forced": False}] * 2, f"the picked ask and its part read {shown}")
    for title, record in (("old record", {"scope": {"goal": "Do it"}}), ("unknown", {"scope": {"goal": "Do it"}, "skill": "deploy", "skillForced": False}),
                          ("not a flag", {"scope": {"goal": "Do it"}, "skill": "debug", "skillForced": "yes"}),
                          ("no mode", {"scope": {"goal": "Do it"}, "skill": "none", "skillForced": False})):
        ask = file(ctx, title)
        step(ctx, "plan", "build", record)
        require(get_trace(ctx, ask)["skill"] is None, f"the {title} ask has a skill: {get_trace(ctx, ask)['skill']}")
    pasted = create_issue(ctx, {"projectId": "LAT", "title": "pasted", "description": out.publication["children"][0]["description"]})["identifier"]
    require(get_trace(ctx, pasted)["skill"] is None, "an owner ask pasting a published description read its skill")
    print("PASS the trace's skill is the route's record, forced or picked, kept after the settings are replaced; a part reads its carried "
          "skill as picked; an old record, an unknown name, a non-flag, no mode and a pasted description read as none")


LEAF_SCOPE = {"goal": "Do it", "done_when": ["The page lists the runs", "No runs shows the empty state"], "scope": "the page", "out_of_scope": [],
              "plan": False, "build": {"difficulty": "low", "maxTurns": 5}, "verify": {"difficulty": "low", "maxTurns": 5}, "kind": "change"}


def prove_plan_display(ctx):
    """The plan carries the planner's prose and the critic's rounds, the criteria and each block's dependencies, demo, files and size;
    a legacy plan stored as markdown gives the markdown outside its fence as prose; a stored value of the wrong type is as if absent."""
    failures = []

    def check(condition, label):
        if not condition:
            failures.append(label)

    create_project(ctx, {"name": "Trace", "key": "LAT"})
    prose = "# Plan\n\nWhy this split."
    rounds = [{"round": 1, "verdict": "revise", "findings": [{"claim": "Too big"}]}]
    trace = planned(ctx, "new plan", {**PUBLISHED.result, "prose": prose, "proseCut": True, "rounds": rounds})
    plan = trace["plan"]
    (chunk,) = plan["chunks"]
    check((plan["prose"], plan["proseCut"], plan["rounds"]) == (prose, True, rounds), f"the plan lost its prose or rounds: {plan}")
    check(plan["criteria"] == [{key: row[key] for key in ("id", "check")} for row in PLAN["criteria"]], f"the plan's criteria are not id and check: {plan['criteria']}")
    check({key: chunk[key] for key in ("depends", "demo", "files", "size")} == {"depends": [], "demo": CONTRACT["demo"], "files": CONTRACT["files"], "size": "S"},
          f"the block lost its depends, demo, files or size: {chunk}")

    fence = "```json plan\n" + json.dumps({"goal": "Legacy goal", "done_when": ["it works"], "chunks": [{"id": "one", "title": "One", "depends": ["zero"]}]}) + "\n```"
    legacy = planned(ctx, "legacy", {"plan": f"Before the plan.\n\n{fence}\n\nAfter the plan."})["plan"]
    check(legacy["goal"] == "Legacy goal" and legacy["prose"].startswith("Before the plan.") and legacy["prose"].endswith("After the plan.")
          and "json plan" not in legacy["prose"], f"a legacy plan's markdown outside the fence is not its prose: {legacy}")
    check(legacy["chunks"][0]["depends"] == ["zero"] and legacy["rounds"] == [], f"a legacy plan's block is not read: {legacy}")
    check(planned(ctx, "fence only", {"plan": fence})["plan"]["prose"] is None, "a legacy plan with nothing outside its fence has prose")
    token = "gh" + "p_" + "A1b2" * 9
    secret = planned(ctx, "legacy token", {"plan": f"Push with {token}.\n\n{fence}"})["plan"]["prose"]
    check(secret == "Push with [hidden].", f"a legacy plan's prose was served unscrubbed: {secret!r}")
    example = "```json plan-example\n{\"goal\": \"Not the plan\"}\n```"
    check(planned(ctx, "example fence", {"plan": f"Before.\n\n{fence}\n\n{example}"})["plan"]["prose"] is not None,
          "a fence labelled json plan-example made a valid legacy plan unreadable")
    for label, opening in (("unclosed", "```json plan\n{\"leakedkey\": 1}"), ("tilde", "~~~json plan\n{\"leakedkey\": 1}\n~~~")):
        broken = planned(ctx, f"{label} fence", {"plan": f"Before.\n\n{opening}\n\nAfter."})["plan"]
        check(broken is None or (broken["prose"] is None and "leakedkey" not in json.dumps(broken)), f"a {label} plan fence leaked its JSON: {broken}")
    check(planned(ctx, "neither", dict(PUBLISHED.result))["plan"]["prose"] is None, "a plan with no prose recorded has prose")

    bad = planned(ctx, "bad stored values", {**PUBLISHED.result, "prose": 5, "proseCut": "yes", "rounds": "text"})["plan"]
    check((bad["prose"], bad["proseCut"], bad["rounds"]) == (None, False, []), f"a prose that is a number or rounds that are text were served: {bad}")
    wrong = planned(ctx, "bad chunk fields", {**PUBLISHED.result, "chunks": [{**CONTRACT, "depends": "x", "files": 3, "demo": 4, "size": None}]})["plan"]
    check(wrong["chunks"][0]["depends"] == [] and wrong["chunks"][0]["files"] == [] and wrong["chunks"][0]["demo"] is None, f"a block's wrong-typed fields were served: {wrong}")
    require(not failures, "\n".join(failures))


def spend(ctx, title, *sessions):
    """A new ask whose plan run holds sessions of (model, input, output, cache read, cache write, turns), as stored: its trace."""
    ask = file(ctx, title)
    claimed = claim(ctx, "plan")
    run = get_trace(ctx, ask)["runs"][0]["id"]
    ctx.db.execute("INSERT INTO run_spans (claim_id, span_id, kind, name, start_ms, end_ms, status) VALUES (?, 'run', 'run', 'plan', 0, 9, 'ok')", (run,))
    for number, (model, *counts, turns) in enumerate(sessions):
        attrs = {**({"model": model} if model else {}), **({"turns": turns} if turns else {})}
        ctx.db.execute("INSERT INTO run_spans (claim_id, span_id, parent_id, kind, name, start_ms, end_ms, status, input_tokens, output_tokens, "
                       "cache_read_tokens, cache_creation_tokens, attrs) VALUES (?, ?, 'run', 'session', 'worker', 0, 1, 'ok', ?, ?, ?, ?, ?)",
                       (run, f"s{number}", *counts, json.dumps(attrs)))
    ctx.db.commit()
    complete(ctx, claimed, "build", {"scope": {"goal": "Cost it"}})
    return get_trace(ctx, ask)


def codex_spent(ctx, title, usage):
    """A new ask whose plan run's one session is gpt-6.2-astra reporting `usage` in its `turn.completed`, decoded as the worker
    decodes it and sent as the worker sends it: its trace."""
    ask = file(ctx, title)
    identifier, token = claim(ctx, "plan")
    stream = CodexStream("gpt-6.2-astra", {"type": "object"})
    for event in ({"type": "thread.started"}, {"type": "item.completed", "item": {"type": "agent_message", "text": "{}"}},
                  {"type": "turn.completed", "usage": usage}):
        stream.feed(json.dumps(event).encode() + b"\n", observed_at=datetime.now(UTC))
    stream.finish(0)
    session = Session(stream, False, "plan")
    session.ended = session.started
    spans = [{"spanId": "run", "kind": "run", "name": "plan", "startMs": 0, "endMs": 1, "status": "ok"},
             {"spanId": "agent", "parentId": "run", "kind": "phase", "name": "agent", "startMs": 0, "endMs": 1, "status": "ok"},
             _session_span(1, session, lambda _: 0)]
    record_telemetry(ctx, *MACHINE, identifier, telemetry_input({"token": token, "final": True, "spans": spans}))
    complete(ctx, (identifier, token), "build", {"scope": {"goal": "Cost it"}})
    return get_trace(ctx, ask)


def prove_cost(ctx):
    """A session is priced at API rates by its model, or null when its price cannot be told; effort sums the priced ones and says when
    any was not."""
    failures = []

    def check(condition, label):
        if not condition:
            failures.append(label)

    def costs(trace):
        return [node["costUsd"] for node in trace["runs"][0]["spans"]["children"]]

    create_project(ctx, {"name": "Trace", "key": "LAT"})
    opus, astra, haiku = "claude-opus-5-5", "gpt-6.2-astra", "claude-haiku-5-5"
    for label, session, expected in (
        ("a small Claude session with cache reads", (opus, 105, 0, 7123, 0, None), 0.001845),
        ("a million Opus input tokens", (opus, 1_000_000, 0, 0, 0, None), 4.0),
        ("a dated Opus snapshot", ("claude-opus-5-5-20261101", 1_000_000, 0, 0, 0, None), 4.0),
        ("an uppercase Codex label", ("GPT-6.2-ASTRA", 200_000, 0, 100_000, 0, None), 0.84),
        ("a million Opus cache-write tokens, at the one-hour rate", (opus, 0, 0, 0, 1_000_000, None), 8.0),
        ("Haiku over 100k tokens in one turn", (haiku, 150_000, 0, 0, 0, 1), 0.075),
        ("Haiku over several turns under 100k", (haiku, 50_000, 0, 0, 0, 3), 0.005),
    ):
        trace = spend(ctx, label, session)
        check(costs(trace) == [expected] and trace["runs"][0]["costUsd"] == expected and trace["effort"]["costUsd"] == expected
              and trace["effort"]["costPartial"] is False, f"{label} is not priced {expected}: {costs(trace)}, {trace['effort']}")
    trace = spend(ctx, "two priced", (opus, 1_000_000, 0, 0, 0, None), (astra, 200_000, 0, 100_000, 0, None))
    check(trace["effort"]["costUsd"] == 4.84 and trace["runs"][0]["costUsd"] == 4.84 and not trace["effort"]["costPartial"], f"effort did not sum the priced sessions: {trace['effort']}")
    trace = spend(ctx, "one priced, one not", (opus, 1_000_000, 0, 0, 0, None), ("claude-mystery-9", 10, 1, 0, 0, None))
    check(trace["effort"]["costUsd"] == 4.0 and trace["effort"]["costPartial"] and trace["runs"][0]["costUsd"] is None and costs(trace) == [4.0, None],
          f"an unpriced session was counted, or hid the priced one: {trace['effort']}, {costs(trace)}")
    for label, session in (
        ("an unknown model", ("claude-mystery-9", 10, 1, 0, 0, None)),
        ("a missing model", (None, 10, 1, 0, 0, None)),
        ("Codex cached above its input", (astra, 100, 1, 200, 0, None)),
        ("Codex cache writes", (astra, 100, 1, 0, 5, None)),
        ("Haiku over several turns above 100k", (haiku, 150_000, 0, 0, 0, 2)),
        ("a missing counter", (opus, None, 1, 0, 0, None)),
        ("a Codex cache write it did not record", (astra, 100, 1, 0, None, None)),
        ("Codex over 272k in one turn", (astra, 1_000_000, 0, 500_000, 0, 1)),
    ):
        trace = spend(ctx, label, session)
        check(costs(trace) == [None] and trace["effort"]["costUsd"] is None and trace["effort"]["costPartial"] is True,
              f"{label} was priced or not marked partial: {costs(trace)}, {trace['effort']}")
    # A real Codex session records no turns: under 272k prompt tokens it is priced, over them it is not, whatever its count of turns.
    for label, (prompt, cached), expected in (("Codex under 272k input, half of it cached", (200_000, 100_000), 0.84),
                                              ("Codex over 272k input", (1_000_000, 500_000), None)):
        trace = codex_spent(ctx, label, {"input_tokens": prompt, "output_tokens": 0, "cached_input_tokens": cached})
        (node,) = sessions_of(trace["runs"][0]["spans"])
        check(node["costUsd"] == expected and "turns" not in node["attrs"] and trace["effort"]["costUsd"] == expected
              and trace["effort"]["costPartial"] is (expected is None), f"{label} is not priced {expected}: {node}, {trace['effort']}")
    shown = spend(ctx, "an unrecorded Codex cache write shown", (astra, 100, 1, 0, None, None))["runs"][0]["spans"]["children"][0]["tokens"]
    check(shown == {"input": 100, "output": 1, "cacheRead": 0, "cacheCreation": 0}, f"an unrecorded Codex cache write hid the session's tokens: {shown}")
    recorded = RECORDED.read_text().splitlines()
    stream = OracleStream(json.loads(recorded[0])["model"], TOOLS)
    stream.feed("\n".join(recorded).encode(), observed_at=datetime.now(UTC))
    stream.finish(0)
    usage, billed = stream.usage, json.loads(recorded[-1])["total_cost_usd"]
    trace = spend(ctx, "a real Claude session", (usage.model, usage.input_tokens, usage.output_tokens, usage.cache_read_tokens,
                                                usage.cache_creation_tokens, usage.turns))
    check(costs(trace)[0] is not None and abs(costs(trace)[0] - billed) < 1e-6,
          f"a real Claude session is priced {costs(trace)}, not the {billed} its CLI reported")
    require(not failures, "\n".join(failures))


def verified(*ids, evidence=None, done_when=None):
    """A verify claim's result that passed, with a row of evidence for each criterion id, and the Done when it checked (a leaf's by default)."""
    rows = [{"criterion": item, "check": f"ran {item}", "result": "ok"} for item in ids] if evidence is None else evidence
    return {"output": {"verdict": "verified", "gate": {"exit": 0}, "evidence": rows}, "doneWhen": done_when or LEAF_SCOPE["done_when"]}


def leaf_verified(ctx, title, evidence):
    """A new issue with no parent, verified with `evidence` and merged, waiting on its live check."""
    file(ctx, title)
    step(ctx, "plan", "build", {"scope": LEAF_SCOPE})
    step(ctx, "build", "verify", {"pr": 9})
    step(ctx, "verify", "merge", {"pr": 9, **evidence})
    return step(ctx, "merge", "verify", {"pr": 9, "merge": MERGE})


def prove_proof(ctx):
    """An issue's proof is its own current verify: a row per Done-when item, whatever the plan authored; a child's verify never fills it;
    evidence that cannot be read, or a gate that did not exit the integer 0, is no proof; a blank check or result meets nothing."""
    failures = []

    def check(condition, label):
        if not condition:
            failures.append(label)

    create_project(ctx, {"name": "Trace", "key": "LAT"})
    done_when = ["First thing works", "Second thing works"]
    plan = published({**PLAN, "done_when": done_when, "chunks": [{**CONTRACT, "depends": []}]}, "planned")
    ask = file(ctx, "proof")
    step(ctx, "plan", "close", plan.result, **plan.publication)
    # The part runs on a frozen clock, so its settlement does not look like a change to the tree after its verify: only the parent's
    # own runs can then keep the part's passing verify out of the parent's proof.
    frozen = ctx.now()
    still = Context(ctx.db, lambda: frozen, ctx.actor)
    part = step(still, "build", "verify", {"pr": 7})
    step(still, "verify", "merge", {"pr": 7, **verified("d1", "d2")})
    step(still, "merge", None, {"pr": 7, "merge": MERGE})
    own = get_trace(ctx, part)["proof"]
    check(own is not None and own["state"] == "met" and [row["id"] for row in own["criteria"]] == ["d1", "d2"], f"a part's own passing verify is no proof: {own}")
    check(len(plan.result["criteria"]) == 3 and get_trace(ctx, ask)["proof"] is None, "a part's passing verify filled its parent's proof")
    step(ctx, "verify", None, verified("d1", "d2", done_when=done_when))
    trace = get_trace(ctx, ask)
    proof = trace["proof"]
    check(proof is not None and proof["runId"] == trace["runs"][-1]["id"] and proof["state"] == "met" and proof["reason"] is None,
          f"the parent's own verify is not its proof: {proof}")
    check(proof is not None and [(row["id"], row["text"], row["state"]) for row in proof["criteria"]] == [("d1", done_when[0], "met"), ("d2", done_when[1], "met")],
          f"three authored criteria and two Done-when items are not two rows: {proof}")

    passed = verified("d1", "d2")
    for label, evidence in (("evidence that is text", {**passed, "output": {**passed["output"], "evidence": "all good"}}),
                            ("an evidence row that is text", verified(evidence=["d1 passed"])), ("no output", {**passed, "output": "verified"}),
                            ("a gate that exited false", {**passed, "output": {**passed["output"], "gate": {"exit": False}}}),
                            ("a gate that exited 1", {**passed, "output": {**passed["output"], "gate": {"exit": 1}}}),
                            ("a gate that is text", {**passed, "output": {**passed["output"], "gate": "failed"}}),
                            ("a gate that is a list", {**passed, "output": {**passed["output"], "gate": [0]}}),
                            ("a verify that stored no Done when", {"output": passed["output"]}),
                            ("a stored Done when that is text", {**passed, "doneWhen": "The page lists the runs"})):
        ref = leaf_verified(ctx, label, evidence)
        step(ctx, "verify", None, {"pr": 9, "merge": MERGE, "live": LIVE, **evidence})  # its live check, with the same evidence
        trace = get_trace(ctx, ref)
        check(trace["proof"] is None, f"{label} was served as a proof: {trace['proof']}")
    good = leaf_verified(ctx, "a good one", verified("d1", "d2"))
    step(ctx, "verify", None, {"pr": 9, "merge": MERGE, "live": LIVE, **verified("d1")})
    check(get_trace(ctx, good)["proof"]["criteria"][1]["state"] == "unknown", "a Done-when item with no evidence row is met")
    blank = verified(evidence=[{"criterion": "d1", "check": " ", "result": "ok"}, {"criterion": "d2", "check": "ran d2", "result": ""}])
    ref = leaf_verified(ctx, "blank rows", blank)
    step(ctx, "verify", None, {"pr": 9, "merge": MERGE, "live": LIVE, **blank})
    proof = get_trace(ctx, ref)["proof"]
    check(proof is not None and [row["state"] for row in proof["criteria"]] == ["unknown", "unknown"],
          f"a row with a blank check or result met its criterion, or a gate that exited 0 was no proof: {proof}")
    edited = leaf_verified(ctx, "edited after its verify", verified("d1", "d2"))
    ctx.db.execute("UPDATE claims SET result = json_set(result, '$.scope.done_when[0]', 'The page lists every run, newest first') "
                   "WHERE stage = 'plan' AND issue_id = (SELECT id FROM issues WHERE number = ?)", (int(edited.rsplit("-", 1)[1]),))
    ctx.db.commit()
    proof = get_trace(ctx, edited)["proof"]
    check(proof is not None and [(row["text"], row["state"]) for row in proof["criteria"]] == [(text, "met") for text in LEAF_SCOPE["done_when"]],
          f"a Done when edited after its verify was served as met by that verify's evidence: {proof}")
    require(not failures, "\n".join(failures))


def prove_proof_changes(ctx):
    """A proof is for the tree it checked: a child filed under the parent, or a child's build, voids it until the parent verifies
    again; evidence text is scrubbed."""
    failures = []

    def check(condition, label):
        if not condition:
            failures.append(label)

    create_project(ctx, {"name": "Trace", "key": "LAT"})
    done_when = ["First thing works", "Second thing works"]
    plan = published({**PLAN, "done_when": done_when, "chunks": [{**CONTRACT, "depends": []}]}, "planned")
    older = file(ctx, "filed before the parent verifies")
    update_issue(ctx, older, {"status": "backlog"})
    ask = file(ctx, "proof changes")
    step(ctx, "plan", "close", plan.result, **plan.publication)
    step(ctx, "build", "verify", {"pr": 7})
    step(ctx, "verify", "merge", {"pr": 7, **verified("d1", "d2")})
    step(ctx, "merge", None, {"pr": 7, "merge": MERGE})
    step(ctx, "verify", None, verified("d1", "d2", done_when=done_when))
    check(get_trace(ctx, ask)["proof"] is not None, "the parent's own verify is no proof")
    # A child filed under the parent reopens it: the proof was for a tree that has since changed, until the parent verifies again.
    create_issue(ctx, {"projectId": "LAT", "title": "late child", "description": "late child", "stage": "plan", "parentId": ask})
    check(get_trace(ctx, ask)["proof"] is None, "a reopened parent kept the proof from before its new child")
    step(ctx, "plan", "build", {"scope": LEAF_SCOPE})
    step(ctx, "build", "verify", {"pr": 8})
    check(get_trace(ctx, ask)["proof"] is None, "a child's build left the parent's old proof standing")
    step(ctx, "verify", "merge", verified("d1", "d2"))  # the child's
    step(ctx, "merge", None, {"pr": 8, "merge": MERGE})
    step(ctx, "verify", None, verified("d1", "d2", done_when=done_when))
    trace = get_trace(ctx, ask)
    check(trace["proof"] is not None and trace["proof"]["runId"] == trace["runs"][-1]["id"], f"the parent's fresh verify did not restore a proof: {trace['proof']}")
    # An issue created before the parent's verify, attached under it afterwards: created and built before, yet it changes the tree.
    update_issue(ctx, older, {"parentId": ask})
    check(get_trace(ctx, ask)["proof"] is None, "an existing issue attached under a verified parent left its old proof standing")
    update_issue(ctx, older, {"status": "canceled"})
    step(ctx, "verify", None, verified("d1", "d2", done_when=done_when))
    trace = get_trace(ctx, ask)
    check(trace["proof"] is not None and trace["proof"]["runId"] == trace["runs"][-1]["id"], f"the parent's verify after the attach did not restore a proof: {trace['proof']}")

    token = "gh" + "p_" + "A1b2" * 9
    secret = leaf_verified(ctx, "token evidence", verified(evidence=[{"criterion": "d1", "check": f"ran {token}", "result": f"saw {token}"}]))
    step(ctx, "verify", None, {"pr": 9, "merge": MERGE, "live": LIVE, **verified(evidence=[{"criterion": "d1", "check": f"ran {token}", "result": f"saw {token}"}])})
    served = json.dumps(get_trace(ctx, secret)["proof"])
    check(token not in served and "[hidden]" in served, f"proof evidence was served unscrubbed: {served}")

    require(not failures, "\n".join(failures))


TREE_DONE_WHEN = ["First thing works", "Second thing works"]
TREE_PLAN = published({**PLAN, "done_when": TREE_DONE_WHEN, "chunks": [{**CONTRACT, "depends": []}]}, "planned")


def landed_parent(ctx, title, grandchild=False):
    """A parent whose planned part and a canceled child (with a canceled child of its own when `grandchild`) are merged, its verify
    next: the parent and that child."""
    ask = file(ctx, title)
    step(ctx, "plan", "close", TREE_PLAN.result, **TREE_PLAN.publication)
    extra = create_issue(ctx, {"projectId": "LAT", "title": f"{title} child", "description": title, "stage": "plan", "parentId": ask})["identifier"]
    if grandchild:
        below = create_issue(ctx, {"projectId": "LAT", "title": f"{title} grandchild", "description": title, "stage": "plan", "parentId": extra})
        update_issue(ctx, below["identifier"], {"status": "canceled"})
    update_issue(ctx, extra, {"status": "canceled"})
    step(ctx, "build", "verify", {"pr": 7})
    step(ctx, "verify", "merge", {"pr": 7, **verified("d1", "d2")})
    step(ctx, "merge", None, {"pr": 7, "merge": MERGE})
    return ask, extra


def prove_proof_tree(ctx):
    """A proof is for the descendants its verify settled with: a child detached or deleted voids it though nothing left in the tree
    changed; a recorded tree that cannot be read is no proof; a verify from before trees were recorded keeps the old rule."""
    failures = []

    def check(condition, label):
        if not condition:
            failures.append(label)

    create_project(ctx, {"name": "Trace", "key": "LAT"})

    def verified_parent(title, padding="", grandchild=False):
        """A landed parent verified done, its verify's result padded by `padding`: the parent and its canceled child."""
        ask, extra = landed_parent(ctx, title, grandchild)
        passed = verified("d1", "d2", done_when=TREE_DONE_WHEN)
        step(ctx, "verify", None, {**passed, "pad": padding + "x" * (MAX_RESULT_BYTES - result_size({**passed, "pad": padding}))} if padding else passed)
        check((get_trace(ctx, ask)["proof"] is None) == bool(padding), f"{title}: the parent's own verify is no proof, or one with no room for its tree is")
        return ask, extra

    # A child taken out of the tree changes nothing left in it, yet the proof was for a tree that held it.
    ask, extra = verified_parent("detached")
    update_issue(ctx, extra, {"parentId": None})
    check(get_trace(ctx, ask)["proof"] is None, "a child detached from a verified parent left its old proof standing")
    ask, extra = verified_parent("deleted")
    delete_issue(ctx, extra)
    check(get_trace(ctx, ask)["proof"] is None, "a child deleted under a verified parent left its old proof standing")
    # A part with its own child, unchanged since the verify: the recorded tree holds every descendant, so the proof stays met.
    verified_parent("grandchild", grandchild=True)
    verified_parent("no room for its tree", "x")
    ask, _ = verified_parent("recorded")
    last = "SELECT id FROM claims WHERE stage = 'verify' AND issue_id = (SELECT id FROM issues WHERE number = ?) ORDER BY rowid DESC LIMIT 1"
    for label, edit in (("a recorded tree that is text", "json_set(result, '$.tree', 'all of it')"),
                        ("a recorded tree of numbers", "json_set(result, '$.tree', json('[1]'))"),
                        ("a verify from before trees were recorded", "json_remove(result, '$.tree')")):
        ctx.db.execute(f"UPDATE claims SET result = {edit} WHERE id = ({last})", (int(ask.rsplit("-", 1)[1]),))
        ctx.db.commit()
        proof = get_trace(ctx, ask)["proof"]
        legacy = label.startswith("a verify from before")
        check((proof is not None) == legacy, f"{label}: {'no proof under the old rule' if legacy else 'served as a proof'}: {proof}")
    require(not failures, "\n".join(failures))


def prove_removed_mid_verify(ctx):
    """A child detached, moved or deleted while the parent's verify is claimed: that verify chose what to check from the old tree, so
    it cannot settle; the parent is back to todo, with no proof until a fresh verify."""
    failures = []

    def check(condition, label):
        if not condition:
            failures.append(label)

    create_project(ctx, {"name": "Trace", "key": "LAT"})
    for removal in ("detached", "moved", "deleted"):
        ask, extra = landed_parent(ctx, f"{removal} mid-verify")
        elsewhere = file(ctx, f"{removal} elsewhere")
        update_issue(ctx, elsewhere, {"status": "backlog"})
        stale = claim(ctx, "verify")
        if removal == "deleted":
            delete_issue(ctx, extra)
        else:
            update_issue(ctx, extra, {"parentId": None if removal == "detached" else elsewhere})
        check(get_trace(ctx, ask)["issue"]["status"] == "todo", f"{removal}: the parent is not back to todo")
        try:
            complete(ctx, stale, None, verified("d1", "d2", done_when=TREE_DONE_WHEN))
        except DomainError:
            pass
        else:
            check(False, f"{removal}: a verify claimed before the child was {removal} still settled")
        check(get_trace(ctx, ask)["proof"] is None, f"{removal}: a passing proof was served before a fresh verify")
        if get_trace(ctx, ask)["issue"]["status"] == "done":
            continue
        step(ctx, "verify", None, verified("d1", "d2", done_when=TREE_DONE_WHEN))
        check(get_trace(ctx, ask)["proof"] is not None, f"{removal}: the fresh verify restored no proof")
    require(not failures, "\n".join(failures))


def prove_trace_scrub(ctx):
    """No field of the trace returns a GitHub token, whichever field it came in through: a plan chunk's demo, a plan criterion's check,
    a proof's criterion text and evidence result, and the finding a failed live check's repair lists."""
    create_project(ctx, {"name": "Trace", "key": "LAT"})
    token = "gh" + "p_" + "A1b2" * 9
    body = token[4:]
    done_when = [f"First thing works {token}"]
    chunk = {**CONTRACT, "depends": [], "demo": f"curl with {token}"}
    plan = published({**PLAN, "done_when": done_when, "criteria": [{**PLAN["criteria"][0], "check": f"checks {token}"}, *PLAN["criteria"][1:]],
                      "chunks": [chunk]}, "planned")
    ask = file(ctx, "token plan")
    step(ctx, "plan", "close", plan.result, **plan.publication)
    step(ctx, "build", "verify", {"pr": 7})
    step(ctx, "verify", "merge", {"pr": 7, **verified("d1", evidence=[{"criterion": "d1", "check": "ran", "result": f"saw {token}"}], done_when=done_when)})
    step(ctx, "merge", None, {"pr": 7, "merge": MERGE})
    step(ctx, "verify", None, verified("d1", evidence=[{"criterion": "d1", "check": "ran", "result": f"saw {token}"}], done_when=done_when))
    parked = leaf_verified(ctx, "token park", verified("d1", "d2"))
    repaired(ctx, parked, _kept_findings([Finding(severity="P1", claim=f"crashed with {token}", evidence="app.py:3", criterion="d2")])["listed"])
    for ref, hidden in ((ask, 4), (parked, 1)):
        served = json.dumps(get_trace(ctx, ref))
        require(token not in served and body[:20] not in served and body[-20:] not in served, f"{ref}: the trace served a token or a slice of one")
        require(served.count("[hidden]") >= hidden, f"{ref}: fewer than {hidden} fields reached the trace to be scrubbed: {served.count('[hidden]')}")
    # Only the plan and the proof are scrubbed: a description holding a token returns as stored, so the editor never saves `[hidden]` over it.
    described = create_issue(ctx, {"projectId": "LAT", "title": "edited", "description": f"Rotate {token} soon."})["identifier"]
    require(get_trace(ctx, described)["issue"]["description"] == f"Rotate {token} soon.", "the trace rewrote an issue's description")
    # A token straddling the queue's cut of a question or the cap on a stored plan is scrubbed before the cut, never left in part.
    long_claim = "x" * (600 - 30) + token
    cut = leaf_verified(ctx, "cut park", verified("d1", "d2"))
    repaired(ctx, cut, _kept_findings([Finding(severity="P1", claim=long_claim, evidence="app.py:3", criterion="d2")])["listed"])
    base = {**PUBLISHED.result, "summary": "x"}
    room = MAX_RESULT_BYTES - result_size({**base, "prose": "", "rounds": []})
    stored = displayed(base, "x" * (room - 4) + token, [])
    require(stored.get("proseCut") is True, "the plan prose was not cut for the test")
    prose = planned(ctx, "cut prose", stored)["plan"]["prose"]
    served = json.dumps([get_trace(ctx, cut)["proof"], prose])
    require(body[:20] not in served and body[-20:] not in served and "[hidden]" in served, f"a token straddling a cut was left in part: {served[-200:]}")


def released(ctx, ref, outcome):
    """Claim `ref`'s live check and release it with the stage outcome `outcome`, as the worker settles one."""
    identifier, token = claim(ctx, "verify")
    assert identifier == ref, identifier
    body = {"token": token, "reason": outcome.reason, "kind": "owner", "code": outcome.code, "questions": list(outcome.questions)}
    release_stage_job(ctx, identifier, release_input(body), machine=MACHINE)


def prove_live_proof(ctx):
    """A live check's own repair is a failed proof until a later build; any other park of the live check, such as
    a red main or an agent's question that offers the same remedies, leaves the proof it had."""
    failures = []

    def check(condition, label):
        if not condition:
            failures.append(label)

    create_project(ctx, {"name": "Trace", "key": "LAT"})
    parked = leaf_verified(ctx, "live check fails", verified("d1", "d2"))
    before = get_trace(ctx, parked)["proof"]
    check(before is not None and before["state"] == "met", f"a merge that went on to its live check voided the proof: {before}")
    repaired(ctx, parked, _kept_findings([Finding(severity="P1", claim="the empty state crashes", evidence="app.py:3", criterion="d2")])["listed"])
    trace = get_trace(ctx, parked)
    proof = trace["proof"]
    check(proof is not None and (proof["state"], proof["reason"], proof["runId"], proof["criteria"]) == ("failed", "[d2] the empty state crashes; evidence: app.py:3", trace["runs"][-1]["id"], []),
          f"a failed live check is not a failed proof whose criteria are unknown: {proof}")
    # The owner's remedy for a failed live check is a new change, not a build of this issue, so date its first build after the park.
    ctx.db.execute("UPDATE claims SET claimed_at = '2099-01-01T00:00:00.000Z' WHERE stage = 'build' AND issue_id = (SELECT id FROM issues WHERE number = ?)",
                   (int(parked.rsplit("-", 1)[1]),))
    ctx.db.commit()
    check(get_trace(ctx, parked)["proof"] is None, f"a later build did not clear the failed proof: {get_trace(ctx, parked)['proof']}")

    waiting = leaf_verified(ctx, "live check waits on main", verified("d1", "d2"))
    identifier, token = claim(ctx, "verify")
    assert identifier == waiting, identifier
    red = [{"q": "The live check judges main from its main-gate run, but it is not green.", "options": [], "recommendation": "", "blocking": True}]
    release_stage_job(ctx, identifier, release_input({"token": token, "reason": "parked:prerequisites", "kind": "owner", "code": "prerequisites",
                                                      "questions": red}), machine=MACHINE)
    proof = get_trace(ctx, waiting)["proof"]
    check(proof is not None and proof["state"] == "met", f"a live check parked on a red main turned a met proof into {proof}")

    mimic = leaf_verified(ctx, "the verifier asks about a revert", verified("d1", "d2"))
    asked = VerifyResult.model_validate({
        "verdict": "needs-input", "gate": {"exit": 0, "tree_clean_before": True, "tree_clean_after": True}, "tier": "T1", "xreview": "not-run",
        "questions": [{"q": "Should this fix forward or revert?", "options": ["fix forward", "revert"], "recommendation": "fix forward", "blocking": True,
                       "liveCheck": True}]})
    released(ctx, mimic, park(asked))
    proof = get_trace(ctx, mimic)["proof"]
    check(proof is not None and proof["state"] == "met", f"an agent's question offering fix forward or revert turned a met proof into {proof}")
    require(not failures, "\n".join(failures))


def prove_requeued_proof(ctx):
    """A live check sent back to the queue (a retry, a usage hold or a wait) checked nothing: the proof it had stays."""
    create_project(ctx, {"name": "Trace", "key": "LAT"})
    ref = leaf_verified(ctx, "live check requeued", verified("d1", "d2"))
    for kind in ({"kind": "retry"}, {"kind": "usage"}, {"kind": "wait", "code": "infra-streak"}):
        identifier, token = claim(ctx, "verify")
        assert identifier == ref, identifier
        release_stage_job(ctx, identifier, release_input({"token": token, "reason": "requeued", **kind}), machine=MACHINE)
        proof = get_trace(ctx, ref)["proof"]
        require(proof is not None and proof["state"] == "met", f"a live check released as {kind['kind']} turned a met proof into {proof}")


def prove_redirected_running(ctx):
    """An owner's redirect of work that was not parked: the story shows planning again with the direction, the attempt it stopped
    (approved and waiting to merge, or still building) is sent back, not open or running, the proof is cleared at once, and the
    run is never a question: not on the desk, in the owner count or on the board, also once the issue is moved to the backlog by hand."""
    create_project(ctx, {"name": "Trace", "key": "LAT"})
    approved = file(ctx, "redirected after its approval")
    step(ctx, "plan", "build", {"scope": LEAF_SCOPE})
    step(ctx, "build", "verify", {"pr": 9})
    step(ctx, "verify", "merge", {"pr": 9, **verified("d1", "d2")})
    building = file(ctx, "redirected while building")
    step(ctx, "plan", "build", {"scope": LEAF_SCOPE})
    running = claim(ctx, "build")
    require(running[0] == building, f"claimed {running}")
    require(get_trace(ctx, approved)["proof"] is not None, "the approved leaf had no proof to clear")
    for ref in (approved, building):
        send_to_planner(ctx, ref, None, f"Use the other approach for {ref}.")
        trace = get_trace(ctx, ref)
        story = trace["story"]
        require([row["why"] for row in story if row["kind"] == "replanned"] == [f"Use the other approach for {ref}."],
                f"the story does not show the direction: {story}")
        attempts = [row for row in story if row["kind"] == "attempt"]
        require([row["outcome"] for row in attempts] == (["sent-back"] if ref == approved else []) and not any("working" in row for row in attempts),
                f"the stopped attempt is still open or running: {attempts}")
        require(trace["proof"] is None, f"the redirect left a proof: {trace['proof']}")
        last = trace["runs"][-1]
        require((last["state"], last["stage"], last["view"]["label"]) == ("released", "plan", "Redirected by you"),
                f"the redirect is not its own run: {trace['runs'][-1]}")
        require(trace["neededOwner"] == 0 and trace["leaf"]["state"] != "needs-you", f"the redirect reads as a question: {trace['leaf']['state']}")
        record = ctx.db.execute("SELECT state, kind, code, result FROM claims WHERE id = ?", (last["id"],)).fetchone()
        require(record[1:3] == ("owner", "redirected") and not _owner_park({"state": record[0], "kind": record[1], "code": record[2], "result": json.loads(record[3])}),
                "the eval's owner-park count includes the redirect")
    require(get_trace(ctx, building)["runs"][-2]["state"] == "revoked", "the running claim was not revoked")
    # Moved to the backlog by hand, it asks nothing of the owner anywhere.
    for ref in (approved, building):
        update_issue(ctx, ref, {"status": "backlog"})
    board = {row["identifier"]: row for row in get_board(ctx, "LAT")["issues"]}
    work = get_work(ctx, None, default_repo="lattice", repos={}, capacities=dict.fromkeys(("plan", "build", "verify", "merge", "answer"), 1))
    desk = {item["identifier"] for group in work["desk"] for item in group["items"]}
    for ref in (approved, building):
        trace = get_trace(ctx, ref)
        require(not board[ref]["parked"] and board[ref]["leaf"]["state"] != "needs-you" and ref not in desk and trace["neededOwner"] == 0
                and trace["leaf"]["state"] != "needs-you" and not any(row["kind"] in ("asked", "answered") for row in trace["story"]),
                f"{ref}, moved to the backlog after a redirect, shows a question: {board[ref]['leaf']}, {trace['story']}")


def prove_redirect_after_clock_steps_back(ctx):
    """The clock steps back, as a host's can; a claim is still stamped after the issue's latest, so history stays in insertion order:
    (a) a redirect of a queued approved leaf clears the trace's proof at once; (b) a merge parked, requeued, claimed with the clock
    behind, marked landing and moved to the backlog by hand is a revoked merge, not the old park: the redirect is refused and writes nothing, as it is
    while a merge lands; (c) the plan after a redirect is after the old verify, so its approval is not reused at the same head."""
    now = [datetime(2026, 11, 16, 10, tzinfo=UTC)]
    ctx = replace(ctx, now=lambda: now[0])
    create_project(ctx, {"name": "Trace", "key": "LAT"})

    def approved(title):
        file(ctx, title)
        step(ctx, "plan", "build", {"scope": LEAF_SCOPE})
        step(ctx, "build", "verify", {"pr": 9})
        now[0] += timedelta(seconds=10)
        return step(ctx, "verify", "merge", {"pr": 9, "head": "h1", **verified("d1", "d2")})

    def refused(ref, why):
        before = ctx.db.execute("SELECT count(*), group_concat(state) FROM claims").fetchone()
        try:
            send_to_planner(ctx, ref, None, "Plan it again.")
        except DomainError as refusal:
            require(why in str(refusal), f"the refusal was {refusal}")
        else:
            raise AssertionError(f"{ref}: a redirect was accepted after the clock stepped back")
        require(ctx.db.execute("SELECT count(*), group_concat(state) FROM claims").fetchone() == before, f"{ref}: the refused redirect wrote")

    queued = approved("queued")
    require(get_trace(ctx, queued)["proof"] is not None, "the approved leaf had no proof")
    now[0] -= timedelta(seconds=60)
    send_to_planner(ctx, queued, None, "Plan it again.")
    require(get_trace(ctx, queued)["proof"] is None, "a redirect after the clock stepped back left the old proof")
    # (c) its replan is after the old verify in its history, so the approval is not reused at its head.
    require(claim(ctx, "plan")[0] == queued, "the redirected leaf was not planned")
    step_done = [row for row in ctx.db.execute("SELECT token FROM claims WHERE state = 'active'")]
    complete_stage_job(ctx, queued, completion_input({"token": step_done[0][0], "outcome": "advanced", "nextStage": "build", "reason": "proof",
                                                      "result": {"scope": LEAF_SCOPE}}), machine=MACHINE)
    require(_already_verified(list_runs(ctx, queued, refresh_leases=False), 9, "h1", False) is None, "the old approval is reused after the replan")

    merging = approved("merging")
    now[0] -= timedelta(seconds=60)
    identifier, token = claim(ctx, "merge")
    require(identifier == merging and begin_landing(ctx, *MACHINE, merging, token), "the merge was not claimed and marked landing")
    refused(merging, "merging")
    update_issue(ctx, merging, {"status": "canceled"})  # frees the merge slot

    parked = approved("parked")
    identifier, token = claim(ctx, "merge")
    require(identifier == parked, f"claimed {identifier}")
    question = [{"q": "CI is not green.", "options": [], "recommendation": "", "blocking": True}]
    release_stage_job(ctx, identifier, release_input({"token": token, "reason": "parked:full-ci-not-green", "kind": "owner", "code": "full-ci-not-green",
                                                      "questions": question}), machine=MACHINE)
    ((park,),) = ctx.db.execute("SELECT id FROM claims WHERE issue_id = (SELECT id FROM issues WHERE number = ?) AND state = 'released'",
                                (int(parked.rsplit("-", 1)[1]),)).fetchall()
    require(requeue_cleared(ctx, parked, park), "the park was not requeued")
    now[0] -= timedelta(seconds=60)
    identifier, token = claim(ctx, "merge")
    require(identifier == parked and begin_landing(ctx, *MACHINE, parked, token), "the requeued merge was not claimed and marked landing")
    update_issue(ctx, parked, {"status": "backlog"})  # revokes the claim: the latest run is a revoked merge, not the old park
    refused(parked, "merging")  # a revoked merge, not the old park
    # Rows written before `claim_stamp` existed: the revoked merge claim sorts before the old park by time, as no clock can make it now.
    # The old park is then the current one, and the redirect must still be refused as merging, before anything is written.
    ctx.db.execute("UPDATE claims SET claimed_at = '2000-01-01T00:00:00.000Z' WHERE state = 'revoked' AND issue_id = (SELECT id FROM issues WHERE number = ?)",
                   (int(parked.rsplit("-", 1)[1]),))
    refused(parked, "merging")


def prove_redirect_scrubbed(ctx):
    """A GitHub token typed into a redirect, of a parked leaf (it also answers the park's question) or of a running one, is stored,
    traced and listed as `[hidden]`: never in the trace, the human run list or the claims table."""
    create_project(ctx, {"name": "Trace", "key": "LAT"})
    token = "ghp_" + "a" * 36
    parked = file(ctx, "parked")
    step(ctx, "plan", "build", {"scope": LEAF_SCOPE})
    identifier, held = claim(ctx, "build")
    release_stage_job(ctx, identifier, release_input({"token": held, "reason": "asked", "kind": "owner", "code": "needs-input",
                                                      "questions": [{"q": "Which one?", "options": [], "recommendation": "", "blocking": True}]}), machine=MACHINE)
    running = file(ctx, "running")
    step(ctx, "plan", "build", {"scope": LEAF_SCOPE})
    require(claim(ctx, "build")[0] == running, "the second leaf was not claimed")
    for ref in (parked, running):
        send_to_planner(ctx, ref, None, f"Use the other one, with {token}.")
        seen = json.dumps(get_trace(ctx, ref)) + json.dumps(list_runs(ctx, ref, human=True)) + json.dumps(ctx.db.execute("SELECT * FROM claims").fetchall(), default=str)
        require(token not in seen and "Use the other one, with [hidden]." in seen, f"{ref}: the token is shown, or the direction is not kept scrubbed")


def prove_proof_after_clock_steps_back(ctx):
    """A verify claimed with the clock behind is stamped after its issue's latest claim, so it may begin (by `claimedAt`) after it ended:
    the proof is dated by the earlier of the two, so a child reopened just after the verify still voids it. Pure decision logic over
    the runs of a verified leaf, one given that stamp."""
    create_project(ctx, {"name": "Trace", "key": "LAT"})
    file(ctx, "verified with the clock behind")
    step(ctx, "plan", "build", {"scope": LEAF_SCOPE})
    step(ctx, "build", "verify", {"pr": 9})
    step(ctx, "verify", "merge", {"pr": 9, **verified("d1", "d2")})
    runs = list_runs(ctx, "LAT-1", refresh_leases=False)
    verify = next(run for run in runs if run["stage"] == "verify")
    ended = milliseconds(verify["endedAt"])
    verify["claimedAt"] = iso_timestamp(datetime.fromisoformat(verify["endedAt"]) + timedelta(seconds=60))  # stamped ahead of the clock
    require(proof_of(runs, [ended - 1000], set()) is not None, "a change before the verify ended voided its proof")
    require(proof_of(runs, [ended + 1000], set()) is None, "a child reopened just after the verify left the proof standing")


def prove_edges(ctx):
    """Dependencies among descendants read as edges among the trace's direct children: merged when several grandchildren give the same
    one, satisfied ones kept, and a cycle between children folded into linked members so what is left is acyclic."""
    failures = []

    def check(condition, label):
        if not condition:
            failures.append(label)

    create_project(ctx, {"name": "Trace", "key": "LAT"})

    def tree(title, **groups):
        root = file(ctx, title)
        refs = {"root": root}
        for group, members in groups.items():
            refs[group] = create_issue(ctx, {"parentId": root, "title": group, "description": group, "stage": "plan"})["identifier"]
            for member in members:
                refs[member] = create_issue(ctx, {"parentId": refs[group], "title": member, "description": member, "stage": "build"})["identifier"]
        return refs

    def read(refs):
        trace = get_trace(ctx, refs["root"])
        names = {value: key for key, value in refs.items()}
        edges = [(names[row["issue"]], names[row["dependsOn"]]) for row in trace["edges"]]
        return sorted(edges), {names[row["identifier"]]: sorted(names[other] for other in row["linked"]) for row in trace["children"]}

    refs = tree("cycle", a=["a1", "a2"], b=["b1", "b2"], c=["c1", "c2"], d=["d1", "d2"], e=["e1"])
    for issue, blocker in (("a2", "b1"), ("b2", "c1"), ("c2", "a1"), ("d1", "a1"), ("d2", "a2"), ("e1", "d1"), ("a2", "a1")):
        add_dependency(ctx, refs[issue], refs[blocker])
    update_issue(ctx, refs["d1"], {"status": "done"})
    edges, linked = read(refs)
    check(edges == [("d", "a"), ("e", "d")], f"the edges are not a grandchild's dependency as its parts' two, merged, with the satisfied one kept: {edges}")
    check(linked == {"a": ["b", "c"], "b": ["a", "c"], "c": ["a", "b"], "d": [], "e": []}, f"the three-group cycle is not three linked members: {linked}")

    refs = tree("two ways", x=["x1", "x2"], y=["y1", "y2"])
    add_dependency(ctx, refs["x1"], refs["y1"])
    add_dependency(ctx, refs["y2"], refs["x2"])
    edges, linked = read(refs)
    check(edges == [] and linked == {"x": ["y"], "y": ["x"]}, f"a two-group two-way cycle is not grouped: {edges}, {linked}")
    require(not failures, "\n".join(failures))


if __name__ == "__main__":
    prove_prerequisites_push()
    with TemporaryDirectory(prefix="lattice-trace-") as directory, closing(open_db(Path(directory) / "issue.sqlite")) as db:
        clock = iter(datetime(2026, 11, 16, 10, tzinfo=UTC) + timedelta(seconds=tick) for tick in range(10_000))
        prove(Context(db, lambda: next(clock), "owner"))
    with TemporaryDirectory(prefix="lattice-said-") as directory, closing(open_db(Path(directory) / "issue.sqlite")) as db:
        prove_said(Context(db, lambda: next(clock), "owner"))
        prove_old_playback(Context(db, lambda: next(clock), "owner"))
    with TemporaryDirectory(prefix="lattice-chunk-") as directory, closing(open_db(Path(directory) / "issue.sqlite")) as db:
        prove_chunk_id(Context(db, lambda: next(clock), "owner"))
    with TemporaryDirectory(prefix="lattice-merged-") as directory, closing(open_db(Path(directory) / "issue.sqlite")) as db:
        prove_merged(Context(db, lambda: next(clock), "owner"))
    with TemporaryDirectory(prefix="lattice-moved-") as directory, closing(open_db(Path(directory) / "issue.sqlite")) as db:
        prove_moved_head(Context(db, lambda: next(clock), "owner"))
    with TemporaryDirectory(prefix="lattice-live-") as directory, closing(open_db(Path(directory) / "issue.sqlite")) as db:
        prove_live_check(Context(db, lambda: next(clock), "owner"))
    with TemporaryDirectory(prefix="lattice-order-") as directory, closing(open_db(Path(directory) / "issue.sqlite")) as db:
        prove_live_check_order(Context(db, lambda: next(clock), "owner"))
    with TemporaryDirectory(prefix="lattice-latest-") as directory, closing(open_db(Path(directory) / "issue.sqlite")) as db:
        prove_latest_run(Context(db, lambda: next(clock), "owner"))
    with TemporaryDirectory(prefix="lattice-rule-") as directory, closing(open_db(Path(directory) / "issue.sqlite")) as db:
        prove_file_rule(Context(db, lambda: next(clock), "owner"))
    with TemporaryDirectory(prefix="lattice-newest-") as directory, closing(open_db(Path(directory) / "issue.sqlite")) as db:
        prove_newest_and_nested(Context(db, lambda: next(clock), "owner"))
    with TemporaryDirectory(prefix="lattice-codex-tokens-") as directory, closing(open_db(Path(directory) / "issue.sqlite")) as db:
        prove_codex_tokens(Context(db, lambda: next(clock), "owner"))
    with TemporaryDirectory(prefix="lattice-model-") as directory, closing(open_db(Path(directory) / "issue.sqlite")) as db:
        prove_unreadable_model(Context(db, lambda: next(clock), "owner"))
    with TemporaryDirectory(prefix="lattice-words-") as directory, closing(open_db(Path(directory) / "issue.sqlite")) as db:
        prove_scope_words(Context(db, lambda: next(clock), "owner"))
    with TemporaryDirectory(prefix="lattice-skill-") as directory, closing(open_db(Path(directory) / "issue.sqlite")) as db:
        prove_skill(Context(db, lambda: next(clock), "owner"))
    for name, proof in (("plan", prove_plan_display), ("cost", prove_cost), ("proof", prove_proof), ("proof-changes", prove_proof_changes), ("proof-tree", prove_proof_tree), ("removed-mid-verify", prove_removed_mid_verify), ("trace-scrub", prove_trace_scrub), ("live-proof", prove_live_proof),
                        ("requeued-proof", prove_requeued_proof), ("redirected-running", prove_redirected_running), ("redirect-clock", prove_redirect_after_clock_steps_back), ("redirect-scrubbed", prove_redirect_scrubbed), ("proof-clock", prove_proof_after_clock_steps_back), ("edges", prove_edges)):
        with TemporaryDirectory(prefix=f"lattice-{name}-") as directory, closing(open_db(Path(directory) / "issue.sqlite")) as db:
            proof(Context(db, lambda: next(clock), "owner"))
    print("PASS the trace reads a published plan, times and marks each story row by its step, stays oldest-first, and says what each agent said")
