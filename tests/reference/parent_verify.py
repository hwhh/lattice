"""Prove a parent is verified on main once its last child has merged, from an installed wheel: a plan's two blocks are
published under the root's issue in-process, then `worker` builds, verifies and merges each in dependency order against a
fake `gh` and a real bare origin, and verifies the parent at the origin's main, where the fake's squash merges have put
every block, with no pull request. A verify that reports done-when met closes the parent, whose recorded head is main's
head and not any block's, and is followed by the milestone audit's session and the PM's; a verify that reports rework parks it for the owner after one session, with neither. Bad input: a block that
fails keeps the parent open, with no verify claimed."""

import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

from http_oracle import require
from support.agent_host import agent_in
from support.park import set_gh
from support.published import PLAN, publish, rows, two
from support.project_http import install_wheel
from support.worker_world import git, require_exit
from worker_build import BUNDLE, COMMIT, OPENED, blocked, case
from worker_main_green import run
from worker_merge import GREEN
from worker_scope import SCOPE
from worker_verify import BLOCKER, OPUS, near_limit, report, row

from lattice.cli import worker as cli_worker
from lattice.dispatch.settle import admitted, settle
from lattice.dispatch.tick import Tick
from lattice.localqueue.queue import LOCAL_AGENT, ONE_SLOT_EACH, LocalQueue
from lattice.stages.consult import OWNER_ONLY
from lattice.stages.outcome import Advance
from lattice.state.ownership import LIVE_CHECK_FAILED
from lattice.state.queue import DispatchConfig, QueueScope
from lattice.dispatch.worker import Worker
from lattice.worker.control import locked_state
from lattice.worker.journal import OWNER_PAUSE, pause_request
from lattice.worker.lease import claim_stage
from lattice.worker.scope import SCOPE_TOOLS

SCRIPT = Path(__file__).resolve()
# LAT-1 is the root, LAT-2 the api block, LAT-3 the contract block that api needs: LAT-3 is built first.
CONTRACT, API = ("work/lat-3", "contract.txt"), ("work/lat-2", "api.txt")
# The audit (read-only) finds nothing. Once the parent settles done the PM (no tools) proposes one follow-up citing the parent.
PM = {"model": OPUS, "effort": "high", "tools": [], "output": {"proposals": [{"kind": "file", "title": "follow up", "why": "left over", "evidence": ["LAT-1"]}]}}
AUDIT = {"model": OPUS, "effort": "high", "tools": list(SCOPE_TOOLS), "output": {"findings": []}}
FINDING = {"severity": "P1", "claim": "the insights page lists nothing", "evidence": "GET /api/insights was empty", "criterion": "d1",
           "quotes": [], "lines": [{"path": "api.txt", "line": 1}]}
DOCS = {"severity": "P2", "claim": "the runbook never mentions the rollback steps", "evidence": "docs/runbook.md", "criterion": "d2", "quotes": [], "lines": []}


def block(name):
    """A build session that commits `name` and bundles it, which the controller publishes, then the verify of it."""
    commands = [f"printf 'one\\n' > {name}", f"git add -- {name}", COMMIT, *BUNDLE]
    checks = [f"test -f {name}", f"test -s {name}"]
    return ({"commands": commands, "output": OPENED},
            {"commands": checks, "output": report("verified", [row("d1", checks[0]), row("d2", checks[1])])})


def parent(verdict, **kwargs):
    checks = [f"test -f {CONTRACT[1]}", f"test -f {API[1]}"]
    return {"commands": checks, "output": report(verdict, [row("d1", checks[0])] if verdict == "verified" else [], **kwargs)}


async def built_back_to_plan(root):
    """LAT-1 scoped and built by a session that recorded claude-opus-5-5, then sent back to plan: the stage claims and
    settles `publish` uses, and the session span the worker would have sent."""
    queue = LocalQueue(root.path / "db/lattice.sqlite", DispatchConfig(ONE_SLOT_EACH, {"LAT": "lattice"}, None),
                       QueueScope(LOCAL_AGENT, "lattice"))
    session = {"spanId": "session1", "parentId": "agent", "kind": "session", "name": "worker", "startMs": 0, "endMs": 1,
               "status": "ok", "attrs": {"model": "claude-opus-5-5"}}
    spans = [{"spanId": "run", "kind": "run", "name": "build", "startMs": 0, "endMs": 1, "status": "ok"},
             {"spanId": "agent", "parentId": "run", "kind": "phase", "name": "agent", "startMs": 0, "endMs": 1, "status": "ok"},
             session]
    with locked_state(root.path, 0) as state:
        path = state / "journal.json"
        for stage, then in (("plan", "build"), ("build", "plan")):
            claimed = await claim_stage(path, queue, stage=stage, agent=LOCAL_AGENT, repo="lattice", slot=0)
            require(claimed is not None, f"LAT-1 was not claimed at {stage}")
            run, _ = claimed
            if stage == "build":
                await queue.telemetry(run["issueId"], run["token"], {"final": True, "spans": spans})
            require(await settle(queue, Worker(path, root.path, root.runs, agent_in(root.path)), path, run, admitted(Advance(then, "earlier", {}), run["token"])) == "advance",
                    f"the {stage} run did not advance to {then}")


def prepared(scratch, name, last, earlier=False, plan=PLAN, before=None):
    """The plan's blocks published (`plan`, the blocks `two` keeps), the contract block's build and verify, then the sessions
    `last`; `earlier`: after a build of the root that went back to plan. `before(root)` runs after the publish, before any worker."""
    sessions = [*block(CONTRACT[1]), *last]
    world, root = case(scratch, name, sessions, merge={"checks": GREEN})
    sidecar = Path(f"{world.claude}.json")
    sidecar.write_text(json.dumps({"sessions": json.loads(sidecar.read_text())["sessions"][1:]}))  # no scope session
    if earlier:
        asyncio.run(built_back_to_plan(root))
    require(asyncio.run(publish(root, two(plan))) == "advance", f"{name}: the plan was not published")
    if before is not None:
        before(root)
    return world, root


def play(scratch, name, last, earlier=False, plan=PLAN, before=None):
    """`prepared`, then the worker run to idle: its stdout."""
    world, root = prepared(scratch, name, last, earlier, plan, before)
    result = root.worker()
    require_exit(result, 0, name)
    return world, root, result.stdout


def lines(*pairs):
    return "".join(f"{word} {issue} {stage}\n" for word, issue, stage in pairs)


CHILDREN = (("advance", "LAT-3", "build"), ("advance", "LAT-3", "verify"), ("done", "LAT-3", "merge"),
            ("advance", "LAT-2", "build"), ("advance", "LAT-2", "verify"), ("done", "LAT-2", "merge"))
PARENT = "SELECT {} FROM claims c JOIN issues i ON i.id = c.issue_id WHERE i.parent_id IS NULL AND c.stage = 'verify'"


def play_all(scratch, name, last, earlier=False, after=(), before=None):
    """`play` with every block built, verified and merged, then the session `last`: the parent's verify, then the sessions `after`."""
    return play(scratch, name, [*block(API[1]), last, *after], earlier, before=before)


def edit(root, sql, params=()):
    """A write to the root's database, as a proof's setup."""
    with closing(sqlite3.connect(root.path / "db/lattice.sqlite")) as db:
        db.execute("PRAGMA foreign_keys = ON")
        with db:
            db.execute(sql, params)


def prove_done(scratch):
    world, root, out = play_all(scratch, "done", parent("verified"), earlier=True, after=(AUDIT, PM))
    require(out == lines(*CHILDREN, ("done", "LAT-1", "verify")) + "audit LAT-1 no findings\npm LAT-1 filed 1 of 1\nidle\n", f"done: the worker printed {out!r}")
    require(root.show().splitlines()[:2] == ["status: done", "stage: close"], f"done: show printed {root.show()!r}")
    ((state, outcome, then, stored, claimed),) = rows(root, PARENT.format("c.state, c.outcome, c.next_stage, c.result, c.claimed_at"))
    (merged,) = rows(root, "SELECT max(ended_at) FROM claims WHERE stage = 'merge'")
    require((state, outcome, then) == ("completed", "done", None) and claimed >= merged[0], f"done: the parent's claim is {state, outcome, then, claimed}")
    main = git(world.home, world.origin, "rev-parse", "refs/heads/main")
    result = json.loads(stored)
    require(result["head"] == result["output"]["head"] == main, f"done: the parent was verified at {result['head']}, not main {main}")
    require(result["doneWhen"] == PLAN["done_when"], f"done: the live check did not store the Done when it checked: {result.get('doneWhen')}")
    heads = [git(world.home, world.origin, "rev-parse", f"refs/heads/{branch}") for branch, _ in (CONTRACT, API)]
    require(main != world.head and main not in heads, "done: main did not move to a commit of its own")
    files = git(world.home, world.origin, "ls-tree", "-r", "--name-only", main).split()
    require({CONTRACT[1], API[1]} <= set(files), f"done: main holds {files}")
    require(Path(f"{world.claude}.taken").read_text() == "7", "done: not seven sessions (five, then the audit's and the PM's)")
    prompt = Path(f"{world.claude}.prompt-4").read_text()
    require(json.dumps(PLAN["done_when"][0]) in prompt and main in prompt, "done: the parent's prompt lacks the done-when or main's head")
    require(f"/actions/runs/1 finished green at {main}" in prompt, "done: the parent's prompt lacks main-gate's green run at main's head")
    asked = Path(f"{world.claude}.prompt-6").read_text()  # the PM's: the summary carries the parent's done-when and each block's verified outcome
    require(json.dumps(PLAN["done_when"][0]) in asked and json.dumps({"criterion": "d1", "result": "ok"}) in asked,
            "done: the PM's summary lacks the parent's done-when or a block's verify evidence")
    modes = rows(root, "SELECT json_extract(s.attrs, '$.mode') FROM claims c JOIN run_spans s ON s.claim_id = c.id "
                       "JOIN issues i ON i.id = c.issue_id WHERE i.parent_id IS NULL AND c.stage = 'verify' AND s.kind = 'session'")
    require(modes == [(None,), (None,)], f"done: the parent's verify modes were {modes}: it has no writer, whatever an earlier build recorded")
    root.require_clean("done")
    queue = LocalQueue(root.path / "db/lattice.sqlite", DispatchConfig(ONE_SLOT_EACH, {"LAT": "lattice"}, None), QueueScope(LOCAL_AGENT, "lattice"))
    for identifier, expected in (("LAT-1", True), ("LAT-3", False)):  # the parent follows the PM and audit; a block's own live check does not
        tick = Tick("done", {"identifier": identifier, "stage": "verify"})
        require(asyncio.run(cli_worker._parent_done(tick, queue)) is expected, f"done: {identifier}'s verify done was not a parent done: {expected}")
    ((proposal,),) = rows(root, "SELECT description FROM issues WHERE title = 'follow up'")
    ((title,),) = rows(root, "SELECT title FROM issues WHERE number = 1")
    require(f'Evidence: "{title}"' in proposal and f'after "{title}" was done.' in proposal and "LAT-" not in proposal, f"done: the PM's proposal reads {proposal!r}")
    print("PASS the last block's merge sends the parent to verify, which checks the plan's done-when at main's own head, "
          "where both blocks are, and returns done: the parent closes with that head recorded")


def prove_unreadable_child(scratch):
    """A block whose description carries no valid scope and whose verify run is gone still has its entry in the PM's summary,
    its done-when and evidence empty, and the PM's event is recorded and filed as for any other."""
    world, root = prepared(scratch, "unreadable", [*block(API[1]), parent("verified"), AUDIT, PM])
    require(root.ticks(len(CHILDREN)) == lines(*CHILDREN).splitlines(), "unreadable: the blocks did not merge")
    edit(root, "UPDATE issues SET description = 'not a scope' WHERE number = 2")
    edit(root, "DELETE FROM claims WHERE stage = 'verify' AND issue_id = (SELECT id FROM issues WHERE number = 2)")
    result = root.worker()
    require_exit(result, 0, "unreadable")
    require(result.stdout == "done LAT-1 verify\naudit LAT-1 no findings\npm LAT-1 filed 1 of 1\nidle\n", f"unreadable: the worker printed {result.stdout!r}")
    asked = Path(f"{world.claude}.prompt-6").read_text()
    require('"title": "Insights endpoint", "status": "done"' in asked and '"done_when": [], "evidence": [], "summary": null}' in asked
            and json.dumps({"criterion": "d1", "result": "ok"}) in asked, f"unreadable: the summary was {asked[-1500:]!r}")
    (event,) = (json.loads(line) for line in (root.state / "pm.jsonl").read_text().splitlines())
    require(event["outcome"] == "filed" and event["parent"] == "LAT-1", f"unreadable: the PM event is {event}")
    root.require_clean("unreadable")
    print("PASS the PM's summary carries the parent's done-when and each block's verify evidence, and a block with no readable "
          "scope and no verify run still has its entry, its fields empty, with the PM's event recorded")


def prove_blocker(scratch):
    lied = parent("verified")
    lied["output"] = {**lied["output"], "discovered": [BLOCKER]}
    # The retried check passes with no room left under the queue's cap for the Done when: it is done, without it.
    full = parent("verified")
    full["output"] = near_limit(full["output"], head="@HEAD", live="default-branch@@HEAD")
    world, root, out = play_all(scratch, "blocker", lied, after=(full, AUDIT, PM))
    require(out == lines(*CHILDREN, ("retry", "LAT-1", "verify"), ("done", "LAT-1", "verify")) + "audit LAT-1 no findings\npm LAT-1 filed 1 of 1\nidle\n",
            f"blocker: the worker printed {out!r}")
    retries = [claim for claim in root.claims() if claim[:2] == ("released", "retry")]
    require(len(retries) == 1 and "discoveries" in retries[0][3], f"blocker: claims {root.claims()}")
    ((stored,),) = rows(root, PARENT.format("c.result") + " AND c.outcome = 'done'")
    require("doneWhen" not in json.loads(stored), f"blocker: the near-limit live check stored {sorted(json.loads(stored))}")
    root.require_clean("blocker")
    print("PASS a parent verify that reports done-when met with a blocker discovery is retried, naming the discoveries, and does not close the parent; "
          "its next check passes with no room under the queue's cap for the Done when and closes it without one")


def prove_failed_child(scratch):
    world, root, out = play(scratch, "failed", [{"commands": [], "output": blocked(1)}, {"tools": [], "effort": "medium", "output": {"option": OWNER_ONLY, "confidence": 0.9, "reason": "only the owner can settle it"}}])
    require(out == lines(*CHILDREN[:3], ("park", "LAT-2", "build")) + "idle\n", f"failed: the worker printed {out!r}")
    require(root.show().splitlines()[:2] == ["status: todo", "stage: close"], f"failed: show printed {root.show()!r}")
    require(rows(root, PARENT.format("count(*)")) == [(0,)], "failed: the parent has a verify claim")
    require(Path(f"{world.claude}.taken").read_text() == "4", "failed: not three sessions and the decision")
    root.require_clean("failed")
    print("PASS a block that fails keeps the parent open at close: the first block merged, the last parked, and no verify "
          "was claimed for the parent")


def prove_rework(scratch):
    """A parent whose live check reports rework files one repair for the whole of it and waits on it at verify, with no session
    spent sending it back to build; when the repair is done, the live check runs again and a pass closes the parent."""
    world, root = prepared(scratch, "rework", [*block(API[1]), parent("rework", findings=[FINDING, DOCS]), parent("verified"), AUDIT, PM])
    require(root.ticks(len(CHILDREN) + 1) == lines(*CHILDREN, ("repair", "LAT-1", "verify")).splitlines(), "rework: the repair was not filed")
    require(root.show().splitlines()[:2] == ["status: todo", "stage: verify"], f"rework: show printed {root.show()!r}")
    require(rows(root, PARENT.format("c.state, c.kind, c.code, c.end_reason")) == [("released", "blocked", None, LIVE_CHECK_FAILED)],
            "rework: not released as the controller's failed live check, waiting on its repair")
    ((stored,),) = rows(root, PARENT.format("c.result"))
    held = json.loads(stored)["blocked"]
    parts = [f'"{title}"' for title, in rows(root, "SELECT title FROM issues WHERE number IN (2, 3)")]
    require(all(any(item["claim"] in text for text in held["listed"]) for item in (FINDING, DOCS)) and all(part in held["reply"] for part in parts) and "LAT-" not in held["reply"],
            f"rework: the repair does not list every finding and the reply the parts to revert: {held}")
    (repair,) = rows(root, "SELECT i.number, i.stage, i.status, i.description FROM issues i WHERE i.number = 4")
    require(PLAN["out_of_scope"][0] in repair[3], "the live check's repair lost the original exclusion")
    require(repair[:3] == (4, "plan", "todo") and rows(root, "SELECT count(*) FROM dependencies d JOIN issues a ON a.id = d.issue_id WHERE a.number = 1") == [(1,)],
            f"rework: the parent's repair is {repair}")
    require(Path(f"{world.claude}.taken").read_text() == "5", "rework: not five sessions")
    edit(root, "UPDATE issues SET status = 'done' WHERE number = 4")
    result = root.worker()
    require_exit(result, 0, "rework")
    require(result.stdout.startswith("done LAT-1 verify\n"), f"rework: the worker printed {result.stdout!r}")
    root.require_clean("rework")
    print("PASS a parent verify that reports rework files one repair listing every finding, waits on it at verify after that one session, "
          "with no session spent sending it back to build, and closes the parent once the repair is done and its live check passes")


def prove_audit_repair(scratch):
    """Invalid evidence cannot trigger a change, a partial recheck cannot pass, and a second failure cannot recurse."""
    defect = {"claim": "Missing check", "part": "black-box", "correctness": True, "evidence": [{"path": "api.txt", "line": 1}]}
    bad = {**defect, "evidence": [{"path": "../api.txt"}]}
    other = {**defect, "part": "engineering", "correctness": False, "claim": "Missing regression test"}
    incomplete = parent("verified")
    incomplete["output"]["evidence"].append(row("d2", "test -f api.txt"))
    plan = {**PLAN, "out_of_scope": ["src/semver.js"]}
    world, root = prepared(scratch, "audit-repair", [
        *block(API[1]), parent("verified"), {**AUDIT, "output": {"findings": [defect, bad]}},
        parent("verified"), {**AUDIT, "output": {"findings": [defect, other]}}, {**AUDIT, "output": SCOPE},
        incomplete, parent("rework", findings=[FINDING]),
    ], plan=plan)
    said = root.ticks(len(CHILDREN) + 3)
    require(said[-3:] == ["retry LAT-1 verify", "repair LAT-1 verify", "advance LAT-4 plan"], f"audit: {said}")
    files = [path for part in two(plan)["chunks"] for path in part["files"]]
    bounds = [*files, *plan["done_when"], *plan["out_of_scope"]]
    audit = Path(f"{world.claude}.prompt-7").read_text()
    repair = Path(f"{world.claude}.prompt-8").read_text()
    require(all(item in audit for item in bounds), "the audit lost the parent scope")
    require(all(item in repair for item in [*bounds, defect["claim"], other["claim"]]), "the repair lost the parent scope or a finding")
    require(rows(root, "SELECT number FROM issues ORDER BY number") == [(1,), (2,), (3,), (4,)], "audit filed another issue")
    edit(root, "UPDATE issues SET status = 'done' WHERE number = 4")
    result = root.worker()
    require_exit(result, 0, "audit recheck")
    require(result.stdout.splitlines() == ["retry LAT-1 verify", "closed LAT-1 verify", "idle"], f"audit recheck: {result.stdout!r}")
    check = Path(f"{world.claude}.prompt-9").read_text()
    require(all(item["claim"] in check for item in (defect, other)), "the recheck lost a finding")
    require(rows(root, "SELECT count(*) FROM issues") == [(4,)], "a failed recheck filed a second repair")
    root.require_clean("audit recheck")
    print("PASS a bad citation prevents repair, the audit and repair keep the parent scope, both obligations must pass and a second failure closes the ask")


def prove_audit_admission(scratch):
    request = pause_request(scratch / "audit-budget/root/state/journal.json")
    paused = {**parent("verified"), "observe": f"touch '{request}'"}
    verified = {**parent("verified"), "usage": {"input_tokens": 1000}}
    world, root = prepared(scratch, "audit-budget", [*block(API[1]), paused, paused, verified, AUDIT])
    project = root.path / "repos/lattice.json"
    project.write_text(json.dumps({**json.loads(project.read_text()), "askTokenBudget": 1000}))
    for _ in range(2):
        require_exit(root.worker(), 3, "audit pause")
        require(root.journal()["pauseReason"] == OWNER_PAUSE, "audit changed the pause reason")
        require_exit(root.run("resume"), 0, "resume audit")
    claims = rows(root, PARENT.format("c.state, c.kind"))
    require(claims == [("released", "usage")] * 2, f"paused audit charged a failure: {claims}")
    result = root.worker()
    require_exit(result, 0, "audit budget")
    require("parked:over-budget" in root.show() and Path(f"{world.claude}.taken").read_text() == "7", f"audit budget: {result.stdout!r}")
    print("PASS two pauses before audit spend no retries, then a verify that exhausted the ask's budget parks before launching the audit")


def prove_main_not_green(scratch):
    """The parent's live check has no verify-to-merge run of its own to read a head from: with main-gate red at main's head it
    parks prerequisites with no session, stays parked while red, and the requeue probe reads main alone once it is green."""
    world, root = prepared(scratch, "main-red", [*block(API[1]), parent("verified"), AUDIT, PM])
    require(root.ticks(len(CHILDREN)) == lines(*CHILDREN).splitlines(), "main-red: the blocks did not merge")
    main = git(world.home, world.origin, "rev-parse", "refs/heads/main")
    set_gh(world, main_runs=[run(main, 1, conclusion="failure")])
    for attempt in ("parked", "stays"):
        result = root.worker()
        require_exit(result, 0, "main-red")
        expected = "park LAT-1 verify\nidle\n" if attempt == "parked" else "idle\n"
        require(result.stdout == expected, f"main-red: {attempt}: the worker printed {result.stdout!r}")
        require(rows(root, PARENT.format("c.state, c.kind, c.code")) == [("released", "owner", "prerequisites")], f"main-red: {attempt}: not parked")
        require(Path(f"{world.claude}.taken").read_text() == "4", f"main-red: {attempt}: the parent's live check started a session")
    set_gh(world, main_runs=[run(main, 2)])
    result = root.worker()
    require_exit(result, 0, "main-red")
    require(result.stdout == "requeued LAT-1 verify\ndone LAT-1 verify\naudit LAT-1 no findings\npm LAT-1 filed 1 of 1\nidle\n",
            f"main-red: green: the worker printed {result.stdout!r}")
    require(f"/actions/runs/2 finished green at {main}" in Path(f"{world.claude}.prompt-4").read_text(), "main-red: the prompt lacks the green run")
    root.require_clean("main-red")
    print("PASS a parent whose live check finds main-gate red at main's head parks prerequisites with no session and stays parked; "
          "once that run is green it is requeued, given the run, and closes")


def installed(scratch):
    require(Path(cli_worker.__file__).is_relative_to(sys.prefix), "not the installed wheel")
    prove_done(scratch)
    prove_unreadable_child(scratch)
    prove_blocker(scratch)
    prove_failed_child(scratch)
    prove_rework(scratch)
    prove_audit_repair(scratch)
    prove_audit_admission(scratch)
    prove_main_not_green(scratch)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--installed":
        installed(Path(sys.argv[2]))
    else:
        uv = shutil.which("uv")
        require(uv is not None, "uv is required to build the wheel proof")
        with TemporaryDirectory(prefix="lattice-parent-") as directory:
            scratch = Path(directory).resolve()
            python = install_wheel(uv, scratch)
            env = {"PATH": os.defpath, "HOME": directory, "TMPDIR": directory}
            subprocess.run([python, "-B", SCRIPT, "--installed", scratch], cwd=scratch, env=env, check=True)
