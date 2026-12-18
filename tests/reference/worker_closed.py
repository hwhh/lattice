"""Prove an ask whose recovery is spent closes as failed instead of parking, from an installed wheel (the asks here allow one block, so
they cannot be planned again into smaller parts, which `worker_replan` proves): the worker closes it with
a reply and nothing waits for the owner (k1), `followup` retries a closed or dismissed ask and `show` prints the reply (k2), a second turn-limit hit
closes it (k3), and a close takes every ask that depends on it along, transitively, in one transaction (k18)."""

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

from http_oracle import require
from support.project_http import install_wheel
from support.worker_world import require_exit
from worker_scope import SCOPE
from worker_verify import HONEST, REWORK, TWO, built, case, closing_view, printed

from lattice.cli import worker as cli_worker
from lattice.localqueue.queue import LOCAL_AGENT, ONE_SLOT_EACH, LocalQueue
from lattice.state.database import open_db
from lattice.state.insights import get_insights
from lattice.state.retry import retry_issues
from lattice.state.queue import DispatchConfig, QueueScope
from lattice.state.trace import get_trace
from lattice.state.workflow import Context

SCRIPT = Path(__file__).resolve()
CLOSURES = "SELECT i.number, c.author_role, c.kind, c.body FROM issue_comments c JOIN issues i ON i.id = c.issue_id ORDER BY i.number, c.rowid"
STATUSES = "SELECT number, status FROM issues ORDER BY number"


def database(root):
    return root.path / "db/lattice.sqlite"


def sql(root, statement, *values):
    with closing(sqlite3.connect(database(root), autocommit=True)) as db:
        return db.execute(statement, values).fetchall()


def capped(scratch, name):
    """A build sent back twice for the same verify finding: the second send-back is the same failure, so the ask closes at its next
    build claim, before a third build session."""
    again = built(2)
    world, root = case(scratch, name, [built(3), REWORK, again, REWORK, again, HONEST], scoped=TWO, github=False)
    root.one_block()
    return world, root


def replayed(root, claim_token, issue):
    """The closing release sent again with the claim's own token, as a worker that crashed after the queue took it would."""
    queue = LocalQueue(database(root), DispatchConfig(ONE_SLOT_EACH, {"LAT": "lattice"}, "lattice"), QueueScope(LOCAL_AGENT, "lattice"))
    (reason, stored) = sql(root, "SELECT end_reason, result FROM claims WHERE token = ?", claim_token)[0]
    body = {"kind": "owner", "code": "closed", "reason": reason, "questions": json.loads(stored)["questions"]}
    return asyncio.run(queue.release(issue, claim_token, body))


def read(root, action, *args):
    with closing(open_db(database(root))) as db:
        return action(Context(db, lambda: datetime.now(UTC), "owner"), *args)


def prove_closed(scratch):
    """k1: the closed ask is canceled with one system closure comment naming the stage and the finding, its last claim released
    owner/closed, and it is on no desk; the same release replayed changes nothing."""
    world, root = capped(scratch, "capped")
    result = root.worker()
    require_exit(result, 0, "capped")
    ticks = ("advance plan", *("advance build", "advance verify") * 2, "closed build")
    require(result.stdout == printed(root, *ticks), f"capped: the worker printed {result.stdout!r}")
    last = root.claims()[-1]
    require(last[:3] == ("released", "owner", "closed") and last[3].startswith("closed:build "), f"capped: claims {root.claims()}")
    require(Path(f"{world.claude}.taken").read_text() == "5", "capped: a third build session started")
    comments = sql(root, CLOSURES)
    require(len(comments) == 1 and comments[0][1:3] == ("system", "closure"), f"capped: comments {comments}")
    body = comments[0][3]
    require(body.startswith("Closed as failed: the build was sent back to the builder twice for the same reason") and "Latest finding: " in body,
            f"capped: the reply {body!r}")
    require(sql(root, STATUSES) == [(1, "canceled")], f"capped: statuses {sql(root, STATUSES)}")
    require(root.show().splitlines()[0] == "status: canceled" and f"closed: {body}" in root.show().splitlines(), f"capped: show printed {root.show()!r}")
    # The closure is the outcome, not a question: no owner wait, no "asked" event, no question park in the insights.
    trace = read(root, get_trace, root.identifier)
    closed = [row for row in trace["story"] if row["kind"] == "closed"]
    require(trace["neededOwner"] == 0 and not any(row["class"] == "parked" for row in trace["waits"])
            and not any(row["kind"] == "asked" for row in trace["story"]) and trace["waitingOnOwnerMs"] == 0
            and len(closed) == 1 and closed[0]["why"] == body and closed[0]["stage"] == "build", f"capped: the trace {trace['story']} needed the owner {trace['neededOwner']}")
    view, _ = closing_view(root)
    require(view == {"class": "closed", "label": "Closed as failed", "action": None}, f"capped: the closing run reads {view}")
    require(all(row["of"] == 0 for row in read(root, get_insights, "24h")["oracle"]), "capped: the closure counted as a question park")
    require(root.identifier not in root.run("list", "--parked").stdout and root.identifier not in root.run("decisions").stdout,
            "capped: a closed ask is on the desk")
    require(root.worker().stdout == "idle\n", "capped: the worker ran a closed ask")
    # Bad input: the closing release replayed leaves one comment and one cancel.
    claim, token, issue = sql(root, "SELECT id, token, issue_id FROM claims WHERE code = 'closed'")[0]
    receipt = replayed(root, token, issue)
    require(receipt.replayed is True and len(sql(root, CLOSURES)) == 1 and sql(root, STATUSES) == [(1, "canceled")],
            f"capped: the replay left {sql(root, CLOSURES)} and {sql(root, STATUSES)}")
    # Bad input: the owner moves the closed ask back to Backlog. The closure is still no question, and retrying its closing claim
    # changes nothing, so the reply is never shown as a question and the ask is never requeued.
    sql(root, "UPDATE issues SET status = 'backlog' WHERE number = 1")
    trace = read(root, get_trace, root.identifier)
    require(trace["parks"] == [] and not any(row["kind"] == "asked" for row in trace["story"]), f"capped: a backlogged closed ask shows a question: {trace['parks']}")
    retried = read(root, retry_issues, [(root.identifier, claim)])["results"]
    require(retried == [{"id": root.identifier, "outcome": "changed"}] and sql(root, STATUSES) == [(1, "backlog")], f"capped: retry of a closure gave {retried}, statuses {sql(root, STATUSES)}")
    root.require_clean("capped")
    print("PASS a build sent back twice for the same finding closes the ask as failed: canceled, one system closure comment naming the stage and the "
          "finding, its last claim released owner/closed, on no desk, and the closing release replayed leaves one comment and one cancel")


def prove_followup(scratch):
    """k2: `followup` on a closed ask files a plan-stage ask with its title, the owner's text first, then the earlier ask and the
    closure reply quoted as data; sent again while that ask is open it files nothing; an ask the owner dismissed is tried again too,
    quoting that the owner stopped it. Bad input: a canceled part is refused and files nothing."""
    world, root = capped(scratch, "followup")
    require_exit(root.worker(), 0, "followup")
    reply = sql(root, CLOSURES)[0][3]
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
    refused = root.run("followup", part, "try again")
    require(refused.returncode == 2 and "is a part of an ask" in refused.stderr and len(sql(root, STATUSES)) == 3,
            f"part: followup exited {refused.returncode}: {refused.stderr!r}")
    # An ask the owner dismissed carries no closure reply: it is retried as one the owner stopped.
    rule = "AGENTS.md: the gate job may not be bypassed. Set it aside for this ask?"
    _, dropped = case(scratch, "dismissed", [], scoped={**SCOPE, "done_when": [], "question": rule}, github=False)
    require(dropped.worker().stdout == f"park {dropped.identifier} plan\nidle\n", "dismissed: the ask did not park")
    require_exit(dropped.run("dismiss", dropped.identifier), 0, "dismiss")
    retried = dropped.run("followup", dropped.identifier, "try again")
    require_exit(retried, 0, "dismissed")
    (stopped,) = sql(dropped, "SELECT description FROM issues WHERE number = 2")[0]
    require(stopped.splitlines()[0] == "try again" and stopped.splitlines()[-1] == "stopped: the owner stopped it.", f"dismissed: description {stopped!r}")
    root.require_clean("followup")
    dropped.require_clean("dismissed")
    print("PASS followup on a closed ask files a plan-stage ask with its title, quoting the earlier ask and the closure reply, and sent again "
          "files nothing; a dismissed ask is retried quoting that the owner stopped it; a canceled part is refused with exit 2")


def prove_turn_ceiling(scratch):
    """k3: a build session that stops at its turn limit twice closes the ask with a reply naming both limits."""
    world, root = case(scratch, "turns", [{"turn_limit": True}, {"turn_limit": True}, built(2)], scoped=TWO, github=False)
    root.one_block()
    result = root.worker()
    require_exit(result, 0, "turns")
    require(result.stdout == printed(root, "advance plan", "retry build", "closed build"), f"turns: the worker printed {result.stdout!r}")
    last = root.claims()[-1]
    require(last[:3] == ("released", "owner", "closed") and last[3].startswith("closed:build hit its turn limit twice, at "), f"turns: claims {root.claims()}")
    body = sql(root, CLOSURES)[0][3]
    limits = re.search(r"hit its turn limit twice, at (\d+) and (\d+) turns", body)
    require(limits is not None and int(limits[2]) == 2 * int(limits[1]) and sql(root, STATUSES) == [(1, "canceled")], f"turns: reply {body!r}")
    require(Path(f"{world.claude}.taken").read_text() == "3", "turns: a third build session started")
    root.require_clean("turns")
    print("PASS a build session that stops at its turn limit twice closes the ask as failed with a reply naming both limits, before a third session")


def prove_dependents(scratch):
    """k18: closing an ask closes every open ask that depends on it, transitively, each with a reply naming the failed prerequisite;
    an ask that depends on nothing closed is left open; a replayed release changes nothing."""
    world, root = capped(scratch, "dependents")
    first = root.identifier
    middle, last, other, waits = (root.run("change", "--repo", "lattice", f"Dependent ask {n}").stdout.strip() for n in range(4))
    numbers = {name: int(name.split("-")[1]) for name in (first, middle, last, other, waits)}
    with closing(sqlite3.connect(database(root), autocommit=True)) as db:
        ids = {name: db.execute("SELECT id FROM issues WHERE number = ?", (number,)).fetchone()[0] for name, number in numbers.items()}
        db.execute("UPDATE issues SET status = 'backlog' WHERE id = ?", (ids[other],))  # parked elsewhere: the worker never claims it
        db.executemany("INSERT INTO dependencies (issue_id, depends_on_id, created_at) VALUES (?, ?, '2026-01-01T00:00:00.000Z')",
                       [(ids[middle], ids[first]), (ids[last], ids[middle]), (ids[waits], ids[other])])
    result = root.worker()
    require_exit(result, 0, "dependents")
    require(result.stdout.splitlines()[-2:] == [f"closed {first} build", "idle"], f"dependents: the worker printed {result.stdout!r}")
    states = dict(sql(root, STATUSES))
    require([states[numbers[name]] for name in (first, middle, last)] == ["canceled"] * 3
            and [states[numbers[name]] for name in (other, waits)] == ["backlog", "todo"], f"dependents: statuses {states}")
    comments = sql(root, CLOSURES)
    require([row[0] for row in comments] == [numbers[first], numbers[middle], numbers[last]] and {row[1:3] for row in comments} == {("system", "closure")},
            f"dependents: comments {comments}")
    titles = dict(sql(root, "SELECT number, title FROM issues"))
    require(f'Closed because "{titles[numbers[first]]}", which' in comments[1][3] and "LAT-" not in comments[1][3] and "closed as failed" in comments[1][3], f"dependents: the first dependent's reply {comments[1][3]!r}")
    require(f'Closed because "{titles[numbers[middle]]}", which' in comments[2][3] and titles[numbers[first]] not in comments[2][3], f"dependents: the second dependent's reply {comments[2][3]!r}")
    require(sql(root, "SELECT count(*) FROM claims WHERE issue_id IN (?, ?)", ids[middle], ids[last]) == [(0,)], "dependents: a dependent was claimed")
    # Bad input: the closing release replayed, with the dependents already closed: one reply each, nothing reopened.
    claim, token, issue = sql(root, "SELECT id, token, issue_id FROM claims WHERE code = 'closed'")[0]
    require(replayed(root, token, issue).replayed is True and sql(root, CLOSURES) == comments and dict(sql(root, STATUSES)) == states,
            "dependents: the replay changed the comments or the statuses")
    require(root.worker().stdout == "idle\n", "dependents: the worker ran a closed dependent")
    root.require_clean("dependents")
    print("PASS closing an ask closes every open ask that depends on it, transitively, each with its own closure reply naming the failed "
          "prerequisite and no claim; an unrelated ask stays open; the closing release replayed leaves one reply per ask")


def prove_completed_child(scratch):
    """A completed sub-issue's output exists: when its ask closes, an ask depending only on that sub-issue stays open and keeps its
    claim, while the ask depending on the failing sibling closes with its reply."""
    world, root = capped(scratch, "completed")
    failing = root.identifier
    ask, done, on_done, on_failing = (root.run("change", "--repo", "lattice", f"Ask {n}").stdout.strip() for n in range(4))
    numbers = {name: int(name.split("-")[1]) for name in (failing, ask, done, on_done, on_failing)}
    with closing(sqlite3.connect(database(root), autocommit=True)) as db:
        ids = {name: db.execute("SELECT id FROM issues WHERE number = ?", (number,)).fetchone()[0] for name, number in numbers.items()}
        db.execute("UPDATE issues SET status = 'backlog' WHERE id = ?", (ids[ask],))  # the ask holding both children: never claimed itself
        db.execute("UPDATE issues SET parent_id = ? WHERE id = ?", (ids[ask], ids[failing]))
        db.execute("UPDATE issues SET parent_id = ?, status = 'done' WHERE id = ?", (ids[ask], ids[done]))
        db.execute("UPDATE issues SET status = 'in_progress' WHERE id = ?", (ids[on_done],))  # held by another worker
        db.executemany("INSERT INTO dependencies (issue_id, depends_on_id, created_at) VALUES (?, ?, '2026-01-01T00:00:00.000Z')",
                       [(ids[on_done], ids[done]), (ids[on_failing], ids[failing])])
        db.execute("INSERT INTO claims (id, issue_id, agent, token, state, claimed_at, lease_seconds, lease_expires_at) "
                   "VALUES ('held', ?, 'lattice', 'held-token', 'active', '2026-01-01T00:00:00.000Z', 3600, '2099-01-01T00:00:00.000Z')", (ids[on_done],))
    require_exit(root.worker(), 0, "completed")
    states = dict(sql(root, STATUSES))
    require([states[numbers[name]] for name in (failing, ask, on_failing)] == ["canceled"] * 3
            and [states[numbers[name]] for name in (done, on_done)] == ["done", "in_progress"], f"completed: statuses {states}")
    require({row[0] for row in sql(root, CLOSURES)} == {numbers[ask], numbers[on_failing]}, f"completed: comments {sql(root, CLOSURES)}")
    require(sql(root, "SELECT state FROM claims WHERE id = 'held'") == [("active",)], "completed: the completed sub-issue's dependent lost its claim")
    root.require_clean("completed")
    print("PASS closing an ask leaves open an ask that depends only on a completed sub-issue, its claim kept, and closes the one that depends "
          "on the failing sibling")


def installed(scratch):
    require(Path(cli_worker.__file__).is_relative_to(sys.prefix), "not the installed wheel")
    for prove in (prove_closed, prove_followup, prove_turn_ceiling, prove_dependents, prove_completed_child):
        prove(scratch)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--installed":
        installed(Path(sys.argv[2]))
    else:
        uv = shutil.which("uv")
        require(uv is not None, "uv is required to build the wheel proof")
        with TemporaryDirectory(prefix="lattice-closed-") as directory:
            scratch = Path(directory).resolve()
            python = install_wheel(uv, scratch)
            env = {"PATH": os.defpath, "HOME": directory, "TMPDIR": directory}
            subprocess.run([python, "-B", SCRIPT, "--installed", scratch], cwd=scratch, env=env, check=True)
