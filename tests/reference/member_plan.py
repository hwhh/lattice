"""A plan over a project of two members binds each build leaf to its member's origin, and a split child's own plan binds its leaves.
Through the real LocalQueue, dispatcher step, ScopeStage and PlanStage over a project of members a and b (and docs, which cannot
deliver), with the claude stand-in scoping, planning and reviewing and the real plan-check. A scope that says no plan still goes to
the planner, unless it parks with a question for the owner. Settling the plan binds each build child to its member's origin, binds no split child (whose repo names no member) and
records leaf_provenance for all three; the split child's own plan finds its filing there and binds its leaves; a leaf's goal is its
member's at that member's commit, in for_stage and human_receipts, and still after member key b is renamed. A chunk naming a non-member,
an undeliverable member or no repo is refused naming the chunk with nothing published, and so is a split child's plan whose filing
row is gone, with no child, edge or completed claim left. A database migrated from version 26 keeps a bound in-flight leaf's filing
and the leaf goes on to merge. Faked: the claude and gh binaries."""

import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
from shutil import which
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

import lattice
from lattice.stages.consult import OWNER_ONLY
from http_oracle import require
from member_citations import Pair
from sqlite_migration import historical
from support.plan_world import chunk, plan, review
from support.project_http import install_wheel
from support.worker_world import GITHUB, git
from worker_scope import SCOPE, SCOPE_MODEL

from lattice.localqueue.queue import LOCAL_AGENT, ONE_SLOT_EACH, LocalQueue
from lattice.stages.plan import PlanStage, plan_path, plan_schema
from lattice.stages.readonly import ReadOnlySession, member_targets
from lattice.stages.scope import ScopeStage
from lattice.state.assignments import NativeCompletion, human_receipts, published_origin
from lattice.state.database import open_db
from lattice.state.executors import write_quota_cache
from lattice.state.queue import DispatchConfig, QueueScope
from lattice.state.result_json import MAX_RESULT_BYTES, result_size
from lattice.state.trace_story import plan_summary
from lattice.worker.scope import SCOPE_TOOLS, scope_transport_schema

LOOK = 'if [ -e docs/.git ]; then echo "docs head $(git -C docs rev-parse HEAD)"; else echo "docs none"; fi > %s'  # a launch's record of read-only docs
NOBODY = "none"  # what a split chunk names: the schema wants a repo, but a split chunk is planned again and is bound to none


class Trio(Pair):
    """Members a and b, which deliver, and docs, which cannot (it names no install, so nothing can be built there)."""

    def __init__(self, scratch):
        super().__init__(scratch)
        self.members = {"a": self.primary, "b": self.other}
        docs = {"local": self.docs, "baseBranch": "main"}
        self.trio = self.project("trio", "TRI", {"a": self.member(self.primary), "b": self.member(self.other), "docs": docs})
        self.config = DispatchConfig(ONE_SLOT_EACH, {"LAT": "lattice"}, "lattice")
        self.queue = self.queue_of(self.members)
        targets, read_only = member_targets(self.trio, goal=True)
        session = lambda role, schema, tools=SCOPE_TOOLS: ReadOnlySession(  # noqa: E731
            root=self.root.path, controller=self.controller, runner=self.runner, targets=targets, role=role, difficulty="high",
            tools=tools, schema=schema, read_only=read_only)
        planner = PlanStage(session("plan", plan_schema()), plan_path(self.controller))
        self.scoper = ScopeStage(session("scope", scope_transport_schema()), "protocol", planner, "trio")

    def queue_of(self, members):
        return LocalQueue(self.database, self.config, QueueScope(LOCAL_AGENT, "lattice"), members=members)

    def sessions(self, *outputs, observe=None):
        """The next launches answer with these outputs in order (scope, planner and critic all route to the high tier). `observe` maps
        a launch's number to the file in which it records whether read-only docs is checked out beside a and b, and at which commit."""
        Path(f"{self.world.claude}.taken").unlink(missing_ok=True)
        entries = [{"model": SCOPE_MODEL, "effort": "high", "tools": list(SCOPE_TOOLS), "output": output,
                    **({"observe": LOOK % observe[number]} if number in (observe or {}) else {})} for number, output in enumerate(outputs)]
        decider = {"model": "claude-sonnet-5-5", "effort": "medium", "tools": [],  # a stop that asks a question is decided before it parks
                   "output": {"option": OWNER_ONLY, "confidence": 0.9, "reason": "only the owner can settle it"}}
        Path(f"{self.world.claude}.json").write_text(json.dumps({"sessions": [*entries, decider]}))

    def title(self, identifier):
        return self.queue.show(identifier)["title"]

    def ask(self, title="Insights page"):
        return self.queue.file("LAT", stage="plan", title=title, description="Show the worker's runs on an insights page")


def member_plan(*chunks, depth=1, repos=("a", "b", NOBODY)):
    """A plan whose chunks are (name, repo, files[, extra]) of the members in `repos`."""
    built = [{**chunk(name, files), "repo": repo, **extra} for name, repo, files, *rest in chunks for extra in [rest[0] if rest else {}]]
    made = plan(*built)
    return {**made, "plan": {**made["plan"], "repos": list(repos), "depth": depth, **({"parent": "insights"} if depth > 1 else {})}}


def top_plan():
    return member_plan(("alpha", "a", ["lattice/alpha.py"]), ("beta", "b", ["lattice/beta.py"]),
                       ("wide", NOBODY, ["lattice/wide.py"], {"split": True, "est_loc": 1500, "size": "XL"}))


def sub_plan():
    made = member_plan(("gamma", "a", ["lattice/gamma.py"]), ("delta", "b", ["lattice/delta.py"]), depth=2)
    return {**made, "plan": {**made["plan"], "done_when": ["check wide"]}}  # the split chunk's verify reads only this


def settle(fixture, *outputs, scoped=True, observe=None):
    """One tick over the scope stage with the stand-in answering `outputs` (the scope's, when `scoped`, then the planner's and critic's)."""
    fixture.sessions(*([SCOPE] if scoped else []), *outputs, observe=observe)
    return asyncio.run(fixture.tick(fixture.scoper))


def bound(fixture, parent):
    """(title, bound origin) of each child of `parent` by number, None for an unbound one."""
    return fixture.sql("""SELECT i.title, a.github FROM issues i LEFT JOIN leaf_assignments a ON a.leaf = i.id
                          WHERE i.parent_id = ? ORDER BY i.number, a.id""", parent)


def provenance(fixture, parent):
    return fixture.sql("""SELECT i.title, p.chunk, p.source_issue FROM leaf_provenance p JOIN issues i ON i.id = p.leaf
                          WHERE i.parent_id = ? ORDER BY i.number""", parent)


def refused(fixture, outputs, reason):
    """A plan the controller refuses: the claim is retried naming the chunk and nothing is published."""
    identifier = fixture.ask()
    before = fixture.sql("SELECT (SELECT count(*) FROM issues), (SELECT count(*) FROM leaf_provenance), (SELECT count(*) FROM dependencies)")
    require(settle(fixture, *outputs) == "retry", f"{reason}: the plan was not refused: {fixture.claims(identifier)}")
    (claim,) = fixture.claims(identifier)
    require(claim[:3] == ("released", "retry", None) and reason in claim[3], f"the refusal was {claim}")
    require(fixture.sql("SELECT (SELECT count(*) FROM issues), (SELECT count(*) FROM leaf_provenance), (SELECT count(*) FROM dependencies)") == before,
            f"{reason}: something was published")
    fixture.sql("UPDATE issues SET status = 'canceled' WHERE id = ?", fixture.queue.show(identifier)["id"])


def prove_bad_inputs(fixture):
    stray = member_plan(("alpha", "a", ["lattice/alpha.py"]), ("beta", "zzz", ["lattice/beta.py"]), repos=("a", "zzz"))
    refused(fixture, [stray, stray], "chunk beta names zzz, which is not a member of this project")
    docs = member_plan(("alpha", "a", ["lattice/alpha.py"]), ("beta", "docs", ["lattice/beta.py"]), repos=("a", "docs"))
    refused(fixture, [docs, docs], "chunk beta names docs, which cannot deliver: missing")
    blank = member_plan(("alpha", "a", ["lattice/alpha.py"]), ("beta", "", ["lattice/beta.py"]), repos=("a", ""))
    refused(fixture, [blank, blank], "chunk beta names no repo")
    absent = member_plan(("alpha", "a", ["lattice/alpha.py"]), ("beta", "b", ["lattice/beta.py"]))
    del absent["plan"]["chunks"][1]["repo"]
    refused(fixture, [absent, absent], "chunk beta names no repo")
    for theirs in (["lattice/alpha.py"], ["lattice"], ["Lattice/Alpha.py"]):  # the same file, its folder, and a case-only alias
        overlap = member_plan(("alpha", "a", ["lattice/alpha.py"]), ("wide", NOBODY, theirs, {"split": True, "est_loc": 1500, "size": "XL"}),
                              repos=("a", NOBODY))
        refused(fixture, [overlap, overlap], "chunks alpha and wide list overlapping files with no dependency between them")
    # Two real leaves in different members can independently edit the same pathname.
    def shared(check):
        made = member_plan(("alpha", "a", ["lattice/alpha.py"]), ("beta", "b", ["lattice/alpha.py"]), repos=("a", "b"))
        made["plan"]["criteria"][0]["check"] = check
        return made
    fix = review("fix", ("P1", "alpha", "alpha has no auth", "add auth", ['"title": "Block alpha"']))
    identifier = fixture.ask()
    parent = fixture.queue.show(identifier)["id"]
    require(settle(fixture, shared("show records"), fix, shared("configure auth"), fix, shared("refuse unauthorized reads"),
                   review("pass")) == "advance", f"the repair failed: {fixture.claims(identifier)}")
    require(bound(fixture, parent) == [("Block alpha", fixture.primary), ("Block beta", fixture.other)]
            and not fixture.sql("SELECT 1 FROM dependencies d JOIN issues i ON d.issue_id = i.id WHERE i.parent_id = ?", parent),
            "an in-place repair lost its member binding or added an edge")
    fixture.sql("UPDATE issues SET status = 'canceled' WHERE id = ?", parent)
    print("PASS invalid member or split assignments are refused before publication. Two leaves with the same path "
          "in different members stay independent after a final repair")


def prove_question(fixture):
    asked_once(fixture)
    print("PASS a scope of a project of two members with no done_when and a question parks needs-input with that question; "
          "no planner starts (one that also says plan is a retry: worker_scope)")


def asked_once(fixture):
    identifier = fixture.ask()
    asked = "Which runs belong on the page?"
    scope = {**SCOPE, "done_when": [], "question": asked}
    require(settle(fixture, scope, scoped=False) == "park", f"the scope did not park: {fixture.claims(identifier)}")
    require([claim[:3] for claim in fixture.claims(identifier)] == [("released", "owner", "needs-input")], f"claims {fixture.claims(identifier)}")
    ((record,),) = fixture.sql("SELECT result FROM claims WHERE issue_id = ?", fixture.queue.show(identifier)["id"])
    require([item["q"] for item in json.loads(record)["questions"]] == [asked], f"the park holds {record}")
    fixture.sql("UPDATE issues SET status = 'canceled' WHERE id = ?", fixture.queue.show(identifier)["id"])


def prove_plan(fixture):
    identifier = fixture.ask()
    parent = fixture.queue.show(identifier)["id"]
    # The scope says no plan, yet a project of several members goes to the planner: only a plan names the member.
    require(not SCOPE["plan"], "the scope in this proof must say no plan")
    records = {1: fixture.scratch / "look-plan.txt", 2: fixture.scratch / "look-critic.txt"}  # the planner, then the critic
    require(settle(fixture, top_plan(), review("pass"), observe=records) == "advance", f"the plan was not accepted: {fixture.claims(identifier)}")
    for session, record in records.items():
        require(record.read_text().split() == ["docs", "head", fixture.world.head], f"session {session} saw docs as {record.read_text()!r}, not checked out at its head")
    require(bound(fixture, parent) == [("Block alpha", fixture.primary), ("Block beta", fixture.other), ("Block wide", None)],
            f"the children are bound {bound(fixture, parent)}: a build child to its member's origin, a split child to none")
    require(provenance(fixture, parent) == [(f"Block {name}", name, parent) for name in ("alpha", "beta", "wide")],
            f"the provenance is {provenance(fixture, parent)}")
    (wide,) = fixture.sql("SELECT id FROM issues WHERE parent_id = ? AND title = 'Block wide'", parent)[0]
    print("PASS a scope with no plan goes to the planner of a project of two members; settling its plan binds each build child to "
          "its member's origin, binds no split child (which names no member), and records leaf_provenance for all three")
    return parent, wide


def prove_anchors(fixture):
    """A line of a project of several members is `<member>/<path>` at that member's head: a's own file is admitted and the
    repair runs; the other citations are rejected and leave a mixed review incomplete."""
    identifier = fixture.ask()
    parent = fixture.queue.show(identifier)["id"]
    cited = {"a/only-a.txt": True, "b/only-a.txt": False, "zzz/only-a.txt": False, "only-a.txt": False, "a": False,
             "a/:(top)only-a.txt": False}
    findings = [("P1", "alpha", f"cites {path}:1", "fix it", [(path, 1)]) for path in cited]
    malformed = review("fix", *findings)
    require(settle(fixture, top_plan(), malformed, malformed) == "park", "a mixed review with bad member citations did not park")
    ((record,),) = fixture.sql("SELECT result FROM claims WHERE issue_id = ? AND kind = 'owner'", parent)
    (asked,) = json.loads(record)["questions"]
    require("submitted fix, effective incomplete" in asked["q"] and not bound(fixture, parent) and not provenance(fixture, parent)
            and all((f"unevidenced: {path}:1 is not a line" in asked["q"]) == (not ok)
                    for path, ok in cited.items()), f"bad member citations or a published child reached the park: {record}")
    fixture.sql("UPDATE issues SET status = 'canceled' WHERE id = ?", parent)

    identifier = fixture.ask()
    repaired = top_plan()
    repaired["plan"]["chunks"][0]["title"] = "Block alpha, repaired"
    require(settle(fixture, top_plan(), review("fix", findings[0]), repaired, review("pass")) == "advance",
            f"the repaired plan was not accepted: {fixture.claims(identifier)}")
    repair = fixture.prompt(3)  # scope, planner, critic, repair
    require([path for path in cited if f"cites {path}:1" in repair] == ["a/only-a.txt"], "the repair was not asked for a's line alone")
    fixture.sql("UPDATE issues SET status = 'canceled' WHERE id = ?", fixture.queue.show(identifier)["id"])
    print("PASS in a project of members a and b, a must-fix citing a/only-a.txt:1 reaches the repair; b/only-a.txt:1, zzz/only-a.txt:1, "
          "the bare only-a.txt:1 and the folder a:1 are recorded rejected and the incomplete review cannot publish")


def completed_plan(fixture, *outputs, observe=None):
    identifier = fixture.ask()
    issue = fixture.queue.show(identifier)["id"]
    require(settle(fixture, *outputs, observe=observe) == "advance", f"plan did not publish: {fixture.claims(identifier)}")
    runs = asyncio.run(fixture.queue.runs(issue))
    summary = plan_summary(runs)
    require(summary is not None, "the completed plan is missing from its trace")
    return next(run["result"] for run in runs if run["id"] == summary["runId"]), summary


def prove_route(scratch, pinned):
    scratch.mkdir()
    fixture = Trio(scratch)
    home = fixture.world.home
    docs = Path(fixture.docs)
    if pinned:
        (docs / ".codex").mkdir()
        (docs / ".codex/config.toml").write_text("# Synthetic routing test.\n")
        git(home, docs, "add", ".codex/config.toml")
        git(home, docs, "commit", "-m", "Track member config")
    head = git(home, docs, "rev-parse", "HEAD")
    count = scratch / "codex-execs"
    passed = review("pass")
    provider = fixture.runner.codex_bin
    provider.write_text(
        f"#!{sys.executable}\n"
        "import json, pathlib, sys\n"
        "if sys.argv[1:2] != ['exec']:\n"
        "    raise SystemExit(0)\n"
        f"with pathlib.Path({str(count)!r}).open('a') as launches:\n"
        "    launches.write('exec\\n')\n"
        "sys.stdin.read()\n"
        'print(json.dumps({"type": "thread.started", "thread_id": "fake-thread"}))\n'
        'print(json.dumps({"type": "turn.started"}))\n'
        'print(json.dumps({"type": "item.completed", "item": '
        f'{{"type": "agent_message", "text": json.dumps({passed!r})}}}}))\n'
        'print(json.dumps({"type": "turn.completed"}), flush=True)\n'
    )
    provider.chmod(0o700)
    write_quota_cache(fixture.root.path, [
        {"provider": "claude", "state": "connected", "windows": [{"window": "weekly", "usedPercent": 10}]},
    ])
    seen = scratch / "claude-critic-head"
    stored, summary = completed_plan(fixture, top_plan(), passed, observe={2: seen})
    (row,) = summary["rounds"]
    launches = count.read_text().splitlines() if count.exists() else []
    require(launches == ([] if pinned else ["exec"]), f"unexpected Codex model launches: {launches}")
    require(row["fallback"] is pinned, f"unexpected critic fallback: {row}")
    if pinned:
        require(seen.read_text().split() == ["docs", "head", head], "the fallback did not review the config-bearing member's pinned head")
    expected = {"provider": "claude", "repoConfigRefused": ["codex"]} if pinned else {"provider": "codex", "repoConfigRefused": []}
    require(row.get("routing") == expected and summary["rounds"] == stored["rounds"], f"unexpected stored/projected routing: {row}")
    critic = fixture.sql("SELECT json_extract(attrs, '$.refused') FROM run_spans WHERE name = 'critic' AND kind = 'session'")
    want = [('{"codex":"The clone carries config its CLI would load"}',)] if pinned else [(None,)]
    require(critic == want, f"the critic span's refused attr was {critic}")
    print(f"PASS installed review pinned_config={pinned}, Codex model launches={len(launches)}, fallback={row['fallback']}, routing={row['routing']}")


def prove_routing_cap(scratch):
    control_dir, capped_dir = scratch / "control", scratch / "capped"
    control_dir.mkdir(parents=True)
    capped_dir.mkdir()
    first, repaired = top_plan(), top_plan()
    repaired["plan"]["chunks"][0]["title"] = "Block alpha, repaired"
    repaired["prose"] = "# Plan: clarified insights"
    finding = ("P1", "alpha, prose", "The alpha title and prose need context.", "Make them specific.")
    bad = review("fix", (*finding, []))
    good = review("fix", (*finding, [("a/only-a.txt", 1)]))
    passed = review("pass")
    control, _ = completed_plan(Trio(control_dir), first, bad, good, repaired, passed)
    room = MAX_RESULT_BYTES - 16 - result_size({**repaired, "prose": ""})
    prose = "# " + "x" * (room - 2)
    stored, summary = completed_plan(Trio(capped_dir), first, bad, good, {**repaired, "prose": prose}, passed)
    for capped, normal in zip(stored["rounds"], control["rounds"], strict=True):
        receipt = {key: value for key, value in normal.items() if key not in ("candidateDigest", "routing")}
        require("routing" not in capped and {key: value for key, value in capped.items() if key != "candidateDigest"} == receipt,
                f"expected corrected review evidence {receipt}, got {capped}")
    require([row["verdict"] for row in stored["rounds"]] == ["incomplete", "fix", "pass"]
            and stored["rounds"][1]["findings"][0]["claim"] == finding[2], "the corrected receipt was not stored")
    require(stored["proseCut"] and result_size(stored) == MAX_RESULT_BYTES
            and stored["prose"] == prose[:len(stored["prose"])] and summary["rounds"] == stored["rounds"],
            "the cap did not retain the longest fitting prose and all corrected round records")
    print(f"PASS installed corrected plan retains {len(stored['prose'])} prose bytes and all three rounds at the cap")


def prove_member_integration(scratch):
    scratch.mkdir()
    fixture = Trio(scratch)
    identifier = fixture.ask()
    parent = fixture.queue.show(identifier)["id"]
    made = member_plan(("api", "a", ["api.py"]), ("page", "a", ["page.py"], {"depends": ["api"]}), repos=("a",))
    made["plan"]["criteria"][1]["runtime"] = True
    require(settle(fixture, made, review("pass")) == "advance", f"plan did not publish: {fixture.claims(identifier)}")
    ((description,),) = fixture.sql("SELECT description FROM issues WHERE parent_id = ? AND title = 'Block page'", parent)
    checks = json.loads(description)["scope"]["done_when"]
    require(checks == ["demo of page", "check page"], f"multi-member consumer checks: {checks}")
    print("PASS a multi-member plan naming only a leaves integration to the parent")


def prove_installed(scratch):
    require("site-packages" in Path(lattice.__file__).parts, "the routing proof must run against the installed package")
    prove_member_integration(scratch / "integration")
    prove_route(scratch / "pinned", pinned=True)
    prove_route(scratch / "plain", pinned=False)
    prove_routing_cap(scratch / "cap")


def prove_goals(fixture, parent):
    """Each leaf's goal is its member's at that member's commit, through for_stage and human_receipts, and after b's key is renamed."""
    wanted = {fixture.primary: fixture.a, fixture.other: fixture.b}
    renamed = fixture.queue_of({"a": fixture.primary, "bee": fixture.other})
    goals = {}
    for _ in range(2):
        job = asyncio.run(fixture.queue.claim("build", LOCAL_AGENT, 60, f"build-{len(goals)}", repo="lattice"))
        issue = job.job.issue
        assignment = asyncio.run(fixture.queue.assignment(issue.id, "build", []))
        (origin,) = fixture.sql("SELECT github FROM leaf_assignments WHERE leaf = ?", issue.id)[0]
        goal = {"path": "lattice/state/database.py", "commit": wanted[origin], "available": True}
        require(assignment is not None and assignment.goal == goal, f"{issue.title}: for_stage gave {assignment}, not {goal}")
        native = NativeCompletion(issue.projectId, assignment.id, fixture.members)
        asyncio.run(fixture.queue.complete(issue.id, job.claim.token, "advanced", "built", {"pr": 1}, next_stage="verify", native=native))
        with closing(sqlite3.connect(fixture.database)) as db:
            (receipt,) = human_receipts(db, issue.id).values()
        require(receipt["github"] == origin and receipt["projectGoal"] == goal, f"{issue.title}: human_receipts gave {receipt}")
        after = asyncio.run(renamed.assignment(issue.id, "verify", asyncio.run(renamed.runs(issue.id))))
        require(after is not None and after.goal == goal, f"{issue.title}: after b was renamed for_stage gave {after}")
        goals[origin] = goal
    require(set(goals) == set(wanted), f"the two leaves were bound to {set(goals)}")
    require(goals[fixture.other]["commit"] != goals[fixture.primary]["commit"], "the two members' goals are at the same commit")
    print("PASS for_stage and human_receipts give each leaf its bound member's goal at that member's commit, and the same after member key b is renamed")


def prove_split(fixture, parent, wide):
    """The split child's plan needs its filing: with the row gone it is refused with nothing left; restored, it binds its leaves."""
    (row,) = fixture.sql("SELECT leaf, plan_claim, project, source_issue, chunk FROM leaf_provenance WHERE leaf = ?", wide)
    fixture.sql("DELETE FROM leaf_provenance WHERE leaf = ?", wide)
    counts = "SELECT (SELECT count(*) FROM issues), (SELECT count(*) FROM dependencies), (SELECT count(*) FROM leaf_assignments), (SELECT count(*) FROM leaf_provenance)"
    before = fixture.sql(counts)
    require(settle(fixture, sub_plan(), review("pass"), scoped=False) == "retry", "the split child's plan was settled with no filing")
    (claim,) = fixture.sql("SELECT state, end_reason FROM claims WHERE issue_id = ? AND stage = 'plan'", wide)
    require(claim[0] == "released" and "has no recorded filing" in claim[1] and "LAT-" in claim[1], f"the refusal was {claim}")
    require(fixture.sql(counts) == before and fixture.sql("SELECT count(*) FROM issues WHERE parent_id = ?", wide) == [(0,)],
            "the refused plan left a child, an edge, a binding or a provenance row")
    fixture.sql("INSERT INTO leaf_provenance(leaf, plan_claim, project, source_issue, chunk) VALUES (?, ?, ?, ?, ?)", *row)
    require(settle(fixture, sub_plan(), review("pass"), scoped=False) == "advance", "the split child's plan was not settled once its filing was back")
    require(bound(fixture, wide) == [("Block gamma", fixture.primary), ("Block delta", fixture.other)], f"the sub-plan's leaves are bound {bound(fixture, wide)}")
    require(provenance(fixture, wide) == [("Block gamma", "gamma", parent), ("Block delta", "delta", parent)],
            f"the sub-plan's provenance is {provenance(fixture, wide)}: its leaves' filing is the ask's")
    print("PASS a split child's plan with no provenance row is refused naming it, with no child, edge, binding or completed claim left; "
          "with the row it binds its leaves to their members' origins and records their provenance")



def deep_child(fixture, title, settings):
    """A split child that plans at depth 4: an ask with `settings` stored plans `top_plan()`, and its split child, which inherits
    them, is told its parent plan was at depth 3."""
    identifier = fixture.ask(title)
    ask = fixture.queue.show(identifier)["id"]
    fixture.sql("UPDATE issues SET execution_settings = ? WHERE id = ?", settings, ask)
    require(settle(fixture, top_plan(), review("pass")) == "advance", f"the top plan was not accepted: {fixture.claims(identifier)}")
    (wide,) = fixture.sql("SELECT id FROM issues WHERE parent_id = ? AND title = 'Block wide'", ask)[0]
    fixture.sql("UPDATE issues SET description = json_set(description, '$.plan.depth', 3) WHERE id = ?", wide)
    return ask, wide


def prove_depth_cap(fixture):
    """Through the real plan stage and the pinned plan-check: under the default maxDepth 3 a depth-4 plan may not split a chunk; under
    a stored maxDepth 5 it may, and the depth-5 child it publishes plans leaves but may not split again."""
    fixture.sql("UPDATE issues SET status = 'canceled' WHERE status NOT IN ('done', 'canceled')")  # earlier proofs leave open children
    def carried(made):  # each split chunk's verify reads only its sub-plan's done_when
        return {**made, "plan": {**made["plan"], "done_when": ["check wide", "check deeper"]}}
    split = lambda name, depth: carried(member_plan(  # noqa: E731
        ("gamma", "a", ["lattice/gamma.py"]), (name, NOBODY, [f"lattice/{name}.py"], {"split": True, "est_loc": 1500, "size": "XL"}), depth=depth))
    reason = lambda issue: fixture.sql("SELECT end_reason FROM claims WHERE issue_id = ? AND stage = 'plan' ORDER BY claimed_at DESC, rowid DESC LIMIT 1", issue)[0][0]  # noqa: E731

    ask, wide = deep_child(fixture, "Deep insights, default depth", None)
    require(settle(fixture, split("deeper", 4), split("deeper", 4), scoped=False) == "retry", "a depth-4 split was admitted under the default maxDepth")
    require("split at max depth 3" in reason(wide) and fixture.sql("SELECT count(*) FROM issues WHERE parent_id = ?", wide) == [(0,)],
            f"the default-depth refusal was {reason(wide)!r}, or it published")
    fixture.sql("UPDATE issues SET status = 'canceled' WHERE id IN (?, ?)", ask, wide)

    _, wide = deep_child(fixture, "Deep insights, depth 5", '{"maxDepth": 5}')
    require(settle(fixture, split("deeper", 4), review("pass"), scoped=False) == "advance", f"the depth-4 split was refused: {reason(wide)!r}")
    require(bound(fixture, wide) == [("Block gamma", fixture.primary), ("Block deeper", None)], f"the depth-4 plan published {bound(fixture, wide)}")
    (deeper,) = fixture.sql("SELECT id FROM issues WHERE parent_id = ? AND title = 'Block deeper'", wide)[0]
    require(settle(fixture, split("deepest", 5), split("deepest", 5), scoped=False) == "retry", "the depth-5 split was not refused")
    require("deepest split at max depth 5" in reason(deeper) and fixture.sql("SELECT count(*) FROM issues WHERE parent_id = ?", deeper) == [(0,)],
            f"the depth-5 refusal was {reason(deeper)!r}, or it published")
    leaves = carried(member_plan(("eps", "a", ["lattice/eps.py"]), ("zeta", "b", ["lattice/zeta.py"]), depth=5))
    require(settle(fixture, leaves, review("pass"), scoped=False) == "advance", f"the depth-5 leaf plan was refused: {reason(deeper)!r}")
    require(bound(fixture, deeper) == [("Block eps", fixture.primary), ("Block zeta", fixture.other)], f"the depth-5 leaves are {bound(fixture, deeper)}")
    print("PASS through the real plan stage and pinned plan-check, a depth-4 plan that splits a chunk is refused at the default max depth 3 "
          "and, under a stored maxDepth 5 its child inherits, published; the depth-5 child plans leaves and is refused a split at max depth 5")

VERSION_TWENTY_SIX = """
    INSERT INTO projects (id,key,name,color,created_at,updated_at) VALUES ('p','LAT','Synthetic','#000','now','now');
    INSERT INTO issues (id,project_id,number,title,status,stage,origin,parent_id,created_at,updated_at) VALUES
      ('ask','p',1,'Ask','todo','close','ordinary',NULL,'now','now'),
      ('leaf','p',2,'Block alpha','todo','verify','publication','ask','now','now');
    INSERT INTO claims (id,issue_id,agent,token,state,end_reason,claimed_at,lease_seconds,lease_expires_at,ended_at,stage,next_stage,outcome,result) VALUES
      ('plan','ask','w','t1','completed','planned','2026-01-01T00:00:00.000Z',900,'x','2026-01-01T00:00:30.000Z','plan','close','advanced','{}'),
      ('build','leaf','w','t2','completed','built','2026-01-01T00:01:00.000Z',900,'x','2026-01-01T00:01:30.000Z','build','verify','advanced','{"pr":4}');
    INSERT INTO leaf_assignments (id,plan_claim,leaf,project,github,source_issue,chunk_plan,chunk,title,description,scope) VALUES
      (1,'plan','leaf','p','%s','ask','plan','alpha','Block alpha','{}','{"goal":"g"}');
    UPDATE claims SET assignment_id = 1 WHERE id = 'build';
"""


def prove_migrated(scratch):
    """A version-26 database holding a leaf bound before this change, built and waiting to verify, keeps its filing through the
    upgrade and goes on to merge through the verify and merge claims."""
    file = scratch / "migrated.db"
    historical(file, 26)
    with closing(sqlite3.connect(file)) as db:
        db.executescript(VERSION_TWENTY_SIX % GITHUB)
    open_db(file).close()
    with closing(sqlite3.connect(file)) as db:
        require(db.execute("SELECT leaf, plan_claim, project, source_issue, chunk FROM leaf_provenance").fetchall()
                == [("leaf", "plan", "p", "ask", "alpha")], "the bound leaf's provenance was not backfilled")
        native = NativeCompletion("p", None, {"a": GITHUB})
        require(published_origin(db, "leaf", native) == ("ask", "plan", "alpha"), "published_origin does not find the migrated leaf's filing")
    queue = LocalQueue(file, DispatchConfig(dict.fromkeys(ONE_SLOT_EACH, 9), {"LAT": "lattice"}, "lattice"), QueueScope(LOCAL_AGENT, "lattice"))
    for stage, outcome, next_stage in (("verify", "advanced", "merge"), ("merge", "done", None)):
        assignment = asyncio.run(queue.assignment("leaf", stage, asyncio.run(queue.runs("leaf"))))
        require(assignment is not None, f"the migrated leaf has no assignment for its {stage}")
        job = asyncio.run(queue.claim(stage, LOCAL_AGENT, 60, f"migrated-{stage}", repo="lattice"))
        require(job.claim is not None and job.job.issue.id == "leaf", f"the {stage} claim did not take the migrated leaf")
        native = NativeCompletion("p", assignment.id, {"a": GITHUB})
        result = {"pr": 4} if stage == "verify" else {"pr": 4, "head": "abc", "merge": "def"}
        asyncio.run(queue.complete("leaf", job.claim.token, outcome, stage, result, next_stage=next_stage, native=native if stage == "verify" else None))
    with closing(sqlite3.connect(file)) as db:
        require(db.execute("SELECT status FROM issues WHERE id = 'leaf'").fetchone() == ("done",), "the migrated leaf did not merge")
    print("PASS a version-26 database with a bound in-flight leaf is migrated with its provenance backfilled, and the leaf goes on to verify and merge")


def main(scratch):
    fixture = Trio(scratch)
    prove_bad_inputs(fixture)
    prove_question(fixture)
    parent, wide = prove_plan(fixture)
    prove_goals(fixture, parent)
    prove_split(fixture, parent, wide)
    prove_anchors(fixture)
    prove_depth_cap(fixture)
    prove_migrated(scratch)
    print("member plan proved")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-member-plan-") as directory:
        scratch = Path(directory).resolve()
        if sys.argv[1:] == ["--installed"]:
            prove_installed(scratch)
        else:
            main(scratch)
            python = install_wheel(which("uv"), scratch)
            subprocess.run([python, "-B", str(Path(__file__).resolve()), "--installed"], cwd=scratch,
                           env={"PATH": os.defpath, "HOME": str(scratch), "TMPDIR": str(scratch)}, check=True)
