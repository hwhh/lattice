"""Prove pausing an ask also pauses the repair its failed live check filed, over a real issue database.
An ask whose live check failed waits on a repair that has no parent. While the ask is paused, the repair and its parts read paused
("Paused with <ask>"), the claim on a part is revoked and returned to todo, no claim takes one, an owner message on one is owed no reply
and its backlog part is not due for the PM; after the resume all of that works again. The ask still waits on its repair alone: no
cycle, and the repair is no child. Bad input: a prerequisite the same ask's blocked build discovered is no repair, so pausing the ask
leaves it claimable, its message owed and its backlog issue due."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from contextlib import closing
from tempfile import TemporaryDirectory

from http_oracle import require

from lattice.localqueue.queue import LOCAL_AGENT, ONE_SLOT_EACH
from lattice.state.comments import add_comment, backlog_due_for_pm, owed_message
from lattice.state.database import open_db
from lattice.state.issues import create_issue
from lattice.state.ownership import LIVE_CHECK_FAILED
from lattice.state.pause import set_paused
from lattice.state.projects import create_project
from lattice.state.queue import DispatchConfig, QueueScope, claim_next
from lattice.state.release_inputs import release_input
from lattice.state.rows import load_graph
from lattice.state.settlement import complete_stage_job, release_stage_job
from lattice.state.completion_inputs import completion_input
from lattice.state.workflow import Context, refresh

MACHINE = (DispatchConfig(ONE_SLOT_EACH, {"LAT": "lattice"}, "lattice"), QueueScope(LOCAL_AGENT, "lattice"))
EVIDENCE = [{"kind": "file", "path": "lattice/state/graph.py", "line": 12, "observation": "Prerequisite missing"}]
BLOCKER = {"kind": "blocker", "title": "Ordinary prerequisite", "done_when": "It exists", "evidence": EVIDENCE}


def claim(ctx, stage):
    claimed = claim_next(ctx, *MACHINE, stage=stage)
    return None if claimed["job"] is None else (claimed["job"]["issue"]["identifier"], claimed["claim"]["token"])


def step(ctx, stage, then, result):
    identifier, token = claim(ctx, stage)
    body = {"token": token, "outcome": "advanced" if then else "done", "reason": "proof", "result": result}
    complete_stage_job(ctx, identifier, completion_input({**body, **({"nextStage": then} if then else {})}), machine=MACHINE)
    return identifier


def release(ctx, release_body):
    identifier, token = claim(ctx, release_body.pop("stage"))
    release_stage_job(ctx, identifier, release_input({"token": token, **release_body}), machine=MACHINE)
    return identifier


def part(ctx, parent, title, stage, status):
    made = create_issue(ctx, {"projectId": "LAT", "parentId": parent, "title": title, "description": title, "stage": stage, "status": status})
    return made["identifier"]


def titled(db, like):
    return db.execute("SELECT p.key || '-' || t.number FROM issues t JOIN projects p ON p.id = t.project_id WHERE t.title LIKE ?", (like,)).fetchone()[0]


def shelve(ctx, like, status="backlog"):
    ctx.db.execute("UPDATE issues SET status = ? WHERE title LIKE ?", (status, like))
    ctx.db.commit()
    refresh(ctx)


def state(ctx, ref):
    graph, rows = load_graph(ctx.db)
    id_ = next(id_ for id_ in rows if graph.label(id_) == ref)
    return graph.readiness(id_)


def run(db, tick):
    ctx = Context(db, lambda: next(tick), "owner")
    repair_listed = {"listed": ["[d1] the feature crashes"], "omitted": 0, "reply": "The change is merged and fails its live check."}
    ask = create_issue(ctx, {"projectId": "LAT", "title": "Failed live check", "description": "x", "stage": "plan"})["identifier"]
    step(ctx, "plan", "build", {"scope": {"goal": "Do it"}})
    # Its build was blocked on a prerequisite, which stays open beside it; later its live check failed.
    release(ctx, {"stage": "build", "kind": "blocked", "reason": "blocked on a prerequisite",
                  "blocked": {"discovered": [BLOCKER], "result": {"summary": "needs a prerequisite"}}})
    follow = titled(db, "Ordinary prerequisite")
    shelve(ctx, "Ordinary prerequisite")  # a shelved issue is claimed by no later step here
    ctx.db.execute("DELETE FROM dependencies")
    shelve(ctx, "Failed live check", "todo")
    step(ctx, "build", "verify", {"pr": 9})
    step(ctx, "verify", "merge", {"pr": 9})
    step(ctx, "merge", "verify", {"pr": 9, "merge": "0123abc"})
    release(ctx, {"stage": "verify", "kind": "repair", "reason": LIVE_CHECK_FAILED, "repair": repair_listed})
    repair = titled(db, "Fix forward%")
    shelve(ctx, "Fix forward%")
    sub = part(ctx, repair, "Claimed part of the repair", "plan", "todo")
    groomed = part(ctx, repair, "Backlog part of the repair", "build", "backlog")
    graph, rows = load_graph(ctx.db)
    ids = {graph.label(id_): id_ for id_ in rows}
    require(graph.find_cycle() is None and graph.children(ids[ask]) == [] and graph.blockers(ids[ask]) == [ids[repair]]
            and graph.waits_on(ids[ask]) == [ids[repair]] and graph.ancestors(ids[repair]) == [], "the ask's waits on its repair changed")

    # A part of the repair is claimed, the repair and its parts have owner messages and the backlog part is old enough to groom.
    shelve(ctx, "Fix forward%", "todo")
    claimed = claim(ctx, "plan")
    require(claimed is not None and claimed[0] == sub, f"the repair's part was not claimed for planning: {claimed}")
    for ref in (repair, sub, groomed, follow):
        add_comment(ctx, ref, author_role="owner", author="owner", body=f"Message on {ref}")
    late = datetime(2030, 1, 2, tzinfo=UTC)  # past the 12 hours after which a backlog part is due
    shelve(ctx, "Ordinary prerequisite")
    require({item["identifier"] for item in backlog_due_for_pm(db, late)} == {groomed, follow}, "the backlog parts were not due before the pause")
    set_paused(ctx, ask, True)

    for ref in (repair, sub, groomed):
        seen = state(ctx, ref)
        require(seen.state == "paused" and seen.reasons[0] == f"Paused with {ask}", f"{ref} is {seen} under the paused ask")
    require(db.execute("SELECT state FROM claims WHERE issue_id = ? ORDER BY rowid DESC", (ids[sub],)).fetchone() == ("revoked",), "the repair's part kept its claim")
    require(db.execute("SELECT status FROM issues WHERE id = ?", (ids[sub],)).fetchone() == ("todo",), "the part's revoked claim did not return it to todo")
    require({item["identifier"] for item in backlog_due_for_pm(db, late)} == {follow}, "a paused repair's part was groomed, or the follow-up's was not")
    owed = owed_message(db, ["LAT"])
    require(owed is not None and owed["identifier"] == follow, f"a paused repair's message is owed a reply, or the follow-up's is not: {owed}")
    require(state(ctx, follow).state != "paused", "a follow-up that is no repair was paused with its ask")
    require(claim(ctx, "plan") is None, "a paused repair's part was claimed")
    shelve(ctx, "Ordinary prerequisite", "todo")
    taken = claim(ctx, "plan")
    require(taken is not None and taken[0] == follow, f"the follow-up was not claimable beside the paused repair: {taken}")

    set_paused(ctx, ask, False)
    for ref in (repair, sub, groomed):
        require(state(ctx, ref).state != "paused", f"{ref} stayed paused after the resume")
    require(groomed in {item["identifier"] for item in backlog_due_for_pm(db, late)}, "the repair's backlog part was not due after the resume")
    resumed = owed_message(db, ["LAT"])
    require(resumed is not None and resumed["identifier"] == repair, f"the repair's message was not owed after the resume: {resumed}")
    release_stage_job(ctx, follow, release_input({"token": taken[1], "kind": "retry", "reason": "the plan slot is free"}), machine=MACHINE)
    again = claim(ctx, "plan")
    require(again is not None and again[0] == sub, f"the repair's part was not claimable after the resume: {again}")


def main(scratch: Path) -> None:
    clock = iter(datetime(2030, 1, 1, tzinfo=UTC) + timedelta(seconds=n) for n in range(10_000))
    with closing(open_db(scratch / "lattice.sqlite")) as db:
        create_project(Context(db, lambda: next(clock), "owner"), {"name": "Pause", "key": "LAT"})
        run(db, clock)
    print("PASS pausing an ask pauses its failed live check's repair and the repair's parts, and the resume frees them; a follow-up that is no repair is left alone")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-pause-repair-") as directory:
        main(Path(directory))
