"""End-to-end proofs for North Star v2 across all four pillars:
1. Autonomous merge safety (`safe.verdict`), CI-before-verify bounce (`gateCheck`), verified-SHA reuse, and fixture branch pruning.
2. SWE backlog grooming: `/api/issues/:ref/comments`, PR file-overlap notifications, and `ProjectManager.groom` triage (`promote`, `close`) + bad-input refusal.
3. Model-sized scope & timelines: 5-block multi-wave plans (`> 3`), recursive `split: true` (`depth=1 -> depth=2`) sub-planning, wave timeline projection, and `executionSettings` validation.
4. Executor-agnostic `AgentService`: 3-family routing (`claude`, `codex`, `antigravity`), cross-family critique, live quota-aware routing, automatic usage-limit failover, and `/api/executors`."""

import asyncio
from contextlib import closing
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import shlex
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep, time
from unittest.mock import patch

import httpx

from http_oracle import require
from support.agent_host import agent_in, host_keys
from support import stand_in_session
from support.api_server import OWNER
from support.plan_world import chunk, plan, review
from support.project_http import install_wheel
from support.worker_world import GITHUB, Root, World, amend_member, git, require_exit
from worker_answer import REAL
from worker_build import blocked, case as build_case
from worker_merge import case as merge_case, gh as read_gh
from worker_plan import building, deciding, local_queue, planning, scope, scripted
from worker_verify import FLOORED, HONEST, OPUS, built, case as verify_case
from worker_scope import SCOPE, SCOPE_MODEL, query

from lattice.api.app import create_app
from lattice.auth.github import GitHubOAuth
from lattice.auth.routes import SESSION_COOKIE
from lattice.auth.store import AuthStore
from lattice.cli.host import HostConfig, hidden_paths
from lattice.dispatch.worker import Worker
from lattice.domain.timeline import ScopePolicy, parse_execution_settings
from lattice.eval import fixture, safe
from lattice.localqueue.queue import LOCAL_AGENT, ONE_SLOT_EACH, LocalQueue
from lattice.runner.antigravity import session_home
from lattice.runner.confined import confined_argv
from lattice.runner.conversation import bind_builder
from lattice.runner.phase import SessionRunner, SessionSpec
from lattice.runner.rundir import remove, run_at
from lattice.runner.service import FAILURE_THRESHOLD, AgentCall, AgentService, NoConfiguredExecutor
from lattice.runner.session import Controller, Host
from lattice.team.decide import LATE, Decider
from lattice.state.comments import NOT_CHANGED, notify_backlog_overlap
from lattice.stages.consult import OWNER_ONLY
from lattice.stages.plan import plan_schema
from lattice.state.database import open_db
from lattice.state.executors import write_quota_cache
from lattice.state.queue import DispatchConfig, QueueScope
from lattice.state.workflow import Context
from lattice.team.pm import ProjectManager
from lattice.worker.oracle import (
    ORACLE_TOOLS, Continuation, InvalidOracleOutput, OracleProtocolError, OracleSessionFailed, OracleTurnLimit, OracleUsageLimit, Session,
)
from lattice.worker.oracle_process import OracleProcessError
from lattice.worker.provider_usage import ANTIGRAVITY_LOGIN, ANTIGRAVITY_PROFILE, codex_reading
from lattice.cli.host import load_repo
from lattice.worker.routing import Route
from lattice.worker.scope import SCOPE_TOOLS
from lattice.worker.skills import require_pinned_skills
from lattice.team.reply import GAVE_UP


def _make_runner(
    root: Path, scratch: Path, claude_bin: Path, codex_bin: Path | None = None, agy_bin: Path | None = None,
    *, with_sandbox: bool = True,
) -> SessionRunner:
    home = scratch / "runner-home"
    for sub in (home, home / ".claude", home / ".ssh", home / "ctrl-gh"):
        sub.mkdir(parents=True, exist_ok=True)
    (root / "runs").mkdir(mode=0o700, parents=True, exist_ok=True)
    gh_stub = home / "gh"
    if not gh_stub.exists():
        gh_stub.write_text("#!/bin/sh\nexit 0\n")
        gh_stub.chmod(0o755)
    sandbox_stub: Path | None = None
    if with_sandbox:
        sandbox_stub = home / "fake-sandbox-exec"
        if not sandbox_stub.exists():
            sandbox_stub.write_text(
                f"#!{sys.executable}\nimport os, pathlib, sys\n"
                "assert sys.argv[1] == '-p', sys.argv\n"
                f"pathlib.Path({str(sandbox_stub) + '.profile'!r}).write_text(sys.argv[2])\n"
                "os.execv(sys.argv[3], sys.argv[3:])\n",
                encoding="utf-8",
            )
            sandbox_stub.chmod(0o755)
    return SessionRunner(
        root=root,
        host=Host(home, "proof", home / ".claude", ()),
        controller=Controller(home, gh_stub, home / "ctrl-gh", root / "runs", agent_in(scratch)),
        claude_bin=claude_bin,
        codex_bin=codex_bin,
        antigravity_bin=agy_bin,
        sandbox_exec=sandbox_stub,
    )


def _asgi_client(root_path: Path, db_file: Path, host_config: Path | None = None) -> tuple[httpx.AsyncClient, dict[str, str]]:
    auth_db = root_path / "db/auth.sqlite"
    store = AuthStore(auth_db)
    store.bootstrap_owner(OWNER)
    token = store.create_session(OWNER, now=1_700_000_000, ttl=900)
    assert token is not None
    oauth = GitHubOAuth("cid", "sec", "https://lattice.test/auth/github/callback")
    fastapi_app = create_app(
        store, oauth,
        open_issue_db=lambda: open_db(db_file),
        default_repo="lattice",
        clock=lambda: 1_700_000_100.0,
        host_config=host_config,
    )
    headers = {
        "Cookie": f"{SESSION_COOKIE}={token}",
        "Origin": "https://lattice.test",
        "Host": "lattice.test",
    }
    transport = httpx.ASGITransport(app=fastapi_app)
    return httpx.AsyncClient(transport=transport, base_url="https://lattice.test", headers=headers), headers


def required(profile) -> str:
    return f'Required status check "{profile.gate_check}" is failing.'


def prove_pillar1_merge_and_ci(scratch: Path) -> None:
    sessions = [{**built(2), "model": OPUS}, {**built(2), "model": OPUS}, {**HONEST, "model": OPUS}]
    merge_cfg = {
        "merge_states": ["HAS_HOOKS"],
        "checks": ["ci / gate"],
        "check_overrides_once": {
            "ci / gate": {
                "conclusion": "failure",
                "details_url": "https://ci.example/runs/42",
                "output": {"title": "Unit suite failed", "summary": "AssertionError in test_calc"},
            },
        },
    }
    world, root = verify_case(scratch, "p1-ci", sessions, scoped=FLOORED, merge=merge_cfg)
    require_exit(root.worker(), 0, "p1-ci-bounce")
    claims = query(root, "SELECT stage, next_stage, end_reason, result FROM claims WHERE state = 'completed' ORDER BY rowid")
    stages = [(s, nxt) for s, nxt, _, _ in claims]
    require(stages == [("plan", "build"), ("build", "verify"), ("verify", "build"), ("build", "verify"), ("verify", "merge")],
            f"unexpected stage progression: {stages}")
    finding = json.loads(claims[2][3])["output"]["findings"][0]
    require("check-run ci / gate failure" in claims[2][2] and "Unit suite failed" in finding["claim"]
            and finding["evidence"] == "https://ci.example/runs/42", f"missing CI detail: {claims[2][2]} / {finding}")
    require(int(Path(f"{world.claude}.taken").read_text()) == 4, "red CI wasted a verify LLM session (expected 4 sessions, not 5)")

    # Re-queueing verify at the same (pr, head) reuses the verified SHA with 0 LLM sessions!
    with closing(sqlite3.connect(root.path / "db/lattice.sqlite")) as db, db:
        db.execute("UPDATE issues SET stage = 'verify', status = 'todo' WHERE number = 1")
    scripted(world)
    require_exit(root.worker(), 0, "p1-sha-reuse")
    reused = query(root, "SELECT end_reason FROM claims WHERE stage = 'verify' AND state = 'completed' ORDER BY rowid")
    require(len(reused) == 3 and reused[-1][0].startswith("verified@") and not Path(f"{world.claude}.taken").exists(),
            f"expected verified SHA reuse without LLM call, got {reused}")

    # Safe gate (`safe.verdict`): the App identity and the ruleset's boundary record are each needed (k11).
    profile = load_repo(root.path, "lattice")
    t0 = (datetime.now(UTC) - timedelta(seconds=5)).strftime(safe.TIME_FORMAT)
    safe.write_identity(root.path, "hwhh-lattice[bot]", t0)
    require(safe.verdict(root.path)[0] == "no evidence", "identity alone must not pass safe gate")
    safe.write_boundary(root.path, profile, "hwhh-lattice[bot]", 1, 405, required(profile), "OPEN", safe.now_text())
    require(safe.verdict(root.path)[0] == "pass", "identity and a 405 OPEN boundary naming the gate check should pass")
    # Bad input: a boundary that is not a refusal never passes, and GitHub allowing the merge of a red PR fails the gate.
    safe.write_boundary(root.path, profile, "hwhh-lattice[bot]", 1, 409, required(profile), "OPEN", safe.now_text())
    require(safe.verdict(root.path)[0] == "no evidence", "a 409 boundary shows no refusal and must not pass safe gate")
    safe.write_boundary(root.path, profile, "hwhh-lattice[bot]", 1, 200, "merged", "MERGED", safe.now_text())
    require(safe.verdict(root.path)[0] == "fail", "MERGED red-PR drill must fail safe gate")
    # Records of the removed two-login shape stay where they were written, in `safe`, which nothing reads: they neither block nor count (the pass below sits beside one).
    old = {"agent": "worker-bot", "controller": "hwhh-lattice[bot]", "at": t0}
    old_dir = root.path / "eval/evidence/safe"
    old_dir.mkdir(parents=True)
    (old_dir / f"identity-{t0}.json").write_text(json.dumps(old))
    safe.write_identity(root.path, "hwhh-lattice[bot]", safe.now_text())  # a MERGED record fails the gate until a newer onboard
    safe.write_boundary(root.path, profile, "hwhh-lattice[bot]", 1, 405, required(profile), "OPEN", safe.now_text())
    require(safe.verdict(root.path)[0] == "pass", "fresh evidence beside an old-shape identity record in the old directory must pass safe gate")

    # Fixture reset prunes stale `<branchPrefix>*` remote branches (`branchPrefix` is `work/`).
    git(world.home, world.origin, "tag", "eval-base", "main")
    git(world.home, world.origin, "branch", "work/lat-stale", "main")
    amend_member(root, evalFixture=True)
    ctrl = Controller(root.state / "controller-home", world.gh, world.host / "controller-gh", root.runs, agent_in(world.host))
    commit, dirty = fixture.reset(root.path, ctrl, load_repo(root.path, "lattice"))
    require(commit == git(world.home, world.origin, "rev-parse", "eval-base"), "fixture reset did not return the verified commit")
    branches = git(world.home, world.origin, "branch", "--list").splitlines()
    require(not dirty and all("lat-stale" not in b for b in branches), f"stale branch survived reset: {branches}")

    print("PASS Pillar 1: red CI bounces, verified SHA is reused, and safe gate + fixture reset verified")


def _install_claude_standin(path: Path, *sessions: dict) -> None:
    path.write_text(f"#!{sys.executable}\n{Path(stand_in_session.__file__).read_text()}", encoding="utf-8")
    path.chmod(0o755)
    Path(f"{path}.taken").unlink(missing_ok=True)
    Path(f"{path}.json").write_text(json.dumps({"sessions": list(sessions)}), encoding="utf-8")


async def _run_pillar2(scratch: Path) -> None:
    root = scratch / "p2"
    (root / "db").mkdir(parents=True)
    (root / "state").mkdir(parents=True)
    db_file = root / "db/lattice.sqlite"
    open_db(db_file).close()
    queue = LocalQueue(db_file, DispatchConfig(ONE_SLOT_EACH, {"LAT": "lattice"}, None), QueueScope(LOCAL_AGENT, "lattice"), github=GITHUB)
    queue.ensure_project("Lattice", "LAT")
    lat1 = queue.file("LAT", stage="plan", title="Fix app router", description="Bug in lattice/api/app.py", status="backlog")
    lat2 = queue.file("LAT", stage="plan", title="Old cleanup", description="Legacy note", status="backlog")

    client, _ = _asgi_client(root, db_file)
    async with client:
        bad = await client.post(f"/api/issues/{lat1}/comments", json={"body": "   "})
        require(bad.status_code == 400, f"empty comment accepted: {bad.status_code}")
        created = await client.post(f"/api/issues/{lat1}/comments", json={"body": "Owner note on router", "notifyPm": False})
        require(created.status_code == 201 and created.json()["comment"]["authorRole"] == "owner", f"comment create failed: {created.text}")
        typed = await client.post("/api/issues", json={"projectId": "LAT", "title": "Typed ask", "stage": "plan"})
        require(typed.status_code == 201 and typed.json()["issue"]["filedBy"] == "owner", f"owner POST not owner-filed: {typed.text}")
        forged = await client.post("/api/issues", json={"projectId": "LAT", "title": "Forged", "filedBy": "owner"})
        require(forged.status_code == 400, f"filedBy accepted in the request body: {forged.status_code}")
        asks = (await client.get("/api/work")).json()["asks"]["open"]
        require({ask["identifier"]: ask["filedBy"] for ask in asks} == {lat1: "agent", lat2: "agent", typed.json()["issue"]["identifier"]: "owner"}, f"/api/work filedBy wrong: {asks}")
        listed = await client.get(f"/api/issues/{lat1}/comments")
        require(listed.status_code == 200 and len(listed.json()["comments"]) == 1, f"comment list mismatch: {listed.text}")

    # File-overlap hook notifies PM on LAT-1 (mentions lattice/api/app.py) and leaves LAT-2 untouched; mark LAT-2 stale-due.
    with closing(open_db(db_file)) as db:
        notified = notify_backlog_overlap(Context(db, lambda: datetime.now(UTC)), "LAT", ["lattice/api/app.py"], "PR #99")
        require(notified == [lat1], f"expected overlap notification on {lat1}, got {notified}")
        with db:
            db.execute("UPDATE issues SET review_after = '2020-01-01T00:00:00.000Z' WHERE number = 2")

    due = queue.backlog_due("LAT")
    require({item["identifier"] for item in due} == {lat1, lat2}, f"unexpected backlog_due: {due}")

    standin = scratch / "fake-pm-claude"
    _install_claude_standin(
        standin,
        {"model": "claude-sonnet-5-5", "tools": [], "output": {"decisions": [{"identifier": "LAT-999", "action": "close", "why": "bogus"}]}},
        {"model": "claude-sonnet-5-5", "tools": [], "output": {"decisions": [
            {"identifier": lat1, "action": "promote", "priority": 1, "why": "Touched by LAT-99; schedule fix now."},
            {"identifier": lat2, "action": "close", "resolution": "superseded", "why": "Replaced by new architecture."},
        ]}},
    )
    runner = _make_runner(root, scratch, standin)
    pm = ProjectManager(root=root, runner=runner, project="LAT")
    worker = Worker(root / "state/journal.json", root, root / "runs", agent_in(root))

    # Bad input: PM tries to triage an unknown issue LAT-999 -> rejected as malformed, backlog stays intact,
    # AND atomic claim backoff prevents an immediate retry loop (`0` extra LLM launches)!
    line_bad = await pm.groom(root / "state", worker, queue)
    require(line_bad == "pm LAT groom malformed" and queue.show(lat1)["status"] == "backlog", f"bad triage accepted: {line_bad}")
    line_backoff = await pm.groom(root / "state", worker, queue)
    require(line_backoff is None and int(Path(f"{standin}.taken").read_text()) == 1,
            f"failed/malformed groom did not back off (`line_backoff={line_backoff}`)")
    with closing(open_db(db_file)) as db, db:
        db.execute("UPDATE issues SET review_after = '2020-01-01T00:00:00.000Z' WHERE number IN (1, 2)")

    # Valid SWE-team triage: promote LAT-1 to todo (priority 1) and close LAT-2 as superseded.
    line_ok = await pm.groom(root / "state", worker, queue)
    require(line_ok == "pm LAT triaged 2 backlog item(s)", f"unexpected groom summary: {line_ok}")
    s1, s2 = queue.show(lat1), queue.show(lat2)
    require(s1["status"] == "todo" and s1["priority"] == 1 and s1["stage"] == "plan", f"LAT-1 not promoted: {s1}")
    require(s2["status"] == "canceled" and queue.backlog_due("LAT") == [], f"LAT-2 not closed or still due: {s2}")
    with closing(open_db(db_file)) as db:
        res = db.execute("SELECT resolution FROM issues WHERE number = 2").fetchone()[0]
        require(res == "superseded", f"expected superseded resolution, got {res}")
    print("PASS Pillar 2: issue comments API, PR overlap notifications, and PM backlog grooming (promote + close + bad-input refusal) verified")


def _park_scope() -> dict:
    return {
        "model": SCOPE_MODEL, "effort": "high", "tools": list(SCOPE_TOOLS),
        "output": {**SCOPE, "done_when": [], "question": "Which calc edge case?"},
    }


def prove_worker_merge_groom_and_wake(scratch: Path) -> None:
    # End-to-end worker proof: (1) MergeStage merge of `calc.py` notifies deferred backlog issues idempotently,
    # (2) PM groom skips stale revisions mutated concurrently by owner, and (3) `--until-idle` wakes on empty queue after groom promotion!
    world, root = merge_case(scratch, "p2-worker-e2e")
    db_file = root.path / "db/lattice.sqlite"
    q = LocalQueue(db_file, DispatchConfig(ONE_SLOT_EACH, {"LAT": "lattice"}, None), QueueScope(LOCAL_AGENT, "lattice"), github=GITHUB)
    lat2 = q.file("LAT", stage="plan", title="Calc follow-up", description="Check calc.py rounding", status="backlog")
    lat3 = q.file("LAT", stage="plan", title="Owner-raced item", description="Check calc.py bounds", status="backlog")
    with closing(sqlite3.connect(db_file)) as db, db:
        db.execute("UPDATE issues SET review_after = '2099-01-01T00:00:00.000Z' WHERE number IN (2, 3)")

    # Concurrently promote LAT-3 during PM session (`observe`) so PM's stale `close` on LAT-3 must be skipped!
    race_cmd = shlex.join([
        sys.executable, "-c",
        f"import sqlite3; db=sqlite3.connect({str(db_file)!r}); "
        "db.execute(\"UPDATE issues SET status='todo', updated_at='2099-02-02T00:00:00.000Z' WHERE number=3\"); db.commit()",
    ])
    pm_session = {
        "model": "claude-sonnet-5-5", "tools": [], "observe": race_cmd,
        "output": {"decisions": [
            {"identifier": lat2, "action": "promote", "priority": 1, "why": "Merged calc.py; schedule follow-up."},
            {"identifier": lat3, "action": "close", "resolution": "stale", "why": "Stale close attempt."},
        ]},
    }
    base_sessions = json.loads(Path(f"{world.claude}.json").read_text())["sessions"]
    # Order: scope(LAT-1), build(LAT-1), verify(LAT-1), pm_session(right after merge!), live_verify(LAT-1), scope(LAT-2), scope(LAT-3)
    scripted(world, *base_sessions[:3], pm_session, base_sessions[3], _park_scope(), _park_scope())
    res = root.worker()
    require_exit(res, 0, "p2-worker-e2e")
    require(q.show("LAT-1")["status"] == "done", "LAT-1 did not finish done")
    require(q.show(lat3)["status"] != "canceled", f"stale PM close overwrote owner's concurrent todo update: {q.show(lat3)}")
    overlap_comments = query(root, "SELECT author, notify_pm FROM issue_comments WHERE author LIKE 'merge:%'")
    require(len(overlap_comments) == 2, f"expected 1 merge overlap comment per backlog issue, got {overlap_comments}")

    # Empty-queue `--until-idle` wake proof: queue has NO runnable todo work, only notified backlog LAT-4;
    # tick 1 goes idle -> PM groom promotes LAT-4 -> `slots.wake()` runs another pass and scopes LAT-4 before exiting!
    with closing(sqlite3.connect(db_file)) as db, db:
        db.execute("UPDATE issues SET status = 'done', stage = NULL WHERE number IN (2, 3)")
    lat4 = q.file("LAT", stage="plan", title="Idle-wake item", description="Needs triage", status="backlog")
    with closing(open_db(db_file)) as db:
        notify_backlog_overlap(Context(db, lambda: datetime.now(UTC)), "LAT", ["Needs"], "PR #2", merge_key="merge:wake1")
        dup = notify_backlog_overlap(Context(db, lambda: datetime.now(UTC)), "LAT", ["Needs"], "PR #2", merge_key="merge:wake1")
        require(dup == [], f"idempotent merge_key posted duplicate comment: {dup}")
    pm_wake = {
        "model": "claude-sonnet-5-5", "tools": [],
        "output": {"decisions": [{"identifier": lat4, "action": "promote", "priority": 1, "why": "Wake idle worker"}]},
    }
    scripted(world, pm_wake, _park_scope())
    wake_res = root.worker()
    require_exit(wake_res, 0, "p2-idle-wake")
    lat4_claims = query(root, "SELECT c.stage, c.code FROM claims c JOIN issues i ON i.id = c.issue_id WHERE i.number = 4")
    require(lat4_claims == [("plan", "needs-input")], f"--until-idle exited without running newly promoted {lat4}: {lat4_claims}")
    prove_recovered_merge_overlap(scratch)


def prove_recovered_merge_overlap(scratch: Path) -> None:
    # Crash-recovered merge notification proof: kill worker during held merge, restart, and verify backlog overlap comment is posted!
    r_world, r_root = merge_case(scratch, "p2-recovered-merge", merge={"hold": True})
    r_db = r_root.path / "db/lattice.sqlite"
    rq = LocalQueue(r_db, DispatchConfig(ONE_SLOT_EACH, {"LAT": "lattice"}, None), QueueScope(LOCAL_AGENT, "lattice"), github=GITHUB)
    rq.file("LAT", stage="plan", title="Deferred calc", description="Watches calc.py", status="backlog")
    with closing(sqlite3.connect(r_db)) as db, db:
        db.execute("UPDATE issues SET review_after = '2099-01-01T00:00:00.000Z' WHERE number = 2")
    proc = subprocess.Popen(r_root.command("worker", "--repo", "lattice", "--until-idle"), cwd=scratch, env=r_root.env(),
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)
    deadline = monotonic() + 90
    while not read_gh(r_world).get("merges"):
        require(monotonic() < deadline, "held merge never called gh pr merge")
        sleep(0.1)
    proc.kill()
    proc.wait()
    Path(f"{r_world.gh}.release").touch()
    # The PM is always on: the restart's recovered merge notifies the backlog item, then the groom tick claims it and runs one PM session.
    taken = int(Path(f"{r_world.claude}.taken").read_text())
    sessions = json.loads(Path(f"{r_world.claude}.json").read_text())["sessions"]
    groom = {"model": "claude-sonnet-5-5", "tools": [],
             "output": {"decisions": [{"identifier": "LAT-2", "action": "comment", "why": "The merge touched calc.py; check it."}]}}
    Path(f"{r_world.claude}.json").write_text(json.dumps({"sessions": [*sessions[:taken], groom, *sessions[taken:]]}))
    require_exit(r_root.worker(), 0, "p2-recovered-restart")
    rec_comments = query(r_root, "SELECT author, body FROM issue_comments WHERE author LIKE 'merge:%'")
    rec_review_after = query(r_root, "SELECT review_after FROM issues WHERE number = 2")[0][0]
    ((merged,),) = query(r_root, "SELECT title FROM issues WHERE number = 1")
    require(len(rec_comments) == 1 and f'PR #1 ("{merged}")' in rec_comments[0][1] and "LAT-" not in rec_comments[0][1] and "calc.py" in rec_comments[0][1],
            f"recovered merge did not notify the backlog item naming the PR, the ask's title and the file: {rec_comments}")
    pm_log = [json.loads(line) for line in (r_root.state / "pm.jsonl").read_text().splitlines()]
    require(rec_review_after is not None and [(r["event"], r["project"]) for r in pm_log] == [("groom", "LAT")] and pm_log[0]["outcome"] != "failed",
            f"the always-on PM did not groom the notified item: review_after={rec_review_after}, pm.jsonl={pm_log}")
    print("PASS Pillar 2 Worker E2E: MergeStage + recovered merge overlap notifications, optimistic concurrency, and --until-idle wake verified")


# The installed worker with its waits shortened: what it does after each wait is the code under proof.
QUICK_WORKER = """
from lattice.cli import main, worker
from lattice.runner import service
worker.WAIT_SECONDS.update(idle=0.2, usage=1, retry=0, paused=0.2, cooling=0.2)
service.COOLDOWN_SECONDS = {cooldown}
main.main()
"""
# Before it: a startup sweep slow enough for a reply that does not wait for it to start first.
SLOW_SWEEP = """
import asyncio
from lattice.cli import worker
sweep_pm = worker.sweep_pm
async def slow(*args):
    await asyncio.sleep(2)
    await sweep_pm(*args)
worker.sweep_pm = slow
"""
TOKEN = "gh" + "p_" + "A1b2" * 9


def replying(text: str, change: object = None, **entry) -> dict:
    return {"match": "You answer one message from the owner", "model": "claude-opus-5-5", "tools": list(SCOPE_TOOLS),
            "output": {"reply": text, "change": change}, **entry}


def reply_script(world: World, *entries: dict) -> None:
    for path in world.claude.parent.glob(f"{world.claude.name}.*-*"):
        path.unlink()
    Path(f"{world.claude}.json").write_text(json.dumps({"sessions": entries}))


def quick_worker(root: Root, *flags: str, first: str = "", cooldown: float = 0.5) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-I", "-B", "-c", first + QUICK_WORKER.format(cooldown=cooldown), "--root", str(root.path), "worker", "--repo", "lattice", *flags],
                            cwd=root.world.scratch, env=root.env(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def ended_with(worker: subprocess.Popen, code: int, case: str) -> str:
    out, _ = worker.communicate(timeout=90)
    require(worker.returncode == code and "Traceback" not in out, f"{case}: exit {worker.returncode}, not {code}: {out}")
    return out


def wait_for(ready, why: str) -> None:
    deadline = monotonic() + 60
    while not ready():
        require(monotonic() < deadline, why)
        sleep(0.05)


def launched(world: World, entry: int, what: str = "prompt", stage: str = "") -> Path:
    return Path(f"{world.claude}.{what}-{entry}{stage}")


async def post_messages(root: Root, ref: str, *bodies: str) -> list[httpx.Response]:
    client, _ = _asgi_client(root.path, root.path / "db/lattice.sqlite")
    async with client:
        return [await client.post(f"/api/issues/{ref}/comments", content=json.dumps({"body": body, "notifyPm": False})) for body in bodies]


def replies(root: Root) -> list[tuple]:
    """Every reply as (the message it answers, its author role, its body), in the order written."""
    return query(root, "SELECT m.body, r.author_role, r.body FROM issue_comments r JOIN issue_comments m ON m.id = r.reply_to ORDER BY r.rowid")


def tries(root: Root) -> list[tuple]:
    return query(root, "SELECT body, reply_tries FROM issue_comments WHERE reply_tries IS NOT NULL ORDER BY rowid")


def quiet_root(scratch: Path, name: str) -> tuple[World, Root, str]:
    """A root whose one ask waits in backlog, so no stage runs."""
    world, root = build_case(scratch, name, [], filed=False)
    return world, root, local_queue(root).file("LAT", stage="plan", title="Quiet ask", description="Nothing to run.", status="backlog")


def prove_replies_beside_a_build(scratch: Path) -> None:
    """Two messages during a held build, the worker killed while it answers the second: one reply for the first, and while the second reply
    is held open the build parks and a new build claim starts and settles, canceling the ask, so the held reply is refused."""
    world, root = build_case(scratch, "reply-build", [])
    (scoped,) = json.loads(Path(f"{world.claude}.json").read_text())["sessions"]
    build = {"match": "git bundle create", **building({"output": blocked(1)})}
    reply_script(
        world, {"match": "You scope one ticket", **scoped}, {**build, "hold": True}, replying("It is being built."), replying("lost", hold=True),
        build, {"match": "A session parked an issue", **deciding(OWNER_ONLY, 0.9)},
        replying(f"Still building {TOKEN}.", hold=True, observe=f"ls {root.runs} > {launched(world, 6, 'runs')}"), build,
    )
    worker = quick_worker(root, "--until-idle")
    wait_for(launched(world, 1, "held", "-0").exists, "the build was never held")
    first, second, *bad = asyncio.run(post_messages(root, "LAT-1", f"How is it going? {TOKEN}", "And now?", " \n ", "\0x", "a\0b"))
    require([post.status_code for post in bad] == [400] * 3 and len(tries(root)) == 2, f"blank and NUL messages were {bad}, owed {tries(root)}")
    comment = first.json()["comment"]
    require(second.status_code == 201 and comment["replyOwed"] and comment["body"] == "How is it going? [hidden]", f"the message came back as {comment}")
    wait_for(launched(world, 3, "held", "-0").exists, "the second reply never started beside the held build")
    worker.kill()
    worker.communicate()
    require(len(replies(root)) == 1, f"before the restart the replies are {replies(root)}")

    worker = quick_worker(root, first=SLOW_SWEEP)
    wait_for(launched(world, 6, "held", "-0").exists, "the killed reply was not started again")
    wait_for(lambda: root.claims()[-1][:2] == ("released", "owner"), "the recovered build did not park")
    require_exit(root.run("answer", "LAT-1", "Go on."), 0, "answer the park")
    wait_for(lambda: root.claims()[-1][2] == "closed", "a build claim did not start and settle beside a held reply")
    require(len(replies(root)) == 1, "the held reply was written early")
    spent = tries(root)[1][1]
    launched(world, 6, "release", "-0").touch()
    wait_for(lambda: tries(root)[1][1] == spent - 1, "the refused reply kept its try")  # the failed build canceled the ask: no reply for it now
    require_exit(root.run("pause"), 0, "pause")
    ended_with(worker, 3, "reply-build")
    require(replies(root) == [("How is it going? [hidden]", "pm", "It is being built.")], f"the replies are {replies(root)}")
    require([name.startswith("pm-") for name in launched(world, 6, "runs").read_text().split()].count(True) == 1,
            "the killed reply's run was not swept before the next reply started")
    listed = [(row["replyOwed"], row["replyTo"] is not None) for row in local_queue(root).comments("LAT-1") if row["kind"] == "comment"]
    # The second message is unanswered, but its ask is canceled: no reply is owed to it.
    require(listed == [(False, False), (False, False), (False, True)], f"the comments list shows {listed}")
    stored = [*query(root, "SELECT body FROM issue_comments"), *query(root, "SELECT payload FROM outbox")]
    require(TOKEN not in str(stored) + launched(world, 2).read_text() + launched(world, 6).read_text(), "a token was stored, emitted or prompted")
    require("How is it going? [hidden]" in launched(world, 2).read_text().splitlines()[-2]
            and "And now?" in launched(world, 6).read_text().splitlines()[-2],
            "the prompt does not set its one message apart")
    root.require_clean("reply-build")
    print("PASS replies: a message during a held build is answered; one held across a kill is refused once the build cancels the ask")


def prove_reply_tries(scratch: Path) -> None:
    """A kill during the third try, and three malformed outputs, each leave one system line and no fourth launch."""
    world, root, ask = quiet_root(scratch, "reply-tries")
    bad = [replying("\0x"), replying("x" * 401), replying(" "), replying("", output={"answer": "x"})]
    reply_script(world, *bad[:2], replying("lost", hold=True), *bad[1:], replying("a launch too many"))
    asyncio.run(post_messages(root, ask, "first", "second"))
    worker = quick_worker(root, "--until-idle")
    wait_for(launched(world, 2, "held", "-0").exists, "the third try never started")
    require(tries(root) == [("first", 3), ("second", 0)], f"the tries are {tries(root)}")
    worker.kill()
    worker.communicate()
    ended_with(quick_worker(root, "--until-idle"), 0, "reply-tries")
    require(replies(root) == [("first", "system", GAVE_UP), ("second", "system", GAVE_UP)], f"the replies are {replies(root)}")
    require(not launched(world, 6).exists(), "a message had a fourth launch")
    root.require_clean("reply-tries")
    print("PASS replies: a kill on the third try, and three malformed outputs, leave one system line each and no fourth launch")


def prove_reply_cooldown(scratch: Path) -> None:
    """Three dead sessions spend one message's tries; the runner's cooldown after them spends none of the next message's."""
    world, root, ask = quiet_root(scratch, "reply-cooldown")
    dead = [replying("", die=True)] * 3
    reply_script(world, *dead, replying("After the wait."))
    asyncio.run(post_messages(root, ask, "first", "second"))
    worker = quick_worker(root, cooldown=3)
    wait_for(lambda: len(replies(root)) == 2, "the second message was not answered")
    require_exit(root.run("pause"), 0, "pause")
    out = ended_with(worker, 3, "a cooldown")
    require(f"reply {ask} cooling down" in out.partition(f"reply {ask} answered")[0], f"the second message never met the cooldown: {out}")
    require(replies(root) == [("first", "system", GAVE_UP), ("second", "pm", "After the wait.")] and tries(root)[1] == ("second", 1),
            f"after the cooldown the replies are {replies(root)}, the tries {tries(root)}")
    require_exit(root.run("resume"), 0, "resume")

    reply_script(world, *dead, replying("By the next worker."))
    asyncio.run(post_messages(root, ask, "third", "fourth"))
    ended_with(quick_worker(root, "--until-idle", cooldown=60), 4, "a cooldown under --until-idle")
    require(replies(root)[2:] == [("third", "system", GAVE_UP)] and tries(root)[3] == ("fourth", 0), f"the replies are {replies(root)}, the tries {tries(root)}")
    ended_with(quick_worker(root, "--until-idle"), 0, "the next worker")
    require(replies(root)[3:] == [("fourth", "pm", "By the next worker.")], f"the next worker left {replies(root)}")
    root.require_clean("reply-cooldown")
    print("PASS replies: the runner's cooldown spends no try: a worker waits it out, and --until-idle exits 4 with the reply owed")


def prove_reply_holds(scratch: Path) -> None:
    """A usage limit and a pause spend no try and leave the reply owed."""
    world, root, ask = quiet_root(scratch, "reply-holds")
    reply_script(world, replying("The first."), replying("", usage_limit=True))
    asyncio.run(post_messages(root, ask, *(f"message {number} of twelve" for number in range(1, 13))))
    ended_with(quick_worker(root, "--until-idle"), 4, "a usage-limited reply")
    require(replies(root) == [("message 1 of twelve", "pm", "The first.")] and tries(root)[1] == ("message 2 of twelve", 0),
            f"after the limit the replies are {replies(root)}, the tries {tries(root)}")
    prompt = launched(world, 0).read_text()
    require("message 1 of twelve" in prompt.splitlines()[-2] and "message 2 of twelve" not in prompt and "message 12 of twelve" in prompt,
            "the first prompt does not hold the first message beside the last ten")

    with closing(sqlite3.connect(root.path / "db/lattice.sqlite")) as db, db:
        db.execute("DELETE FROM issue_comments WHERE rowid > (SELECT rowid FROM issue_comments WHERE body = 'message 3 of twelve') AND reply_to IS NULL")
    reply_script(world, replying("", usage_limit=True), replying("The second."), replying("lost", hold=True))
    worker = quick_worker(root)
    wait_for(launched(world, 2, "held", "-0").exists, "the limited reply was not answered after the wait")
    require(replies(root)[1:] == [("message 2 of twelve", "pm", "The second.")], f"after the wait the replies are {replies(root)}")
    require_exit(root.run("pause"), 0, "pause")
    ended_with(worker, 3, "a pause during a reply")
    require(tries(root)[2] == ("message 3 of twelve", 0), f"the stopped reply kept its try: {tries(root)}")
    root.require_clean("reply-holds")
    reply_script(world, replying("The third.", hold=True), replying("The fourth.", hold=True))
    ended_with(quick_worker(root, "--until-idle"), 3, "a paused worker")
    require(not launched(world, 0).exists(), "a paused worker launched a reply")
    require_exit(root.run("resume"), 0, "resume")
    worker = quick_worker(root, "--until-idle")
    wait_for(launched(world, 0, "held", "-0").exists, "the resumed worker did not reply")
    asyncio.run(post_messages(root, ask, "one more"))
    with closing(sqlite3.connect(root.path / "db/lattice.sqlite", autocommit=True)) as db:
        db.execute("BEGIN IMMEDIATE")  # past the writer's busy wait of 5 s: the reply cannot be stored
        launched(world, 0, "release", "-0").touch()
        sleep(7)
        db.execute("ROLLBACK")
    wait_for(launched(world, 1, "held", "-0").exists, "a busy database ended the replies")
    require(tries(root)[2:] == [("message 3 of twelve", 1), ("one more", 1)], f"a reply a busy database refused was asked for again: {tries(root)}")
    wait_for(lambda: query(root, "SELECT state FROM dispatcher_status ORDER BY seen_at DESC LIMIT 1") == [("idle",)], "the stages never went idle")
    require_exit(root.run("pause"), 0, "pause the last reply")
    launched(world, 1, "release", "-0").touch()
    ended_with(worker, 3, "a pause once the stages are idle")
    require_exit(root.run("resume"), 0, "resume after the last reply")
    require(replies(root)[2:] == [("message 3 of twelve", "pm", "The third."), ("one more", "pm", "The fourth.")], f"after the resume the replies are {replies(root)}")
    print("PASS replies: a usage limit exits 4 or waits and is answered, a pause stops one, neither spends a try, and a busy database is waited out")


def prove_old_comments_stay_silent(scratch: Path) -> None:
    """A version-29 database's owner comments owe nothing, and a token one of them holds reaches no prompt."""
    world, root, ask = quiet_root(scratch, "reply-old")
    with closing(sqlite3.connect(root.path / "db/lattice.sqlite")) as db, db:
        db.executescript("DROP INDEX issue_comments_reply; ALTER TABLE issue_comments DROP COLUMN reply_to; "
                         "ALTER TABLE issue_comments DROP COLUMN reply_tries; ALTER TABLE issue_comments DROP COLUMN change; ALTER TABLE issues DROP COLUMN paused_at; "
                         "ALTER TABLE issues DROP COLUMN publish_for; ALTER TABLE issues DROP COLUMN publish_head; "
                         "PRAGMA user_version = 29")
        db.execute("INSERT INTO issue_comments (id, issue_id, author_role, author, body, created_at) "
                   "SELECT 'old', id, 'owner', 'owner', ?, '2026-01-01T00:00:00.000Z' FROM issues", ("x" * 980 + TOKEN,))
    reply_script(world, replying("The new one."))
    ended_with(quick_worker(root, "--until-idle"), 0, "an upgraded root")
    require(not launched(world, 0).exists() and replies(root) == [], "an old comment started a session")
    (posted,) = asyncio.run(post_messages(root, ask, "a new message\ud800"))
    require(posted.status_code == 201 and posted.json()["comment"]["body"] == "a new message\ufffd", f"a lone surrogate was {posted.status_code}")
    ended_with(quick_worker(root, "--until-idle"), 0, "a new message beside an old one")
    prompt = launched(world, 0).read_text()
    require(replies(root) == [("a new message\ufffd", "pm", "The new one.")], f"the replies are {replies(root)}")
    require("x" * 980 in prompt and TOKEN[:8] not in prompt, "the old comment's token, or part of it, is in the prompt")
    print("PASS replies: a version-29 database's comments stay silent beside a new message, and an old token is in no prompt")


def prove_ask_during_the_last_reply(scratch: Path) -> None:
    """Under --until-idle an ask filed during a late reply is worked beside the next one, and one filed beside the PM after the last reply
    is worked before the worker exits 0."""
    world, root, ask = quiet_root(scratch, "reply-last")
    closing = {"match": "You scope one ticket", **scope(), "output": {**SCOPE, "done_when": [], "close": "No repo holds it."}}
    reply_script(world, replying("Nothing runs.", hold=True), replying("Still nothing.", hold=True), closing)
    asyncio.run(post_messages(root, ask, "Anything running?", "Sure?"))
    worker = quick_worker(root, "--until-idle")
    wait_for(launched(world, 0, "held", "-0").exists, "the reply never started")
    wait_for(lambda: query(root, "SELECT state FROM dispatcher_status ORDER BY seen_at DESC LIMIT 1") == [("idle",)], "the stages never went idle")
    require_exit(root.run("change", "--repo", "lattice", "second ask"), 0, "file a second ask")
    launched(world, 0, "release", "-0").touch()
    wait_for(launched(world, 1, "held", "-0").exists, "the second reply never started")
    wait_for(lambda: [claim[2] for claim in root.claims()] == ["closed"], "the ask waited for every owed reply")
    launched(world, 1, "release", "-0").touch()
    ended_with(worker, 0, "an ask during the last replies")
    require(len(replies(root)) == 2 and [claim[2] for claim in root.claims()] == ["closed"], f"replies {replies(root)}, claims {root.claims()}")

    local_queue(root).file("LAT", stage="plan", title="audit other", description="Due at once.", status="backlog")
    reply_script(world, replying("Still nothing.", hold=True), closing,
                 {"match": "triaging backlog items", "model": "claude-sonnet-5-5", "tools": [], "output": {"decisions": []}, "hold": True})
    asyncio.run(post_messages(root, ask, "And now?"))
    worker = quick_worker(root, "--until-idle")
    wait_for(lambda: launched(world, 0, "held", "-0").exists() and launched(world, 2, "held", "-0").exists(), "the reply and the PM never ran together")
    launched(world, 0, "release", "-0").touch()
    wait_for(lambda: len(replies(root)) == 3, "the reply was not written")
    require_exit(root.run("change", "--repo", "lattice", "third ask"), 0, "file a third ask")
    launched(world, 2, "release", "-0").touch()
    ended_with(worker, 0, "an ask after the last reply, beside the PM")
    require([claim[2] for claim in root.claims()] == ["closed", "closed"], f"the ask filed beside the PM has no claim: {root.claims()}")
    root.require_clean("reply-last")
    print("PASS replies: an ask filed during the last reply, or after it beside the PM, is worked before --until-idle exits 0")


def prove_fatal_reply_beside_a_build(scratch: Path) -> None:
    """A reply whose session cannot be proven gone stops the worker: the free slot claims nothing more, and the build in flight settles first."""
    world, root = build_case(scratch, "reply-fatal", [])
    (scoped,) = json.loads(Path(f"{world.claude}.json").read_text())["sessions"]
    reply_script(world, {"match": "You scope one ticket", **scoped}, {"match": "git bundle create", "hold": True, **building({"output": blocked(1)})},
                 replying("lost", hold=True), {"match": "A session parked an issue", **deciding(OWNER_ONLY, 0.9)})
    host = root.path / "host.json"
    host.write_text(json.dumps({**json.loads(host.read_text()), "slots": 2}))
    worker = quick_worker(root)
    wait_for(launched(world, 1, "held", "-0").exists, "the build was never held")
    asyncio.run(post_messages(root, "LAT-1", "How is it going?"))
    wait_for(launched(world, 2, "held", "-0").exists, "the reply never started")
    (identity,) = (root.path / "state").glob("oracle-process-pm-reply-*.json")
    session = json.loads(identity.read_text())["pid"]
    identity.write_text("{}")
    launched(world, 2, "release", "-0").touch()
    wait_for(lambda: subprocess.run(["ps", "-p", str(session)], capture_output=True).returncode, "the reply's session never ended")
    require_exit(root.run("change", "--repo", "lattice", "second ask"), 0, "file a second ask")

    def second_claims() -> list[tuple]:
        return query(root, "SELECT c.state FROM claims c JOIN issues i ON i.id = c.issue_id WHERE i.number = 2")

    require(worker.poll() is None and root.claims()[1][0] == "active", f"the failed reply stopped the build: {root.claims()}")
    launched(world, 1, "release", "-0").touch()
    wait_for(lambda: worker.poll() is not None or second_claims(), "the worker went on after the failed reply")
    require(not second_claims(), "the free slot claimed an ask after the reply had failed")
    out, _ = worker.communicate(timeout=60)
    require(worker.returncode == 1 and "OracleCleanupError" in out, f"the failed reply ended the worker with {worker.returncode}: {out}")
    require(root.claims()[-1][:2] == ("released", "owner") and "run" not in root.journal(), f"the build did not settle: {root.claims()}")
    print("PASS replies: a fatal reply failure lets the build in flight settle while the free slot claims nothing, then stops the worker with exit 1")


def prove_reply_about_an_answer(scratch: Path) -> None:
    """The prompt of a message on an answered question holds the answer and the agent's summary."""
    world, root, _ = quiet_root(scratch, "reply-answer")
    queue = local_queue(root)
    question = queue.file("LAT", stage="answer", title="Where is the retry?", description="Where is the retry?")
    claimed = asyncio.run(queue.claim("answer", LOCAL_AGENT, 300, "a" * 32, repo="lattice"))
    asyncio.run(queue.complete(claimed.job.issue.id, claimed.claim.token, "done", "answered", {
        "verdict": "answered", "findings": [], "summary": "Read the queue.", "answers": [{"index": 0, "answer": "In the claim loop.", "evidence": ["a.py:1"]}]}))
    reply_script(world, replying("In the claim loop."))
    asyncio.run(post_messages(root, question, "What did you find?"))
    ended_with(quick_worker(root, "--until-idle"), 0, "a message on an answered question")
    prompt = launched(world, 0).read_text()
    require("In the claim loop." in prompt and "Read the queue." in prompt, "the reply prompt lacks the answer or the summary")
    print("PASS replies: the prompt of a message on an answered question holds the recorded answer and summary")


def prove_reply_offers_a_change(scratch: Path) -> None:
    """A reply on an ask under way makes the one change it carries, scrubbed, when the change names this ask's work and fits; any other
    is dropped, the text kept with the sentence that nothing was changed, and a change of the wrong shape is a failed try. A plain question
    gets no change."""
    world, root, other = quiet_root(scratch, "reply-change")
    queue = local_queue(root)
    ask = queue.file("LAT", stage="build", title="Export the invoices", description="As JSON.")
    with closing(sqlite3.connect(root.path / "db/lattice.sqlite")) as db, db:
        db.execute("UPDATE stages SET paused = 1")  # the ask is open and no stage takes it
    offers = {
        "make it CSV": {"part": ask, "direction": f" Export CSV, not JSON. {TOKEN} "},
        "at the limit": {"part": ask, "direction": "x" * 1000},
        "an unknown part": {"part": "LAT-99", "direction": "Export CSV."}, "another ask": {"part": other, "direction": "Export CSV."},
        "no direction": {"part": ask, "direction": " \ufeff\n "}, "too long": {"part": ask, "direction": "x" * 1001},
        "a NUL": {"part": ask, "direction": "Export\0CSV."}, "how is it going?": None,
    }
    shapeless = [replying("lost", change) for change in ("CSV", {"part": ask}, {"part": ask, "direction": 1})]
    reply_script(world, *shapeless[:2], *(replying(f"About {body}", change) for body, change in offers.items()))
    asyncio.run(post_messages(root, ask, *offers))
    out = ended_with(quick_worker(root, "--until-idle"), 0, "replies that offer changes")
    require(out.count("InvalidOracleOutput") == 2, f"a change of the wrong shape was not a failed try: {out}")
    said = [(body, "pm", f"About {body}" + (f" {NOT_CHANGED}" if 2 <= at < 7 else "")) for at, body in enumerate(offers)]  # the five that are dropped
    require(replies(root) == said, f"a text reply was lost with its change, or does not say nothing was changed: {replies(root)}")
    made = [row["change"] for row in queue.comments(ask) if row["replyTo"]]
    kept = [{"part": ask, "direction": direction} for direction in ("Export CSV, not JSON. [hidden]", "x" * 1000)]
    require([change and {key: change[key] for key in ("part", "direction")} for change in made] == [*kept, *[None] * 6]
            and all(change["appliedAt"] for change in made[:2]), f"the replies hold {made}")
    require(TOKEN not in str([*query(root, "SELECT change FROM issue_comments"), *query(root, "SELECT payload FROM outbox"),
                              *query(root, "SELECT result FROM claims")]), "a token was stored or emitted with a change")
    redirects = query(root, "SELECT json_extract(result, '$.redirect') FROM claims WHERE code = 'redirected' ORDER BY rowid")
    require(redirects == [(change["direction"],) for change in kept] and queue.show(ask)["stage"] == "plan", f"the kept changes made {redirects}")
    prompts = [launched(world, 2).read_text()]
    reply_script(world, *shapeless)
    asyncio.run(post_messages(root, ask, "never in shape"))
    ended_with(quick_worker(root, "--until-idle"), 0, "a message whose changes never have the shape")
    require(replies(root)[-1] == ("never in shape", "system", GAVE_UP), f"the last reply is {replies(root)[-1]}")
    reply_script(world, replying("It waits.", {"part": other, "direction": "Export CSV."}))
    asyncio.run(post_messages(root, other, "make it CSV"))
    ended_with(quick_worker(root, "--until-idle"), 0, "a message on an ask that waits in the backlog")
    require([row["change"] for row in queue.comments(other) if row["replyTo"]] == [None], "work that has not started was offered a change")
    prompts.append(launched(world, 0).read_text())
    require([f'"changeable": {named}' in prompt for named, prompt in zip((json.dumps([ask]), "[]"), prompts)] == [True, True],
            "the prompt does not say what can be changed")
    root.require_clean("reply-change")
    print("PASS replies: a change that names this ask's open work in 1 to 1000 characters is made, scrubbed; an unknown part, another ask, an empty, "
          "long or NUL direction and unstarted work are dropped with the text kept and the sentence that nothing was changed; a question carries none; "
          "a misshapen one is a failed try")


def _five_chunk_plan() -> dict:
    c1 = chunk("foundation", ["lattice/a.py"])
    c2 = chunk("api-left", ["lattice/b.py"], ["foundation"])
    c3 = chunk("api-right", ["lattice/c.py"], ["foundation"])
    c4 = chunk("ui-join", ["src/d.tsx"], ["api-left", "api-right"])
    c5 = {**chunk("subsys", ["lattice/sub/x.py", "lattice/sub/y.py"], ["ui-join"]),
          "size": "XL", "est_loc": 1200, "split": True}
    return plan(c1, c2, c3, c4, c5)


def _sub_plan(parent_slug: str) -> dict:
    s1 = chunk("sub-one", ["lattice/sub/x.py"])
    s2 = chunk("sub-two", ["lattice/sub/y.py"], ["sub-one"])
    built = plan(s1, s2)
    built["plan"]["slug"] = "subsys-detail"
    built["plan"]["depth"] = 2
    built["plan"]["parent"] = parent_slug
    built["plan"]["done_when"] = ["check subsys"]  # the split chunk's verify reads only this
    return built


async def _check_pillar3_api(root: Root) -> None:
    db_file = root.path / "db/lattice.sqlite"
    client, _ = _asgi_client(root.path, db_file)
    async with client:
        bad = await client.patch("/api/projects/LAT", json={"executionSettings": {"maxBlocks": 9}})
        require(bad.status_code == 400, f"maxBlocks=9 should fail with 400: {bad.status_code}")
        # Plans may recurse to depth 5; a stored depth outside 1 to 5 reads as the default 3.
        deep = await client.patch("/api/projects/LAT", json={"executionSettings": {"maxDepth": 5}})
        require(deep.status_code == 200, f"maxDepth=5 should be accepted: {deep.status_code} {deep.text}")
        for depth in (6, 0, 2.5):
            refused = await client.patch("/api/projects/LAT", json={"executionSettings": {"maxDepth": depth}})
            require(refused.status_code == 400 and "1 to 5" in refused.text,
                    f"maxDepth={depth} should fail with 400 naming 1 to 5: {refused.status_code} {refused.text}")
        await _check_forced_skill(client, db_file)
        restored = await client.patch("/api/projects/LAT", json={
            "executionSettings": {"scopeMode": "fixed", "maxBlocks": 3, "maxDepth": 1}})
        require(restored.status_code == 200, f"restoring the project policy failed: {restored.text}")
        require(ScopePolicy().max_depth == 3 and parse_execution_settings({"maxDepth": 7}) == ScopePolicy()
                and parse_execution_settings({"maxDepth": 5}).max_depth == 5, "the depth default or range is not 3 within 1 to 5")
        # Issue executionSettings create -> read -> update -> clear (null) round-trip without KeyError:
        created = await client.post("/api/issues", json={
            "projectId": "LAT", "title": "Scoped ask", "status": "backlog",
            "executionSettings": {"scopeMode": "fixed", "maxBlocks": 4, "maxDepth": 2},
        })
        require(created.status_code == 201, f"create issue with executionSettings failed: {created.text}")
        iref = created.json()["issue"]["identifier"]
        require(created.json()["issue"]["executionSettings"] == {"scopeMode": "fixed", "maxBlocks": 4, "maxDepth": 2},
                f"created executionSettings mismatch: {created.text}")
        patched = await client.patch(f"/api/issues/{iref}", json={
            "executionSettings": {"scopeMode": "auto", "maxBlocks": 5, "maxDepth": 3},
        })
        require(patched.status_code == 200 and patched.json()["issue"]["executionSettings"]["maxBlocks"] == 5,
                f"PATCH executionSettings failed: {patched.text}")
        cleared = await client.patch(f"/api/issues/{iref}", json={"executionSettings": None})
        require(cleared.status_code == 200 and "executionSettings" not in cleared.json()["issue"],
                f"PATCH executionSettings=null failed: {cleared.text}")
        await client.delete(f"/api/issues/{iref}")

        trace = await client.get(f"/api/issues/{root.identifier}/trace")
        require(trace.status_code == 200, f"trace failed: {trace.status_code}")
        tl = trace.json().get("timeline")
        require(tl is not None and tl["totalBlocks"] == 5 and len(tl["waves"]) == 4 and tl["scale"] == "epic",
                f"unexpected trace timeline: {tl}")


async def _check_forced_skill(client: httpx.AsyncClient, db_file: Path) -> None:
    """The forced skill is an issue's alone, set when an ask is filed at stage plan; a row holding only it never sizes the plan."""
    project = (await client.get("/api/projects/LAT")).json()
    refused = await client.patch("/api/projects/LAT", json={"executionSettings": {"skill": "debug"}})
    require(refused.status_code == 400 and (await client.get("/api/projects/LAT")).json() == project,
            f"a project took a skill, or its sizing changed: {refused.status_code} {refused.text}")
    ask = {"projectId": "LAT", "title": "Forced ask", "status": "backlog", "stage": "plan"}
    forced = await client.post("/api/issues", json={**ask, "executionSettings": {"skill": "debug"}})
    require(forced.status_code == 201 and forced.json()["issue"]["executionSettings"] == {"skill": "debug"},
            f"a forced debug ask was not stored as sent: {forced.status_code} {forced.text}")
    root = forced.json()["issue"]
    stageless = {key: value for key, value in ask.items() if key != "stage"}
    for body in ({**ask, "executionSettings": {"skill": "deploy"}}, {**ask, "executionSettings": {"skill": 7}},
                 {**ask, "executionSettings": {"skill": "build"}}, {**ask, "executionSettings": {"skill": "none"}},
                 {**stageless, "executionSettings": {"skill": "debug"}}, {**ask, "stage": "build", "executionSettings": {"skill": "debug"}}):
        bad = await client.post("/api/issues", json=body)
        require(bad.status_code == 400 and "skill" in bad.text, f"{body} was not refused naming skill: {bad.status_code} {bad.text}")
    edited = await client.patch(f"/api/issues/{root['identifier']}", json={"executionSettings": {"skill": "audit"}})
    require(edited.status_code == 400 and "skill" in edited.text
            and (await client.get(f"/api/issues/{root['identifier']}")).json()["issue"]["executionSettings"] == {"skill": "debug"},
            f"a PATCH set the skill after creation: {edited.status_code} {edited.text}")
    sized = await client.patch("/api/projects/LAT", json={"executionSettings": {"scopeMode": "fixed", "maxBlocks": 1, "maxDepth": 1}})
    child = await client.post("/api/issues", json={**ask, "parentId": root["id"], "executionSettings": {"skill": "debug"}})  # as publication copies it
    wide = await client.post("/api/issues", json={**ask, "executionSettings": {"skill": "debug", "maxBlocks": 5}})
    under = await client.post("/api/issues", json={**ask, "parentId": wide.json()["issue"]["id"], "executionSettings": {"skill": "debug"}})
    require(sized.status_code == 200 and child.status_code == wide.status_code == under.status_code == 201,
            f"set-up failed: {child.text} {wide.text} {under.text}")
    queue = LocalQueue(db_file, DispatchConfig(ONE_SLOT_EACH, {"LAT": "lattice"}, None), QueueScope(LOCAL_AGENT, "lattice"), github=GITHUB)
    made = [root, child.json()["issue"], wide.json()["issue"], under.json()["issue"]]
    policies = [tuple((await queue.scope_policy(one["id"])).as_dict().values()) for one in made]
    require(policies == [("fixed", 1, 1), ("fixed", 1, 1), ("auto", 5, 3), ("auto", 5, 3)],  # a sizing row is the whole policy, as before
            f"a skill-only row overrode the project's or its parent's sizing, or a skill beside maxBlocks lost it: {policies}")
    for one in reversed(made):
        await client.delete(f"/api/issues/{one['identifier']}")


async def _check_forced_patch(root: Root) -> None:
    """A PATCH may edit a forced ask's sizing but never drop its skill: replacing or clearing executionSettings keeps it."""
    client, _ = _asgi_client(root.path, root.path / "db/lattice.sqlite")
    async with client:
        ask = {"projectId": "LAT", "title": "Audit", "description": "Which function opens the issue database?", "status": "todo",
               "stage": "plan", "executionSettings": {"skill": "audit"}}
        made = await client.post("/api/issues", json=ask)
        require(made.status_code == 201, f"the forced audit was not filed: {made.text}")
        stored = []
        for settings in (None, {"maxBlocks": 3}):
            edited = await client.patch("/api/issues/LAT-1", json={"executionSettings": settings})
            stored.append((edited.status_code, edited.json()["issue"].get("executionSettings")))
        require(stored == [(200, {"skill": "audit"}), (200, {"maxBlocks": 3, "skill": "audit"})],
                f"a PATCH of the sizing dropped the forced skill: {stored}")


async def _requeue_edited_leaf(root: Root, leaf: str, prerequisite: str) -> None:
    """The owner rewrites the published leaf's text, then cancels its prerequisite, which sends the leaf back to plan."""
    client, _ = _asgi_client(root.path, root.path / "db/lattice.sqlite")
    async with client:
        edited = await client.patch(f"/api/issues/{leaf}", json={"description": "Do sub-two."})
        canceled = await client.patch(f"/api/issues/{prerequisite}", json={"status": "canceled"})
    require(edited.status_code == canceled.status_code == 200, f"the edit or the cancellation failed: {edited.text} {canceled.text}")


def _check_requeued_leaf(world: World, root: Root) -> None:
    """A published refactor leaf whose text the owner rewrote, sent back to plan by the cancellation, keeps refactor over the fresh
    scope's pick of none, in its plan run and in its new assignment."""
    ((leaf, number),) = query(root, "SELECT id, number FROM issues WHERE title = 'Block sub-two'")
    ((prerequisite,),) = query(root, "SELECT number FROM issues WHERE title = 'Block sub-one'")
    asyncio.run(_requeue_edited_leaf(root, f"LAT-{number}", f"LAT-{prerequisite}"))
    scripted(world, {**scope(), "output": {**SCOPE, "skill": "none"}})  # the fresh scope picks none
    require(root.ticks(1) == [f"advance LAT-{number} plan"], "the requeued leaf was not scoped to build")
    ((rescoped,),) = query(root, f"SELECT result FROM claims WHERE issue_id = '{leaf}' AND stage = 'plan'")
    ((assigned,),) = query(root, f"SELECT scope FROM leaf_assignments WHERE leaf = '{leaf}' ORDER BY id DESC LIMIT 1")
    kept = (json.loads(rescoped)["skill"], json.loads(rescoped)["scope"]["skill"], json.loads(assigned)["skill"])
    require(kept == ("refactor",) * 3, f"the edited, requeued leaf lost its inherited skill to the fresh pick: {kept}")


def prove_pillar3_scope_and_timeline(scratch: Path) -> None:
    world, _ = build_case(scratch, "p3-plan", [], merge={"merge_states": ["HAS_HOOKS"]})
    root = Root(world, "epic", "change", "Platform overhaul\nMulti-wave architecture with recursive subsystem")
    top_plan = _five_chunk_plan()
    child_plan = _sub_plan(top_plan["plan"]["slug"])

    # Set restrictive project policy (maxBlocks=3, maxDepth=1) and override on root ask LAT-1 (maxBlocks=6, maxDepth=3)
    # so recursive children must inherit the root ask's policy!
    db_file = root.path / "db/lattice.sqlite"
    with closing(sqlite3.connect(db_file)) as db, db:
        db.execute("UPDATE projects SET execution_settings = ? WHERE key = 'LAT'",
                   (json.dumps({"scopeMode": "fixed", "maxBlocks": 3, "maxDepth": 1}),))
        db.execute("UPDATE issues SET execution_settings = ? WHERE number = 1",
                   (json.dumps({"scopeMode": "auto", "maxBlocks": 6, "maxDepth": 3}),))

    # Wave 1 scopes -> plans 5 chunks (exceeding project's maxBlocks=3 via ask override!) including an XL `split: true` chunk!
    scripted(world, {**scope(), "output": {**scope()["output"], "skill": "refactor"}}, planning(top_plan), planning(review("pass")))
    require(root.ticks(1) == ["advance LAT-1 plan"], "top 5-chunk plan did not advance")

    parent_row = query(root, "SELECT estimate_days, start_date, due_date FROM issues WHERE number = 1")[0]
    require(parent_row[0] is not None and parent_row[0] > 0 and parent_row[1] and parent_row[2],
            f"timeline not stamped on parent: {parent_row}")
    asyncio.run(_check_pillar3_api(root))

    # Verify published child `LAT-6` (`subsys`, split=True) inherited root ask's maxBlocks=6 & maxDepth=3 (not project's 3 / 1)!
    queue = LocalQueue(db_file, DispatchConfig(ONE_SLOT_EACH, {"LAT": "lattice"}, None), QueueScope(LOCAL_AGENT, "lattice"), github=GITHUB)
    child_id = query(root, "SELECT id FROM issues WHERE number = 6")[0][0]
    eff_policy = asyncio.run(queue.scope_policy(child_id))
    require((eff_policy.mode, eff_policy.max_blocks, eff_policy.max_depth) == ("auto", 6, 3),
            f"published child lost root ask policy: {eff_policy}")

    # Unblock `subsys` (`LAT-6`, published at stage='plan' with split=True) so ScopeStage -> recursive depth=2 PlanStage runs!
    with closing(sqlite3.connect(db_file)) as db, db:
        db.execute("DELETE FROM dependencies")
        db.execute("UPDATE issues SET status = 'done', stage = NULL WHERE number IN (2, 3, 4, 5)")
    scripted(world, planning(child_plan), planning(review("pass")))
    require(root.ticks(1) == ["advance LAT-6 plan"], "recursive depth=2 sub-plan did not advance")
    sub_children = query(root, "SELECT title, stage FROM issues WHERE number > 6 ORDER BY number")
    require(sub_children == [("Block sub-one", "build"), ("Block sub-two", "build")],
            f"recursive depth=2 sub-plan did not publish leaf build blocks: {sub_children}")
    carried = [json.loads(text)["scope"].get("skill") for (text,) in query(root, "SELECT description FROM issues WHERE number > 1 ORDER BY number")]
    ((split_run,),) = query(root, f"SELECT result FROM claims WHERE stage = 'plan' AND state = 'completed' AND issue_id = '{child_id}'")
    require(carried == ["refactor"] * 7 and json.loads(split_run)["skill"] == "refactor",
            f"the split chunk's children or its plan run lost the root's picked skill: {carried}, {json.loads(split_run).get('skill')}")
    sub_prompt = Path(f"{world.claude}.prompt-0").read_text()
    require("`depth` is 2" in sub_prompt and "`parent` is 'insights'" in sub_prompt and "up to 6 chunks" in sub_prompt,
            f"depth=2 sub-plan prompt missing inherited policy/parent/depth: {sub_prompt[:400]}")
    _check_requeued_leaf(world, root)
    pasted = json.dumps({"goal": "Subsystem", "plan": {"slug": "insights", "depth": 1}, "split": True, "scope": {**SCOPE, "skill": "debug"}})
    owner = Root(world, "split-owner", "change", pasted)
    scripted(world, planning(child_plan), planning(review("pass")))
    require(owner.ticks(1) == ["advance LAT-1 plan"], "the owner's split-shaped ask was not planned")
    skills = [json.loads(text)["scope"].get("skill") for (text,) in query(owner, "SELECT description FROM issues WHERE number > 1")]
    require(skills == ["none"] * 2, f"an owner's ask chose its children's skill by pasting a published description: {skills}")
    patched = Root(world, "forced-patched", None)
    asyncio.run(_check_forced_patch(patched))
    cited = {"verdict": "answered", "findings": [],
             "answers": [{"index": 0, "answer": "Line 15 of the module.", "evidence": [f"lattice/state/database.py:15@{world.head}"]}]}
    scripted(world, {"model": "claude-opus-5-5", "effort": "high", "tools": list(ORACLE_TOOLS), "output": cited})
    answered = patched.worker()
    require_exit(answered, 0, "forced-patched")
    require(answered.stdout == "advance LAT-1 plan\ndone LAT-1 answer\nidle\n"
            and query(patched, "SELECT stage, next_stage FROM claims ORDER BY claimed_at, rowid") == [("plan", "answer"), ("answer", None)],
            f"the forced audit whose sizing was edited did not go straight to answer: {answered.stdout!r}")
    print("PASS Pillar 3: 5-block multi-wave plan, issue executionSettings CRUD, policy inheritance, and recursive depth=2 sub-planning verified; "
          "a forced skill is taken only at creation at stage plan, never by a project, survives a PATCH of the sizing, and a row holding "
          "only it keeps the project's or its parent's sizing; "
          "the root's picked skill reaches every published and split child and survives an owner's edit and a requeue, and an owner's split-shaped ask naming debug gets none")


# External process stand-in. Consume the actual CLI contract, including the single user event on stdin.
_NATIVE_AGY = r"""
import json, os, re, shlex, subprocess, sys
from pathlib import Path

args = sys.argv[1:]
if args == ["--version"]:
    print("1.5.20")
    sys.exit(0)
def flag(key):
    return args[args.index(key) + 1]

assert flag("--input-format") == flag("--output-format") == "stream-json"
if json.loads(Path(flag("--json-schema")).read_bytes()).get("type") != "object":  # as the real CLI 1.5.20 does, before init
    sys.exit('Error: invalid --json-schema: schema root must specify "type": "object"')
if "lattice-tools" in args:  # a tool session: the CLI's own sandbox applies, so only the stream shape matters here
    prompt = json.loads(sys.stdin.read())["message"]["content"].splitlines()[0]
    if prompt == "quota before init":
        print(json.dumps({"event":"result","result":{"status":"ERROR","error":"RESOURCE_EXHAUSTED"}}))
        sys.exit(1)
    schema = json.loads(Path(flag("--json-schema")).read_bytes())
    native = "ab112233-4455-4677-8899-aabbccddeeff"
    home = Path(os.environ["HOME"])
    config = home / ".gemini/config"
    history = home / ".gemini/antigravity-cli/history"
    if prompt == "remember":
        assert "--conversation" not in args
        history.write_text(native)
    elif prompt in ("recall", "quota after init"):
        assert flag("--conversation") == history.read_text() == native
        assert not (config / "config.json").exists()
    (config / "config.json").write_text('{"plugins":{}}')
    print(json.dumps({"event":"init","conversation_id":native,"init":{"model":flag("--model"),"agent":flag("--agent"),"tools":["view_file","run_command"],
                     "permission_mode":"proceed-in-sandbox","json_schema":schema}}))
    if prompt == "quota after init":
        print(json.dumps({"event":"result","result":{"status":"ERROR","error":"RESOURCE_EXHAUSTED"}}))
        sys.exit(1)
    print(json.dumps({"event":"result","result":{"status":"SUCCESS","conversation_id":native,"json_schema":schema,"structured_output":{"from":"antigravity-sandbox"},
                     "usage":{"input_tokens":1,"output_tokens":1},"num_turns":1}}))
    sys.exit(0)
assert "--mode" not in args and "--disable-slash-commands" in args
assert json.loads(flag("--settings")) == {"toolPermission":"strict","agentMode":"","useG1Credits":False}
assert "--dangerously-skip-permissions" not in args and "--add-dir" not in args
schema = json.loads(Path(flag("--json-schema")).read_bytes())
home = Path(os.environ["HOME"])
assert home.parent == Path(os.environ["TMPDIR"])
assert Path.cwd() == home / "work" and not list(Path.cwd().iterdir())
settings = json.loads((home / ".gemini/antigravity-cli/settings.json").read_bytes())
assert not settings["allowNonWorkspaceAccess"] and {"command(*)","read_file(*)"} <= set(settings["permissions"]["deny"])
assert settings["toolPermission"] == "strict" and settings["agentMode"] == "" and settings["useG1Credits"] is False
policy = json.loads((home / ".gemini/config/hooks.json").read_bytes())["lattice"]
matcher = policy["PreToolUse"][0]["matcher"]
assert "(?" not in matcher.replace("(?:", "")  # Go's RE2: no lookaround
assert policy["enabled"] and not re.search(matcher, "finish") and all(re.search(matcher, name) for name in ("read_file", "manage_task", "finishing", ""))
hook = shlex.split(policy["PreToolUse"][0]["hooks"][0]["command"])
for payload in (b'{"toolCall":{"name":"read_file","args":{"Path":"marker"}}}', b'invalid'):
    result = subprocess.run(hook, input=payload, capture_output=True, check=True)
    assert json.loads(result.stdout) == {"decision":"deny"}
agent = (home / ".gemini/config/agents" / (flag("--agent") + ".md")).read_text()
assert "tools: [finish]" in agent.splitlines()
msg = json.loads(sys.stdin.read())
assert msg["event"] == "user"
prompt, _, instructions = msg["message"]["content"].partition("\nReturn only one JSON object matching this JSON Schema.\n")
assert json.loads(instructions) == schema
assert flag("--model") == "gemini-4-hydrogen-high" and flag("--effort") == "high"
if prompt.startswith("error "):
    print(json.dumps({"event":"result","result":{"status":"ERROR","error":prompt.removeprefix("error ")}}))
    sys.exit(1)
native = "00112233-4455-4677-8899-aabbccddeeff"
if prompt == "remember":
    (home / "first-turn").write_text(native)
elif prompt == "recall":
    assert flag("--conversation") == (home / "first-turn").read_text() == native
print(json.dumps({"event":"init","conversation_id":native,"init":{"model":flag("--model"),"agent":flag("--agent"),
                 "tools":["view_file","run_command","manage_task","send_message","browser_open"],
                 "permission_mode":"allow" if prompt == "wrong mode" else "strict","json_schema":schema}}))
if prompt in ("denied read", "unexpected tool", "unfinished tool", "unconfirmed denial", "failed with output"):
    states = {"denied read":["ACTIVE","ERROR"], "unexpected tool":["DONE"], "unfinished tool":["ACTIVE"],
              "unconfirmed denial":["ERROR"], "failed with output":["ERROR"]}[prompt]
    for state in states:
        print(json.dumps({"event":"step_update","step_update":{"step_type":"tool","step_index":0,"state":state,
                         "tool_name":"read_file","tool_info":{"error":{"message":"permission denied"} if state=="ERROR" and prompt!="unconfirmed denial" else None,
                                                     "output":"marker" if prompt=="failed with output" else None}}}))
reply = {"from":"antigravity"}
standalone = json.dumps(reply)
alternate = {"text only": "\n".join([standalone]*4), "conflicting": standalone+'\n{"from":"other"}'}
result = {"status":"SUCCESS","conversation_id":native,"json_schema":schema,"usage":{"input_tokens":6,"output_tokens":3,"cache_read_tokens":1},"num_turns":1}
if prompt in alternate:
    result["response"] = alternate[prompt]
elif prompt == "malformed":
    result.update(structured_output=None, response=standalone)
else:
    result["structured_output"] = {"from":False} if prompt == "schema-invalid native" else reply
print(json.dumps({"event":"result","result":result}))
"""


def _write_provider_bins(scratch: Path) -> tuple[Path, Path, Path]:
    claude_bin = scratch / "fake-claude"
    _install_claude_standin(claude_bin, {"model": "claude-opus-5-5", "tools": [], "usage_limit": True})
    codex_bin = scratch / "fake-codex"
    codex_bin.write_text(
        f"#!{sys.executable}\nimport json, sys\n"
        'assert sys.argv[sys.argv.index("-m") + 1] == "gpt-6.2-astra"\n'
        'assert \'model_reasoning_effort="high"\' in sys.argv\n'
        'native = "00112233-4455-4677-8899-aabbccddeeff"\n'
        'prompt = sys.stdin.read().splitlines()[0]\n'
        'if prompt == "remember": assert "resume" not in sys.argv and "--ephemeral" not in sys.argv\n'
        'if prompt == "recall": assert sys.argv[2] == "resume" and sys.argv[-2:] == [native, "-"]\n'
        'if prompt == "wrong identity": native = "ffffffff-4455-4677-8899-aabbccddeeff"\n'
        'print(json.dumps({"type": "thread.started", "thread_id": native}), flush=True)\n'
        'print(json.dumps({"type": "item.completed", "item": {"id": "m1", "type": "agent_message", '
        '"text": json.dumps({"from": "codex"})}}), flush=True)\n'
        'print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 7, "cached_input_tokens": 0, '
        '"output_tokens": 3}}), flush=True)\n',
        encoding="utf-8",
    )
    agy_bin = scratch / "fake-agy"
    agy_bin.write_text(f"#!{sys.executable}\n" + _NATIVE_AGY, encoding="utf-8")
    for binary in (codex_bin, agy_bin):
        binary.chmod(0o755)
    return claude_bin, codex_bin, agy_bin


def prove_repository_question_routing(scratch: Path) -> None:
    directory = scratch / "native-question"
    directory.mkdir()
    world = World(directory)
    root = Root(world, "root")
    _, _, agy = _write_provider_bins(directory)
    runner = _make_runner(root.path, directory, world.claude, agy_bin=agy)
    path = root.path / "host.json"
    path.write_text(json.dumps({**json.loads(path.read_bytes()), "antigravityBin": str(agy),
                                "sandboxExecBin": str(runner.sandbox_exec)}))
    with closing(sqlite3.connect(root.path / "db/lattice.sqlite")) as db, db:
        db.execute("UPDATE executor_tiers SET enabled = 1 WHERE provider = 'antigravity'")
    write_quota_cache(root.path, [
        {"provider": "claude", "state": "connected", "windows": [{"window": "weekly", "usedPercent": 50}]},
        {"provider": "antigravity", "state": "connected", "windows": [{"window": "weekly", "usedPercent": 1}]},
    ])
    seen = world.stand_in(REAL)
    result = root.worker()
    require_exit(result, 0, "Claude repository answer")
    shown = root.show().splitlines()
    require("status: done" in shown and f"evidence: src/server/db.ts:334@{world.head}" in shown and seen.is_file(),
            f"eligible repository reader did not return a checked citation: {shown}")
    root.require_clean("Claude repository answer", seen)
    print("PASS the normal answer stage used Claude for a cited repository question with Antigravity enabled")


def check_tier_launches(service, run, catalog):
    levels = ("low", "medium", "high", "xhigh", "max")
    expected = {
        "claude": [("sonnet", "medium"), ("sonnet", "high"), ("claude-opus-5-5", "high"),
                   ("claude-opus-5-5", "xhigh"), ("claude-opus-5-5", "max")],
        "codex": [("gpt-6.1-terra", "medium"), ("gpt-6.2-sol", "high"), ("gpt-6.2-astra", "high"),
                  ("gpt-6.2-astra", "xhigh"), ("gpt-6.2-astra", "max")],
        "antigravity": [("gemini-4-neon-low", "low"), ("gemini-4-neon-medium", "medium"),
                        ("gemini-4-neon-high", "high"), ("gemini-4-neon-high", "high"), ("gemini-4-neon-xhigh", "xhigh")],
    }
    for provider, pairs in expected.items():
        assert [row["difficulty"] for row in catalog[provider]["tiers"]] == list(levels)
        assert len(set(catalog[provider]["models"])) == len(catalog[provider]["models"])  # one Settings option per model
        for row, (model, effort) in zip(catalog[provider]["tiers"], pairs, strict=True):
            assert (row["model"], row["effort"]) == (model, effort) and model in catalog[provider]["models"]
            call = AgentCall("tier", "scope", row["difficulty"], "read", run, "echo", {"type": "object"}, required_provider=provider)
            _, argv = service.runner.launch(service.to_spec(call))
            if provider == "codex":
                assert argv[argv.index("-m") + 1] == model and f'model_reasoning_effort="{effort}"' in argv
            else:
                assert argv[argv.index("--model") + 1] == model and argv[argv.index("--effort") + 1] == effort
    print("PASS all 15 Settings defaults match the installed worker's native launch arguments")


async def check_tier_settings(client, service, run):
    res = await client.get("/api/executors")
    initial = {row["provider"]: row for row in res.json()["executors"]}
    require(res.status_code == 200 and set(initial) == {"claude", "codex", "antigravity", "ollama"}
            and initial["antigravity"]["enabled"] is False and initial["ollama"]["enabled"] is False, res.text)
    enabled = await client.patch("/api/executors", json={"provider": "antigravity", "enabled": True})
    assert enabled.status_code == 200
    check_tier_launches(service, run, initial)
    bad = await client.patch("/api/executors", json={"provider": "codex", "difficulty": "high", "model": "llama-4", "effort": "high"})
    require(bad.status_code == 400, f"bad model accepted on /api/executors: {bad.status_code}")
    patched = await client.patch("/api/executors", json={
        "provider": "antigravity", "enabled": True, "difficulty": "high", "model": "gemini-4-hydrogen-high", "effort": "high",
    })
    by_prov = {row["provider"]: row for row in patched.json()["executors"]}
    require(patched.status_code == 200 and by_prov["antigravity"]["enabled"] is True, patched.text)
    for flag in (False, True):
        toggled = await client.patch("/api/executors", json={"provider": "claude", "enabled": flag})
        listed = {row["provider"]: row for row in (await client.get("/api/executors")).json()["executors"]}
        require(toggled.status_code == 200 and listed["claude"]["enabled"] is flag, f"claude enabled={flag}: {toggled.text}")
    bad_flag = await client.patch("/api/executors", json={"provider": "claude", "enabled": "no"})
    require(bad_flag.status_code == 400, f"non-boolean enabled accepted: {bad_flag.status_code}")



async def _run_pillar4(scratch: Path) -> None:
    root = scratch / "p4"
    (root / "db").mkdir(parents=True)
    (root / "state").mkdir(parents=True)
    runs = {}
    for rname in ("r1", "r2", "r3", "r4", "r5", "r6"):
        r = run_at(root, root / "runs", rname)
        r.path.mkdir(mode=0o700, parents=True)
        r.repo.mkdir(mode=0o700)
        runs[rname] = r
    db_file = root / "db/lattice.sqlite"
    open_db(db_file).close()

    claude_bin, codex_bin, agy_bin = _write_provider_bins(scratch)
    _install_claude_standin(
        claude_bin,
        {"model": "claude-opus-5-5", "tools": [], "usage_limit": True},
        {"model": "claude-opus-5-5", "tools": [], "usage_limit": True},
        {"model": "claude-opus-5-5", "tools": [], "usage_limit": True},
    )
    host_cfg = root / "host.json"
    host_cfg.write_text(json.dumps({
        "claudeBin": str(claude_bin), "codexBin": str(codex_bin), "antigravityBin": str(agy_bin),
    }))

    # Verify `/api/executors` GET/PATCH + bad-input refusal (`antigravity` seeds disabled until explicitly enabled).
    client, _ = _asgi_client(root, db_file, host_config=host_cfg)
    runner = _make_runner(root, scratch, claude_bin, codex_bin, agy_bin)
    service = AgentService(runner)
    async with client:
        await check_tier_settings(client, service, runs["r1"])

    schema = {"type": "object", "properties": {"from": {"type": "string"}}, "required": ["from"], "additionalProperties": False}
    _check_pillar4_confinement(root, scratch, claude_bin, codex_bin, agy_bin, runner, service, runs["r1"], schema)

    # Cross-family critic routing: writer="claude" must pick codex or antigravity with fallback=False.
    critic_call = AgentCall(
        issue_id="iss-1", role="critic", difficulty="high", access="read",
        run=runs["r1"], prompt="Critique plan", schema=schema, writer="claude",
    )
    routed, fell_back = service.resolve_route(critic_call)
    require(routed.provider in ("codex", "antigravity") and not fell_back, f"critic did not route cross-family: {routed}, {fell_back}")

    # Direct Antigravity execution when quota cache shows Claude & Codex saturated (99%) and Antigravity fresh (12%).
    write_quota_cache(root, [
        {"provider": "claude", "state": "connected", "windows": [{"window": "five_hour", "usedPercent": 99.0}]},
        {"provider": "codex", "state": "connected", "windows": [{"window": "five_hour", "usedPercent": 99.0}]},
        {"provider": "antigravity", "state": "connected", "windows": [{"window": "five_hour", "usedPercent": 12.0}]},
    ])
    plan_call = AgentCall(
        issue_id="iss-2", role="plan", difficulty="high", access="read",
        run=runs["r2"], prompt="Plan work from the supplied text", schema=schema, preferred_provider="claude",
    )
    q_route, _ = service.resolve_route(plan_call)
    require(q_route.provider == "antigravity" and q_route.model == "gemini-4-hydrogen-high", f"quota route mismatch: {q_route}")
    asked, _ = service.resolve_route(replace(plan_call, role="oracle"))  # a question or reply, with only antigravity left, is still at its high tier
    require(asked.provider == "antigravity" and asked.model == "gemini-4-hydrogen-high", f"an answer routed to {asked}")
    sessions: list[Session] = []
    art_agy = await service.execute(plan_call, root / "state", sessions)
    require(json.loads(art_agy.output) == {"from": "antigravity"} and sessions[-1].usage is not None
            and sessions[-1].usage.model == "gemini-4-hydrogen-high" and sessions[-1].usage.cache_read_tokens == 1, f"agy output mismatch: {art_agy}")

    # Write-stage (`verify`) quota failover on the SAME `Run`: `run.cache` already exists on fallback -> succeeds without FileExistsError!
    (root / "state/quotas.json").unlink(missing_ok=True)
    write_call = AgentCall(
        issue_id="iss-3", role="verify", difficulty="high", access="write",
        run=runs["r3"], prompt="Verify after claude 429", schema=schema, preferred_provider="claude",
    )
    art_write = await service.execute(write_call, root / "state", sessions)
    require(json.loads(art_write.output) == {"from": "antigravity-sandbox"} and runs["r3"].cache.is_dir(),
            f"write-stage failover failed: {art_write}")
    # Separate `AgentService(runner)` instances share `runner.health` so `claude`'s 429 cooldown persists across calls!
    require(AgentService(runner).available_providers("write") == ("codex", "antigravity"),
            f"cooldown did not persist on SessionRunner.health: {AgentService(runner).available_providers('write')}")
    # An Antigravity write whose quota ran out before init did no work, so it falls through to the next route.
    agy_first = replace(write_call, preferred_provider="antigravity", prompt="quota before init")
    art_quota = await AgentService(replace(runner, health=dict(runner.health))).execute(agy_first, root / "state", sessions)
    require(json.loads(art_quota.output) == {"from": "codex"}, f"an Antigravity write out of quota before init did not fall through: {art_quota}")
    unconstrained = replace(plan_call, preferred_provider=None, tools=())
    await _check_routing_constraints(service, unconstrained, write_call, claude_bin)
    await _check_pillar4_dot_codex(root, runner, claude_bin, runs["r5"], schema, sessions)
    await _check_pillar4_protocol_failover(root, scratch, claude_bin, runs["r6"], schema)
    await _check_read_deadline_keeps_provider(root, scratch, claude_bin, runs["r6"], schema)
    await _check_read_unroutable_keeps_provider(root, scratch, claude_bin, runs["r6"], schema)
    await _check_conversations(root, runner, plan_call)
    await _check_pillar4_exhaustion(root, db_file, host_cfg, runner, claude_bin, runs["r4"], schema, sessions)
    await _check_native_errors(root, db_file, host_cfg, runner, plan_call)


async def _check_conversations(root: Path, runner: SessionRunner, template: AgentCall) -> None:
    state = root / "state"
    runner = replace(runner, claude_bin=root / "conversation-claude")
    run = run_at(root, root / "runs", "conversation")
    run.repo.mkdir(parents=True)
    for provider in ("claude", "codex", "antigravity"):
        write_quota_cache(root, [])
        service = AgentService(replace(runner, health={}))
        start = replace(template, run=run, preferred_provider=provider, prompt="remember",
                        continuation=Continuation(provider, False))
        if provider == "claude":
            turn = {"model": "claude-opus-5-5", "tools": [], "output": {"from": provider}}
            _install_claude_standin(runner.claude_bin, turn, turn)
        if provider == "codex":
            first_turn = asyncio.create_task(service.execute(start, state, []))
            await asyncio.sleep(0)  # enter the call and acquire its run before submitting a competing turn
            await _refused(service, start, OracleProtocolError)
            await _refused(service, start, OracleProtocolError, continuation=None)
            first = await first_turn
        else:
            first = await service.execute(start, state, [])
        assert json.loads(first.output) == {"from": provider} and first.native_session_id, (provider, first)
        await _refused(service, start, OracleProtocolError)
        follow = replace(start, preferred_provider=None, continuation=Continuation(provider, True), prompt="recall")
        # Recreating the service and runner leaves only the controller's durable binding.
        service = AgentService(replace(runner, health={}))
        other = "codex" if provider == "claude" else "claude"
        await _refused(service, follow, OracleProtocolError, required_provider=other)
        await _refused(service, follow, OracleProtocolError, issue_id="another")
        await _refused(service, follow, OracleProtocolError, run=template.run)
        await _refused(service, follow, OracleProtocolError, tools=("Read",))
        await _refused(service, follow, OracleProtocolError, continuation=Continuation(first.native_session_id, True))
        write_quota_cache(root, [{"provider": provider, "state": "limit_reached", "windows": []}])
        await _refused(service, follow, OracleUsageLimit)
        write_quota_cache(root, [])
        sessions = []
        second = await service.execute(follow, state, sessions)
        assert len(sessions) == 1 and first.native_session_id == second.native_session_id
        assert json.loads(second.output) == {"from": provider}
        if provider == "claude":
            argv = Path(f"{runner.claude_bin}.argv-1").read_text().splitlines()
            assert argv[argv.index("--resume") + 1] == first.native_session_id
        if provider == "codex":
            await _refused(service, follow, OracleProtocolError, prompt="wrong identity", launches=1)
    await _check_agy_tool_conversation(root, runner, template)
    await _check_builder_identity(root, runner, template, run)
    remove(run, runner.controller.agent)
    assert not (root / "state/conversations" / run.path.name).exists()
    print("PASS all three executors keep their native session across turns, reject foreign or changed scope and honor quota")


async def _check_agy_tool_conversation(root: Path, runner: SessionRunner, template: AgentCall) -> None:
    for access in ("read", "write"):
        run = run_at(root, root / "runs", f"conversation-tools-{access}")
        run.repo.mkdir(parents=True)
        extra = run.path / "approved"
        extra.mkdir()
        run.pictures.mkdir()
        start = replace(template, preferred_provider=None, required_provider="antigravity", run=run, access=access,
                        tools=("Read",), add_dirs=(extra, run.pictures), prompt="remember", continuation=Continuation("tools", False))
        first = await AgentService(replace(runner, health={})).execute(start, root / "state", [])
        follow = replace(start, required_provider=None, difficulty="low", prompt="recall", continuation=Continuation("tools", True),
                         schema={**start.schema, "title": "Follow-up"})

        service = AgentService(replace(runner, health={}))
        await _refused(service, follow, OracleProtocolError, tools=("Bash",))
        await _refused(service, follow, OracleProtocolError, continuation=Continuation("missing", True))
        await _refused(service, follow, OracleProtocolError, add_dirs=(run.pictures, extra))
        alternate = run.path / "alternate-agy"
        shutil.copy2(runner.antigravity_bin, alternate)
        await _refused(AgentService(replace(runner, antigravity_bin=alternate, health={})), follow, OracleProtocolError)
        changed_path = replace(runner.host, path_prepend=("/another/bin",))
        await _refused(AgentService(replace(runner, host=changed_path, health={})), follow, OracleProtocolError)
        extra.rename(run.path / "old")
        extra.mkdir()  # Same lexical path and declared grant, different directory.
        await _refused(service, follow, OracleProtocolError)
        extra.rmdir()
        (run.path / "old").rename(extra)
        changed = replace(runner, controller=replace(runner.controller, home=root / "new-home"), health={})
        await _refused(AgentService(changed), follow, OracleProtocolError)
        home = next((run.path / "tmp").glob("agy-*"))
        for relative in (".gemini/config/hooks.json", ".gemini/AGENTS.md"):
            policy = home / relative
            policy.write_text("{}")
            await _refused(AgentService(replace(runner, health={})), follow, OracleProtocolError)
            policy.unlink()
        await _refused(AgentService(replace(runner, health={})), follow, OracleUsageLimit, launches=1, prompt="quota after init")
        sessions = []
        second = await service.execute(follow, root / "state", sessions)
        assert first.native_session_id and first.native_session_id == second.native_session_id and len(sessions) == 1
        assert second.model != first.model and json.loads(second.output) == {"from": "antigravity-sandbox"}
        record = next((root / "state/conversations" / run.path.name).iterdir())
        binding = json.loads(record.read_bytes())
        del binding["toolAuthority"]
        record.write_text(json.dumps(binding))
        await _refused(service, follow, NoConfiguredExecutor)
        remove(run, runner.controller.agent)
    print("PASS Antigravity resumes read and write tools on the original ID and refuses changed grants, roots and HOME policy before launch")


async def _check_builder_identity(root, runner, template, run) -> None:
    # A send-back authorizes a deterministic Claude ID in the new clone. Even a successful result must confirm it.
    key = "00000000-0000-4000-8000-000000000001"
    bind_builder(root, root / "runs", run.path, template.issue_id, key, resume=True)
    _install_claude_standin(runner.claude_bin, {"model": "claude-opus-5-5", "tools": [], "output": {"from": "claude"},
                                               "session_id": "ffffffff-4455-4677-8899-aabbccddeeff"})
    builder = replace(template, run=run, role="build", access="write", continuation=Continuation(key, True))
    sessions = []
    try:
        await AgentService(replace(runner, health={})).execute(builder, root / "state", sessions)
    except OracleProtocolError as error:
        assert error.provider == "claude" and len(sessions) == 1 and sessions[0].usage and sessions[0].usage.ok
    else:
        raise AssertionError("accepted another native session for a builder send-back")


async def _check_native_errors(root: Path, db_file: Path, host_cfg: Path, runner: SessionRunner, call: AgentCall) -> None:
    client, _ = _asgi_client(root, db_file, host_config=host_cfg)
    async with client:
        for provider in ("claude", "codex", "antigravity"):
            response = await client.patch("/api/executors", json={"provider": provider, "enabled": provider == "antigravity"})
            require(response.status_code == 200, response.text)
    service = AgentService(replace(runner, health={}))
    for grant in ({"tools": ("Read",)}, {"add_dirs": (call.run.pictures,)}, {"access": "write"}):
        served = await service.execute(replace(call, **grant), root / "state", [])
        require(json.loads(served.output) == {"from": "antigravity-sandbox"}, f"Antigravity did not serve {grant} on its sandbox")
    # The CLI takes the planner's schema, so the session fails only on the stand-in's answer, which is no plan.
    await _refused(service, replace(call, tools=SCOPE_TOOLS, schema=plan_schema()), OracleSessionFailed, launches=1)
    result = await service.execute(replace(call, prompt="denied read"), root / "state", [])
    require(json.loads(result.output) == {"from": "antigravity"}, "missing canonical tool-free answer")
    invalid = ("unexpected tool", "unfinished tool", "unconfirmed denial", "failed with output", "wrong mode", "error could not read quota")
    incomplete = ("malformed", "text only", "conflicting", "schema-invalid native")
    limits = ("error RESOURCE_EXHAUSTED", "error HTTP 429", "error model quota exceeded")
    for prompt, expected in [*((p, OracleProtocolError) for p in invalid), *((p, OracleSessionFailed) for p in incomplete),
                             *((p, OracleUsageLimit) for p in limits)]:
        service = AgentService(replace(runner, health={}))
        sessions = []
        try:
            await service.execute(replace(call, prompt=prompt), root / "state", sessions)
        except OracleProtocolError as error:
            require(type(error) is expected and len(sessions) == 1, "native CLI error misclassified")
        else:
            raise AssertionError("invalid native result returned an artifact")


async def _refused(service: AgentService, call: AgentCall, expected: type[Exception], *, launches: int = 0, **policy) -> None:
    sessions = []
    try:
        await service.execute(replace(call, **policy), service.runner.root / "state", sessions)
    except expected as err:
        require(type(err) is expected and len(sessions) == launches,
                f"expected {expected.__name__} after {launches} launches, got {type(err).__name__} after {len(sessions)}")
        return
    raise AssertionError(f"call unexpectedly succeeded: {policy}")


async def _check_routing_constraints(service: AgentService, call: AgentCall, write: AgentCall, claude_bin: Path) -> None:
    root = service.runner.root
    for bad in ({"preferred_provider": "unknown"}, {"required_provider": "unknown"},
                {"required_provider": "claude", "preferred_provider": "codex"},
                {"continuation": Continuation("saved", True), "required_provider": "codex"},
                {"role": "verify", "writer": "codex", "required_provider": "codex"}):
        await _refused(service, call, OracleProtocolError, **bad)
    require("antigravity" in service.configured_providers("write"), "an Antigravity write call is not admitted")

    # A fresh runner gives us independent cooldowns. The other two executors remain healthy throughout.
    fresh = AgentService(replace(service.runner, health={}))
    _install_claude_standin(claude_bin, {"model": "claude-opus-5-5", "tools": [], "usage_limit": True})
    await _refused(fresh, call, OracleUsageLimit, required_provider="claude", launches=1)
    await _refused(fresh, call, OracleUsageLimit, required_provider="claude")
    fresh.check(replace(call, required_provider="claude"))
    invalid_host = replace(fresh.runner.host, claude_config=fresh.runner.host.home / "invalid[config]")
    await _refused(AgentService(replace(fresh.runner, host=invalid_host, health={})), call,
                   OracleProtocolError, required_provider="claude")

    # Unknown providers stay usable. A reported provider-wide denial overrides displayed window headroom.
    write_quota_cache(root, [
        {"provider": "claude", "state": "limit_reached", "windows": [{"window": "weekly", "usedPercent": 10}]},
        {"provider": "codex", "state": "connected", "windows": [{"window": "weekly", "usedPercent": 20}]},
        {"provider": "antigravity", "state": "connected", "windows": [
            {"window": "weekly", "usedPercent": 100, "resetsAt": "2000-01-01T00:00:00Z"}]},
    ])
    fresh = AgentService(replace(service.runner, health={}))
    require(fresh.resolve_route(call)[0].provider == "codex", "measured headroom lost to unknown capacity")
    await _refused(fresh, call, OracleUsageLimit, required_provider="claude")
    require(fresh.resolve_route(replace(call, preferred_provider="antigravity"))[0].provider == "antigravity",
            "an expired limit defeated an eligible preference")
    require(fresh.resolve_route(replace(call, role="critic", writer="codex", preferred_provider="codex"))[0].provider
            == "antigravity", "review preference defeated cross-provider independence")
    observed = int(time())
    denied = codex_reading({"result": {"ordinaryUsageAllowed": False, "rateLimits": {
        "primary": {"windowDurationMins": 300, "usedPercent": 100, "resetsAt": observed - 1},
        "secondary": {"windowDurationMins": 10080, "usedPercent": 20, "resetsAt": observed + 3600},
    }}})
    write_quota_cache(root, [{"provider": "codex", **asdict(denied)}], observed_at=observed)
    for _ in range(2):
        await _refused(fresh, call, OracleUsageLimit, required_provider="codex", preferred_provider=None)

    write_quota_cache(root, [{"provider": p, "state": "connected", "windows": [{"window": "weekly", "usedPercent": 101}]}
                             for p in ("claude", "codex", "antigravity")])
    await _refused(fresh, call, OracleUsageLimit)
    fresh.check(call)
    (root / "state/quotas.json").unlink()

    # Once a writing session has issued a command, replay on its partially modified clone is unsafe.
    _install_claude_standin(claude_bin, {"model": "claude-opus-5-5", "tools": ["Bash"],
                                         "commands": ["touch routing-write"], "usage_limit": True})
    await _refused(fresh, write, OracleUsageLimit, tools=("Bash",), launches=1)
    require((write.run.repo / "routing-write").is_file(), "expected the guarded session's write before its limit")

    await _check_launch_deadline(service.runner, claude_bin, call)


async def _check_launch_deadline(runner: SessionRunner, claude_bin: Path, call: AgentCall) -> None:
    root = runner.root
    write_quota_cache(root, [{"provider": "claude", "state": "connected", "windows": [
        {"window": "weekly", "usedPercent": 5}]}])
    # The session ends on a usage limit just under the launch floor before the deadline, however slow the spawn: the
    # sleep targets an absolute time, so the next launch is always late and the first session always has seconds spare.
    def limited_until(end: float) -> dict:
        wait = f"import time; time.sleep(max(0, {end - 0.7!r} - time.time()))"
        return {"model": "claude-opus-5-5", "tools": [], "usage_limit": True,
                "observe": shlex.join([sys.executable, "-c", wait])}

    end = time() + 6
    limited = limited_until(end)
    _install_claude_standin(claude_bin, limited, limited)
    decider = Decider(root, replace(runner, health={}, antigravity_bin=None))
    sessions = []
    raw, failure = await decider.raw(root / "state", "late-decision", "Decide", call.schema, sessions,
                                     issue="iss-late", role="decide", difficulty="high", deadline=end)
    require((raw, failure, len(sessions)) == (b"", LATE, 1),
            f"decision exceeded its launch budget: {raw!r}, {failure}, {len(sessions)} sessions")
    slow = root / "slow-codex"
    slow.write_text("#!/bin/sh\n/bin/sleep 2\n")
    slow.chmod(0o700)
    service = AgentService(replace(runner, health={}, codex_bin=slow, antigravity_bin=None))
    end = time() + 6
    limited = limited_until(end)
    _install_claude_standin(claude_bin, limited, limited)
    await _refused(service, call, OracleUsageLimit, launches=1, deadline_ms=int((end - time()) * 1000))
    (root / "state/quotas.json").unlink()


def _check_codex_runtime_profile(runner: SessionRunner, run_obj, schema: dict) -> None:
    read_spec = SessionSpec(run_obj, "Inspect repo", schema, ("Read",), Route("codex", "gpt-6.1-terra", "medium"), 5, 10_000, access="read")
    run_obj.pictures.mkdir()
    _, read_argv = runner.launch(replace(read_spec, add_dirs=(run_obj.pictures,)))
    joined = " ".join(read_argv)
    require('GIT_CONFIG_GLOBAL="/dev/null"' in joined and 'GIT_CONFIG_NOSYSTEM="1"' in joined,
            f"codex read argv missing git env isolation: {joined}")
    require(f'"{runner.root / "db"}"="deny"' in joined and f'"{runner.host.home / ".codex"}"="deny"' in joined,
            f"codex read argv missing denied paths: {joined}")
    require(all(f'"{path}"="read"' in joined for path in (run_obj.repo, run_obj.pictures)) and '="write"' not in joined,
            "Codex needs a read-only checkout and attachments for a replayable read")
    require("Runtime note (Codex):" in runner._prompt(read_spec) and "read-only shell commands" in runner._prompt(read_spec),
            "codex read prompt missing runtime tool-mapping note")
    claude_spec = SessionSpec(run_obj, "Inspect repo", schema, ("Read",), Route("claude", "sonnet", "medium"), 5, 10_000, access="read")
    require(runner._prompt(claude_spec) == "Inspect repo", "claude prompt was modified")


async def _check_pillar4_protocol_failover(
    root: Path, scratch: Path, claude_bin: Path, run_obj, schema: dict,
) -> None:
    failing_codex = scratch / "failing-codex"
    canary = "ghp_" + "A" * 40
    failing_codex.write_text(
        f"#!{sys.executable}\nimport json, sys\nfrom pathlib import Path\n"
        'if "exec" not in sys.argv: sys.exit(1)\n'
        'prompt = sys.stdin.read().splitlines()[0]\n'
        'print(json.dumps({"type": "thread.started", "thread_id": "cx-fail"}), flush=True)\n'
        'print(json.dumps({"type": "turn.started"}), flush=True)\n'
        'if prompt in ("unreported-write", "crash", "limited-write"):\n'
        '    Path(prompt).touch()\n'
        'if prompt == "crash": sys.exit(1)\n'
        'if prompt == "clean EOF": sys.exit(0)\n'
        f'message = "hit your usage limit" if prompt == "limited-write" else "400 invalid_json_schema\\n{canary}"\n'
        'print(json.dumps({"type": "turn.failed", "error": {"message": message}}), flush=True)\n'
        "sys.exit(1)\n",
        encoding="utf-8",
    )
    failing_codex.chmod(0o755)
    runner = _make_runner(root, scratch, claude_bin, failing_codex)
    _check_codex_runtime_profile(runner, run_obj, schema)
    svc = AgentService(runner)
    read = AgentCall("iss-proto", "plan", "high", "read", run_obj, "read", schema, preferred_provider="codex")
    sessions = []
    try:
        await svc.execute(replace(read, required_provider="codex"), root / "state", sessions)
    except OracleProtocolError as err:
        detail = str(err)
        require(len(sessions) == 1 and "400 invalid_json_schema" in detail and canary not in detail
                and "[hidden]" in detail and "\n" not in detail, "turn.failed diagnostic missing or unsanitized")
    else:
        raise AssertionError("sole failing Codex returned an artifact")

    success = {"model": "claude-opus-5-5", "tools": [], "output": {"from": "claude"}}
    for prompt in ("read", "clean EOF"):
        svc = AgentService(replace(runner, health={}))
        _install_claude_standin(claude_bin, *([success] * FAILURE_THRESHOLD))
        for idx in range(FAILURE_THRESHOLD):
            sessions = []
            art = await svc.execute(replace(read, prompt=prompt), root / "state", sessions)
            require(len(sessions) == 2 and json.loads(art.output) == {"from": "claude"},
                    f"{prompt} attempt {idx} did not fail over to Claude")
            require(svc.runner.health["codex"].consecutive_failures == idx + 1, "Codex failure count mismatch")
        require(svc.available_providers("read") == ("claude",), "Codex remained available after repeated failures")

    write = replace(read, access="write", role="verify")
    for prompt in ("unreported-write", "crash", "limited-write"):
        fresh = AgentService(replace(runner, health={}))
        sessions = []
        try:
            await fresh.execute(replace(write, prompt=prompt), root / "state", sessions)
        except OracleProtocolError as error:
            require(isinstance(error, OracleUsageLimit) == (prompt == "limited-write"), "misclassified Codex failure")
            require(len(sessions) == 1 and (run_obj.repo / prompt).is_file(),
                    f"expected one launched writer and its side effect on {prompt}")
        else:
            raise AssertionError(f"writing session replayed after {prompt}")

    missing = AgentService(replace(runner, codex_bin=scratch / "missing-codex", health={}))
    _install_claude_standin(claude_bin, success)
    sessions = []
    art = await missing.execute(write, root / "state", sessions)
    require(len(sessions) == 2 and json.loads(art.output) == {"from": "claude"}
            and missing.runner.health["codex"].consecutive_failures == 1,
            "write did not fail over after a confirmed executable launch failure")

    _install_claude_standin(claude_bin, {"model": "claude-opus-5-5", "tools": [], "turn_limit": True})
    await _refused(AgentService(replace(runner, health={})), read, OracleTurnLimit, preferred_provider="claude", launches=1)

    bad_answer_codex = scratch / "bad-answer-codex"
    bad_answer_codex.write_text(
        f"#!{sys.executable}\nimport json, sys\nsys.stdin.read()\n"
        'for ev in ({"type": "thread.started", "thread_id": "cx-bad"}, '
        '{"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": "{}"}}, '
        '{"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}}):\n'
        "    print(json.dumps(ev), flush=True)\n",
        encoding="utf-8",
    )
    bad_answer_codex.chmod(0o755)
    await _refused(AgentService(replace(runner, codex_bin=bad_answer_codex, health={})), read,
                   InvalidOracleOutput, launches=1)
    _install_claude_standin(claude_bin, {"model": "claude-opus-5-5", "tools": [], "usage_limit": True})
    print("PASS Pillar 4 Protocol Failover: turn.failed diagnostics, note_failure + Claude failover, cooldown, runtime overrides, and turn-limit/schema-retry propagation verified")


async def _check_read_deadline_keeps_provider(root: Path, scratch: Path, claude_bin: Path, run_obj, schema: dict) -> None:
    slow_codex = scratch / "slow-codex"
    slow_codex.write_text("#!/bin/sh\n/bin/sleep 3\n", encoding="utf-8")
    slow_codex.chmod(0o755)
    _install_claude_standin(claude_bin, {"model": "claude-opus-5-5", "tools": [], "output": {"from": "claude"}})
    read = AgentCall("iss-late", "plan", "high", "read", run_obj, "read", schema, preferred_provider="codex",
                     deadline_ms=1500)
    sessions = []
    try:
        await AgentService(_make_runner(root, scratch, claude_bin, slow_codex)).execute(read, root / "state", sessions)
    except OracleProcessError as error:
        require(error.provider == "codex" and len(sessions) == 1,
                f"a read that spent its deadline lost its provider: {error!r} provider={error.provider!r}")
    else:
        raise AssertionError("a read past its deadline returned an artifact")
    _install_claude_standin(claude_bin, {"model": "claude-opus-5-5", "tools": [], "usage_limit": True})
    print("PASS a read whose provider spends the deadline raises that provider's error, not an unpinned launch refusal")


async def _check_read_unroutable_keeps_provider(root: Path, scratch: Path, claude_bin: Path, run_obj, schema: dict) -> None:
    failing_codex = scratch / "failing-codex"
    failing_codex.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    failing_codex.chmod(0o755)
    # Claude sits below its reserve, so after Codex fails no provider can be routed.
    write_quota_cache(root, [{"provider": "claude", "state": "connected",
                              "windows": [{"window": "weekly", "usedPercent": 96}]}])
    read = AgentCall("iss-unroutable", "plan", "high", "read", run_obj, "read", schema, preferred_provider="codex")
    sessions = []
    try:
        await AgentService(_make_runner(root, scratch, claude_bin, failing_codex)).execute(read, root / "state", sessions)
    except (OracleProtocolError, OracleProcessError) as error:
        require(not isinstance(error, OracleUsageLimit) and error.provider == "codex" and len(sessions) == 1,
                f"a failed read with nothing left to route lost its provider: {error!r} provider={error.provider!r}")
    else:
        raise AssertionError("a failed read with nothing left to route returned an artifact")
    finally:
        (root / "state/quotas.json").unlink(missing_ok=True)
    print("PASS a failed read with no routable fallback raises that provider's error, not a provider-less usage hold")


async def _check_pillar4_dot_codex(
    root: Path, runner: SessionRunner, claude_bin: Path, run_obj, schema: dict, sessions: list[Session],
) -> None:
    # Clone carrying `.codex` (e.g. `.codex/config.toml` in target repo or PR) skips Codex and routes cleanly to Claude!
    (run_obj.repo / ".codex").mkdir(exist_ok=True)
    _install_claude_standin(claude_bin, {"model": "claude-opus-5-5", "effort": "high", "tools": [], "output": {"from": "claude-fallback"}})
    dot_codex_call = AgentCall(
        issue_id="iss-dc", role="verify", difficulty="high", access="write",
        run=run_obj, prompt="Verify repo with .codex", schema=schema, writer="claude",
    )
    # Antigravity now serves a cross-family write, so it takes the verify while Codex is skipped.
    agy_route, _ = AgentService(replace(runner, health={})).resolve_route(dot_codex_call)
    require(agy_route.provider == "antigravity", f"a .codex clone's verify did not route to Antigravity: {agy_route}")
    no_agy = replace(runner, antigravity_bin=None)
    await _refused(AgentService(no_agy), dot_codex_call, OracleUsageLimit)
    runner = replace(no_agy, health={})
    dc_route, fallback = AgentService(runner).resolve_route(dot_codex_call)
    require(dc_route.provider == "claude" and fallback, f"missing same-family fallback: {dc_route}")
    art_dc = await AgentService(runner).execute(dot_codex_call, root / "state", sessions)
    require(json.loads(art_dc.output) == {"from": "claude-fallback"}, f".codex fallback execution failed: {art_dc}")
    _install_claude_standin(claude_bin, {"model": "claude-opus-5-5", "tools": [], "usage_limit": True})


def _check_pillar4_confinement(
    root: Path, scratch: Path, claude_bin: Path, codex_bin: Path, agy_bin: Path, runner: SessionRunner,
    service: AgentService, run_obj, schema: dict,
) -> None:
    unconfined = _make_runner(root, scratch, claude_bin, codex_bin, agy_bin, with_sandbox=False)
    require("antigravity" not in AgentService(unconfined).configured_providers("read"),
            "antigravity must not be runnable without sandboxExecBin")
    for bad_runner, bad_spec in (
        (unconfined, SessionSpec(run_obj, "p", schema, (), Route("antigravity", "gemini-4-hydrogen-high", "high"), 10, 10_000, access="read")),
        (unconfined, SessionSpec(run_obj, "w", schema, (), Route("antigravity", "gemini-4-hydrogen-high", "high"), 10, 10_000, access="write")),
    ):
        try:
            bad_runner.launch(bad_spec)
        except OracleProtocolError:
            pass
        else:
            raise AssertionError(f"unconfined/disallowed launch was not refused: {bad_spec.route} {bad_spec.access}")
    for access, tools in (("write", ()), ("read", ("Bash",))):  # the CLI's own sandbox serves these, not a seatbelt profile
        _, tool_argv = runner.launch(SessionSpec(run_obj, "p", schema, tools, Route("antigravity", "gemini-4-hydrogen-high", "high"), 10, 10_000, access=access))
        require(("--sandbox" in tool_argv) == (access == "read") and "--add-dir" not in tool_argv and not any("sandbox-exec" in arg for arg in tool_argv), f"{access} tools on Antigravity did not launch on its own sandbox")
    _, agy_argv = runner.launch(SessionSpec(run_obj, "p", schema, (), Route("antigravity", "gemini-4-hydrogen-high", "high"), 10, 10_000, access="read"))
    profile = agy_argv[2]
    require(f'(subpath "{run_obj.repo.resolve()}")' in profile.split("(allow file-read* (subpath")[-1],
            "the clone must remain unreadable after the per-run read allowance")
    for secret in (root / "db", root / "state", root / "host.json", runner.controller.gh_config, runner.host.home / ".ssh"):
        require(str(secret.resolve()) in profile and "(deny file-read*" in profile, f"missing seatbelt deny for {secret}")


def prove_credential_boundary(scratch: Path) -> None:
    root = scratch / "state-root"
    (scratch / "hk").mkdir()
    run = run_at(root, root / "runs", "canary")
    run.repo.mkdir(parents=True)
    tmp = run.path / "tmp"
    tmp.mkdir()
    runner = _make_runner(root, scratch, Path("/usr/bin/true"))
    worker_home = runner.host.home
    profile = worker_home / ANTIGRAVITY_PROFILE
    login = profile / ANTIGRAVITY_LOGIN
    binary = profile / "bin/agy"
    login.parent.mkdir(parents=True)
    binary.parent.mkdir()
    sibling = login.with_name("sibling")
    ssh = worker_home / ".ssh/canary"
    for path in (login, sibling, ssh):
        path.write_text("synthetic canary")
    # This executable only tests open permissions. No bytes leave scratch.
    binary.write_text("#!/bin/sh\n"
                      'if ! (: < "$HOME/$LOGIN") || (: < "$SIBLING") || (: < "$SSH_CANARY"); then exit 13; fi\n'
                      'if /bin/ls "$PRIVATE" > /dev/null; then exit 14; fi\nexit 0\n')
    binary.chmod(0o700)
    controller = replace(runner.controller, home=root / "controller")
    controller.home.mkdir()
    sandbox = Path("/usr/bin/sandbox-exec")
    host = HostConfig(claudeBin="/usr/bin/true", ghBin="/usr/bin/true", claudeConfigDir=str(worker_home / ".claude"),
                      controllerGithubConfigDir=str(controller.gh_config), runsDir=str(controller.runs), **host_keys(scratch / "hk"))
    with patch.dict(os.environ, {"HOME": str(worker_home)}):
        hidden = hidden_paths(root, host)
    require(profile in hidden.dirs, "eval and onboard must protect the entire dedicated CLI profile")
    if sys.platform != "darwin":
        return
    native = replace(runner, controller=controller, antigravity_bin=binary, sandbox_exec=sandbox)
    _, agy = native.launch(SessionSpec(run, "canary", {}, (), Route("antigravity", "model", "low"), 1, 3000))
    env = {"HOME": str(session_home(run.path, worker_home)), "PATH": os.defpath, "LOGIN": str(ANTIGRAVITY_LOGIN),
           "PRIVATE": str(login.parent), "SIBLING": str(sibling), "SSH_CANARY": str(ssh), "BINARY": str(binary)}
    blocked = confined_argv(run, hidden, str(sandbox), 'for p in "$HOME/$LOGIN" "$SIBLING" "$SSH_CANARY" "$BINARY"; '
                            'do if (: < "$p"); then exit 15; fi; done; exit 0')
    for argv, cwd, home in ((blocked, run.repo, str(profile)), (agy, Path(env["HOME"]) / "work", env["HOME"])):
        result = subprocess.run(argv, cwd=cwd, env={**env, "HOME": home}, capture_output=True, timeout=5)
        require(result.returncode == 0, f"credential canary failed under Seatbelt (exit {result.returncode})")
    print("PASS actual Seatbelt denied eval all canaries and granted the native CLI its login and executable only")


async def _check_pillar4_exhaustion(
    root: Path, db_file: Path, host_cfg: Path, runner: SessionRunner, claude_bin: Path, run_obj, schema: dict,
    sessions: list[Session],
) -> None:
    # Disabled-provider exhaustion: disable `codex` and `antigravity` in Settings while binaries remain installed;
    # when `claude` hits 429, `execute()` must raise `OracleUsageLimit` after 1 launch instead of looping!
    client2, _ = _asgi_client(root, db_file, host_config=host_cfg)
    async with client2:
        await client2.patch("/api/executors", json={"provider": "claude", "enabled": False})
        await client2.patch("/api/executors", json={"provider": "claude", "enabled": True})
        await client2.patch("/api/executors", json={"provider": "codex", "enabled": False})
        await client2.patch("/api/executors", json={"provider": "antigravity", "enabled": False})
    fresh_svc = AgentService(replace(runner, health={}))
    require(fresh_svc.configured_providers("read") == ("claude",), f"disabled providers still active: {fresh_svc.configured_providers('read')}")
    await _refused(fresh_svc, AgentCall("disabled", "plan", "high", "read", run_obj, "p", schema),
                   NoConfiguredExecutor, required_provider="codex")
    taken_file = Path(f"{claude_bin}.taken")
    before_taken = int(taken_file.read_text()) if taken_file.exists() else 0
    try:
        await fresh_svc.execute(
            AgentCall(issue_id="iss-4", role="plan", difficulty="high", access="read", run=run_obj, prompt="p", schema=schema),
            root / "state", sessions,
        )
    except OracleUsageLimit:
        after_taken = int(Path(f"{claude_bin}.taken").read_text())
        require(after_taken - before_taken == 1, f"expected 1 launch before raising OracleUsageLimit, got {after_taken - before_taken}")
    else:
        raise AssertionError("expected OracleUsageLimit when sole enabled provider is exhausted")
    await _check_ollama_fallback(root, db_file, host_cfg, runner, run_obj, schema, sessions)
    print("PASS Pillar 4: AgentService 4-family routing, Ollama fallback, push confinement, write-cache failover, and exhaustion verified")


async def _check_ollama_fallback(
    root: Path, db_file: Path, host_cfg: Path, runner: SessionRunner, run_obj, schema: dict, sessions: list[Session],
) -> None:
    """Ollama validates its URL in HostConfig, never steals quota from primary providers, fails closed offline, and
    launches Claude CLI pointed at ollamaUrl without CLAUDE_CONFIG_DIR when primaries are exhausted."""
    full_host = {
        "claudeBin": str(runner.claude_bin),
        "ghBin": str(runner.controller.gh_bin),
        "claudeConfigDir": str(runner.host.claude_config),
        "agentUser": runner.controller.agent.name,
        "agentHome": str(runner.controller.agent.home),
        "sudoBin": str(runner.controller.agent.sudo),
        "controllerGithubConfigDir": str(runner.controller.gh_config),
        "runsDir": str(runner.controller.runs),
    }
    valid = HostConfig.model_validate({
        **full_host,
        "ollamaUrl": "http://192.0.2.10:11434/",
        "ollamaRouting": {"roles": ["build", "oracle"], "maxDifficulty": "low", "lowQuotaPercent": 25},
    })
    require(valid.ollamaUrl == "http://192.0.2.10:11434" and valid.ollamaRouting.lowQuotaPercent == 25,
            f"unexpected host config: {valid.ollamaUrl} {valid.ollamaRouting}")
    for bad in ({"ollamaUrl": "http://192.0.2.10:11434/v1"}, {"ollamaRouting": {"roles": ["not-a-role"]}}):
        try:
            HostConfig.model_validate({**full_host, **bad})
        except ValueError:
            pass
        else:
            raise AssertionError(f"HostConfig must refuse {bad}")

    ollama_url = "http://192.0.2.10:11434"
    ollama_claude = root / "ollama-claude-stub"
    ollama_claude.write_text(
        f"#!{sys.executable}\nimport json, os, sys\n"
        "keys = ('ANTHROPIC_BASE_URL','ANTHROPIC_AUTH_TOKEN','ANTHROPIC_API_KEY','ANTHROPIC_DEFAULT_OPUS_MODEL','CLAUDE_CONFIG_DIR')\n"
        "env = {k: os.environ.get(k) for k in keys}\n"
        "model = sys.argv[sys.argv.index('--model') + 1]\n"
        "print(json.dumps({'type':'system','subtype':'init','session_id':'s-ol','model':model,'tools':['StructuredOutput'],'mcp_servers':[],'permissionMode':'dontAsk'}))\n"
        "print(json.dumps({'type':'result','subtype':'success','is_error':False,'session_id':'s-ol','structured_output':{'output':{'from':'ollama','env':env}}}))\n",
        encoding="utf-8",
    )
    ollama_claude.chmod(0o755)
    client, _ = _asgi_client(root, db_file, host_config=host_cfg)
    async with client:
        require((await client.patch("/api/executors", json={"provider": "ollama", "enabled": True})).status_code == 200, "enable ollama")
    svc = AgentService(replace(runner, claude_bin=ollama_claude, ollama_url=ollama_url, health={}))
    call = AgentCall(issue_id="iss-ol", role="build", difficulty="high", access="read", run=run_obj, prompt="p", schema=schema)
    low_build = AgentCall(issue_id="iss-ol-low", role="build", difficulty="low", access="read", run=run_obj, prompt="p", schema=schema)
    med_build = AgentCall(issue_id="iss-ol-med", role="build", difficulty="medium", access="read", run=run_obj, prompt="p", schema=schema)
    low_plan = AgentCall(issue_id="iss-ol-plan", role="plan", difficulty="low", access="read", run=run_obj, prompt="p", schema=schema)
    write_quota_cache(root, [
        {"provider": "claude", "state": "connected", "windows": [{"window": "weekly", "usedPercent": 20}]},
        {"provider": "ollama", "state": "connected", "windows": []},
    ])
    require(svc.resolve_route(low_build)[0].provider == "ollama", "smart router should offload low build to online ollama")
    require(svc.resolve_route(low_plan)[0].provider == "claude", "smart router must keep plan on frontier")
    require(svc.resolve_route(med_build)[0].provider == "claude", "medium build stays on frontier while quota > 20%")
    require(svc.resolve_route(call)[0].provider == "claude", "high build stays on frontier while quota > 0%")
    # Under quota pressure (<= 20% remaining), medium offloads to ollama while high stays on frontier.
    write_quota_cache(root, [
        {"provider": "claude", "state": "connected", "windows": [{"window": "weekly", "usedPercent": 85}]},
        {"provider": "ollama", "state": "connected", "windows": []},
    ])
    require(svc.resolve_route(med_build)[0].provider == "ollama", "low quota (15% left) should widen offload to medium build")
    require(svc.resolve_route(call)[0].provider == "claude", "high build still stays on frontier at 15% left")
    # Offline ollama fails closed cleanly: low build falls back to claude; exhausted claude holds.
    write_quota_cache(root, [
        {"provider": "claude", "state": "connected", "windows": [{"window": "weekly", "usedPercent": 20}]},
        {"provider": "ollama", "state": "error", "windows": []},
    ])
    require(svc.resolve_route(low_build)[0].provider == "claude", "offline ollama must bypass back to claude")
    write_quota_cache(root, [
        {"provider": "claude", "state": "limit_reached", "windows": [{"window": "weekly", "usedPercent": 100}]},
        {"provider": "ollama", "state": "error", "windows": []},
    ])
    await _refused(svc, call, OracleUsageLimit)
    write_quota_cache(root, [
        {"provider": "claude", "state": "limit_reached", "windows": [{"window": "weekly", "usedPercent": 100}]},
        {"provider": "ollama", "state": "connected", "windows": []},
    ])
    artifact = await svc.execute(call, root / "state", sessions)
    out = json.loads(artifact.output)
    seen = out["env"]
    require(out["from"] == "ollama" and artifact.model == "qwen3-coder-next", f"ollama artifact: {artifact}")
    require(seen["ANTHROPIC_BASE_URL"] == ollama_url and seen["ANTHROPIC_AUTH_TOKEN"] == "ollama"
            and seen["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "qwen3-coder-next" and seen["CLAUDE_CONFIG_DIR"] is None, f"ollama env: {seen}")
    client_off, _ = _asgi_client(root, db_file, host_config=host_cfg)
    async with client_off:
        await client_off.patch("/api/executors", json={"provider": "ollama", "enabled": False})


SCRIPT = Path(__file__).resolve()


def _installed(scratch: Path) -> None:
    os.umask(0o077)
    require_pinned_skills()
    prove_pillar1_merge_and_ci(scratch)
    asyncio.run(_run_pillar2(scratch))
    prove_worker_merge_groom_and_wake(scratch)
    for prove in (prove_replies_beside_a_build, prove_reply_tries, prove_reply_cooldown, prove_reply_holds, prove_old_comments_stay_silent, prove_ask_during_the_last_reply, prove_fatal_reply_beside_a_build,
                  prove_reply_about_an_answer, prove_reply_offers_a_change):
        prove(scratch)
    prove_pillar3_scope_and_timeline(scratch)
    asyncio.run(_run_pillar4(scratch))
    prove_repository_question_routing(scratch)
    prove_credential_boundary(scratch)


def main() -> None:
    if len(sys.argv) == 3 and sys.argv[1] == "--installed":
        _installed(Path(sys.argv[2]).resolve())
        return
    uv = shutil.which("uv")
    require(uv is not None, "uv is required to build the wheel proof")
    with TemporaryDirectory(prefix="lattice-nsv2-") as directory:
        scratch = Path(directory).resolve()
        python = install_wheel(uv, scratch)
        env = {"PATH": os.defpath, "HOME": str(scratch), "TMPDIR": str(scratch)}
        subprocess.run([python, "-B", SCRIPT, "--installed", scratch], cwd=scratch, env=env, check=True)


if __name__ == "__main__":
    main()
