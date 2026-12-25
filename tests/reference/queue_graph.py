"""Prove cycle refusal, plan publication, discovered blockers, decisions, completion replay and rollback, and the
owner's cross-project reads: machine calls through LocalQueue, the owner's through the installed API."""

import asyncio
from contextlib import closing
import json
import os
from pathlib import Path
from secrets import token_hex
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import time

from support.api_server import OWNER, args, available_port, request, serve, write_profiles
from http_oracle import LOOPBACK, require
from support.project_http import backup, install_wheel

from lattice.api import app
from lattice.auth.routes import SESSION_COOKIE
from lattice.auth.store import AuthStore
from lattice.domain.scrub import NAMED_CHARS, named
from lattice.localqueue.queue import LOCAL_AGENT, ONE_SLOT_EACH, LocalQueue
from lattice.cli.printable import TITLE_CHARS, printable_line
from lattice.state.assignments import NativeCompletion
from lattice.state.database import open_db
from lattice.state.park import PARKS, park_priority
from lattice.state.ownership import LIVE_CHECK_FAILED
from lattice.state.queue import DispatchConfig, QueueScope
from lattice.team.audit import Finding, filed_description, filed_title
from lattice.worker.ladder import PREREQUISITE_REFUSED, Evidence, failure_evidence
from lattice.worker.wire import Fenced, HttpStatusError, Refused

SCRIPT = Path(__file__).resolve()
OAUTH = token_hex(32)
TITLE = "Shared privacy title"
EVIDENCE = [{"kind": "file", "path": "lattice/state/graph.py", "line": 12, "observation": "Prerequisite missing"}]
FOLLOW_UP = {"kind": "follow-up", "title": "Synthetic follow-up", "done_when": "Filed once",
             "evidence": [{"kind": "command", "command": "pytest -q", "result": "Missing coverage"}]}


class Api:
    def __init__(self, port, session, issue_db, scratch, queue):
        self.port, self.issue_db, self.scratch, self.queue = port, issue_db, scratch, queue
        authority = f"{LOOPBACK}:{port}"
        self.owner = {"host": authority, "cookies": {SESSION_COOKIE: session}, "origin": f"https://{authority}"}

    def owner_call(self, method, path, expected=200, body=None):
        return json.loads(request(self.port, method, path, expected, **self.owner, body=body)[1])

    def issue(self, project, title, stage, status="todo", description=""):
        return self.owner_call("POST", "/api/issues", 201, {
            "projectId": project, "title": title, "description": description, "status": status, "stage": stage,
        })["issue"]

    def claim(self, stage, request_id, expected_issue, project):
        job = asyncio.run(self.queue.claim(stage, LOCAL_AGENT, 60, request_id, project_id=project, repo="alpha"))
        require(job.job is not None and job.claim is not None and job.job.issue.id == expected_issue,
                f"{stage} claim did not take the prepared issue")
        return job.claim

    def snapshot(self):
        """The whole committed database as bytes, so any write by a refused call shows."""
        copy = self.scratch / "snapshot.sqlite"
        copy.unlink(missing_ok=True)
        backup(self.issue_db, copy)
        raw = copy.read_bytes()
        copy.unlink()
        return raw

    def refused(self, expected_code, call):
        before = self.snapshot()
        error = call()["error"]
        require(error["code"] == expected_code, f"refusal answered {error['code']!r}, not {expected_code!r}")
        require(self.snapshot() == before, f"refused call ({expected_code}) changed the database")
        return error

    def fails(self, error_type, call):
        """The queue call raises error_type and the database is byte for byte what it was."""
        before = self.snapshot()
        try:
            asyncio.run(call())
        except error_type as error:
            require(self.snapshot() == before, f"refused {error_type.__name__} changed the database")
            return error
        raise AssertionError(f"the call raised no {error_type.__name__}")

    def invalid(self, call):
        """The queue's 400, caused by the state error that names invalid_request."""
        error = self.fails(HttpStatusError, call)
        require(error.status == 400 and getattr(error.__cause__, "code", None) == "invalid_request",
                f"refused as {error!r} from {error.__cause__!r}, not invalid_request")

    def rows(self, sql, params=()):
        with closing(sqlite3.connect(self.issue_db.as_uri() + "?mode=ro", uri=True)) as db:
            return db.execute(sql, params).fetchall()

    def write(self, sql, params=()):
        with closing(sqlite3.connect(self.issue_db)) as db, db:
            db.execute(sql, params)


def prove_cycle(api, project):
    first, second, third = (api.issue(project, f"Cycle {name}", "build", "backlog") for name in "ABC")
    api.owner_call("POST", f"/api/issues/{first['id']}/dependencies", 201, {"dependsOn": second["id"]})
    api.owner_call("POST", f"/api/issues/{second['id']}/dependencies", 201, {"dependsOn": third["id"]})

    # Bad input: C depends on A closes A -> B -> C -> A.
    error = api.refused("dependency_cycle", lambda: api.owner_call(
        "POST", f"/api/issues/{third['id']}/dependencies", 409, {"dependsOn": first["id"]}))
    require(set(error["cycle"]) == {first["identifier"], second["identifier"], third["identifier"]},
            f"cycle refusal did not name the cycle: {error}")
    require(api.rows("SELECT issue_id, depends_on_id FROM dependencies WHERE issue_id = ?", (third["id"],)) == [],
            "the refused dependency was written")
    print("PASS a dependency closing a cycle is refused with dependency_cycle and the database is unchanged")


def prove_publication(api, project):
    parent = api.issue(project, "Plan parent", "plan")
    claim = api.claim("plan", "publish", parent["id"], project)
    children = [{"key": key, "title": f"Child {key}", "description": f"Leaf {key}", "stage": "build"}
                for key in ("schema", "api", "ui")]
    edges = [{"issue": "api", "dependsOn": "schema"}, {"issue": "ui", "dependsOn": "api"}]

    def complete(edges):
        return api.queue.complete(parent["id"], claim.token, "advanced", "plan ready", {"chunks": 3},
                                  next_stage="close", publication={"children": children, "edges": edges})

    # Bad input: edges that close a cycle among the children. Validation passes; the graph refuses it
    # after the children were inserted, so the whole completion must roll back.
    cyclic = edges + [{"issue": "schema", "dependsOn": "ui"}]
    refusal = api.fails(Refused, lambda: complete(cyclic))
    require(refusal.code == "dependency_cycle", f"cyclic plan refused as {refusal.code!r}, not dependency_cycle")
    require(api.rows("SELECT state FROM claims WHERE id = ?", (claim.id,)) == [("active",)],
            "refused publication settled the claim")

    receipt = asyncio.run(complete(edges))
    require(receipt.replayed is False and receipt.issue.stage == "close",
            f"publication did not move the parent to close: {receipt}")
    published = dict(api.rows("SELECT title, id FROM issues WHERE parent_id = ?", (parent["id"],)))
    require(sorted(published) == ["Child api", "Child schema", "Child ui"], f"children not published: {published}")
    found = set(api.rows("SELECT issue_id, depends_on_id FROM dependencies WHERE issue_id IN (?, ?, ?)",
                         tuple(published.values())))
    require(found == {(published["Child api"], published["Child schema"]), (published["Child ui"], published["Child api"])},
            f"published dependencies differ: {found}")

    before = api.snapshot()
    replay = asyncio.run(complete(edges))
    require(replay.replayed is True and api.snapshot() == before, "second publication changed the database")
    print("PASS a plan publishes its children and edges together, a cyclic plan is refused as dependency_cycle and "
          "writes nothing, and a second publication changes nothing")
    return parent, published


def prove_assumption(api, project):
    """A scope completion's assumption becomes one system comment in the settlement transaction; a replay posts none, and only a
    plan claim may carry one."""
    ask = api.issue(project, "Vague ask", "plan")
    claim = api.claim("plan", "assume", ask["id"], project)
    other = api.issue(project, "Built ask", "build")
    built = api.claim("build", "assume-build", other["id"], project)

    def complete(**publication):
        return api.queue.complete(ask["id"], claim.token, "advanced", "scoped", {"scope": {}}, next_stage="build", publication=publication)

    api.invalid(lambda: complete(assumption="   "))
    require(api.rows("SELECT state FROM claims WHERE id = ?", (claim.id,)) == [("active",)]
            and api.rows("SELECT count(*) FROM issue_comments WHERE issue_id = ?", (ask["id"],)) == [(0,)],
            "a blank assumption settled the claim or wrote a comment")
    settled = asyncio.run(complete(assumption="the lease module is meant"))
    require(settled.replayed is False, f"the assumption did not settle: {settled}")
    comments = api.rows("SELECT author_role, kind, body, notify_pm FROM issue_comments WHERE issue_id = ?", (ask["id"],))
    require(comments == [("system", "comment", "Assumed: the lease module is meant", 0)], f"the ask holds {comments}")
    before = api.snapshot()
    require(asyncio.run(complete(assumption="the lease module is meant")).replayed is True and api.snapshot() == before,
            "a replayed completion wrote a second comment or changed the database")
    refusal = api.fails(Refused, lambda: api.queue.complete(
        other["id"], built.token, "advanced", "built", {"normal": True}, next_stage="verify", publication={"assumption": "a build's reading"}))
    require(refusal.code == "invalid_transition" and api.rows("SELECT count(*) FROM issue_comments WHERE issue_id = ?", (other["id"],)) == [(0,)],
            f"a build completion carried an assumption: {refusal.code}")
    print("PASS a plan completion's assumption is one system comment starting Assumed:, a blank one is refused, a replay posts no second, "
          "and a build completion carrying one is refused with nothing written")


def prove_decision(api, project):
    issue = api.issue(project, "Needs the owner", "answer")
    claim = api.claim("answer", "decide", issue["id"], project)
    question = {"q": "Which store?", "options": ["sqlite", "postgres"], "recommendation": "sqlite", "blocking": True}
    asyncio.run(api.queue.release(issue["id"], claim.token, {
        "kind": "owner", "code": "needs-owner", "reason": "owner decides", "questions": [question],
    }))
    path = f"/api/issues/{issue['id']}/answers"

    # Bad input: an answer to a second question the run never asked.
    api.refused("invalid_request", lambda: api.owner_call("POST", path, 400, {
        "claimId": claim.id, "answers": [{"index": 0, "answer": "sqlite"}, {"index": 1, "answer": "extra"}],
    }))
    require(api.owner_call("GET", "/api/decisions")["decisions"] == [], "refused answer recorded a decision")

    answered = api.owner_call("POST", path, body={"claimId": claim.id, "answers": [{"index": 0, "answer": "sqlite"}]})
    require(answered["replayed"] is False and answered["issue"]["status"] == "todo", "answer did not requeue the issue")
    decision, = api.owner_call("GET", "/api/decisions")["decisions"]
    require({key: decision[key] for key in ("claimId", "issueId", "identifier", "stage", "questions", "answers",
                                            "answeredBy")}
            == {"claimId": claim.id, "issueId": issue["id"], "identifier": issue["identifier"], "stage": "answer",
                "questions": [question], "answers": [{"index": 0, "answer": "sqlite"}], "answeredBy": "owner"},
            f"decision read back differs: {decision}")
    print("PASS a decision is recorded and read back; an answer to an unasked question writes nothing")


def part_plan(api, queue, project, title, github, plan_claim):
    """Settle a plan the way production does: it publishes one build leaf, bound to the member `github` it names. Returns the leaf's id."""
    chunk = {"repo": "alpha", "demo": "demo", "files": [], "criteria": [], "gate_cmd": "true", "scope": {"goal": "Ship it", "criteria": []}}
    child = api.owner_call("GET", f"/api/issues/{plan_claim['issue']}")["issue"]
    asyncio.run(queue.complete(child["id"], plan_claim["claim"].token, "advanced", "planned", {"chunks": 1}, next_stage="close", native=NativeCompletion(project, None, {"alpha": github}),
                               publication={"children": [{"key": "leaf", "title": title, "description": json.dumps(chunk), "stage": "build"}], "edges": []}))
    return api.owner_call("GET", f"/api/issues/{child['id']}")["children"][0]["id"]


def settle_pr(api, project, parent, title, number, github=None, result=None):
    """Settle a part's plan and build; `github` binds the build through a plan's bound leaf, None leaves the part unbound."""
    child = api.owner_call("POST", "/api/issues", 201, {"projectId": project, "parentId": parent, "title": title, "description": "", "status": "todo", "stage": "plan"})["issue"]
    queue = LocalQueue(api.issue_db, DispatchConfig(ONE_SLOT_EACH, {"TR": "alpha"}, "alpha"), QueueScope(LOCAL_AGENT, "alpha"))
    claim = api.claim("plan", f"{title}-plan", child["id"], project)
    if github is None:
        asyncio.run(queue.complete(child["id"], claim.token, "advanced", "scoped", {"scope": {"goal": "Ship it", "criteria": []}}, next_stage="build"))
        leaf, native = child["id"], None
    else:
        leaf = part_plan(api, queue, project, title, github, {"issue": child["id"], "claim": claim})
        assignment = asyncio.run(queue.assignment(leaf, "build", asyncio.run(queue.runs(leaf))))
        require(assignment is not None, "the plan settled with the native binding left no assignment for the build")
        native = NativeCompletion(project, assignment.id, {"alpha": github})
    claim = api.claim("build", f"{title}-build", leaf, project)
    asyncio.run(queue.complete(leaf, claim.token, "advanced", "built", result or {"pr": number}, next_stage="verify", native=native))
    return leaf


def rework_pr(api, project, parent, title, old, new, github):
    """One part: an unbound build names `old`, verify sends it back, then a natively bound build names `new`."""
    child = api.owner_call("POST", "/api/issues", 201, {"projectId": project, "parentId": parent, "title": title, "description": "", "status": "todo", "stage": "plan"})["issue"]["id"]
    roomy = dict.fromkeys(ONE_SLOT_EACH, 9)
    queue = LocalQueue(api.issue_db, DispatchConfig(roomy, {"TR": "alpha"}, "alpha"), QueueScope(LOCAL_AGENT, "alpha"))

    def claim(stage, name, issue):
        job = asyncio.run(queue.claim(stage, LOCAL_AGENT, 60, f"{title}-{name}", project_id=project, repo="alpha"))
        require(job.claim is not None and job.job.issue.id == issue, f"{stage} claim did not take the prepared issue")
        return job.claim

    leaf = part_plan(api, queue, project, title, github, {"issue": child, "claim": claim("plan", "plan", child)})
    asyncio.run(queue.complete(leaf, claim("build", "old", leaf).token, "advanced", "built", {"pr": old}, next_stage="verify"))
    asyncio.run(queue.complete(leaf, claim("verify", "back", leaf).token, "advanced", "sent back", {}, next_stage="build"))
    assignment = asyncio.run(queue.assignment(leaf, "build", asyncio.run(queue.runs(leaf))))
    require(assignment is not None, "the reworked build has no assignment")
    native = NativeCompletion(project, assignment.id, {"alpha": github})
    asyncio.run(queue.complete(leaf, claim("build", "new", leaf).token, "advanced", "built", {"pr": new}, next_stage="verify", native=native))
    return leaf


def merge_pr(api, project, child, number, github, verify_names=True):
    """Verify the part through the native binding (github None: unbound), then settle its merge as the worker does: a done outcome naming the PR, with no native."""
    roomy = dict.fromkeys(ONE_SLOT_EACH, 9)  # earlier proofs leave live claims that fill the one-slot stages
    queue = LocalQueue(api.issue_db, DispatchConfig(roomy, {"TR": "alpha"}, "alpha"), QueueScope(LOCAL_AGENT, "alpha"))

    def claim(stage):
        job = asyncio.run(queue.claim(stage, LOCAL_AGENT, 60, f"{child}-{stage}", project_id=project, repo="alpha"))
        require(job.claim is not None and job.job.issue.id == child, f"{stage} claim did not take the prepared issue")
        return job.claim

    native = None
    if github:
        assignment = asyncio.run(queue.assignment(child, "verify", asyncio.run(queue.runs(child))))
        require(assignment is not None, "the build settled with the native binding left no assignment for the verify")
        native = NativeCompletion(project, assignment.id, {"alpha": github})
    asyncio.run(queue.complete(child, claim("verify").token, "advanced", "verified", {"pr": number} if verify_names else {}, next_stage="merge", native=native))
    asyncio.run(queue.complete(child, claim("merge").token, "done", "merged", {"pr": number, "head": "abc", "merge": "def"}))
    if github:  # the merged leaf was the plan's only one, so the plan's own issue is now live checked
        parent = api.owner_call("GET", f"/api/issues/{child}")["issue"]["parentId"]
        job = asyncio.run(queue.claim("verify", LOCAL_AGENT, 60, f"{child}-live", project_id=project, repo="alpha"))
        require(job.claim is not None and job.job.issue.id == parent, "the merged leaf's plan did not come up for its live check")
        asyncio.run(queue.complete(parent, job.claim.token, "done", "live", {}))


def trace_prs(api, issue):
    return api.owner_call("GET", f"/api/issues/{issue}/trace")["prs"]


def prove_pull_links(api, project):
    def link(repo, number):
        return f"https://github.com/{repo}/pull/{number}"

    ask = api.issue(project, "Pull link ask", "plan", "backlog")["id"]
    bound = settle_pr(api, project, ask, "Bound part", 7, "example-owner/alpha")
    require(trace_prs(api, bound) == [{"number": 7, "url": link("example-owner/alpha", 7)}], f"a bound part's pull request did not link: {trace_prs(api, bound)}")

    # A successful merge settles unbound and names the same number; the link stays.
    merge_pr(api, project, bound, 7, "example-owner/alpha")
    require(trace_prs(api, bound) == [{"number": 7, "url": link("example-owner/alpha", 7)}], f"a merged part's pull request lost its link: {trace_prs(api, bound)}")

    # An older unbound run's number stays unlinked after the part is reworked and a bound build merges under a different number.
    reworked = rework_pr(api, project, ask, "Reworked part", 11, 12, "example-owner/alpha")
    merge_pr(api, project, reworked, 12, "example-owner/alpha")
    require(trace_prs(api, reworked) == [{"number": 11, "url": None}, {"number": 12, "url": link("example-owner/alpha", 12)}],
            f"an older unbound pull request linked to the later repository: {trace_prs(api, reworked)}")

    # A part whose only run naming the number is an unbound merge, beside a bound part naming it.
    ask2 = api.issue(project, "Merge link ask", "plan", "backlog")["id"]
    quiet = settle_pr(api, project, ask2, "Quiet part", 0, result={})
    merge_pr(api, project, quiet, 13, None, verify_names=False)
    settle_pr(api, project, ask2, "Bound sibling", 13, "example-owner/alpha")
    require(trace_prs(api, ask2) == [{"number": 13, "url": None}], f"an unbound merge's number linked: {trace_prs(api, ask2)}")
    # Bad input: the same PR settled without the binding, and one whose result names another repository.
    unbound = settle_pr(api, project, ask, "Unbound part", 8)
    require(trace_prs(api, unbound) == [{"number": 8, "url": None}], f"an unbound part's pull request linked: {trace_prs(api, unbound)}")
    named = settle_pr(api, project, ask, "Worker named part", 9, result={"pr": 9, "repo": "other-owner/other"})
    require(trace_prs(api, named) == [{"number": 9, "url": None}], f"a worker-named repository made a link: {trace_prs(api, named)}")

    # Bad input: two parts of one ask that name the same number under different repositories, and a bound part sharing a number with an unbound one.
    former = settle_pr(api, project, ask, "Former part", 10, "example-owner/former")
    current = settle_pr(api, project, ask, "Current part", 10, "example-owner/alpha")
    loose = settle_pr(api, project, ask, "Loose part", 7)
    require(trace_prs(api, former) == [{"number": 10, "url": link("example-owner/former", 10)}]
            and trace_prs(api, current) == [{"number": 10, "url": link("example-owner/alpha", 10)}], "a part did not link to its own repository")
    urls = {row["number"]: row["url"] for row in trace_prs(api, ask)}
    require(urls[10] is None and urls[7] is None and urls[8] is None and urls[9] is None, f"the ask linked an ambiguous or unbound number: {urls}")
    require(trace_prs(api, loose) == [{"number": 7, "url": None}], "an unbound part linked")
    # Bad input: a build that names no pull request reads Built and carries its cleaned summary; the plan run, which stored none, carries none.
    nameless = settle_pr(api, project, ask, "Nameless part", 0, result={"output": {"summary": "Did the work"}})
    plan, build = api.owner_call("GET", f"/api/issues/{nameless}/trace")["runs"]
    require((build["view"]["label"], build["said"], plan["said"]) == ("Built", "Did the work", None), f"a build with no pull request reads {build['view']} / {build['said']}")
    print("PASS a part settled with the native binding links its pull request to the bound repository; an unbound run, a repository the worker named, "
          "two repositories for one number, and a bound run beside an unbound one give no link")


def decided_trace(api, issue):
    return [event for event in api.owner_call("GET", f"/api/issues/{issue['id']}/trace")["story"] if event["kind"] == "answered"]


def decide_park(api, project, stage, cites):
    issue = api.issue(project, f"Decided {stage}", stage)
    claim = api.claim(stage, f"decided-{stage}", issue["id"], project)
    questions = [{"q": f"Question {index}?", "options": ["a", "b"], "recommendation": "a", "blocking": True} for index in range(2)]
    oracle = {"verdict": "answered", "answers": [{"index": index, "answer": "a", "evidence": cites} for index in range(2)]}
    asyncio.run(api.queue.release(issue["id"], claim.token, {"kind": "owner", "code": "decided", "reason": "decided", "questions": questions, "oracle": oracle}))
    return issue, claim


def prove_decided_trace(api, project):
    why = "a is the smaller change"
    def summary(issue):
        return next(row["why"] for row in api.owner_call("GET", "/api/decisions")["summary"] if row["identifier"] == issue["identifier"])

    issue, claim = decide_park(api, project, "answer", ["decide:0123456789ab", why])
    event, = decided_trace(api, issue)
    require([item["decided"] for item in event["items"]] == [{"why": why}] * 2 and summary(issue) == why, f"the decider's answers carry {event['items']}")

    # Bad input: the owner changes one of the two answers.
    api.owner_call("POST", f"/api/issues/{issue['id']}/answers", body={"claimId": claim.id, "answers": [{"index": 1, "answer": "b"}]})
    event, = decided_trace(api, issue)
    require([item["decided"] for item in event["items"]] == [{"why": why}, None], f"a changed answer kept its decision: {event['items']}")
    require(summary(issue) == why, "the summary reason changed after a partial override")

    # Bad input: a record that cites only the decide marker.
    bare, _ = decide_park(api, project, "build", ["decide:abcdef012345"])
    event, = decided_trace(api, bare)
    require([item["decided"] for item in event["items"]] == [{"why": None}] * 2 and summary(bare) == "", f"a bare marker carries {event['items']}")

    # Bad input: the marker is not the first citation, and the reason itself begins with `decide:`.
    text = "decide: a, the smaller change"
    later, _ = decide_park(api, project, "plan", [text, "decide:0123456789ab"])
    event, = decided_trace(api, later)
    require([item["decided"] for item in event["items"]] == [{"why": text}] * 2 and summary(later) == text, f"a trailing marker carries {event['items']}")

    # Bad input: a park the owner answered.
    owned = api.issue(project, "Owner answered", "merge")
    claim = api.claim("merge", "owner-answered", owned["id"], project)
    asyncio.run(api.queue.release(owned["id"], claim.token, {"kind": "owner", "code": "needs-owner", "reason": "owner decides", "questions": [
        {"q": "Which?", "options": ["a", "b"], "recommendation": "a", "blocking": True}]}))
    api.owner_call("POST", f"/api/issues/{owned['id']}/answers", body={"claimId": claim.id, "answers": [{"index": 0, "answer": "a"}]})
    event, = decided_trace(api, owned)
    require([item["decided"] for item in event["items"]] == [None], f"an owner's answer carries {event['items']}")
    print("PASS the story marks each question the decider answered with its recorded reason, drops the mark on an owner-changed answer, "
          "gives a null reason for a bare decide marker, and marks nothing on an owner-answered park; the decisions summary reason is unchanged")


def park(api, project, stage, code, question="Which way?"):
    """Park a new issue at `stage` with `code`, and answer it through the decider when it asks a question, citing a decide line."""
    issue = api.issue(project, f"Park {code}", stage)
    claim = api.claim(stage, f"park-{code}", issue["id"], project)
    questions = [{"q": question, "options": ["a", "b"], "recommendation": "a", "blocking": True}]
    release = {"kind": "owner", "code": code, "reason": f"{code} stopped it", "questions": questions}
    if code == "decided":
        release["oracle"] = {"verdict": "answered", "answers": [
            {"index": 0, "answer": "a", "evidence": ["decide:0123456789ab", "a is the smaller change"]}]}
    asyncio.run(api.queue.release(issue["id"], claim.token, release))
    return issue


TOKEN = "gh" + "p_" + "A1b2" * 9  # 40 characters, built here so no token-shaped literal is in the source


def require_unstored(raw, what):
    """No 8 characters of the token's body are in a stored byte of the database."""
    body = TOKEN[4:]
    leaked = [i for i in range(len(body) - 7) if body[i:i + 8].encode() in raw]
    require(not leaked, f"{what}: {len(leaked)} 8-character slices of the token are stored")


def prove_write_boundary(api, project):
    """Every cut of worker text scrubs the whole text first, so a cut never leaves part of a token, and the queue scrubs whole tokens at
    its write point: a token that a cut would keep 11, 20, 30 or 39 characters of, in an audit finding's title and description, a PM
    proposal's description, a failed run's historical claim, has no 8 characters of its body in a stored byte."""
    queue = api.queue
    for chars in (11, 20, 30, 39):
        claim = printable_line(("y" * (TITLE_CHARS - len("audit black-box: ") - chars)) + TOKEN)  # filed_title cuts at the token's `chars`th character
        finding = Finding(part="black-box", correctness=True, claim=claim + " " + TOKEN, evidence=[])
        description = filed_description(finding, "y" * (NAMED_CHARS - 1 - chars) + TOKEN)  # and so does the name of the audited ask
        title = filed_title(finding.part, claim, TITLE_CHARS)
        require("[hidden]" in title and TOKEN[:chars] not in title, f"the audit title is {title!r}")
        audit_id = queue.file(project, stage="plan", status="backlog", title=title, description=description)
        queue.comment(audit_id, f"Filed by milestone audit.\n\n{description}", author_role="auditor", author="auditor")
        pm_id = queue.file(project, stage="plan", status="backlog", title="Proposal",
                           description=f"{TOKEN}\n\nEvidence: a.py\n\nProposed by PM run pm-x.")
        queue.triage(pm_id, "comment", f"why {TOKEN}")

        issue = api.issue(project, f"Run cap {chars}", "build")
        claim_ = api.claim("build", f"write-boundary-{chars}", issue["id"], project)
        earlier = Evidence("sig", "z" * (299 - chars) + TOKEN)  # the 299-character cut would keep `chars` characters of the token
        reason = failure_evidence(earlier, Evidence("sig", "again"))
        asyncio.run(queue.release(issue["id"], claim_.token, {"kind": "owner", "code": "needs-input", "reason": f"parked:{reason}",
                                  "questions": [{"q": "Which way?", "options": [], "recommendation": "", "blocking": True}]}))
    # A completion result nested deeper than Python's recursion limit, with the token at the bottom, settles with the token hidden.
    issue = api.issue(project, "Deep result", "build")
    claim_ = api.claim("build", "write-boundary-deep", issue["id"], project)
    deep = [TOKEN]
    for _ in range(1100):
        deep = [deep]
    receipt = asyncio.run(queue.complete(issue["id"], claim_.token, "advanced", "deep", deep, next_stage="verify"))
    require(receipt.issue.stage == "verify", f"the deep completion did not settle: {receipt}")
    raw = api.snapshot()
    require(b"[hidden]" in raw, "no token was stored hidden: the proof did not reach the queue")
    require_unstored(raw, "write boundary")
    print("PASS a token that a cut would keep 11 to 39 characters of, in an audit finding, a PM proposal, or a failure's reason, "
          "has no 8 characters of its body in a stored byte")


def prove_summary(api, project):
    stopped, merge, decided = park(api, project, "build", "needs-input"), park(api, project, "merge", "approve-merge"), park(api, project, "answer", "decided")
    summary = api.owner_call("GET", "/api/decisions")["summary"]
    rows = {row["identifier"]: row for row in summary}
    require([rows[issue["identifier"]]["priority"] for issue in (merge, stopped, decided)] == ["P0", "P1", "P2"],
            f"the summary holds {summary}")
    require(rows[decided["identifier"]]["decision"] == "a" and rows[decided["identifier"]]["why"] == "a is the smaller change",
            "the decider's answer and reason are not in the summary")
    order = [row["priority"] for row in summary]
    require(order == sorted(order) and summary[0]["identifier"] == merge["identifier"], f"the summary is not in priority order: {order}")
    desk = {item["identifier"]: item["priority"] for group in api.owner_call("GET", "/api/work")["desk"] for item in group["items"]}
    require(desk[merge["identifier"]] == "P0" and desk[stopped["identifier"]] == "P1", f"the desk holds {desk}")
    print("PASS a needs-input park is P1, an approve-merge park is P0 and first, a decider-answered park is P2 with the decider's reason, and the desk carries each park's priority")


def prove_park_priority():
    # A per-case code is a deliberate change here; a general mechanism parks under an existing one.
    require(set(PARKS) == {"needs-input", "blocked", "over-budget", "stuck", "closed", "approve-merge", "full-ci-not-green", "publish-checks", "disk-full"},
            f"the park codes changed: {sorted(PARKS)}")
    require(all(park_priority(code, "build") in ("P0", "P1", "P3") for code in PARKS), "a park code has no priority")
    require(park_priority("stale-base", "build") == "P0" and park_priority(None, None) == "P0", "an unknown code is not P0")
    require((park_priority("blocked", "merge"), park_priority("blocked", "build")) == ("P0", "P1"), "blocked ignores its stage")
    require(park_priority("full-ci-not-green", "merge") == "P3", "a CI wait is not P3")
    require((park_priority("disk-full", "merge"), PARKS["disk-full"].cls) == ("P0", "cause-clears"), "the owner, who alone can free the disk, is not told, or the wait does not clear by itself")
    print("PASS every park code has a priority, an unknown code is P0 and a blocked merge is P0")


def prove_discovered_blocker(api, project):
    bystander = api.issue(project, "Unrelated build work", "build", "backlog")
    issue = api.issue(project, "Build needs a prerequisite", "build")
    claim = api.claim("build", "discover", issue["id"], project)
    blocker = {"kind": "blocker", "title": "Add the missing prerequisite", "done_when": "The prerequisite exists",
               "evidence": EVIDENCE}
    release = {"kind": "blocked", "reason": "blocked on a prerequisite",
               "blocked": {"discovered": [blocker], "result": {"summary": "needs a prerequisite"}}}

    # Bad input: evidence that points outside the repository.
    outside = [EVIDENCE[0] | {"path": "../outside.py"}]
    api.invalid(lambda: api.queue.release(issue["id"], claim.token, release | {
        "blocked": release["blocked"] | {"discovered": [blocker | {"evidence": outside}]}}))
    require(api.rows("SELECT state FROM claims WHERE id = ?", (claim.id,)) == [("active",)],
            "refused discovery settled the claim")

    receipt = asyncio.run(api.queue.release(issue["id"], claim.token, release))
    target, = receipt.targets
    require(target.kind == "blocker" and target.created is True, f"blocker was not filed: {receipt}")
    require(api.rows("SELECT issue_id FROM dependencies WHERE depends_on_id = ?", (target.targetIssueId,))
            == [(issue["id"],)], "the filed blocker does not block the claimed issue alone")
    require(api.rows("SELECT count(*) FROM dependencies WHERE issue_id = ?", (bystander["id"],)) == [(0,)],
            "the filed blocker reached another issue")
    filed = api.owner_call("GET", f"/api/issues/{issue['id']}")
    require([item["id"] for item in filed["blockers"]] == [target.targetIssueId]
            and filed["issue"]["readiness"]["state"] == "blocked", "the claimed issue is not blocked by its discovery")
    other = api.issue(project, "A different ask needing the same prerequisite", "build")
    again = api.claim("build", "reuse", other["id"], project)
    reused, = asyncio.run(api.queue.release(other["id"], again.token, release)).targets
    require(not reused.created and reused.targetIssueId == target.targetIssueId, "the second blocker was not reused")
    trace = api.owner_call("GET", f"/api/issues/{issue['id']}/trace")
    require([item["identifier"] for item in trace["children"]] == [target.targetIdentifier]
            and not api.owner_call("GET", f"/api/issues/{other['id']}/trace")["children"], "the blocker belongs only to the ask that filed it")
    api.owner_call("PATCH", f"/api/issues/{issue['id']}", body={"status": "canceled"})
    require(target.targetIdentifier in {ask["identifier"] for ask in api.owner_call("GET", "/api/work")["asks"]["open"]},
            "the still-runnable blocker disappeared with its canceled ask")
    api.owner_call("PATCH", f"/api/issues/{target.targetIssueId}", body={"status": "backlog"})
    print("PASS a created blocker joins only its original ask and remains visible if that ask stops; evidence outside the repo writes nothing")


def prove_repair_release(api, project):
    """A failed live check's release files one repair at the ask's own discovery depth and makes the ask wait on it; only a live check
    may release one, for its own reason, with findings."""
    repair = {"listed": ["[d1] the feature crashes"], "omitted": 0, "reply": "The change is merged and fails its live check."}
    release = {"kind": "repair", "reason": LIVE_CHECK_FAILED, "repair": repair}
    reports = api.rows("SELECT count(*) FROM discovery_reports")

    # Bad input: a verify of an unmerged change and a build claim are no live check; each is refused, files nothing and is set aside.
    for stage, title in (("verify", "Not merged yet"), ("build", "Not a live check")):
        other = api.issue(project, title, stage)
        taken = api.claim(stage, f"repair-{stage}", other["id"], project)
        api.fails(Refused, lambda: api.queue.release(other["id"], taken.token, release))
        asyncio.run(api.queue.release(other["id"], taken.token, {"kind": "retry", "reason": "not a live check"}))
        api.write("UPDATE issues SET status = 'backlog' WHERE id = ?", (other["id"],))

    ask = api.issue(project, "Repair subject", "merge")
    api.write("UPDATE issues SET discovery_depth = 2 WHERE id = ?", (ask["id"],))
    asyncio.run(api.queue.complete(ask["id"], api.claim("merge", "repair-merge", ask["id"], project).token, "advanced", "merged",
                                   {"pr": 5, "merge": "a" * 40}, next_stage="verify"))
    claim = api.claim("verify", "repair-live", ask["id"], project)
    # Bad input: another reason, no findings, an unknown field.
    api.invalid(lambda: api.queue.release(ask["id"], claim.token, release | {"reason": "parked:needs-input"}))
    api.invalid(lambda: api.queue.release(ask["id"], claim.token, release | {"repair": repair | {"listed": []}}))
    api.invalid(lambda: api.queue.release(ask["id"], claim.token, release | {"repair": repair | {"extra": 1}}))
    require(api.rows("SELECT count(*) FROM discovery_reports") == reports, "a refused release filed a repair")

    receipt = asyncio.run(api.queue.release(ask["id"], claim.token, release))
    target, = receipt.targets
    filed = api.owner_call("GET", f"/api/issues/{target.targetIssueId}")["issue"]
    require(target.kind == "follow-up" and target.created and filed["stage"] == "plan" and filed["status"] == "todo" and filed["discoveryDepth"] == 2,
            f"the repair is not a plan-stage change at the ask's depth: {filed}")
    require(api.rows("SELECT issue_id FROM dependencies WHERE depends_on_id = ?", (target.targetIssueId,)) == [(ask["id"],)], "the ask does not wait on its repair alone")
    seen = api.owner_call("GET", f"/api/issues/{ask['id']}")
    require(seen["issue"]["status"] == "todo" and seen["issue"]["stage"] == "verify" and [item["id"] for item in seen["blockers"]] == [target.targetIssueId]
            and seen["issue"]["readiness"]["state"] == "blocked", f"the ask is not waiting on its repair at verify: {seen['issue']}")
    require(asyncio.run(api.queue.repair_of(target.targetIssueId)) == ask["title"] and asyncio.run(api.queue.repair_of(ask["id"])) is None
            and asyncio.run(api.queue.repair_of(api.issue(project, "An ordinary follow-up", "build", "backlog")["id"])) is None, "repair_of is not the failed ask alone")
    print("PASS a failed live check's release files one repair at the ask's own discovery depth that the ask waits on at verify; another reason, no findings, "
          "an unmerged verify and a build claim are refused and file nothing")
    prove_repair_chat(api, project, ask, target)


def prove_repair_chat(api, project, ask, target):
    # Park the repair and answer it with the identifier and claim shown in the original chat.
    question = {"q": "Which limit?", "options": ["10", "20"], "recommendation": "10", "blocking": True}
    taken = api.claim("plan", "repair-plan", target.targetIssueId, project)
    asyncio.run(api.queue.release(target.targetIssueId, taken.token, {
        "kind": "owner", "code": "needs-input", "reason": "owner decides", "questions": [question],
    }))
    work = api.owner_call("GET", "/api/work")
    asks = {item["identifier"]: item for item in work["asks"]["open"]}
    require(asks[ask["identifier"]]["state"] == "needs-you" and target.targetIdentifier not in asks,
            "the repair became its own chat")
    item, = [item for group in work["desk"] for item in group["items"] if item["identifier"] == target.targetIdentifier]
    require(item["ask"]["identifier"] == ask["identifier"], "the desk points away from the repair's chat")
    root = f"/api/issues/{ask['identifier']}"
    trace = api.owner_call("GET", root + "/trace")
    park, = trace["parks"]
    require(park["identifier"] == target.targetIdentifier and park["questions"][0]["q"] == question["q"] and trace["proof"]["state"] == "failed",
            "the root lost its repair question or live check")
    body = {"claimId": park["claimId"], "answers": [{"index": 0, "answer": "20"}]}
    api.refused("stale_run", lambda: api.owner_call("POST", root + "/answers", 409, body))
    response = api.owner_call("POST", f"/api/issues/{park['identifier']}/answers", body=body)
    require(response["issue"]["status"] == "todo" and response["issue"]["id"] == target.targetIssueId, "the repair was not requeued")
    trace = api.owner_call("GET", root + "/trace")
    require(not trace["parks"] and trace["decisions"][0]["identifier"] == target.targetIdentifier, "the chat lost the decision")
    api.owner_call("PATCH", f"/api/issues/{target.targetIssueId}", body={"status": "done"})
    board = api.owner_call("GET", "/api/projects/RP/board")["issues"]
    require(next(item for item in board if item["id"] == target.targetIssueId)["askId"] == ask["id"], "the finished repair became a separate chat")
    resumed = asyncio.run(api.queue.claim("verify", LOCAL_AGENT, 60, "verify-again", project_id=project, repo="alpha"))
    workflow = resumed.job.workflow
    require(workflow.id == ask["id"] and workflow.parts == workflow.done == 1 and workflow.recent[0]["answer"] == "20",
            "the PM lost the repair answer on the next live check")
    asyncio.run(api.queue.complete(ask["id"], resumed.claim.token, "done", "verified", {}))
    print("PASS the repair parks and resumes under one ask; its answer stays in the chat and PM context; the wrong issue is refused")


def prove_duplicate_names_title(api, project):
    """The note a duplicate keeps names the original by its title, shortened when long, on one line and with no identifier; a title's
    NUL, which a comment refuses, is dropped."""
    original = api.issue(project, "Export the ledger\nas a file " + "y" * NAMED_CHARS, "plan")
    copy = api.issue(project, "Ledger export", "plan", description="Please.")
    marked = api.owner_call("POST", f"/api/issues/{copy['id']}/duplicate", body={"duplicateOf": original["identifier"]})["issue"]
    note = marked["description"].removeprefix("Please.\n\n")
    require(note.startswith('Duplicate of "Export the ledger as a file yyy') and note.endswith('y…".') and len(note) == len('Duplicate of "".') + NAMED_CHARS
            and original["identifier"] not in note, f"the duplicate's note is {note!r}")
    require(named("a\0b") == '"a b"' and named("y" * NAMED_CHARS) == f'"{"y" * NAMED_CHARS}"', "a title is not named on one printable line, whole when it fits")
    print("PASS a duplicate's note names the original by its shortened title, on one line and with no identifier")


def prove_owner_reads(api, alpha, beta):
    blocker = api.issue(beta, TITLE, "plan", description="beta-private-description")
    lookalike = api.issue(beta, TITLE, "plan", description="beta-private-description")
    # Timestamps are milliseconds and a lookalike must be strictly older than the issue read, so do not leave it to the clock.
    api.write("UPDATE issues SET created_at = '2000-01-01T00:00:00.000Z' WHERE id = ?", (lookalike["id"],))
    dependent = api.issue(beta, "Beta dependent canary", "plan", description="beta-private-description")
    blocked = api.issue(alpha, TITLE, "plan")
    api.owner_call("POST", f"/api/issues/{blocked['id']}/dependencies", 201, {"dependsOn": blocker["id"]})
    api.owner_call("POST", f"/api/issues/{dependent['id']}/dependencies", 201, {"dependsOn": blocked["id"]})

    seen = api.owner_call("GET", f"/api/issues/{blocked['id']}")
    require([item["id"] for item in seen["blockers"]] == [blocker["id"]], "owner lost the foreign blocker")
    require([item["id"] for item in seen["dependents"]] == [dependent["id"]], "owner lost the foreign dependent")
    require(lookalike["id"] in [item["id"] for item in seen["similar"]], "owner lost the foreign lookalike")
    require(seen["issue"]["readiness"]["blockerIds"] == [blocker["id"]], "owner readiness lost the blocker")
    print("PASS the owner sees another repo's blocker, dependent and lookalike on an issue, and its readiness blocker")


def prove_completion(api, project, sibling, beta):
    issue = api.issue(project, "Completion subject", "build")
    claim = api.claim("build", "complete", issue["id"], project)
    result = {"normal": True}

    def complete(next_stage="verify", outcome="advanced", discovered=(FOLLOW_UP,)):
        return api.queue.complete(issue["id"], claim.token, outcome, "synthetic completion", result,
                                  next_stage=next_stage, publication={"discovered": list(discovered)} if discovered else None)

    # Bad input: a completion that is done and also names a next stage.
    api.invalid(lambda: complete(outcome="done", discovered=()))
    require(api.rows("SELECT state FROM claims WHERE id = ?", (claim.id,)) == [("active",)],
            "malformed completion settled the claim")
    print("PASS a malformed completion is refused as invalid_request and writes nothing")

    # Bad input: the outbox write that ends the settlement fails, after the follow-up was filed and the claim,
    # the issue and the span changed; the follow-up and its discovery report must roll back with them.
    api.write("INSERT INTO run_spans (claim_id, span_id, kind, name, start_ms, status) "
              "VALUES (?, 'completion-open', 'run', 'Completion rollback', 0, 'open')", (claim.id,))
    api.write(f"""
        CREATE TRIGGER late_completion_abort BEFORE INSERT ON outbox
        WHEN new.type = 'job.ready' AND new.key = '{issue["id"]}'
            AND (SELECT state FROM claims WHERE id = '{claim.id}') = 'completed'
            AND (SELECT status FROM run_spans WHERE span_id = 'completion-open') = 'interrupted'
            AND (SELECT status = 'todo' AND stage = 'verify' FROM issues WHERE id = '{issue["id"]}')
            AND EXISTS (SELECT 1 FROM outbox WHERE key = '{issue["id"]}' AND type = 'job.completed')
            AND EXISTS (SELECT 1 FROM discovery_reports WHERE source_claim_id = '{claim.id}')
        BEGIN SELECT RAISE(ABORT, 'synthetic late completion failure'); END""")
    aborted = api.fails(sqlite3.IntegrityError, complete)
    require("synthetic late completion failure" in str(aborted), f"the abort was {aborted!r}, not the trigger's")
    api.write("DROP TRIGGER late_completion_abort")
    require(api.rows("SELECT state FROM claims WHERE id = ?", (claim.id,)) == [("active",)],
            "the rolled-back completion left the claim settled")
    require(api.rows("SELECT count(*) FROM issues WHERE title = ?", (FOLLOW_UP["title"],)) == [(0,)]
            and api.rows("SELECT count(*) FROM discovery_reports WHERE source_claim_id = ?", (claim.id,)) == [(0,)],
            "the rolled-back completion kept its follow-up or discovery report")

    settled = asyncio.run(complete())
    require(settled.replayed is False and settled.issue.stage == "verify", f"retry did not settle: {settled}")
    target, = settled.targets
    require(target.kind == "follow-up" and target.created is True, f"the follow-up was not filed once: {settled}")
    require(api.owner_call("GET", f"/api/issues/{target.targetIssueId}/trace")["ask"] is None, "an independent follow-up joined its source chat")
    require(api.rows("SELECT title, project_id FROM issues WHERE id = ?", (target.targetIssueId,))
            == [(FOLLOW_UP["title"], project)], "the filed follow-up is not an issue of the claimed project")
    require(api.rows("SELECT count(*) FROM issues WHERE title = ?", (FOLLOW_UP["title"],)) == [(1,)],
            "the retry filed the follow-up more than once")
    require(api.rows("SELECT count(*) FROM outbox WHERE key = ? AND type = 'job.completed'", (issue["id"],)) == [(1,)],
            "the retry did not settle exactly once")
    require(api.rows("SELECT status FROM run_spans WHERE span_id = 'completion-open'") == [("interrupted",)],
            "the retry did not close the span")
    stored, = api.rows("SELECT state, end_reason, next_stage, result FROM claims WHERE id = ?", (claim.id,))
    require(stored[:3] == ("completed", "synthetic completion", "verify") and json.loads(stored[3]) == result,
            f"completion stored the wrong claim: {stored}")
    print("PASS a failure at the last outbox write rolls back the completion and its follow-up, and the identical retry settles and files once")

    before = api.snapshot()
    replay = asyncio.run(complete())
    require(replay.model_dump(exclude_unset=True) == settled.model_dump(exclude_unset=True) | {"replayed": True}
            and api.snapshot() == before, "the replay differed from the settlement or wrote rows")
    print("PASS the same completion again replays the receipt and writes nothing")

    # The stored target lives in another project mapped to the same repo as the completion subject.
    peer = api.issue(sibling, "Same-repo target", "build", "backlog")
    foreign = api.issue(beta, "Other-repo target", "build", "backlog")
    report = "INSERT OR REPLACE INTO discovery_reports VALUES (?, 0, ?, ?, ?, ?, 'follow-up', 0, '[]', '[]')"
    for target, identifier in ((peer["id"], peer["identifier"]), (foreign["id"], foreign["identifier"]),
                               ("deleted-target", "AL-9999")):
        api.write(report, (claim.id, issue["id"], issue["identifier"], target, identifier))
        if target == peer["id"]:
            before = api.snapshot()
            replayed = asyncio.run(complete())
            require(replayed.replayed is True and [item.model_dump() for item in replayed.targets] == [{
                "ordinal": 0, "targetIssueId": target, "targetIdentifier": identifier, "kind": "follow-up",
                "created": False,
            }] and api.snapshot() == before, "a same-repo stored target was not replayed")
            continue
        fenced = api.fails(Fenced, complete)
        require(str(fenced) == "queue claim fenced" and getattr(fenced.__cause__, "code", None) == "claim_unknown",
                f"replay with target {identifier} was fenced as {fenced!r} from {fenced.__cause__!r}")
    print("PASS a replay whose stored target is in another repo or was deleted is fenced as claim_unknown and writes nothing")


def prove_waits(api, project, beta):
    own = api.issue(project, "Own wait", "merge", "backlog")
    other = api.issue(project, "Other agent's wait", "merge", "backlog")
    foreign = api.issue(beta, "Other repo's wait", "merge", "backlog")
    for name, agent, issue in (("local", LOCAL_AGENT, own), ("other", "other", other), ("foreign", LOCAL_AGENT, foreign)):
        api.write("""INSERT INTO claims (id, issue_id, agent, token, request_id, state, end_reason, kind, stage, claimed_at,
                                           lease_expires_at, lease_seconds)
                     VALUES (?, ?, ?, ?, ?, 'released', 'Waiting', 'wait', 'merge', '2026-10-01T23:00:00.000Z',
                             '2026-10-01T23:01:00.000Z', 60)""",
                  (f"wait-{name}", issue["id"], agent, f"token-{name}", f"wait-{name}"))
    # The claim selects from the graph as it was before it consumed the waits, so it answers no job.
    taken = asyncio.run(api.queue.claim("merge", LOCAL_AGENT, 60, "after-waits", repo="alpha"))
    require(taken.job is None, "the claim took work before the waits were consumed")
    require(api.rows("SELECT requeued_at IS NOT NULL, (SELECT status FROM issues WHERE id = ?) FROM claims "
                     "WHERE id = 'wait-local'", (own["id"],)) == [(1, "todo")],
            "the claim did not consume the worker's own wait")
    require(api.rows("SELECT requeued_at, (SELECT status FROM issues WHERE id = ?) FROM claims WHERE id = 'wait-foreign'",
                     (foreign["id"],)) == [(None, "backlog")], "the claim consumed the worker's wait in another repo")
    require(api.rows("SELECT requeued_at, (SELECT status FROM issues WHERE id = ?) FROM claims WHERE id = 'wait-other'",
                     (other["id"],)) == [(None, "backlog")], "the claim consumed another agent's historical wait")
    print("PASS a claim consumes the worker's own wait and leaves another agent's and another repo's waits untouched")


def stop(api, project, issue, name, code="stuck", reply="It could not be finished."):
    """Claim the issue, which must come next, and release it as a worker does when its recovery is spent."""
    claim = api.claim(issue["stage"], name, issue["id"], project)
    question = {"q": reply, "options": ["Try again"], "recommendation": "", "blocking": True}
    asyncio.run(api.queue.release(issue["id"], claim.token, {"kind": "owner", "code": code, "reason": f"{code}:why", "questions": [question]}))


def land(api, project, issue, name, merge="a" * 40):
    """Take the issue through its stages. With no `merge` commit, its merge only found the branch moved and sends it back."""
    for stage, then in (("build", "verify"), ("verify", "merge"), ("merge", None if merge else "verify")):
        claim = api.claim(stage, f"{name}-{stage}", issue["id"], project)
        asyncio.run(api.queue.complete(issue["id"], claim.token, "advanced" if then else "done", stage, {"head": "a" * 40, **({"merge": merge} if stage == "merge" and merge else {})}, **({"next_stage": then} if then else {})))


def prove_tried_again(api, project):
    """A stuck part goes back by itself once, when other work of its ask landed since its last attempt began and nothing else of the ask can run."""
    def split(title, count):
        parent = api.issue(project, title, "plan")
        claim = api.claim("plan", title, parent["id"], project)
        children = [{"key": f"p{number}", "title": f"{title} {number}", "description": f"Leaf {number}", "stage": "build"} for number in range(count)]
        asyncio.run(api.queue.complete(parent["id"], claim.token, "advanced", "plan ready", {"chunks": count}, next_stage="close", publication={"children": children, "edges": []}))
        return [{"id": id_, "stage": "build"} for id_, in api.rows("SELECT id FROM issues WHERE parent_id = ? ORDER BY number", (parent["id"],))]

    def state(issue):
        return api.rows("SELECT status FROM issues WHERE id = ?", (issue["id"],))[0][0]

    def poll(name):
        return asyncio.run(api.queue.claim("build", LOCAL_AGENT, 60, name, project_id=project, repo="alpha")).job

    first, stuck = split("Landed before", 2)
    land(api, project, first, "before")
    stop(api, project, stuck, "before-stuck")
    require(poll("before-poll") is None and state(stuck) == "backlog", "a part that already had the other's work went back")

    stuck, moved = split("Landed nothing", 2)
    stop(api, project, stuck, "nothing-stuck")
    land(api, project, moved, "nothing", merge=None)
    stop(api, project, {**moved, "stage": "verify"}, "nothing-moved", "needs-input", "Which one?")
    require(poll("nothing-poll") is None and state(stuck) == "backlog", "a merge that landed nothing sent a part back")

    during, stuck, question, last = split("Landed during", 4)
    for stage, then in (("build", "verify"), ("verify", "merge")):
        asyncio.run(api.queue.complete(during["id"], api.claim(stage, f"during-{stage}", during["id"], project).token, "advanced", stage, {"head": "a" * 40}, next_stage=then))
    attempt = api.claim("build", "during-stuck", stuck["id"], project)
    asyncio.run(api.queue.complete(during["id"], api.claim("merge", "during-merge", during["id"], project).token, "done", "merge", {"head": "a" * 40, "merge": "a" * 40}))
    asyncio.run(api.queue.release(stuck["id"], attempt.token, {"kind": "owner", "code": "stuck", "reason": "stuck:why", "questions": [
        {"q": "It could not be finished.", "options": ["Try again"], "recommendation": "", "blocking": True}]}))
    stop(api, project, question, "during-question", "needs-input", "Which key?")
    require(asyncio.run(api.queue.claim("verify", LOCAL_AGENT, 60, "during-busy", project_id=project, repo="alpha")).job is None and state(stuck) == "backlog",
            "a stuck part went back while another part could still run")
    stop(api, project, last, "during-last", "needs-input", "Which name?")
    stop(api, project, stuck, "during-again")  # the poll that puts it back is the one that claims it
    require(api.rows("SELECT kind, code, requeued_at IS NOT NULL FROM claims WHERE issue_id = ? ORDER BY rowid", (stuck["id"],)) == [("wait", "stuck", 1), ("owner", "stuck", 0)],
            "the first stop still reads as a question, or the second does not")
    require(poll("during-over") is None and [state(issue) for issue in (stuck, question, last)] == ["backlog"] * 3, "a part went back twice for one landing, or a question to the owner did")
    print("PASS a stuck part goes back once by itself, after other work of its ask landed since its attempt began and nothing else can run; a merge that landed nothing "
          "never sends it back, and a question to the owner never goes back")


def prove_refused_prerequisite(api, project):
    """A prerequisite Lattice refuses whole goes back to the build that reported it as a failed attempt. One that other work waits for as well is stuck."""
    release = {"kind": "blocked", "reason": "blocked on a prerequisite", "blocked": {"result": {"summary": "needs it"}}}

    def reported(title):
        issue = api.issue(project, f"Needs {title}", "build")
        claim = api.claim("build", f"needs {title}", issue["id"], project)
        blocker = {"kind": "blocker", "title": title, "done_when": "It exists", "evidence": [{"kind": "command", "command": f"make {title}", "result": "missing"}]}
        target, = asyncio.run(api.queue.release(issue["id"], claim.token, release | {"blocked": release["blocked"] | {"discovered": [blocker]}})).targets
        return issue, {"id": target.targetIssueId, "stage": "plan"}, claim

    issue, target, claim = reported("alone")
    stop(api, project, target, "refuse-alone", "closed", "It would break a rule.")
    (kind, reason), = api.rows("SELECT kind, end_reason FROM claims WHERE id = ?", (claim.id,))
    require(kind == "retry" and reason == f"{PREREQUISITE_REFUSED}; Lattice said: It would break a rule.", f"the build that asked is told {kind} {reason}")
    seen = api.owner_call("GET", f"/api/issues/{issue['id']}")
    require(not seen["blockers"] and seen["issue"]["readiness"]["state"] == "ready" and api.rows("SELECT status FROM issues WHERE id = ?", (target["id"],)) == [("canceled",)],
            f"the build that asked still waits: {seen}")
    api.write("UPDATE issues SET status = 'backlog' WHERE id = ?", (issue["id"],))

    issue, target, claim = reported("shared")
    other = api.issue(project, "The owner's other ask", "build")
    api.owner_call("POST", f"/api/issues/{other['id']}/dependencies", 201, {"dependsOn": target["id"]})
    stop(api, project, target, "refuse-shared", "closed", "It would break a rule.")
    require(api.rows("SELECT code FROM claims WHERE issue_id = ?", (target["id"],)) == [("stuck",)]
            and api.rows("SELECT kind FROM claims WHERE id = ?", (claim.id,)) == [("blocked",)], "work that never reported the prerequisite would run without it")
    print("PASS a refused prerequisite goes back to the build that reported it with the reason; one another ask waits for is stuck")


def prove_claim_identity(api, project, config):
    issue = api.issue(project, "Claim identity subject", "verify")
    claim = api.claim("verify", "identity", issue["id"], project)

    def reclaim(stage="verify"):
        return asyncio.run(api.queue.claim(stage, LOCAL_AGENT, 60, "identity", project_id=project, repo="alpha"))

    # A worker that crashed before journaling its claim asks again with the same request id.
    before = api.snapshot()
    require(reclaim().claim == claim and api.snapshot() == before, "the same request id did not replay the claim")
    # Bad input: the same request id for another stage.
    api.invalid(lambda: api.queue.claim("build", LOCAL_AGENT, 60, "identity", project_id=project, repo="alpha"))

    # A live claim cannot be completed through another repo's queue; production builds one queue per repo.
    other = LocalQueue(api.issue_db, config, QueueScope(LOCAL_AGENT, "beta"))
    fenced = api.fails(Fenced, lambda: other.complete(issue["id"], claim.token, "advanced", "foreign", None, next_stage="merge"))
    require(str(fenced) == "queue claim fenced" and getattr(fenced.__cause__, "code", None) == "claim_unknown",
            f"another repo's completion was fenced as {fenced!r} from {fenced.__cause__!r}")
    require(api.rows("SELECT state FROM claims WHERE id = ?", (claim.id,)) == [("active",)], "the foreign completion settled the claim")
    print("PASS a repeated request id replays its claim, another stage is refused, and another repo cannot complete it")


def installed(scratch):
    require(Path(app.__file__).is_relative_to(sys.prefix), "API did not import from the installed wheel")
    auth, issue_db, secret = (scratch / name for name in ("auth.sqlite", "issue.sqlite", "oauth"))
    store = AuthStore(auth)
    require(store.bootstrap_owner(OWNER) is not None, "create owner fixture")
    auth.chmod(0o600)
    session = store.create_session(OWNER, now=int(time()), ttl=300)
    require(session is not None, "create owner session")
    issue_db.touch(mode=0o600)
    with closing(open_db(issue_db)):
        pass
    secret.touch(mode=0o600)
    secret.write_text(OAUTH)
    repos = write_profiles(scratch, {"AL": "alpha"})
    port = available_port()
    launch = [sys.executable, "-I", "-B", "-m", "lattice.api",
              *args(auth, issue_db, secret, port, origin=f"https://{LOOPBACK}:{port}", repos_dir=repos)]
    env = {"PATH": str(Path(sys.executable).parent), "HOME": str(scratch), "TMPDIR": str(scratch)}
    with serve(launch, scratch, env, port, [session, OAUTH]):
        config = DispatchConfig(ONE_SLOT_EACH, {"AL": "alpha", "WK": "alpha", "SM": "alpha", "TR": "alpha", "TD": "alpha", "WB": "alpha", "RP": "alpha", "BETA": "beta"}, "alpha")
        queue = LocalQueue(issue_db, config, QueueScope(LOCAL_AGENT, "alpha"))
        api = Api(port, session, issue_db, scratch, queue)
        project = api.owner_call("POST", "/api/projects", 201, {"key": "AL", "name": "Alpha fixture"})["project"]["id"]
        work = api.owner_call("POST", "/api/projects", 201, {"key": "WK", "name": "Alpha completion fixture"})["project"]["id"]
        beta = api.owner_call("POST", "/api/projects", 201, {"key": "BETA", "name": "Foreign fixture"})["project"]["id"]
        # Each proof claims its own stage, or its own project within a stage, so no proof's ready issues reach another's claim.
        prove_cycle(api, project)
        prove_decision(api, project)
        prove_publication(api, project)
        discovering = api.owner_call("POST", "/api/projects", 201, {"key": "RP", "name": "Discovery fixture"})["project"]["id"]
        prove_discovered_blocker(api, discovering)
        prove_repair_release(api, discovering)
        prove_owner_reads(api, project, beta)
        prove_completion(api, work, project, beta)
        prove_waits(api, work, beta)
        prove_tried_again(api, api.owner_call("POST", "/api/projects", 201, {"key": "TA", "name": "Tried again fixture"})["project"]["id"])
        prove_refused_prerequisite(api, api.owner_call("POST", "/api/projects", 201, {"key": "PQ", "name": "Prerequisite fixture"})["project"]["id"])
        prove_claim_identity(api, project, config)  # leaves its verify claim active, which holds the stage's one slot
        prove_park_priority()
        prove_pull_links(api, api.owner_call("POST", "/api/projects", 201, {"key": "TR", "name": "Pull link fixture"})["project"]["id"])
        prove_decided_trace(api, api.owner_call("POST", "/api/projects", 201, {"key": "TD", "name": "Decided trace fixture"})["project"]["id"])
        prove_duplicate_names_title(api, api.owner_call("POST", "/api/projects", 201, {"key": "DN", "name": "Duplicate note fixture"})["project"]["id"])
        prove_write_boundary(api, api.owner_call("POST", "/api/projects", 201, {"key": "WB", "name": "Write boundary fixture"})["project"]["id"])
        prove_summary(api, api.owner_call("POST", "/api/projects", 201, {"key": "SM", "name": "Summary fixture"})["project"]["id"])
        # last: it leaves a todo build ask, which every later build claim would take
        prove_assumption(api, api.owner_call("POST", "/api/projects", 201, {"key": "AS", "name": "Assumption fixture"})["project"]["id"])

if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--installed":
        installed(Path(sys.argv[2]))
    else:
        uv = shutil.which("uv")
        require(uv is not None, "uv is required to build the wheel proof")
        with TemporaryDirectory(prefix="lattice-queue-graph-") as directory:
            scratch = Path(directory)
            python = install_wheel(uv, scratch)
            env = {"PATH": os.defpath, "HOME": directory, "TMPDIR": directory}
            subprocess.run([python, "-B", SCRIPT, "--installed", scratch], cwd=scratch, env=env, check=True)
