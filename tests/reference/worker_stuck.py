"""Prove, from an installed wheel, that work whose recovery is spent waits instead of closing its ask (the asks here allow one block, so they cannot be
planned again into smaller parts, which `worker_replan` proves). An ask of one block waits as `stuck` with its work kept and one press resumes it; a stuck
part of a split ask holds up only what depends on it, and the ask finishes after the answer; a second turn-limit hit is stuck too. An ask Lattice refuses
whole still closes with a reply, unless other work waits for it, and `followup` files it again."""

import asyncio
from contextlib import closing
import os
import json
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime
from tempfile import TemporaryDirectory

from folder_delivery import AUTHOR, BUILD, CHECK, PM, SCOPED, asked, controller_of, held_up, names_at, sessions, split_case, tip, verified
from http_oracle import require
from parent_verify import AUDIT, api_block, block
from support.project_http import install_wheel
from support.published import PLAN
from support.worker_world import require_exit
from worker_build import BUNDLE, COMMIT, OPENED, asking_about, clone_of, deciding
from worker_scope import SCOPE, SCOPE_MODEL, scripted as scope_scripted
from worker_verify import HONEST, REWORK, TWO, built, case, closing_view, finding, printed, report

from lattice.cli import worker as cli_worker
from lattice.localqueue.queue import LOCAL_AGENT, ONE_SLOT_EACH, LocalQueue
from lattice.runner.rundir import in_history
from lattice.state.database import open_db
from lattice.state.insights import get_insights
from lattice.state.retry import retry_issues
from lattice.state.queue import DispatchConfig, QueueScope
from lattice.state.trace import get_trace
from lattice.state.workflow import Context

SCRIPT = Path(__file__).resolve()
CLOSURES = "SELECT i.number, c.author_role, c.kind, c.body FROM issue_comments c JOIN issues i ON i.id = c.issue_id WHERE c.kind = 'closure' ORDER BY i.number, c.rowid"
STATUSES = "SELECT number, status FROM issues ORDER BY number"
# A build that needs a prerequisite, and the scope of that prerequisite, which would break a rule of the repo.
NEEDS = {"commands": [], "output": {**OPENED, "status": "blocked", "head": None, "discovered": [
    {"kind": "blocker", "title": "Exempt the helper from lint", "done_when": "lint skips the helper",
     "evidence": [{"kind": "file", "path": "tracked.txt", "line": 1, "observation": "lint refuses the helper's name"}]}]}}
RULE = "AGENTS.md says lint findings are fixed, never suppressed. Suppress this one?"
REFUSAL = {**SCOPED, "output": {**SCOPE, "done_when": [], "question": RULE}}


def database(root):
    return root.path / "db/lattice.sqlite"


def sql(root, statement, *values):
    with closing(sqlite3.connect(database(root), autocommit=True)) as db:
        return db.execute(statement, values).fetchall()


def capped(scratch, name):
    """A build sent back twice for the same verify finding: the second send-back is the same failure, so the ask is stuck at its next
    build claim, before a third build session."""
    again = built(2)
    world, root = case(scratch, name, [built(3), REWORK, again, REWORK, again, HONEST, HONEST], scoped=TWO)
    root.one_block()
    return world, root


def refused(scratch, name):
    """An ask that no repo of the project holds."""
    return case(scratch, name, [], scoped={**SCOPE, "done_when": [], "close": "It asks for a change to another product."})


def replayed(root, code):
    """The last release under `code` sent again with its claim's own token, as a worker that crashed after the queue took it would."""
    (token, issue, reason, stored) = sql(root, "SELECT token, issue_id, end_reason, result FROM claims WHERE code = ? ORDER BY rowid DESC LIMIT 1", code)[0]
    queue = LocalQueue(database(root), DispatchConfig(ONE_SLOT_EACH, {"LAT": "lattice"}, "lattice"), QueueScope(LOCAL_AGENT, "lattice"))
    body = {"kind": "owner", "code": code, "reason": reason, "questions": json.loads(stored)["questions"]}
    return asyncio.run(queue.release(issue, token, body)).replayed


def read(root, action, *args):
    with closing(open_db(database(root))) as db:
        return action(Context(db, lambda: datetime.now(UTC), "owner"), *args)


def prove_stuck(scratch):
    """The ask waits with one question that says what stopped it; the release replayed changes nothing; one press resumes it to done."""
    world, root = capped(scratch, "capped")
    result = root.worker()
    require_exit(result, 0, "capped")
    require(result.stdout == printed(root, "advance plan", *("advance build", "advance verify") * 2, "park build"), f"capped: the worker printed {result.stdout!r}")
    last = root.claims()[-1]
    require(last[:3] == ("released", "owner", "stuck") and last[3].startswith("stuck:build "), f"capped: claims {root.claims()}")
    require(Path(f"{world.claude}.taken").read_text() == "5", "capped: a third build session started")
    require(sql(root, CLOSURES) == [] and sql(root, STATUSES) == [(1, "backlog")], f"capped: {sql(root, CLOSURES)} {sql(root, STATUSES)}")
    trace = read(root, get_trace, root.identifier)
    (park,), view = trace["parks"], next(run for run in trace["runs"] if run["id"] == trace["latestRunId"])["view"]
    (question,) = park["questions"]
    require(question["q"].startswith("The build was sent back to the builder twice for the same reason") and "Latest finding: " in question["q"]
            and question["options"] == ["Try again"], f"capped: the owner is asked {question}")
    require(view["label"] == "Needs you · could not finish this part" and trace["neededOwner"] == 1, f"capped: the run reads {view}")
    require(root.identifier in root.run("list", "--parked").stdout, "capped: a stuck ask is not on the desk")
    # Bad input: the release replayed, and a worker with nothing answered.
    require(replayed(root, "stuck") and root.worker().stdout == "idle\n" and sql(root, STATUSES) == [(1, "backlog")], "capped: a stuck ask moved by itself")
    require_exit(root.run("answer", root.identifier, "Try again"), 0, "answer")
    again = root.worker()
    require(again.stdout.startswith("".join(f"advance {root.identifier} {stage}\n" for stage in ("build", "verify", "merge"))) and sql(root, STATUSES) == [(1, "done")],
            f"capped: the answer did not finish the ask: {again.stdout!r} {again.stderr!r} {root.claims()}")
    root.require_clean("capped")
    print("PASS a build sent back twice for the same finding waits as stuck, naming the stage and the finding, with nothing canceled; the release replayed "
          "changes nothing, and one answer takes the same ask to done")


def parted(scratch, name):
    """A split ask of three parts, `lat-2` waiting for `lat-3`: its world, the sessions of a part's builds and checks, each by the part it is for, and
    the sessions that end the ask."""
    titles = {chunk["id"]: chunk["title"] for chunk in PLAN["chunks"]}
    plan = {**PLAN, "chunks": [{key: value for key, value in chunk.items() if key != "split"} for chunk in PLAN["chunks"]]}
    world, root, folder, branch = split_case(scratch, name, plan)
    root.one_block()

    def of(leaf, chunk, build, *checks):
        # A build's prompt holds its check's match too, so an entry list names each part's builds first.
        return [{**one, "match": f"Branch: work/{leaf} "} for one in build], [{**one, "match": f'"title": "{titles[chunk]}", "description":'} for one in checks]

    ending = ({**verified("contract.txt", "api.txt", "page.txt"), "match": "live check of work that is merged"}, {**AUDIT, "match": ""}, {**PM, "match": ""})
    return world, root, folder, branch, of, ending


def prove_split(scratch):
    """One part of three is stuck: the part that does not need it lands, the one that does waits, and the part is tried again and the ask finishes, with no answer."""
    (contract, contract_check), (api, api_check), (page, page_check) = block("contract.txt"), api_block(), block("page.txt")
    world, root, folder, branch, of, ending = parted(scratch, "split")
    wrong = {"commands": ["test -f contract.txt"], "output": report("rework", findings=[finding("it says one line", lines=[("contract.txt", 1)])])}
    more = {"commands": [*AUTHOR, "printf 'two\\n' >> contract.txt", "git add -- contract.txt", COMMIT, *BUNDLE], "output": OPENED}

    # A rebuild and its check run a tier higher until the owner's answer.
    parts = [of("lat-3", "contract", [contract, {**more, "model": SCOPE_MODEL}, more], wrong, {**wrong, "model": SCOPE_MODEL}, contract_check), of("lat-2", "api", [api], api_check), of("lat-4", "page", [page], page_check)]
    sessions(world, *(entry for builds, _ in parts for entry in builds), *(entry for _, checks in parts for entry in checks), *ending)
    result = root.worker()
    require_exit(result, 0, "split")
    said = result.stdout.splitlines()
    stop, landed, again = said.index("park LAT-3 build"), said.index("done LAT-4 merge"), said.index("advance LAT-3 build", 4)
    require(stop < landed < again < said.index("done LAT-2 merge") < said.index("done LAT-1 verify") and not any("LAT-2" in line or "LAT-1" in line for line in said[:again]),
            f"split: {result.stdout!r} {result.stderr!r} {root.claims()}")
    builds = "SELECT json_extract(result, '$.head') FROM claims WHERE stage = 'build' AND state = 'completed' AND issue_id = (SELECT id FROM issues WHERE number = 3) ORDER BY rowid"
    kept = sql(root, builds)[1][0]
    head = tip(world, folder, branch)
    require({"contract.txt", "api.txt", "page.txt"} <= names_at(world, folder, branch) and in_history(clone_of(root), controller_of(world, root), head, kept),
            "split: the branch lacks a part's change, or the stuck part began again from nothing")
    require(sql(root, "SELECT count(*) FROM claims WHERE json_extract(result, '$.answers') IS NOT NULL") == [(0,)], "split: someone answered")
    require(set(sql(root, STATUSES)) == {(number, "done") for number in (1, 2, 3, 4)}, f"split: statuses {sql(root, STATUSES)}")
    print("PASS a stuck part of a split ask cancels nothing: the part that does not need it lands, the one that does waits, and once nothing else can run the stuck one is tried again "
          "and the whole ask finishes on the same branch, with no answer from anyone")


def prove_followup(scratch):
    """An ask refused whole closes with its reply, on no desk. `followup` on it files a plan-stage ask with its title, the owner's text first, then the earlier ask and the
    closure reply quoted as data; sent again while that ask is open it files nothing; an ask the owner dismissed is tried again too,
    quoting that the owner stopped it. Bad input: a canceled part is refused and files nothing."""
    world, root = refused(scratch, "followup")
    require(root.worker().stdout == printed(root, "closed plan"), f"followup: not refused: {root.claims()}")
    ((number, author, _, reply),) = sql(root, CLOSURES)
    require((number, author) == (1, "system") and "It asks for a change to another product." in reply and f"closed: {reply}" in root.show().splitlines(), f"followup: the reply {reply!r}")
    # The closure is the outcome, not a question.
    trace = read(root, get_trace, root.identifier)
    view, story = closing_view(root)
    require(trace["neededOwner"] == 0 and trace["parks"] == [] and view == {"class": "closed", "label": "Closed as failed", "action": None}
            and [row["why"] for row in story if row["kind"] == "closed"] == [reply], f"followup: the closing run reads {view}, {story}")
    require(root.identifier not in root.run("list", "--parked").stdout + root.run("decisions").stdout
            and all(row["of"] == 0 for row in read(root, get_insights, "24h")["oracle"]), "followup: a closed ask is on the desk or counted as a question")
    require(replayed(root, "closed") and len(sql(root, CLOSURES)) == 1, "followup: the closing release replayed left a second reply")
    # Bad input: the owner moves the closed ask back to Backlog. Its reply is still no question, and its closing claim cannot be retried.
    claim = sql(root, "SELECT id FROM claims WHERE code = 'closed'")[0][0]
    sql(root, "UPDATE issues SET status = 'backlog' WHERE number = 1")
    retried = read(root, retry_issues, [(root.identifier, claim)])["results"]
    require(read(root, get_trace, root.identifier)["parks"] == [] and retried == [{"id": root.identifier, "outcome": "changed"}], f"followup: a backlogged closed ask gave {retried}")
    sql(root, "UPDATE issues SET status = 'canceled' WHERE number = 1")
    filed = root.run("followup", root.identifier, "try again, keeping calc.py small")
    require_exit(filed, 0, "followup")
    new = filed.stdout.strip()
    (title, stage, status, description) = sql(root, "SELECT title, stage, status, description FROM issues WHERE number = ?", int(new.split("-")[1]))[0]
    lines = description.splitlines()
    require((title, stage, status) == (sql(root, "SELECT title FROM issues WHERE number = 1")[0][0], "plan", "todo"), f"followup: filed {title} {stage} {status}")
    require(lines[0] == "try again, keeping calc.py small" and lines[-2].startswith("earlier ask: ") and lines[-1] == "closed: " + " ".join(reply.split())[:1000]
            and root.identifier not in description, f"followup: description {description!r}")
    again = root.run("followup", root.identifier, "try again, keeping calc.py small")
    require(again.stdout.strip() == new and len(sql(root, STATUSES)) == 2, f"followup: sent again it printed {again.stdout!r}, statuses {sql(root, STATUSES)}")
    # Bad input: a canceled part is not an ask to try again.
    part = root.run("change", "--repo", "lattice", "A part").stdout.strip()
    sql(root, "UPDATE issues SET parent_id = (SELECT id FROM issues WHERE number = 1), status = 'canceled' WHERE number = ?", int(part.split("-")[1]))
    of_part = root.run("followup", part, "try again")
    require(of_part.returncode == 2 and "is a part of an ask" in of_part.stderr and len(sql(root, STATUSES)) == 3,
            f"part: followup exited {of_part.returncode}: {of_part.stderr!r}")
    # An ask the owner dismissed carries no closure reply: it is retried as one the owner stopped.
    rule = "AGENTS.md: the gate job may not be bypassed. Set it aside for this ask?"
    world, dropped = case(scratch, "dismissed", [], scoped={**SCOPE, "done_when": [], "question": rule})
    scope_scripted(world, {**SCOPE, "done_when": [], "question": rule}, scopes=2)
    require(dropped.worker().stdout == f"park {dropped.identifier} plan\n" * 2 + "idle\n", "dismissed: the ask did not park")
    require_exit(dropped.run("dismiss", dropped.identifier), 0, "dismiss")
    retried = dropped.run("followup", dropped.identifier, "try again")
    require_exit(retried, 0, "dismissed")
    (stopped,) = sql(dropped, "SELECT description FROM issues WHERE number = 2")[0]
    require(stopped.splitlines()[0] == "try again" and stopped.splitlines()[-1] == "stopped: the owner stopped it.", f"dismissed: description {stopped!r}")
    root.require_clean("followup")
    dropped.require_clean("dismissed")
    print("PASS an ask refused whole closes with its reply, on no desk; followup on it files a plan-stage ask with its title, quoting the earlier ask and the closure reply, and sent again "
          "files nothing; a dismissed ask is retried quoting that the owner stopped it; a canceled part is refused with exit 2")


def prove_turn_ceiling(scratch):
    """A build session that stops at its turn limit twice leaves the ask stuck, naming both limits."""
    world, root = case(scratch, "turns", [{"turn_limit": True}, {"turn_limit": True}, built(2)], scoped=TWO)
    root.one_block()
    result = root.worker()
    require_exit(result, 0, "turns")
    require(result.stdout == printed(root, "advance plan", "retry build", "park build"), f"turns: the worker printed {result.stdout!r}")
    last = root.claims()[-1]
    require(last[:3] == ("released", "owner", "stuck") and last[3].startswith("stuck:build hit its turn limit twice, at "), f"turns: claims {root.claims()}")
    body = sql(root, "SELECT json_extract(result, '$.questions[0].q') FROM claims ORDER BY rowid DESC LIMIT 1")[0][0]
    limits = re.search(r"hit its turn limit twice, at (\d+) and (\d+) turns", body)
    require(limits is not None and int(limits[2]) == 2 * int(limits[1]) and sql(root, STATUSES) == [(1, "backlog")], f"turns: asked {body!r}")
    require(Path(f"{world.claude}.taken").read_text() == "3", "turns: a third build session started")
    root.require_clean("turns")
    print("PASS a build session that stops at its turn limit twice leaves the ask stuck, naming both limits, before a third session")


def prove_needed(scratch):
    """Another ask waits for the one Lattice refuses, so it is stuck instead: closed, it would count as resolved and the other would run without its output."""
    _, root = refused(scratch, "needed")
    waits = root.run("change", "--repo", "lattice", "It needs the first").stdout.strip()
    sql(root, """INSERT INTO dependencies (issue_id, depends_on_id, created_at)
                 SELECT b.id, a.id, '2026-01-01T00:00:00.000Z' FROM issues a, issues b WHERE a.number = 1 AND b.number = 2""")
    require(root.worker().stdout == printed(root, "park plan"), f"needed: {root.claims()}")
    last = root.claims()[-1]
    require(last[1:3] == ("owner", "stuck") and last[3].startswith("stuck:scope found no repo") and sql(root, CLOSURES) == [], f"needed: {last}, {sql(root, CLOSURES)}")
    require(sql(root, STATUSES) == [(1, "backlog"), (2, "todo")] and replayed(root, "stuck"), f"needed: {waits} moved: {sql(root, STATUSES)}")
    print("PASS an ask that another ask waits for is never closed: it is stuck, and the other one waits")


def prove_missing_work(scratch):
    """A part whose build keeps asking for a file another part brings is stuck, not the owner's question, and its next build starts from the branch that has it."""
    (contract, contract_check), (api, api_check), (page, page_check) = block("contract.txt"), api_block(), block("page.txt")
    world, root, folder, branch, of, ending = parted(scratch, "missing")
    asks = {"commands": ["test ! -e page.txt", "printf 'draft\\n' > draft.txt"], "output": asking_about("Where is page.txt?", ["Wait for it", "Write it"])}
    write, *rest = contract["commands"]
    found = {**contract, "commands": [f"test -f page.txt && test ! -e draft.txt && {write}", *rest]}  # or it has nothing to commit
    parts = [of("lat-3", "contract", [asks, asks, found], contract_check), of("lat-2", "api", [api], api_check), of("lat-4", "page", [page], page_check)]
    sessions(world, *(entry for builds, _ in parts for entry in builds), {**deciding("Wait for it"), "match": "Where is page.txt?"},
             *(entry for _, checks in parts for entry in checks), *ending)
    result = root.worker()
    require_exit(result, 0, "missing")
    said = result.stdout.splitlines()
    require(said.index("done LAT-4 merge") < said.index("advance LAT-3 build") and set(sql(root, STATUSES)) == {(number, "done") for number in (1, 2, 3, 4)},
            f"missing: {result.stdout!r} {result.stderr!r} {root.claims()}")
    require(sql(root, "SELECT kind, code, oracle_verdict FROM claims WHERE json_extract(result, '$.questions') IS NOT NULL ORDER BY rowid")
            == [("owner", "needs-input", "answered"), ("wait", "stuck", None)], f"missing: {root.claims()}")
    print("PASS a build that asks again for a file another part brings is stuck, and once that part landed its next build has the file and none of the old draft: "
          "the whole ask finishes with no answer from the owner")


def prove_refused_prerequisite(scratch):
    """A build files a prerequisite that would break a rule of the repo. Lattice refuses it and tells the build that asked, which finishes without it. The owner is asked nothing."""
    world, root, folder = asked(scratch, "refused", SCOPED, NEEDS, REFUSAL, BUILD, CHECK, CHECK, PM)
    result = root.worker()
    require_exit(result, 0, "refused")
    said = result.stdout.splitlines()
    require(said[:3] == ["advance LAT-1 plan", "blocked LAT-1 build", "closed LAT-2 plan"] and "done LAT-1 verify" in said, f"refused: {result.stdout!r} {result.stderr!r} {root.claims()}")
    told = Path(f"{world.claude}.prompt-3").read_text()
    require("the prerequisite this build filed was refused" in told and RULE in told, "refused: the next build is not told why")
    require(sql(root, STATUSES) == [(1, "done"), (2, "canceled")] and sql(root, "SELECT count(*) FROM dependencies") == [(0,)] and RULE in sql(root, CLOSURES)[0][3],
            f"refused: {sql(root, STATUSES)} {sql(root, CLOSURES)}")
    require(sql(root, "SELECT count(*) FROM claims WHERE kind = 'owner' AND code != 'closed'") == [(0,)], f"refused: the owner was asked: {root.claims()}")
    print("PASS a prerequisite a build filed that would break a rule is refused with its reason given to the next build, which finishes the ask with no question to the owner")


def prove_allowed_prerequisite(scratch):
    """Bad input: a refused prerequisite another ask needs too is the owner's to settle. Once they have, a question about its rule never refuses it again."""
    _, root, _ = asked(scratch, "allowed", SCOPED, NEEDS, REFUSAL, REFUSAL)
    require(root.ticks(2) == ["advance LAT-1 plan", "blocked LAT-1 build"], f"allowed: {root.claims()}")
    root.run("change", "--repo", "lattice", "It needs the exemption")
    sql(root, """INSERT INTO dependencies (issue_id, depends_on_id, created_at)
                 SELECT b.id, a.id, '2026-01-01T00:00:00.000Z' FROM issues a, issues b WHERE a.number = 2 AND b.number = 3""")
    require(root.ticks(1) == ["park LAT-2 plan"] and root.claims()[-1][2] == "stuck", f"allowed: {root.claims()}")
    require_exit(root.run("answer", "LAT-2", "Yes, suppress it"), 0, "answer")
    require(root.ticks(1) == ["park LAT-2 plan"] and root.claims()[-1][1:3] == ("owner", "needs-input") and sql(root, CLOSURES) == [], f"allowed: refused after the owner's word: {root.claims()}")
    print("PASS a refused prerequisite another ask needs too waits for the owner, whose answer is never overruled by a second refusal")


def prove_asking_repair(scratch):
    """The repair of a failed live check asks the same thing again: the owner is asked, and the repair is not thrown away with its question."""
    wrong = {"commands": ["test -f change.txt"], "output": report("rework", findings=[finding("it says one line", lines=[("change.txt", 1)])])}
    asks = {"commands": [], "output": asking_about("Which account?", ["The first", "The second"])}
    world, root, folder = asked(scratch, "asking", SCOPED, BUILD, CHECK, wrong, SCOPED, asks, deciding("The first"), asks)
    held_up(world, root, folder)
    result = root.worker()
    require_exit(result, 0, "asking")
    require(result.stdout.splitlines()[-2:] == ["park LAT-2 build", "idle"] and root.claims()[-1][:3] == ("released", "owner", "needs-input")
            and sql(root, "SELECT status FROM issues WHERE number = 2") == [("backlog",)] and sql(root, CLOSURES) == [], f"asking: {result.stdout!r} {result.stderr!r} {root.claims()}")
    print("PASS a repair that asks the same question again keeps its work and asks the owner")


def installed(scratch):
    require(Path(cli_worker.__file__).is_relative_to(sys.prefix), "not the installed wheel")
    for prove in (prove_stuck, prove_followup, prove_turn_ceiling, prove_needed):
        prove(scratch)
    prove_split(scratch / "asks")
    prove_missing_work(scratch / "lacking")
    prove_refused_prerequisite(scratch / "prerequisite")
    prove_allowed_prerequisite(scratch / "allowing")
    prove_asking_repair(scratch / "repairs")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--installed":
        installed(Path(sys.argv[2]))
    else:
        uv = shutil.which("uv")
        require(uv is not None, "uv is required to build the wheel proof")
        with TemporaryDirectory(prefix="lattice-stuck-") as directory:
            scratch = Path(directory).resolve()
            python = install_wheel(uv, scratch)
            env = {"PATH": os.defpath, "HOME": directory, "TMPDIR": directory}
            subprocess.run([python, "-B", SCRIPT, "--installed", scratch], cwd=scratch, env=env, check=True)
