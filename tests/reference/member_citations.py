"""A read-only answer over a project of several members cites by member, and every citation is checked against that member alone.
Through the real LocalQueue, dispatcher step, AnswerStage and ReadOnlyAnswerActor over a project of two members (a and b), with the
claude stand-in answering and a fake gh serving both origins: `b/<path>:<line>@<b's head>`, `commit:b@<sha>`, `pr:b#<n>` and
`ci:b:<id> on <sha>` are accepted, and b's lookups reach b's origin. A pull request that exists only in a, a commit of a, a path of a only,
an unqualified citation and an unknown member are each refused with their reason, the first through the one retry, and a retried
session is told why. A project of one member keeps its unqualified citations. Faked: the claude and gh binaries."""

import asyncio
from contextlib import closing
from datetime import UTC, datetime
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory

from http_oracle import require
from member_checkout import OTHER, Fixture
from support.agent_host import agent_in
from support import fake_gh
from support.worker_world import GITHUB, git

from lattice.dispatch.tick import step
from lattice.dispatch.worker import Worker
from lattice.localqueue.queue import LOCAL_AGENT, ONE_SLOT_EACH, LocalQueue
from lattice.stages.answer import REFUSED, AnswerStage, ReadOnlyAnswerActor
from lattice.stages.readonly import ReadOnlySession, member_targets, solo
from lattice.state.database import open_db
from lattice.state.projects import create_project
from lattice.state.queue import DispatchConfig, QueueScope
from lattice.state.workflow import Context
from lattice.worker.control import locked_state
from lattice.worker.oracle import MAX_GITHUB_LOOKUPS, ORACLE_OUTPUT_SCHEMA, ORACLE_TOOLS

MODEL, EFFORT = "claude-opus-5-5", "high"  # the claude/high tier the answer role routes to
RUN = 4242  # a workflow run that exists only in b


class Pair(Fixture):
    """Two served members a and b, plain folders (repositories on GitHub with `github`): a has a file and a commit that b lacks. On
    GitHub, PR 7 and the default run exist only in a, PR 3 and run 4242 only in b."""

    def __init__(self, scratch, github=False):
        super().__init__(scratch, github)
        world = self.world
        self.first = world.head  # the commit both members start from
        work = scratch / "work" if github else world.folder
        (work / "only-a.txt").write_text("only in a\n")
        git(world.home, work, "add", ".")
        git(world.home, work, "commit", "-m", "only a")
        if github:
            git(world.home, work, "push", "origin", "main")
        self.a = git(world.home, work, "rev-parse", "HEAD")
        self.b = self.second
        if github:
            world.gh.write_text(f"#!{sys.executable}\n{Path(fake_gh.__file__).read_text()}")
            pull = lambda number: {"number": number, "state": "MERGED", "head": "main", "base": "main", "login": "worker-bot"}  # noqa: E731
            run = {"id": RUN, "head_sha": self.b, "head_branch": "main", "event": "push", "status": "completed", "conclusion": "success", "jobs": []}
            other = {"origin": scratch / f"github/{OTHER}.git", "prs": [pull(3)], "main_runs": [run]}
            fake_gh.seed(world.gh, world.origin, "worker-bot", [pull(7)], others={OTHER: other})
        self.pair = self.project("pair", "PAI", {"a": self.member(self.primary), "b": self.member(self.other)})
        self.database = self.root.path / "queue.sqlite"
        self.queue = LocalQueue(self.database, DispatchConfig(ONE_SLOT_EACH, {"LAT": "lattice"}, "lattice"), QueueScope(LOCAL_AGENT, "lattice"))
        with closing(open_db(self.database)) as db:
            create_project(Context(db, lambda: datetime.now(UTC), "owner"), {"name": "Pair", "key": "LAT"})

    def stage(self, targets, read_only=()):
        session = ReadOnlySession(root=self.root.path, controller=self.controller, runner=self.runner, targets=targets, role="oracle",
                                  difficulty="high", tools=ORACLE_TOOLS, schema=ORACLE_OUTPUT_SCHEMA)
        return AnswerStage(ReadOnlyAnswerActor(session, "protocol"))

    def script(self, *evidence):
        """The next stand-in launches each answer one question with this list of citations, in order."""
        Path(f"{self.world.claude}.taken").unlink(missing_ok=True)
        answers = [{"verdict": "answered", "answers": [{"index": 0, "answer": "yes", "evidence": list(cites)}], "findings": []}
                   for cites in evidence]
        entries = [{"model": MODEL, "effort": EFFORT, "tools": list(ORACLE_TOOLS), "output": answer} for answer in answers]
        Path(f"{self.world.claude}.json").write_text(json.dumps({"sessions": entries}))

    def prompt(self, number):
        return Path(f"{self.world.claude}.prompt-{number}").read_text()

    def ask(self):
        return self.queue.file("LAT", stage="answer", title="Where is it?", description="Where is it?")

    async def tick(self, stage):
        root = self.root.path
        with locked_state(root, 1) as state:
            return (await step(root, state, worker=Worker(state / "journal.json", root, self.root.runs, agent_in(root)), slot=1, queue=self.queue, agent=LOCAL_AGENT,
                               repo="lattice", stages=[stage])).word

    def sql(self, statement, *values):
        with closing(sqlite3.connect(self.database, autocommit=True)) as db:
            return db.execute(statement, values).fetchall()

    def claims(self, identifier):
        """Each claim's (state, kind, code, end_reason), oldest first."""
        return self.sql("SELECT state, kind, code, end_reason FROM claims WHERE issue_id = ? ORDER BY claimed_at, rowid",
                        self.queue.show(identifier)["id"])

    def calls(self):
        """Each gh call so far as (command, the repo it named, the repo whose origin answered it)."""
        if not self.github:
            return self.world.gh_calls.read_text().splitlines() if self.world.gh_calls.exists() else []  # a folder project never calls gh
        state = json.loads(Path(f"{self.world.gh}.json").read_text())
        return [(call[0], *target) for call, target in zip(state.get("calls", []), state.get("targets", []), strict=True)]


def accepted(fixture, stage, evidence):
    fixture.script(evidence)
    identifier = fixture.ask()
    require(asyncio.run(fixture.tick(stage)) == "done" and fixture.queue.show(identifier)["status"] == "done",
            f"{evidence} did not complete the issue: {fixture.claims(identifier)}")
    return identifier


def refused(fixture, stage, evidence, reason, expected_calls):
    """One answer whose citation is refused: the claim is retried with `reason` in it, without echoing the citation. Returns the
    issue, still waiting for its retry, and the claim's reason."""
    before = len(fixture.calls())
    fixture.script(evidence)
    identifier = fixture.ask()
    require(asyncio.run(fixture.tick(stage)) == "retry", f"{evidence} was not refused: {fixture.claims(identifier)}")
    (claim,) = fixture.claims(identifier)
    why = claim[3]
    require(claim[:3] == ("released", "retry", None) and why.startswith(REFUSED) and reason in why and evidence[0] not in why,
            f"{evidence}: the refusal was {claim}")
    require(fixture.calls()[before:] == expected_calls, f"{evidence}: gh took {fixture.calls()[before:]}, not {expected_calls}")
    return identifier, why


def drop(fixture, identifier):
    """Cancel an issue whose retry is not the point, so the next tick claims the next one."""
    fixture.sql("UPDATE issues SET status = 'canceled' WHERE id = ?", fixture.queue.show(identifier)["id"])


def prove_members(fixture):
    stage = fixture.stage(member_targets(fixture.pair)[0])
    a, b, first = fixture.a, fixture.b, fixture.first
    evidence = [f"b/extra.txt:1@{b}", f"commit:b@{b}", f"commit:b@{first}", f"a/only-a.txt:1@{a}"]
    if fixture.github:  # pull requests and runs exist on GitHub only
        evidence += ["pr:b#3", f"ci:b:{RUN} on {b}", "pr:a#7"]
    identifier = accepted(fixture, stage, evidence)
    (result,) = fixture.sql("SELECT result FROM claims WHERE issue_id = ?", fixture.queue.show(identifier)["id"])[0]
    require(json.loads(result)["answers"][0]["evidence"] == evidence, f"the stored answer cites {result}")
    mine = ", ".join(f"{key} {head}" for key, head in (("a", a), ("b", b)))
    prompt = fixture.prompt(0)
    require(mine in prompt and "commit:<member>@" in prompt, "the prompt does not give each member's head and the qualified forms")
    require(f"a: {a}" in prompt and f"b: {b}" in prompt, "the prompt's history is not labelled by member")
    if fixture.github:
        calls = fixture.calls()
        require(all(named == served for _, named, served in calls), f"a call reached another origin than it named: {calls}")
        require(sorted(calls) == sorted([("pr view", OTHER, OTHER), ("api", OTHER, OTHER), ("pr view", GITHUB, GITHUB)]),
                f"b's pull request and run, and a's pull request, each went to its own origin: {calls}")
    else:
        require(not fixture.calls(), f"a folder project reached gh: {fixture.calls()}")
    print("PASS a project of two members: b/<path>:<line>@<head> and commit:b@<sha> (on GitHub also pr:b#<n> and ci:b:<id> on <sha>) are accepted beside a's, "
          "the prompt names each member's head and the qualified forms, and a lookup reaches its own member's origin or none")


def prove_refusals(fixture):
    stage = fixture.stage(member_targets(fixture.pair)[0])
    a, b = fixture.a, fixture.b
    # A pull request that exists only in a, cited as b's (a path only in a, on folders): the lookup goes to b's origin, which has none. The retry is told why.
    first, reason, calls = ("pr:b#7", "pull request", [("pr view", OTHER, OTHER)]) if fixture.github else (f"b/only-a.txt:1@{b}", "file", [])
    identifier, why = refused(fixture, stage, [first], reason, calls)
    fixture.script([f"b/extra.txt:1@{b}"])
    require(asyncio.run(fixture.tick(stage)) == "done" and fixture.queue.show(identifier)["status"] == "done", "the retried session was not accepted")
    require(json.dumps(why) in fixture.prompt(0), "the retried session was not told why")
    unqualified = [f"extra.txt:1@{b}", f"commit:{b}"]
    cases = [([f"commit:b@{a}"], "history"), ([f"b/only-a.txt:1@{b}"], "file"), *(([cite], "member") for cite in unqualified), ([f"zz/extra.txt:1@{b}"], "member")]
    if fixture.github:
        many = [f"pr:{key}#{number}" for key, number in (("a", 7), ("b", 3), ("b", 4), ("a", 5), ("b", 5), ("a", 6))]
        cases += [*(([cite], "member") for cite in ("pr:3", f"ci:{RUN} on {b}", "pr:zz#3")), (many, str(MAX_GITHUB_LOOKUPS))]
    for evidence, reason in cases:
        drop(fixture, refused(fixture, stage, evidence, reason, [])[0])
    print("PASS a path only in a cited as b's, a commit of a cited as b's, each unqualified form and an unknown member (on GitHub also a pull "
          "request only in a, the unqualified pr and ci forms and more than the lookup cap) are refused with their reason and without echoing the citation; the first "
          "refusal is retried once and the next session is told why")


def prove_one_member(fixture):
    stage = fixture.stage(solo(fixture.solo.served, goal=True))
    identifier = accepted(fixture, stage, [f"lattice/state/database.py:15@{fixture.a}", f"commit:{fixture.a}", *(["pr:7"] if fixture.github else [])])
    require(fixture.queue.show(identifier)["status"] == "done", "the one-member answer was not accepted")
    require("folder of several repositories" not in fixture.prompt(0) and f"Head sha: {fixture.a}" in fixture.prompt(0),
            "the one-member prompt changed")
    drop(fixture, refused(fixture, stage, [f"a/lattice/state/database.py:15@{fixture.a}"], "file", [])[0])
    print("PASS a project of one member keeps its unqualified citations and prompt, and reads a member-qualified one as a path")


def main(scratch):
    for github in (False, True):  # the members are folders, then repositories on GitHub, whose pull request and run citations only it has (c5e deletes the second pass with the route)
        (where := scratch / ("github" if github else "folders")).mkdir()
        fixture = Pair(where, github)
        prove_members(fixture)
        prove_refusals(fixture)
        prove_one_member(fixture)
    print("member citations proved")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-citations-") as directory:
        main(Path(directory).resolve())
