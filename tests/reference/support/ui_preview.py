"""Show the built UI on seeded data with no real run: the API from source, an owner session, and a loopback forwarder.

Run after `pnpm build`, from the repo root:
    PYTHONPATH=tests/reference uv run --locked --no-python-downloads --python 3.15.2 \
        python tests/reference/support/ui_preview.py [--scenario full|empty|none] [--no-session] [--member] [--fail 'GET ^/api/'] \
        [--refuse-answers already_answered] [--delay-answers 3] [--host-config /abs/host.json]

Seeds go through the owner API and the local queue, the routes the proofs use. Faults act in the forwarder only."""

import argparse
import asyncio
from contextlib import closing, contextmanager
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import random
import re
from secrets import token_hex
import shutil
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep, time
from urllib.parse import unquote, urlsplit

from http_oracle import LOOPBACK, ROOT, require
from support.api_server import OWNER, args, available_port, private_file, request, write_profiles
from worker_verify import report, row

from lattice.api.http import MAX_BODY_BYTES, MAX_SUBMISSION_BYTES, SUBMISSION_OWNER
from lattice.auth.routes import SESSION_COOKIE
from lattice.auth.store import AuthStore
from lattice.localqueue.queue import LOCAL_AGENT, LocalQueue, capacity_for
from lattice.state.assignments import NativeCompletion
from lattice.state.database import open_db
from lattice.state.queue import DispatchConfig, QueueScope
from lattice.state.ownership import LIVE_CHECK_FAILED
from lattice.worker.dispatcher_models import DispatcherCurrent, DispatcherReport

MEMBER = 202  # a signed-in member who is not the owner: `--member` browses as them
PROJECTS = {"BEACON": "beacon", "SHIPYARD": "shipyard", "QUIET": "quiet", "ATLAS": "atlas", "HARBOR": "harbor", "LEDGER": "ledger", "DOCK": "dock",
            "BACKSTAGE": "backstage", "ENCORE": "encore", "REPRISE": "reprise", "SEXTANT": "sextant", "CINDER": "cinder", "LANTERN": "lantern",
            "CANDLE": "candle", "TIDE": "tide", "FERRY": "ferry", "PIER": "pier", "QUAY": "quay", "WHARF": "wharf", "JETTY": "jetty", "SHOAL": "shoal", "REEF": "reef"}
LEASE = 86_400  # the part being checked stays claimed for the whole preview
BEAT = 600  # the longest report interval the API takes; a report is live for twice that, so resend at half
METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE")
ANSWERS = re.compile(r"/api/issues/[^/]+/answers")
OWNER_AUTH = re.compile(r"auth/(session|members(/[0-9]+)?)")  # what Settings reads and writes; sign-in and sign-out stay stubbed
MAX_DELAY_SECONDS = 60
NO_SIGN_IN = b"The real app sends you to GitHub sign-in here; the preview has none.\n"
DROPPED = {"host", "cookie", "origin", "connection", "keep-alive", "proxy-connection", "te", "upgrade"}
PROOF = report("verified", [row("d1", "pnpm check"), row("d2", "bash tests/reference/run.sh")])
LONG = ("A deliberately long title that keeps going so the layout has to wrap or truncate it without breaking the row, "
        "the lane, the sidebar or the decision panel, and that still reads as a sentence when it is finally cut off "
        "somewhere near the end of three hundred characters of plain words, and then a stop.")


def private_copy(ui, scratch):
    """The export copied with no group or world write bit, which the API refuses and Next writes on some chunks."""
    copy = Path(shutil.copytree(ui, scratch / "ui", copy_function=shutil.copyfile))
    for path in (copy, *copy.rglob("*")):
        path.chmod(path.stat().st_mode & ~0o022)
    return copy


@contextmanager
def api(scratch, ui, host_config=None, *, owner=OWNER, issue_db=None):
    """The API from source on temporary databases, with a synthetic OAuth secret and one long owner session.

    With host_config the API keeps the real HOME, where the provider CLIs keep their logins (CODEX_HOME is ~/.codex)."""
    folder = scratch / "auth"
    folder.mkdir(mode=0o700)
    store = AuthStore(folder / "auth.sqlite")
    require(store.bootstrap_owner(owner) is not None, "create the owner")
    session = store.create_session(owner, now=int(time()), ttl=LEASE)
    require(session is not None, "create the owner session")
    require(store.admit_member(session, str(MEMBER), clock=time) is not None, "admit the member")
    member = store.create_session(MEMBER, now=int(time()), ttl=LEASE)
    require(member is not None, "create the member session")
    secret = private_file(folder / "oauth", token_hex(32).encode())
    (folder / "auth.sqlite").chmod(0o600)
    if issue_db is None:
        issue_db = scratch / "lattice.sqlite"
        issue_db.touch(mode=0o600)
        with closing(open_db(issue_db)):
            pass
    port = available_port()
    command = [sys.executable, "-I", "-B", "-m", "lattice.api", *map(str, args(
        folder / "auth.sqlite", issue_db, secret, port, origin=f"https://{LOOPBACK}:{port}",
        repos_dir=write_profiles(scratch, PROJECTS), host_config=host_config)), "--ui-dir", str(private_copy(ui, scratch))]
    home = Path.home() if host_config else scratch
    env = {"PATH": str(Path(sys.executable).parent), "HOME": str(home), "TMPDIR": str(scratch)}
    log = scratch / "api.log"
    with log.open("wb") as output, subprocess.Popen(
        command, cwd=scratch, env=env, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
    ) as server:
        try:
            marker = f"Uvicorn running on http://{LOOPBACK}:{port} ".encode()
            deadline = monotonic() + 15
            while marker not in log.read_bytes() and server.poll() is None and monotonic() < deadline:
                sleep(0.1)
            require(marker in log.read_bytes(), f"the API did not start; its log is {log.read_text()[-2000:]!r}")
            yield port, session, member, issue_db
        finally:
            server.terminate()
            server.wait(timeout=10)


def session_spans(stage, model, names=("worker",)):
    """A run span, its agent phase and one session per name by `model`, in order: what the worker reports when a run ends."""
    return [{"spanId": "run", "kind": "run", "name": stage, "startMs": 0, "endMs": 90_000, "status": "ok"},
            {"spanId": "agent", "parentId": "run", "kind": "phase", "name": "agent", "startMs": 0, "endMs": 90_000, "status": "ok"},
            *({"spanId": "session" if len(names) == 1 else f"session{n}", "parentId": "agent", "kind": "session", "name": name,
               "startMs": n * 1_000, "endMs": 90_000, "status": "ok", "attrs": {"model": model}} for n, name in enumerate(names, 1))]


class Seeder:
    """Owner calls through the API, machine calls through each project's local queue."""

    def __init__(self, port, session, issue_db):
        self.port, self.issue_db = port, issue_db
        authority = f"{LOOPBACK}:{port}"
        self.owner = {"host": authority, "cookies": {SESSION_COOKIE: session}, "origin": f"https://{authority}"}
        self.config = DispatchConfig(capacity_for(2), PROJECTS, "beacon")  # two verify slots: one stays held by F1
        self.keys, self.fixtures, self.beat = {}, [], None

    def call(self, method, path, expected=200, body=None):
        return json.loads(request(self.port, method, path, expected, **self.owner, body=body)[1])

    def project(self, key, name):
        project = self.call("POST", "/api/projects", 201, {"key": key, "name": name})["project"]
        self.keys[project["id"]] = key
        return project["id"]

    def ask(self, project, title, stage, **fields):
        body = {"projectId": project, "title": title, "description": f"{title}.", "stage": stage, **fields}
        return self.call("POST", "/api/issues", 201, body)["issue"]

    def record(self, fixture, issue, note):
        self.fixtures.append((fixture, issue["identifier"], self.keys[issue["projectId"]], note))

    def claim(self, issue, stage):
        """Claim at stage in the issue's project, which must hand out this issue and no other."""
        repo = PROJECTS[self.keys[issue["projectId"]]]
        queue = LocalQueue(self.issue_db, self.config, QueueScope(LOCAL_AGENT, repo))
        taken = asyncio.run(queue.claim(stage, LOCAL_AGENT, LEASE, token_hex(8), project_id=issue["projectId"], repo=repo))
        got = taken.job.issue.identifier if taken.job else None
        require(got == issue["identifier"], f"the {stage} claim took {got}, not {issue['identifier']}")
        return queue, taken.claim

    def talk(self, queue, claim, issue, stage, rows, model=None, session=None):
        """Store a closed session's transcript through the telemetry route the worker uses: a string is something said, a tuple
        the tools used, each a name or (name, detail). `model` makes the session that model's; `session` adds span fields."""
        said = []
        for item in rows:
            said += [{"kind": "assistant", "text": item}] if isinstance(item, str) else [
                {"kind": "assistant", "text": "", "tool": tool} if isinstance(tool, str) else
                {"kind": "assistant", "text": tool[1], "tool": tool[0]} for tool in item]
        spans = [{"kind": "run", "name": stage, "spanId": "run", "startMs": 0, "status": "open"},
                 {"kind": "phase", "name": "agent", "spanId": "agent", "parentId": "run", "startMs": 0, "status": "open"},
                 {"kind": "session", "name": "worker", "spanId": "session1", "parentId": "agent", "startMs": 0, "endMs": 1,
                  "status": "ok", "transcript": said, **({"attrs": {"model": model}} if model else {}), **(session or {})}]
        asyncio.run(queue.telemetry(issue["id"], claim.token, {"spans": spans}))

    def advance(self, issue, stage, next_stage, result, reason="advanced", publication=None, native=None, model=None, talk=(), names=("worker",)):
        """`model` makes the run's session that model's, so the run reads as made by it; with `talk` it rides the transcript's session."""
        queue, claim = self.claim(issue, stage)
        if model and not talk:
            asyncio.run(queue.telemetry(issue["id"], claim.token, {"final": True, "spans": session_spans(stage, model, names)}))
        if talk:
            self.talk(queue, claim, issue, stage, talk, model)
        asyncio.run(queue.complete(issue["id"], claim.token, "advanced", reason, result,
                                   next_stage=next_stage, publication=publication, native=native))

    def finish(self, issue, stage, result, talk=()):
        queue, claim = self.claim(issue, stage)
        if talk:
            self.talk(queue, claim, issue, stage, talk)
        asyncio.run(queue.complete(issue["id"], claim.token, "done", "done", result))

    def retry(self, issue, stage, talk=()):
        """A claim given back for another try, as a worker that ran out of time does."""
        queue, claim = self.claim(issue, stage)
        if talk:
            self.talk(queue, claim, issue, stage, talk)
        asyncio.run(queue.release(issue["id"], claim.token, {"kind": "retry", "reason": "The session ran out of time"}))

    def park(self, issue, stage, code, reason, questions=None, oracle=None, record=None):
        """`oracle` is the decider's answers to the questions: the park is then answered by Lattice, not the owner."""
        queue, claim = self.claim(issue, stage)
        body = ({"kind": "owner", "code": code, "reason": reason} | ({"questions": questions} if questions else {}) | ({"oracle": oracle} if oracle else {})
                | ({"record": record} if record else {}))
        asyncio.run(queue.release(issue["id"], claim.token, body))
        return claim.id

    def repair(self, issue, stage, listed, hold=True):
        """The live check `issue` is at fails: it files its one repair and waits on it. `hold` parks the repair in the backlog, so
        no later claim at its stage takes it; its id."""
        queue, claim = self.claim(issue, stage)
        repair = {"listed": listed, "omitted": 0, "reply": "The change is merged and fails its live check; to undo it, revert its PR."}
        receipt = asyncio.run(queue.release(issue["id"], claim.token, {"kind": "repair", "reason": LIVE_CHECK_FAILED, "repair": repair}))
        filed = receipt.targets[0].targetIssueId
        if hold:
            self.call("PATCH", f"/api/issues/{filed}", body={"status": "backlog"})
        return filed

    def ship(self, issue, pr, proof=True, said=(None, None), model=None, publication=None, branch=None):
        """Build, verify (with recorded checks unless proof is False) and merge, as one PR, then live check an issue with no parent;
        the merge records no telemetry.
        `said` is the build's and the verify's own summary; None leaves it out. `model` makes both runs' sessions that model.
        `publication` rides the build's completion. With `branch` the merge delivers to that branch of a folder, as a folder's change does."""
        built, checked = said
        pulled = {} if branch else {"pr": pr}  # a folder's change is delivered to its branch, in no pull request
        self.advance(issue, "build", "verify", {**pulled, "linesChanged": {"additions": 40 + pr, "deletions": 9},
                                                **({"output": {"summary": built}} if built else {})}, model=model, publication=publication)
        self.advance(issue, "verify", "merge", {**pulled, **({"output": checking(checked)} if proof else {})}, model=model)
        merged = {**pulled, "merge": f"m{pr}", **({"branch": branch} if branch else {})}
        with closing(open_db(self.issue_db)) as db:
            (parent,) = db.execute("SELECT parent_id FROM issues WHERE id = ?", (issue["id"],)).fetchone()
        if parent:
            return self.finish(issue, "merge", merged)
        self.advance(issue, "merge", "verify", merged)  # an issue with no parent is done by its live check, a verify after the merge
        # A passing live check records the verifier's checks, as `_live` in lattice/stages/verify.py does.
        self.finish(issue, "verify", merged | ({"doneWhen": ["The change is on its branch", "The checks pass"]} if branch else {"live": f"default-branch@m{pr}"}) | ({"output": PROOF} if proof else {}))

    def publish(self, parent, parts, edges=(), plan=None, said=None, talk=(), planned=None, shown=None, model=None, names=("worker",)):
        """The plan stage publishes parts {key: (title, stage)} with edges (part, blocker); returns {key: issue}. `planned`
        is the plan's own {key: title} when it lists more parts than are published; `shown` adds the planner's prose and rounds. `plan` is
        the plan itself, the result a plan stage completes with, or a str: a legacy plan's markdown around its fence."""
        if plan is None:
            chunks = [{"id": key, "title": title, "files": []} for key, title in (planned or {key: title for key, (title, _) in parts.items()}).items()]
            plan = plan_doc(parent["title"], ["Each part merged"], chunks, ["Anything the ask did not name"])
        result = plan if isinstance(plan, dict) else {"plan": plan}
        children = [{"key": key, "title": title, "description": f"{title}.", "stage": stage}
                    for key, (title, stage) in parts.items()]
        self.advance(parent, "plan", "close", {**result, **({"summary": said} if said else {}), **(shown or {})}, "plan ready", {
            "children": children, "edges": [{"issue": issue, "dependsOn": blocker} for issue, blocker in edges]}, talk=talk, model=model, names=names)
        published = {item["title"]: item for item in self.call("GET", f"/api/issues/{parent['id']}")["children"]}
        return {key: published[title] for key, (title, _) in parts.items()}

    def bind(self, leaf, folder):
        """Binds a part's every claim to a folder, as a plan over several folders does, by the leaf's own assignment under its parent's plan."""
        with closing(open_db(self.issue_db)) as db, db:
            plan, source = db.execute("SELECT c.id, c.issue_id FROM claims c WHERE c.stage = 'plan' AND c.issue_id = (SELECT parent_id FROM issues WHERE id = ?)", (leaf["id"],)).fetchone()
            db.execute("INSERT INTO leaf_assignments (plan_claim, leaf, project, github, source_issue, chunk_plan, title, description, scope) "
                       "SELECT ?, id, project_id, ?, ?, ?, title, description, '{}' FROM issues WHERE id = ?", (plan, folder, source, plan, leaf["id"]))
            db.execute("UPDATE claims SET assignment_id = (SELECT id FROM leaf_assignments WHERE leaf = ?) WHERE issue_id = ?", (leaf["id"], leaf["id"]))

    def depend(self, issue, blocker):
        self.call("POST", f"/api/issues/{issue['id']}/dependencies", 201, {"dependsOn": blocker["id"]})


def checking(summary=None):
    """The recorded checks, with the verifier's own summary when it gave one."""
    return PROOF | {"summary": summary} if summary else PROOF


def builds(*titles):
    return {f"p{index}": (title, "build") for index, title in enumerate(titles, 1)}


def seed_done(seed, shipyard):
    """F13 F14 F19 F15 F16, newer than the twenty filler asks so they lead the finished list."""
    f13 = seed.ask(shipyard, "Ship the release notes page", "plan")
    parts = seed.publish(f13, builds("Render the notes from tags", "Link the notes from the footer"))
    seed.ship(parts["p1"], 61, said=("I made the notes page build its list from the release tags.",
                                     "I opened the page and checked that every tag shows up as a note."))
    second = parts["p2"]
    seed.advance(second, "build", "verify", {"pr": 62})
    seed.advance(second, "verify", "merge", {"pr": 62, "output": PROOF})
    seed.advance(second, "merge", "build", {"pr": 62}, "head moved after verification")
    seed.advance(second, "build", "verify", {"pr": 62})
    seed.advance(second, "verify", "merge", {"pr": 62})  # this attempt recorded no checks
    seed.finish(second, "merge", {"pr": 62, "merge": "m62"})
    seed.finish(f13, "verify", {"output": checking("I checked the whole notes page again and everything works together.")})
    seed.record("F13", f13, "done; p1 freshly verified, p2's passing verification superseded by a later build")
    f14 = seed.ask(shipyard, "Rename the export button", "build")
    seed.ship(f14, 63, proof=False)
    seed.record("F14", f14, "done with no proof recorded")
    f19 = seed.ask(shipyard, "Fix the broken avatar upload", "build")
    seed.ship(f19, 64, said=("The avatar fix. " + "It is a very long summary. " * 15, None))
    seed.record("F19", f19, "done as one PR, no parts, freshly verified; its build summary is 400 characters, so it is not shown")
    f15 = seed.ask(shipyard, "Which cache does the sidebar read?", "answer")
    seed.finish(f15, "answer", {"verdict": "answered", "answers": [{
        "answer": "The sidebar reads the workspace query cache, refreshed every few seconds.",
        "evidence": ["src/lib/api.ts:146", "lattice/state/work.py:213"]}], "summary":
        "I looked through the sidebar code and found that it reads one shared cache that keeps itself fresh."})
    seed.record("F15", f15, "answered question with evidence")
    f16 = seed.ask(shipyard, "Who approved the old billing flow?", "answer")
    seed.finish(f16, "answer", {"verdict": "unanswered", "reason": "Nothing in the repo records it"})
    seed.record("F16", f16, "answered question with answers null")


def seed_words(seed, shipyard):
    """F23 F24 F25: what each agent said, where the old rule showed the wrong words or the wrong row."""
    f23 = seed.ask(shipyard, "Rotate the deploy key", "build")
    leaked = "ghp_" + "a1B2c3D4" * 5  # token-shaped, built here: posted raw, the queue stores it as [hidden]
    seed.ship(f23, 80, said=(f"I rotated the key {leaked} in the \u202esettings.", f"I checked the new key {leaked} works."))
    seed.record("F23", f23, "build and verify summaries posted with a token-shaped string and a right-to-left override: shown as "
                            "[hidden] with no override on the finished page and in the part's strip")
    f24 = seed.ask(shipyard, "Add the audit log", "plan")
    parts = seed.publish(f24, {"a": ("Write the log", "build"), "b": ("Show the log", "build")})
    seed.advance(parts["a"], "build", "verify", {"pr": 81})
    seed.advance(parts["b"], "build", "verify", {"pr": 82})
    seed.advance(parts["a"], "verify", "merge", {"pr": 81, "output": {"summary": "I checked that the log records every change."}})
    seed.advance(parts["b"], "verify", "merge", {"pr": 82, "output": {"summary": "I opened the log page and checked it lists the changes."}},
                 talk=["I opened the log page.", ("Read", "Grep"), "Every change I made is in the list, newest first."])
    seed.call("PATCH", f"/api/issues/{parts['b']['id']}", body={"priority": 1})  # the part checked last merges first
    seed.finish(parts["b"], "merge", {"pr": 82, "merge": "m82"})
    seed.finish(parts["a"], "merge", {"pr": 81, "merge": "m81"})
    seed.finish(f24, "verify", {"output": PROOF},  # the whole ask's check said nothing of its own
                talk=["I read the whole audit log feature again.", ("Read", "Read", "Bash"), "The log and its page work together."])
    seed.record("F24", f24, "two parts merged in the reverse of the order they were checked: What happened says the second check; "
                            "the second part's verify and the parent's final verify have transcripts")
    f25 = seed.ask(shipyard, "Split the billing screen", "plan")
    group = seed.publish(f25, {"g": ("Billing group", "plan")}, said="I split the billing screen into one group.")["g"]
    leaf = seed.publish(group, builds("Show the invoices"), said="I split the billing group into one part.")["p1"]
    seed.ship(leaf, 83, said=(None, "I checked that the invoices show."))
    seed.finish(group, "verify", {"output": checking("I checked the whole billing group works together.")},
                talk=["I looked over the billing group as a whole.", ("Glob",), "The group holds together."])
    seed.record("F25", f25, "a part with parts of its own: its Plan step and its Check step each carry their own words; "
                            "the group's final verify has a transcript")


def seed_retry(seed, shipyard):
    """F26: a part whose first build was given back and built again, with a transcript each; its planning row and the ask's own check have none."""
    f26 = seed.ask(shipyard, "Export the audit log", "plan")
    part = seed.publish(f26, builds("Write the export file"))["p1"]
    seed.retry(part, "build", talk=["I started on the export file.", ("Read",), "I ran out of time before finishing."])
    seed.advance(part, "build", "verify", {"pr": 84}, talk=["I wrote the export file.", ("Edit", "Bash")])
    seed.advance(part, "verify", "merge", {"pr": 84, "output": PROOF})
    seed.finish(part, "merge", {"pr": 84, "merge": "m84"})
    seed.finish(f26, "verify", {"output": PROOF})
    seed.record("F26", f26, "a part whose first build was retried; the retried and the second build have transcripts, its other steps none")


def seed_retried_part(seed, project):
    """F27: a part whose first build was given back before it had any story row: its transcript sits on the parent's planning row, read under the part."""
    f27 = seed.ask(project, "Import the audit log", "plan")
    part = seed.publish(f27, builds("Read the import file"), said="I split the import into one part.")["p1"]
    seed.retry(part, "build", talk=["I opened the import file.", ("Read",), "I ran out of time reading it."])
    seed.record("F27", f27, "a part's first build was retried and nothing since: the transcript on the ask's Plan step is the part's, and opens from the part's strip")


UNSAFE = "<script>alert('x')</script>\n\n<img src=x onerror=\"alert('img')\">\n\n[a bad link](javascript:alert(1)) and [the spec](https://example.com/spec)"


def plan_doc(goal, done_when, chunks, out_of_scope=("The export button", "Old logs")):
    """A plan as the plan stage completes with it."""
    return {"goal": goal, "done_when": done_when, "out_of_scope": list(out_of_scope), "chunks": chunks}


def plan_fence(goal, done_when, chunks):
    """A plan as an older planner wrote it: one ```json plan fence in markdown."""
    return "```json plan\n" + json.dumps(plan_doc(goal, done_when, chunks)) + "\n```"


def seed_plan_pages(seed, project):
    """F33 F34: the plan and session pages. Seeded right after F17, so each claim in this project finds only its own issue."""
    f33 = seed.ask(project, "Summarise the import log", "plan")
    chunks = [{"id": "A", "title": "Read the import log", "depends": [], "demo": "The log's rows print in order", "files": ["src/import.ts"]},
              {"id": "B", "title": "Write the summary", "depends": ["A"], "demo": "The summary shows totals", "files": ["src/summary.ts", "src/a.ts"]}]
    done_when = ["The log is read without errors", "The summary shows the totals", "The summary page loads on phones"]
    prose = f"## Why two parts\n\nThe summary builds on the rows the reader returns, so **A** comes first.\n\n- one\n- two\n\n{UNSAFE}\n"
    rounds = [{"round": 1, "verdict": "replan", "model": "gpt-6.2-astra", "family": "codex", "repaired": []},
              {"round": 2, "verdict": "pass", "model": "gpt-6.2-astra", "family": "codex", "repaired": ["B"]}]
    parts = seed.publish(f33, builds("Read the import log", "Write the summary"), [("p2", "p1")],
                         plan=plan_doc(f33["title"], done_when, chunks), shown={"prose": prose, "rounds": rounds}, model="claude-opus-5-5",
                         names=("scope", "planner", "critic"))
    first = parts["p1"]
    queue, claim = seed.claim(first, "build")
    seed.talk(queue, claim, first, "build", [
        "I read the importer before changing it.", (("Read", "src/a.ts"), ("Grep", "src"), ("Glob", "src/**/*.ts"), ("Read", "src/import.ts")),
        f"Here is the plan:\n\n1. Parse rows\n2. Sort them\n\n`readLog()` now streams. {UNSAFE}",
        (("Edit", "src/import.ts"),), (("Bash", "pnpm"), ("Read", "src/b.ts"), "constructor"), "Done; the rows print in order."],
        session={"endMs": 252_000, "inputTokens": 1_200, "outputTokens": 9_400, "cacheReadTokens": 310_000, "cacheCreationTokens": 18_000,
                 "attrs": {"model": "claude-opus-5-5", "family": "claude", "mode": "fresh", "turns": 14}})
    asyncio.run(queue.complete(first["id"], claim.token, "advanced", "advanced", {"pr": 71}, next_stage="verify"))
    queue, claim = seed.claim(first, "verify")
    codex = session_spans("verify", "gpt-6.2-astra")
    # Codex counts cached tokens inside its input, so input covers the cache reads.
    codex[2] |= {"inputTokens": 160_000, "outputTokens": 3_000, "cacheReadTokens": 120_000, "cacheCreationTokens": 0,
                 "attrs": {"model": "gpt-6.2-astra", "family": "codex", "mode": "fresh", "turns": 6}}
    asyncio.run(queue.telemetry(first["id"], claim.token, {"final": True, "spans": codex}))
    asyncio.run(queue.complete(first["id"], claim.token, "advanced", "advanced", {"pr": 71, "output": PROOF}, next_stage="merge"))
    seed.finish(first, "merge", {"pr": 71, "merge": "m71"})
    seed.ship(parts["p2"], 72)
    seed.finish(f33, "verify", {"output": checking("I read the whole summary page again."), "doneWhen": done_when})
    seed.record("F33", f33, "plan page: prose with rounds and an XSS payload, two parts, Done when d1 d2 met and d3 not; "
                            "part A's build is a Claude session with tool details, its check a Codex session with no transcript, its merge no session")
    f34 = seed.ask(project, "Trim the import log", "plan")
    legacy = f"# Trim the log\n\nKeep the last week only.\n\n{plan_fence(f34['title'], ['Old rows are gone'], [{'id': 'A', 'title': 'Trim the rows'}])}"
    seed.ship(seed.publish(f34, builds("Trim the rows"), plan=legacy)["p1"], 73)
    seed.finish(f34, "verify", {"output": checking()})
    seed.record("F34", f34, "a legacy plan: its markdown sits beside the fence and shows as the full plan")


def seed_held_build(seed, project):
    """F28: a one-piece ask whose only build is claimed and has a transcript. Releasing that claim for retry empties its story while the transcript stays readable.
    Seeded before F27 so F27's retry claim cannot take it; once released it waits, and no later fixture claims in this project."""
    f28 = seed.ask(project, "Sort the audit log", "build")
    queue, claim = seed.claim(f28, "build")
    seed.talk(queue, claim, f28, "build", ["I started sorting the log.", ("Read",), "Sorting by date now."])
    seed.record("F28", f28, "a one-piece ask whose build is claimed with a transcript: release the claim for retry and the story empties")


def seed_shipyard(seed, shipyard):
    f8 = seed.ask(shipyard, "Tidy the onboarding copy", "build")
    seed.park(f8, "build", "blocked", "The ask does not say which screens to change")
    seed.record("F8", f8, "edit park, no question")
    f9 = seed.ask(shipyard, "Speed up the search index", "build")
    seed.advance(f9, "build", "verify", {"pr": 57})
    seed.advance(f9, "verify", "merge", {"pr": 57, "output": PROOF})
    seed.park(f9, "merge", "full-ci-not-green", "The gate check is not green at the verified head")
    seed.record("F9", f9, "send-back park, no question (Retry)")
    f20 = seed.ask(shipyard, "Split the settings page", "plan")
    seed.park(f20, "plan", "already-published", "Its plan was already published")
    seed.record("F20", f20, "stuck park already-published, no Retry")
    f35 = seed.ask(shipyard, "Rename the export button", "plan")
    seed.park(f35, "plan", "needs-input", "One question before planning", [
        {"q": "What should the export button be called? " + LONG * 2, "options": [], "recommendation": "", "blocking": True}])
    seed.record("F35", f35, "planning park with one long question and no options: answered from a text box")
    seed_done(seed, shipyard)
    seed_retry(seed, shipyard)
    seed_words(seed, shipyard)
    f21 = seed.ask(shipyard, "Move payments to the new provider", "plan")
    parts = seed.publish(f21, {"m": ("Add the provider client", "build"), "g": ("Switch the checkout", "plan")},
                         [("g", "m")])
    seed.ship(parts["m"], 70)
    seed.publish(parts["g"], {"x": ("Route checkout through the client", "build")})
    seed.record("F21", f21, "merged part blocks a group holding another part")
    f18 = seed.ask(shipyard, "Drop the legacy CSV export", "plan")
    seed.call("PATCH", f"/api/issues/{f18['id']}", body={"status": "canceled"})
    seed.record("F18", f18, "canceled ask")
    f22 = seed.ask(shipyard, "Is the sidebar cache shared between tabs?", "answer")
    seed.finish(f22, "answer", {"verdict": "answered", "answers": [{"answer": "No. Each tab keeps its own cache."}]})
    seed.record("F22", f22, "answered question with no evidence")


def seed_f1(seed, beacon):
    f1 = seed.ask(beacon, "Redesign the route map", "plan")
    parts = seed.publish(f1, builds("Draw the stations", "Lay out the route", "Animate the train",
                                    "Add the route data", "Check the layout on phones"),
                         [("p2", "p4"), ("p5", "p2"), ("p1", "p2"), ("p3", "p5"), ("p3", "p1")],
                         said="I split the route into five parts.")
    follow_up = {"kind": "follow-up", "title": "Cache the route data between visits", "done_when": "A second visit reads it from the cache",
                 "evidence": [{"kind": "command", "command": "pnpm test route", "result": "The route data is fetched again on every visit"}]}
    seed.ship(parts["p4"], 41, model="claude-opus-5-5", said=("I added the route data the stations read.", "I checked that every station shows."),
              publication={"discovered": [follow_up]})
    seed.ship(parts["p2"], 42, model="claude-sonnet-5-5")
    asked = [{"q": "Should the stations use the brand colour?", "options": ["Yes", "No"], "recommendation": "Yes", "blocking": True},
             {"q": "Should the route line be dashed while a part is blocked?", "options": ["Yes", "No"], "recommendation": "No", "blocking": True}]
    seed.park(parts["p1"], "build", "decided", "Lattice answered two questions itself", asked, {"verdict": "answered", "answers": [
        {"index": 0, "answer": "Yes", "evidence": ["decide:0123456789ab", "The brand colour is already used by every other map in the app."]},
        {"index": 1, "answer": "No", "evidence": ["decide:0123456789ab"]}]})
    seed.park(parts["p1"], "build", "needs-input", "Two questions before drawing", [
        {"q": "Should the old route URL keep working?", "options": ["Keep the old route", "Redirect to the new route"],
         "recommendation": "Redirect to the new route", "blocking": True},
        {"q": "Where should the station legend live?", "options": [],
         "recommendation": "Ship behind the existing setting", "blocking": False}])
    seed.advance(parts["p5"], "build", "verify", {"pr": 43}, model="claude-opus-5-5", talk=["I read the route layout.", ("Read", "Edit"), "The layout now follows the new route."])
    queue, claim = seed.claim(parts["p5"], "verify")
    tool = {"kind": "tool", "parentId": "session", "startMs": 1_000, "endMs": 2_000, "status": "ok"}
    asyncio.run(queue.telemetry(parts["p5"]["id"], claim.token, {"spans": [
        {"spanId": "run", "kind": "run", "name": "verify", "startMs": 0, "status": "open"},
        {"spanId": "agent", "parentId": "run", "kind": "phase", "name": "agent", "startMs": 0, "status": "open"},
        {"spanId": "session", "parentId": "agent", "kind": "session", "name": "worker", "startMs": 0, "status": "open", "attrs": {"model": "claude-opus-5-5"}},
        {"spanId": "tool1", "name": "Read", **tool}, {"spanId": "tool2", "name": "Grep", **tool}]}))
    held = DispatcherCurrent(claimId=claim.id, issueId=parts["p5"]["id"], stage="verify", phase="agent")
    seed.beat = (queue, DispatcherReport(agent=LOCAL_AGENT, state="running", intervalSeconds=BEAT, current=held))
    seed.record("F1", f1, "five parts: p4 filed a follow-up, two merged, p1 had a park Lattice answered then one the owner must, "
                          "p5 was built with a transcript and its check is running with a model and two tool calls, p3 not started")


def seed_pull_trace(seed, beacon):
    """Asks whose pull request or lack of one the trace shows. Seeded before the other beacon asks, so each build claim finds only its own."""
    ask = seed.ask(beacon, "Add a trip summary card", "plan")
    github = "example-owner/beacon"
    members = {"beacon": github}
    chunk = {"repo": "beacon", "demo": "demo", "files": [], "criteria": [], "gate_cmd": "true", "scope": {"goal": "Ship it", "criteria": []}}
    seed.advance(ask, "plan", "close", {"chunks": 1}, "planned", {"children": [{"key": "card", "title": ask["title"], "description": json.dumps(chunk), "stage": "build"}], "edges": []},
                 native=NativeCompletion(beacon, None, members))
    (child,) = seed.call("GET", f"/api/issues/{ask['id']}")["children"]
    f23 = {**child, "projectId": beacon}
    queue = LocalQueue(seed.issue_db, seed.config, QueueScope(LOCAL_AGENT, "beacon"))
    assignment = asyncio.run(queue.assignment(f23["id"], "build", asyncio.run(queue.runs(f23["id"]))))
    require(assignment is not None, "the plan settled with the native binding left no assignment for the build")
    seed.advance(f23, "build", "verify", {"pr": 45}, native=NativeCompletion(beacon, assignment.id, members))
    seed.record("F26", f23, f"built with the native binding: its PR #45 links to {github}")
    f24 = seed.ask(beacon, "Tune the station labels", "build")
    seed.advance(f24, "build", "verify", {"output": {"summary": "I tidied the station labels."}})
    seed.record("F27", f24, "built and named no PR: reads Built, no pull-request line, one summary line")
    f28 = seed.ask(beacon, "Colour the route lines", "build")
    seed.advance(f28, "build", "verify", {"pr": 46, "output": {"summary": 42}}, model="claude-sonnet-5-5")
    seed.record("F28", f28, "built with a summary that is not a string: no summary line")


def seed_beacon(seed, beacon):
    seed_f1(seed, beacon)
    seed_pull_trace(seed, beacon)
    f3 = seed.ask(beacon, "Add offline maps", "plan")
    parts = seed.publish(f3, builds("Sync on reconnect", "Draw cached tiles", "Show the offline badge", "Cache the tiles"),
                         [("p2", "p4"), ("p3", "p4"), ("p1", "p2"), ("p1", "p3")])
    seed.ship(parts["p4"], 44)
    seed.record("F3", f3, "diamond numbered against its dependency order, its first part merged")
    f2 = seed.ask(beacon, "Export trips as GPX", "plan")
    chain = seed.publish(f2, builds("Write the GPX encoder", "Add the export endpoint", "Add the export button"),
                         [("p2", "p1"), ("p3", "p2")])
    seed.record("F2", f2, "three-part chain")
    f4 = seed.ask(beacon, "Translate the app", "plan")
    fan = seed.publish(f4, builds("Extract the strings", *(f"Translate to language {n}" for n in range(1, 7))),
                       [(f"p{n}", "p1") for n in range(2, 8)])
    for n in range(7, 10):
        extra = seed.ask(beacon, f"Translate to language {n}", "build", parentId=f4["id"])
        seed.depend(extra, fan["p1"])
    seed.record("F4", f4, "nine-wide fan-out from one part")
    f5 = seed.ask(beacon, "Polish the settings screen", "plan")
    seed.publish(f5, builds("Align the toggles", "Fix the dark mode colours", "Shorten the labels"))
    seed.record("F5", f5, "parts with no edges")
    f6 = seed.ask(beacon, "Share a trip link", "plan")
    shared = seed.publish(f6, builds("Make the share link", "Open a shared link"))
    seed.depend(shared["p1"], chain["p1"])
    seed.record("F6", f6, f"a part blocked by {chain['p1']['identifier']}, outside the ask")
    f7 = seed.ask(beacon, LONG, "plan")
    seed.publish(f7, {"p1": (LONG, "build"), "p2": ("A short part", "build")})
    seed.record("F7", f7, "ask and part with 300-character titles")
    f11 = seed.ask(beacon, "Add trip statistics", "plan")
    seed.publish(f11, builds("Count the distance", "Show the totals"))
    seed.record("F11", f11, "readable plan, no part started")
    f12 = seed.ask(beacon, "Improve the start-up time", "plan")
    seed.publish(f12, builds("Defer the map load"), plan="The planner wrote prose here instead of a plan block.")
    seed.record("F12", f12, "plan unreadable")
    f10 = seed.ask(beacon, "Let riders save favourite stops", "plan")
    seed.record("F10", f10, "just filed")


LAYERS = [4, 4, 12, 4, 12, 2, 3, 4, 5, 4, 3, 2, 1]
SKIPS = (((4, 5), (2, 6)), ((8, 0), (6, 0)), ((10, 2), (8, 4)), ((7, 3), (4, 11)))  # parts that also wait for a part two or three layers back
STEPS = ("Map the old checkout", "Write the new totals", "Price every basket", "Check the stock", "Take the card details", "Send the receipt",
         "Handle a declined card", "Refund a return", "Show the order history", "Email the courier", "Print the labels", "Test both phones",
         "Switch everyone to the new checkout")


def layered_deps():
    """Each part (layer, n) waits for the parts of the layer before it that sit under it, sometimes a neighbour too, and the SKIPS."""
    rng = random.Random(11)
    deps = {(i, j): set() for i, width in enumerate(LAYERS) for j in range(width)}
    for i in range(1, len(LAYERS)):
        width, before = LAYERS[i], LAYERS[i - 1]
        for j in range(width):
            mine = {j * before // width} if width >= before else {k for k in range(before) if k * width // before == j}
            if rng.random() < 0.35:
                near = [k for k in (min(mine) - 1, max(mine) + 1) if 0 <= k < before]
                if near:
                    mine.add(rng.choice(near))
            deps[(i, j)] = {(i - 1, k) for k in mine}
    for part, blocker in SKIPS:
        deps[part].add(blocker)
    return deps


def seed_big(seed, project, title, started):
    """60 parts in 13 layers; only the last is published with the plan, the rest are filed under the ask. With `started` the first six
    layers are done and the seventh's three parts, the only ones that can be claimed, are numbered 1 to 3: the first is parked on a
    question, the other two are claimed and held."""
    ask = seed.ask(project, title, "plan")
    deps = layered_deps()
    last = (len(LAYERS) - 1, 0)
    names = {(layer, n): LONG if started and (layer, n) == (8, 0) else f"{STEPS[layer]}, part {n + 1}" for layer, n in deps} | {last: STEPS[-1]}
    planned = {f"p{i}": names[part] for i, part in enumerate(sorted(deps), 1)}
    parts = {last: seed.publish(ask, {"p60": (STEPS[-1], "build")}, planned=planned)["p60"]}
    for (layer, n) in sorted(deps.keys() - {last}):
        fields = {"status": "done"} if started and layer < 6 else {"priority": n + 1} if started and layer == 6 else {}
        parts[layer, n] = seed.ask(project, names[layer, n], "build", parentId=ask["id"], **fields)
    for part, blockers in sorted(deps.items()):
        for blocker in sorted(blockers):
            seed.depend(parts[part], parts[blocker])
    if started:
        seed.park(parts[6, 0], "build", "needs-input", "One question before starting", [
            {"q": "Should a declined card keep the basket?", "options": ["Keep the basket", "Empty it"], "recommendation": "Keep the basket", "blocking": True}])
        for n in (1, 2):
            seed.claim(parts[6, n], "build")
    return ask


def seed_group_park(seed, atlas):
    """F31: one part parked on a question, one canceled, and a group that planned one shipped part whose own final check is parked."""
    f31 = seed.ask(atlas, "Move the invoices to the new ledger", "plan")
    parts = seed.publish(f31, {"g": ("Switch the ledger", "plan"), "a": ("Import the old invoices", "build"), "b": ("Print the old ledger", "build")},
                         talk=["I looked at how invoices are stored.", ("Read", "Grep"), "I split the move into a group and two parts."])
    seed.call("PATCH", f"/api/issues/{parts['b']['id']}", body={"status": "canceled"})
    seed.park(parts["a"], "build", "needs-input", "One question before importing", [
        {"q": "Should the old invoice numbers be kept?", "options": ["Keep them", "Renumber"], "recommendation": "Keep them", "blocking": True}])
    leaf = seed.publish(parts["g"], builds("Write the new ledger"))["p1"]
    seed.ship(leaf, 90)
    seed.park(parts["g"], "verify", "full-ci-not-green", "CI is not green on main")
    seed.record("F31", f31, "the group's own final check is parked with no question (Retry), one part parked on a question, one canceled; "
                            "the group has no dot on the map; the ask's planning run has a transcript")


def seed_no_stage(seed, atlas):
    """F32: an ask with no stage of its own, holding a group whose planning run has a transcript."""
    f32 = seed.ask(atlas, "Add dark mode to the dashboard", None)
    group = seed.ask(atlas, "Restyle the dashboard", "plan", parentId=f32["id"])
    seed.publish(group, builds("Swap the dashboard colours"), said="I split the restyle into one part.",
                 talk=["I read the dashboard styles.", ("Read",), "One part is enough."])
    seed.record("F32", f32, "no stage, so no run and no step of its own; its story lists the group's planning transcript")


def seed_canceled_rest_done(seed, atlas):
    """F39: one part shipped and one canceled, nothing else: All together is done."""
    f39 = seed.ask(atlas, "Retire the old export", "plan")
    parts = seed.publish(f39, builds("Remove the export button", "Delete the export logs"))
    seed.call("PATCH", f"/api/issues/{parts['p2']['id']}", body={"status": "canceled"})
    seed.ship(parts["p1"], 91)
    seed.record("F39", f39, "one part shipped and one canceled: All together is done, the canceled card stays on the map")


def seed_failed_live_check(seed, atlas):
    """F40: its one part merged, then the ask's own live check failed and it waits on its repair: the Live check stop reads failed."""
    f40 = seed.ask(atlas, "Add the export filter", "plan")
    seed.ship(seed.publish(f40, builds("Filter the export rows"))["p1"], 92)
    seed.repair(f40, "verify", ["[d1] the filter is missing on main."])
    seed.record("F40", f40, "its part merged, then its own live check failed and it waits on its repair: the Live check stop reads failed, and nothing asks you")


def checked_ask(seed, harbor, title, part, pr):
    """An ask whose live check met its Done when: the trace holds a met proof."""
    ask = seed.ask(harbor, title, "plan")
    seed.ship(seed.publish(ask, builds(part))["p1"], pr)
    done_when = ["The import page loads", "Every column has its new name"]
    seed.finish(ask, "verify", {"output": checking(f"I checked every column on the import page for {title}."), "doneWhen": done_when},
                talk=["I read the import page.", ("Read",), "Every column has its new name."])
    require(seed.call("GET", f"/api/issues/{ask['id']}/trace")["proof"]["state"] == "met", f"{title}: its check did not leave a met proof")
    return ask


def reopen(seed, harbor, ask, title):
    """A new part, left unbuilt so no later claim takes it, clears the ask's proof."""
    part = seed.ask(harbor, title, "build", parentId=ask["id"])
    require(seed.call("GET", f"/api/issues/{ask['id']}/trace")["proof"] is None, f"{ask['identifier']}: its proof was not cleared")
    return part


def seed_live_check_stops(seed, harbor):
    """F41 F42 F43 F44, in a project of their own, in the order their claims need: the retried check holds the last verify slot."""
    f41 = seed.ask(harbor, "Add the import filter", "plan")
    seed.ship(seed.publish(f41, builds("Filter the import rows"))["p1"], 95)
    filed = seed.repair(f41, "verify", ["[d1] the import filter is missing on main."])
    f42 = seed.ask(harbor, "Trim the import log", "plan")
    seed.ship(seed.publish(f42, builds("Shorten the log lines"))["p1"], 96)
    seed.call("PATCH", f"/api/issues/{f42['id']}", body={"status": "done"})
    seed.record("F42", f42, "its part merged and the ask was marked done by hand, with no proof recorded: the Live check stop reads no result")
    f43 = checked_ask(seed, harbor, "Rename the import columns", "Rename the first column", 97)
    f44 = checked_ask(seed, harbor, "Order the import columns", "Sort the first column", 98)
    seed.call("PATCH", f"/api/issues/{filed}", body={"status": "todo"})
    change = seed.call("GET", f"/api/issues/{filed}")["issue"]
    seed.advance(change, "plan", "build", {"plan": "Fix the import filter."})
    seed.ship(change, 99)  # done before the reopened parts exist, so no other build or verify is open; F41 goes back to its live check
    reopen(seed, harbor, f43, "Rename the last import column")
    seed.record("F43", f43, "done, then reopened by a new part: its proof is cleared, Evidence says no current check result, then the last check's words and a link to it")
    part = reopen(seed, harbor, f44, "Sort the last import column")
    seed.call("PATCH", f"/api/issues/{part['id']}", body={"status": "canceled"})  # an open part blocks done
    seed.call("PATCH", f"/api/issues/{f44['id']}", body={"status": "done"})
    seed.record("F44", f44, "like F43, then its new part canceled and the ask marked done by hand: the Live check stop reads no result, not passed from the check before the new part")
    seed.claim(f41, "verify")  # held, and not reported live: the run still reads active
    seed.record("F41", f41, f"its live check failed, its repair {change['identifier']} was filed, and once that was done the check is being tried again: "
                "the Live check stop reads running, not failed")


def seed_cycles(seed, atlas):
    """F36 F37: parts of different groups wait on each other, so the groups are linked. Only plans are claimed here."""
    f36 = seed.ask(atlas, "Rename the ledger terms", "plan")
    two = seed.publish(f36, {key: (f"Group {key}", "plan") for key in "ab"})
    groups = {key: seed.publish(two[key], builds(f"Edit {key} one", f"Edit {key} two")) for key in "ab"}
    seed.depend(groups["a"]["p2"], groups["b"]["p1"])
    seed.depend(groups["b"]["p2"], groups["a"]["p1"])
    seed.record("F36", f36, "two groups whose parts wait on each other both ways: linked with each other, in one column")
    f37 = seed.ask(atlas, "Untangle the ledger modules", "plan")
    three = seed.publish(f37, {**{key: (f"Group {key}", "plan") for key in "abc"}, "d": ("Tidy the leftovers", "build")})
    ring = {key: seed.publish(three[key], builds(f"Edit {key} one", f"Edit {key} two")) for key in "abc"}
    for key, blocker in (("a", "b"), ("b", "c"), ("c", "a")):
        seed.depend(ring[key]["p2"], ring[blocker]["p1"])
    seed.depend(three["d"], ring["c"]["p1"])
    seed.record("F37", f37, "three groups in a ring (a2 waits on b1, b2 on c1, c2 on a1) and a fourth part that waits on c1: the three linked in one column, the fourth after")


def seed_atlas(seed, atlas):
    """Seeded in the order the claims need: each fixture's claims find only its own builds, and every slot is free again before the
    two builds F29 holds."""
    seed_group_park(seed, atlas)
    seed_failed_live_check(seed, atlas)  # before F39, whose finished part would leave its own live check claimable
    seed_canceled_rest_done(seed, atlas)
    seed_no_stage(seed, atlas)
    f29 = seed_big(seed, atlas, "Rebuild checkout on both phones", True)
    seed.record("F29", f29, "60 parts in 13 layers, 4 links skipping a layer: 38 done, one parked on a question, two being built, one title over 200 characters")
    f30 = seed_big(seed, atlas, "Rebuild checkout on both phones, again", False)
    seed.record("F30", f30, "the same 60 parts just planned: nothing started, nothing parked, nothing done")
    seed_cycles(seed, atlas)


def priced_run(seed, issue, stage, next_stage, result, sessions, publication=None):
    """A run whose sessions, each (name, model, input and output tokens or None), are reported with those counts: a priced model with counts is priced."""
    queue, claim = seed.claim(issue, stage)
    spans = session_spans(stage, "unset", tuple(name for name, *_ in sessions))
    for span, (_, model, tokens) in zip(spans[2:], sessions):
        span["attrs"] = {"model": model}
        if tokens:
            span |= {"inputTokens": tokens[0], "outputTokens": tokens[1], "cacheReadTokens": 0, "cacheCreationTokens": 0}
    asyncio.run(queue.telemetry(issue["id"], claim.token, {"final": True, "spans": spans}))
    asyncio.run(queue.complete(issue["id"], claim.token, "advanced", "advanced", result, next_stage=next_stage, publication=publication))


def seed_priced(seed, ledger):
    """F45 F46: an ask with priced plan and build sessions and one unpriced build session (its cost reads "—"), and a comment that is markup."""
    f45 = seed.ask(ledger, "Total the ledger by month", "plan")
    chunks = {"p1": "Sum the March rows", "p2": "Sum the April rows"}
    plan = plan_doc(f45["title"], ["Each part merged"], [{"id": key, "title": title, "files": []} for key, title in chunks.items()], ["Anything the ask did not name"])
    priced_run(seed, f45, "plan", "close", plan, [("planner", "claude-opus-5-5", (90_000, 6_000)), ("critic", "claude-sonnet-5-5", (40_000, 2_000))], {
        "children": [{"key": key, "title": title, "description": f"{title}.", "stage": "build"} for key, title in chunks.items()], "edges": []})
    parts = {item["title"]: item for item in seed.call("GET", f"/api/issues/{f45['id']}")["children"]}
    priced_run(seed, parts[chunks["p1"]], "build", "verify", {"pr": 120, "linesChanged": {"additions": 40, "deletions": 3}}, [("worker", "claude-opus-5-5", (120_000, 8_000))])
    priced_run(seed, parts[chunks["p2"]], "build", "verify", {"pr": 121, "linesChanged": {"additions": 30, "deletions": 2}}, [("worker", "claude-mystery-9", (50_000, 3_000))])
    seed.record("F45", f45, "two parts built: the first by a priced model (a cost shows), the second by a model with no price (its cost reads —); the plan's planner and critic are both priced")
    seed.call("POST", f"/api/issues/{f45['id']}/comments", 201, {"body": "<script>alert(1)</script>", "notifyPm": False})
    seed.record("F46", f45, "a comment whose body is <script>alert(1)</script>: the conversation shows it as plain text")


def lives(seed, ask):
    """The ask's verify runs, oldest first, each as served: whether it is the live check."""
    return [run["liveCheck"] for run in seed.call("GET", f"/api/issues/{ask['id']}/trace")["runs"] if run["stage"] == "verify"]


def seed_live_runs(seed, dock):
    """F47 F48 F49, in a project of their own, in the order their claims need: F47 stays at merge and F49's part stays at plan, so no later claim takes them."""
    f48 = seed.ask(dock, "Name the export file", "build")
    done_when = ["pnpm check passes", "The reference run passes"]
    merged = {"pr": 130, "merge": "m130"}
    seed.advance(f48, "build", "verify", {"pr": 130, "linesChanged": {"additions": 40, "deletions": 9}})
    seed.advance(f48, "verify", "merge", {"pr": 130, "output": checking(), "doneWhen": done_when})
    seed.advance(f48, "merge", "verify", merged)
    seed.finish(f48, "verify", merged | {"live": "default-branch@m130", "output": checking(), "doneWhen": done_when})
    require(seed.call("GET", f"/api/issues/{f48['id']}/trace")["proof"]["state"] == "met", "F48: its live check left no met proof")
    require(lives(seed, f48) == [False, True], "F48: its verify runs are not pre-merge then live")
    seed.record("F48", f48, "merged and then live checked: the Live check stop reads passed and lists only the second verify; The work lists the first verify with the build and merge")
    f49 = seed.ask(dock, "Sort the export file", "build")
    seed.ship(f49, 131)
    seed.ask(dock, "Sort the export file by date", "plan", parentId=f49["id"])
    seed.record("F49", f49, "its own build, merge and live check, then a part was added: The work still shows its own runs, and the part shows beside it")
    f47 = seed.ask(dock, "Zip the export file", "build")
    seed.advance(f47, "build", "verify", {"pr": 132, "linesChanged": {"additions": 40, "deletions": 9}})
    seed.advance(f47, "verify", "merge", {"pr": 132, "output": checking(), "doneWhen": ["pnpm check passes", "The reference run passes"]})
    require(lives(seed, f47) == [False], "F47: its pre-merge verify reads as live")
    require(seed.call("GET", f"/api/issues/{f47['id']}/trace")["proof"]["state"] == "met", "F47: its pre-merge verify left no met proof")
    seed.record("F47", f47, "its verify passed before the merge, which has not run: the Live check stop reads queued, not passed; The work lists that verify")


def plan_sessions(sessions):
    """A live plan claim's spans: each session (name, model, closed, said) in launch order, a millisecond apart; an open one has no end."""
    return [{"spanId": "run", "kind": "run", "name": "plan", "startMs": 0, "status": "open"},
            {"spanId": "agent", "parentId": "run", "kind": "phase", "name": "agent", "startMs": 0, "status": "open"},
            *({"spanId": f"session{n}", "parentId": "agent", "kind": "session", "name": name, "startMs": n, "attrs": {"model": model},
               **({"endMs": n + 30_000, "status": "ok"} if closed else {"status": "open"}),
               **({"transcript": [{"kind": "assistant", "text": text} for text in said]} if said else {})}
              for n, (name, model, closed, said) in enumerate(sessions, 1))]


def seed_behind(seed, backstage):
    """F50 F51 F52, in a project of their own, in the order their plan claims need: F52 is given back first, then F50 (put first in
    line) is claimed and held, so its plan claim is the one at a time and F52 stays waiting."""
    f51 = seed.ask(backstage, "Count the stage hands", "plan")
    priced_run(seed, f51, "plan", "close", plan_doc(f51["title"], ["The count prints"], [{"id": "p1", "title": "Count them", "files": []}]),
               [("scope", "claude-opus-5-5", None), ("planner", "gpt-6.2-astra", None), ("critic", "claude-opus-5-5", None)],
               {"children": [{"key": "p1", "title": "Count them", "description": "Count them.", "stage": "build"}], "edges": []})
    seed.record("F51", f51, "planned by a Codex planner that kept no transcript: the plan is published and the Map shows its part")
    f52 = seed.ask(backstage, "Sweep the stage", "plan")
    queue, claim = seed.claim(f52, "plan")
    asyncio.run(queue.telemetry(f52["id"], claim.token, {"final": True, "spans": session_spans("plan", "claude-opus-5-5", ("planner", "planner"))}))
    asyncio.run(queue.release(f52["id"], claim.token, {"kind": "retry", "reason": "The session ran out of time"}))
    seed.record("F52", f52, "a plan run from before sessions were named by role, every session called planner, given back: Behind the scenes reads Session 1 and Session 2, never a critic")
    f50 = seed.ask(backstage, "Hang the stage lights", "plan", priority=1)
    queue, claim = seed.claim(f50, "plan")
    asyncio.run(queue.telemetry(f50["id"], claim.token, {"spans": plan_sessions([
        ("scope", "claude-opus-5-5", True, ["I read the lighting rig's code."]), ("planner", "gpt-6.2-astra", True, ()),
        ("critic", "claude-opus-5-5", False, ["The cues need the rig first."])])}))
    seed.record("F50", f50, "planning now: Reading the code, then a Codex planner that ended with no transcript, then the critic, each with its model and time; "
                "the owner sees each one's last line (the planner's reads no transcript recorded), and with --member the same rows with no text")


def seed_replan(seed, encore):
    """F53: a plan published, then the ask sent back from build to the planner, whose new plan claim is held."""
    f53 = seed.ask(encore, "Tune the encore", "plan")
    seed.advance(f53, "plan", "build", {"plan": plan_fence(f53["title"], ["The encore plays"], [{"id": "p1", "title": "Tune it"}])})
    seed.advance(f53, "build", "plan", {"reason": "The ask needs a new plan"})
    queue, claim = seed.claim(f53, "plan")
    asyncio.run(queue.telemetry(f53["id"], claim.token, {"spans": plan_sessions([("planner", "claude-opus-5-5", False, ["I am planning the encore again."])])}))
    seed.record("F53", f53, "planned once, then sent back to the planner, which is planning again: the panel shows Behind the scenes with the new run's "
                "planner and its line, not the old plan's Map")


def seed_queued_replan(seed, reprise):
    """F54: a plan published, then the ask sent back from build to the planner, with no new plan claim yet."""
    f54 = seed.ask(reprise, "Reprise the finale", "plan")
    seed.advance(f54, "plan", "build", {"plan": plan_fence(f54["title"], ["The finale plays"], [{"id": "p1", "title": "Reprise it"}])},
                 model="claude-opus-5-5", names=("planner",))
    seed.advance(f54, "build", "plan", {"reason": "The ask needs a new plan"})
    seed.record("F54", f54, "planned once by a planner, then sent back to the planner, which has not started: Behind the scenes reads "
                "Waiting for the planner to start., shows none of the old plan's sessions and asks for no transcript")


def seed_full(seed):
    quiet = seed.project("QUIET", "Quiet")
    shipyard = seed.project("SHIPYARD", "Shipyard")
    beacon = seed.project("BEACON", "Beacon")
    atlas = seed.project("ATLAS", "Atlas")
    harbor = seed.project("HARBOR", "Harbor")
    ledger = seed.project("LEDGER", "Ledger")
    dock = seed.project("DOCK", "Dock")
    f17 = seed.ask(quiet, "Set up the quiet project", "build")
    seed.ship(f17, 1)
    seed.record("F17", f17, "the quiet project's oldest finished ask, older than the 20 newest finished asks")
    f38 = seed.ask(quiet, "Add the quiet mode toggle", "build")
    seed.advance(f38, "build", "verify", {"pr": 2})
    seed.advance(f38, "verify", "merge", {"pr": 2, "output": checking()})
    seed.advance(f38, "merge", "verify", {"pr": 2, "merge": "m2"})
    seed.repair(f38, "verify", ["[d1] the toggle is missing on main."])
    seed.record("F38", f38, "merged, then its live check failed and it waits on its repair: Evidence shows the check failed with its first finding")
    seed_plan_pages(seed, quiet)
    for n in range(1, 21):
        seed.ask(shipyard, f"Finished shipyard ask {n}", "build", status="done")
    seed_shipyard(seed, shipyard)
    seed_beacon(seed, beacon)
    seed_atlas(seed, atlas)
    seed_held_build(seed, quiet)
    seed_live_check_stops(seed, harbor)
    seed_retried_part(seed, quiet)  # in the project with no other builds waiting: its retried build stays claimable
    seed_priced(seed, ledger)
    seed_live_runs(seed, dock)
    seed_behind(seed, seed.project("BACKSTAGE", "Backstage"))
    seed_replan(seed, seed.project("ENCORE", "Encore"))
    seed_queued_replan(seed, seed.project("REPRISE", "Reprise"))
    seed_publishing(seed)


BRANCH = "lattice/{}-1a2b"


def landed(seed, project, title, said, commits=(), unknown=False):
    """A finished ask whose change sits on its branch in the folder, as a folder's does: a plan that started on the owner's own unpushed `commits` (the
    newest five are named), or that could not count them (`unknown`), a build with its summary, a passing check, and the merge that delivered it to the branch with no pull request; not published."""
    ask = seed.ask(project, title, "plan")
    branch = BRANCH.format(ask["identifier"].lower())
    start = [{"folder": ask["identifier"].split("-")[0].lower(), "commits": list(commits[:5]), "unpushed": None if unknown else len(commits)}] if commits or unknown else []
    seed.advance(ask, "plan", "build", {"scope": {"goal": title, "done_when": ["It works"]}, **({"start": start} if start else {})})
    seed.ship(ask, 90 + len(ask["identifier"]), said=(said, said), branch=branch)
    return ask, branch


def press(seed, ask):
    """The owner presses Publish: the parts filed, by identifier."""
    return seed.call("POST", f"/api/issues/{ask['identifier']}/publish")["parts"]


def seed_publishing(seed):
    """Publish card states: FERRY not published with seven unpushed commits; PIER waiting for checks, with Stop publishing; SHOAL not published, its unpushed commits not countable; REEF stopped by the owner; QUAY stopped, a fix having changed seven CI files;
    WHARF published to two repos, the first with a red check on main; JETTY published to one and kept in the other, which has no GitHub remote."""
    ferry = seed.project("FERRY", "Ferry")
    ask, _ = landed(seed, ferry, "Show the crossing times", "I put the crossing times in a table that reads from the timetable file.",
                    ("Add the tide data", "Tidy the table header", "Rename the timetable file", "Fix the ferry names", "Add the Sunday sailings", "Drop the old map", "Start the timetable"))
    seed.record("F70", ask, "finished, on its branch, not published; seven unpushed commits of the owner's went into it")
    pier = seed.project("PIER", "Pier")
    ask, _ = landed(seed, pier, "Add the berth map", "I drew the berths on a map and linked each berth to its tide table.")
    (part,) = press(seed, ask)
    seed.park(seed.call("GET", f"/api/issues/{part}")["issue"], "merge", "publish-checks", f"parked:publish-checks:example-owner/pier@{'a' * 40}:1",
              [{"q": "Waiting for the checks on pull request 4, which clears by itself.", "options": [], "recommendation": "", "blocking": True}],
              record={"pull": {"github": "example-owner/pier", "number": 4}})
    seed.record("F71", ask, "published: the pull request is waiting for its checks, and linked")
    quay = seed.project("QUAY", "Quay")
    ask, branch = landed(seed, quay, "Move the ticket office", "I moved the ticket office to the east gate and updated the signs that point to it.")
    (part,) = press(seed, ask)
    seed.park(seed.call("GET", f"/api/issues/{part}")["issue"], "merge", "blocked",
              "stopped", [{"q": f"Lattice's fix changes CODEOWNERS and 6 more, which decide whether the checks pass, so it pushed and merged nothing. Look at 3f9a1c2 on {branch}: press Publish again to approve them.",
                           "options": [], "recommendation": "", "blocking": True}],
              record={"gateFiles": ["CODEOWNERS", ".github/workflows/ci.yml", ".github/workflows/lint.yml", ".github/workflows/release.yml", ".github/actions/setup/action.yml"],
                      "gateMore": 2})  # a stop before the push: no pull request exists yet
    seed.record("F72", ask, "stopped: a fix changed seven CI files; the card asks the owner to approve them with Publish again, and the ask is in Needs you")
    ask, _ = landed(seed, seed.project("SHOAL", "Shoal"), "Mark the shallows", "I marked the shallows on the chart.", unknown=True)
    seed.record("F75", ask, "finished, not published; GitHub could not be checked when it started and the folder never fetched, so the card says it may send commits that cannot be counted")
    ask, _ = landed(seed, seed.project("REEF", "Reef"), "Chart the reef", "I charted the reef edge.")
    (part,) = press(seed, ask)
    seed.call("PATCH", f"/api/issues/{part}", 200, {"status": "canceled"})
    seed.record("F76", ask, "publishing was stopped by the owner before anything merged; the card says what stays on GitHub and offers Publish again")
    seed_pair(seed, seed.project("WHARF", "Wharf"), "Rename the harbour pages", published=("api", "web"), red="api", number="F73")
    seed_pair(seed, seed.project("JETTY", "Jetty"), "Move the jetty lights", published=("api",), red=None, number="F74")


def seed_pair(seed, project, title, published, red, number):
    """A split ask delivered to the folders api and web, and pressed: those of `published` merged (the `red` one with a failed check on main afterwards),
    the other kept on its branch for want of a GitHub remote."""
    ask = seed.ask(project, title, "plan")
    branch = BRANCH.format(ask["identifier"].lower())
    titles = {"p1": "Change the API routes", "p2": "Change the web links"}
    plan = {"goal": ask["title"], "done_when": ["Both folders hold the change"], "out_of_scope": [],
            "chunks": [{"id": key, "title": name, "files": [f"{key}.txt"]} for key, name in titles.items()]}
    seed.advance(ask, "plan", "close", plan, "plan ready", {"children": [{"key": key, "title": name, "description": f"{name}.", "stage": "build"} for key, name in titles.items()], "edges": []})
    children = {item["title"]: item for item in seed.call("GET", f"/api/issues/{ask['id']}")["children"]}
    for position, (name, folder) in enumerate(zip(titles.values(), ("api", "web"), strict=True)):
        seed.ship(children[name], 80 + position, said=(f"I changed the {folder} side.", f"I checked the {folder} side against its criteria."), branch=branch)
        seed.bind(children[name], f"/work/{folder}")
    seed.finish(ask, "verify", {"doneWhen": ["Both folders hold the change"], "output": checking("Both folders hold the change.")})
    for count, (part, folder) in enumerate(zip(press(seed, ask), ("api", "web"), strict=True), 1):
        part = seed.call("GET", f"/api/issues/{part}")["issue"]
        if folder not in published:
            seed.finish(part, "merge", {"kept": f"No GitHub remote: the change stays on {branch}."})
            continue
        merged = {"head": f"m{79 + count}", "merge": "d" * 40, "pr": 40 + count, "branch": branch, "github": f"example-owner/{ask['identifier'].split('-')[0].lower()}-{folder}", "mergedAt": 1_700_000_000}
        seed.finish(part, "merge", merged | ({"mainChecks": ["check-run ci / gate failure"]} if folder == red else {}))
    seed.record(number, ask, f"split over two folders; published: {', '.join(published)}; red check on main: {red}")


class Forwarder(BaseHTTPRequestHandler):
    """Signs every browser request in as the owner, with the faults the options name; the server holds the settings."""

    def refused(self):
        """Allowlist: only the printed authority, and a write only from the printed origin, so a foreign page or host is never signed in."""
        authority = self.server.authority
        if self.request_version == "HTTP/0.9" or self.headers.get_all("Host") != [authority]:
            return True
        return self.command not in ("GET", "HEAD") and self.headers.get_all("Origin") != [f"http://{authority}"]

    def body_length(self):
        """Allowlist, checked before any read: no Transfer-Encoding and at most one decimal Content-Length within the API's limit. Returns (error, length)."""
        lengths = self.headers.get_all("Content-Length", ["0"])
        if "Transfer-Encoding" in self.headers or len(lengths) > 1 or not (lengths[0].isascii() and lengths[0].isdecimal()):
            return (400, {"error": {"code": "invalid_request", "message": "Preview takes one decimal Content-Length"}}), 0
        digits = lengths[0].lstrip("0") or "0"
        submission = self.command == "POST" and self.path == "/api/issues" and SUBMISSION_OWNER in self.headers
        limit = MAX_SUBMISSION_BYTES if submission else MAX_BODY_BYTES
        if len(digits) > len(str(limit)) or int(digits) > limit:
            return (413, {"error": {"code": "too_large", "message": f"Request body must be at most {limit} bytes"}}), 0
        return None, int(digits)

    def handle_any(self):
        if self.refused():
            return self.reply(403, {"error": {"code": "forbidden", "message": "Preview refuses a foreign host or origin"}})
        error, length = self.body_length()
        if error:
            return self.reply(*error)
        path = urlsplit(self.path).path
        # Decoded and without leading slashes, so an encoded or doubled slash never reaches the API's real sign-in.
        route = unquote(path).lstrip("/")
        if (route == "auth" or route.startswith("auth/")) and not OWNER_AUTH.fullmatch(route):
            return self.send(200, NO_SIGN_IN, "text/plain; charset=utf-8")
        body = self.rfile.read(length) if length else None
        options = self.server.options
        failing = options.failing
        answer = self.command == "POST" and ANSWERS.fullmatch(path)
        if failing and self.command == failing[0] and failing[1].search(path):
            return self.reply(503, {"error": {"code": "unavailable", "message": "Preview fault: this call fails"}})
        if answer and options.refuse_answers is not None:
            return self.reply(409, {"error": {"code": options.refuse_answers, "message": "Preview refused the answer"}})
        if answer and options.delay_answers:
            sleep(options.delay_answers)
        return self.relay(body)

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = handle_any

    def relay(self, body):
        authority = f"{LOOPBACK}:{self.server.api_port}"
        with closing(http.client.HTTPConnection(LOOPBACK, self.server.api_port, timeout=60)) as conn:
            conn.putrequest(self.command, self.path, skip_host=True, skip_accept_encoding=True)
            conn.putheader("Host", authority)
            for name, value in self.headers.items():
                if name.lower() not in DROPPED:
                    conn.putheader(name, value)
            if not self.server.options.no_session:
                conn.putheader("Cookie", f"{SESSION_COOKIE}={self.server.session}")
            if self.command not in ("GET", "HEAD"):
                conn.putheader("Origin", f"https://{authority}")
            conn.endheaders(body)
            with conn.getresponse() as response:
                data = response.read()
                response_length = response.getheader("Content-Length") if self.command == "HEAD" else None
                self.send_response_only(response.status)
                for name, value in response.getheaders():
                    if name.lower() not in ("transfer-encoding", "connection", "content-length"):
                        self.send_header(name, value)
        self.finish_body(data, response_length)

    def reply(self, status, error):
        self.send(status, json.dumps(error).encode(), "application/json")

    def send(self, status, data, content_type):
        self.send_response_only(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.finish_body(data)

    def finish_body(self, data, length=None):
        self.send_header("Content-Length", str(len(data) if length is None else length))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def log_message(self, *_):
        pass


def keep_reporting(queue, report):
    """Report now, then twice per live window for as long as the preview runs."""
    queue.report(report)

    def repeat():
        while True:
            sleep(BEAT / 2)
            queue.report(report)

    Thread(target=repeat, daemon=True).start()


def forwarder(api_port, session, options):
    server = ThreadingHTTPServer((LOOPBACK, 0), Forwarder)
    server.api_port, server.session, server.options = api_port, session, options
    server.authority = f"{LOOPBACK}:{server.server_address[1]}"
    return server


def seconds(text):
    value = float(text)
    if not 0 <= value <= MAX_DELAY_SECONDS:
        raise argparse.ArgumentTypeError(f"must be between 0 and {MAX_DELAY_SECONDS} seconds")
    return value


def error_code(text):
    if not re.fullmatch(r"[a-z][a-z_]*", text):
        raise argparse.ArgumentTypeError("must be lowercase letters and underscores, starting with a letter")
    return text


def options():
    parser = argparse.ArgumentParser(description="Preview the built UI on seeded data.")
    parser.add_argument("--scenario", choices=("full", "empty", "none"), default="full")
    parser.add_argument("--member", action="store_true", help="forward with an admitted member's session, not the owner's")
    parser.add_argument("--no-session", action="store_true", help="forward without the owner's session cookie")
    parser.add_argument("--fail", metavar="'METHOD REGEX'", help="answer 503 to calls of METHOD whose path matches REGEX")
    parser.add_argument("--refuse-answers", metavar="CODE", type=error_code, help="answer POSTs get 409 with this error code")
    parser.add_argument("--delay-answers", metavar="SECONDS", type=seconds, help="hold answer POSTs, then pass them on")
    parser.add_argument("--host-config", metavar="PATH", type=Path, help="host.json for the API's provider settings (Settings > Connections)")
    parsed = parser.parse_args()
    parsed.failing = None
    if parsed.fail is not None:
        method, _, pattern = parsed.fail.partition(" ")
        if method not in METHODS or not pattern or pattern[0].isspace():
            parser.error("--fail takes '<METHOD> <path regex>': a method, one space, then a regex that does not start with a space")
        try:
            parsed.failing = (method, re.compile(pattern))
        except re.error as error:
            parser.error(f"--fail regex: {error}")
    return parsed


def main():
    chosen = options()
    ui = ROOT / "out"
    if not (ui / "index.html").is_file():
        sys.exit(f"ui_preview: {ui / 'index.html'} is missing; run `pnpm build` first")
    for stop in (signal.SIGINT, signal.SIGTERM):
        signal.signal(stop, lambda *_: sys.exit(0))
    with TemporaryDirectory(prefix="lattice-ui-preview-") as directory, api(Path(directory), ui, chosen.host_config) as (port, session, member, db):
        seed = Seeder(port, session, db)
        if chosen.scenario == "full":
            seed_full(seed)
        elif chosen.scenario == "empty":
            seed.project("BEACON", "Beacon")
        if seed.beat:
            keep_reporting(*seed.beat)
        server = forwarder(port, member if chosen.member else session, chosen)
        for fixture in seed.fixtures:
            print(*fixture)
        print(f"Lattice UI preview ({chosen.scenario}): http://{LOOPBACK}:{server.server_address[1]}/", flush=True)
        try:
            server.serve_forever()
        finally:
            server.server_close()


if __name__ == "__main__":
    main()
