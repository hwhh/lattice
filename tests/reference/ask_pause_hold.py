"""Prove a paused or stopped ask is left alone by the worker's replies, requeues and grooming, over the real worker and the local queue.
With the real worker running, an owner message on a paused ask and one on a part of it get no reply and no counted try until the ask
is resumed, then one reply each. When the owner stops a paused ask with PATCH status canceled, its open parts are canceled, no part is
claimed, and a message on it, posted before or after, is never answered or counted. On the queue, a released wait and a cleared park
of a paused ask's parts stay where they are and its backlog parts are not due for the PM, with no review_after or pm_reviewed_at
stamped; after the resume the next claim requeues the wait, requeue_cleared requeues the park and the backlog part is due again.
Bad input: a part stopped while its ask was paused is neither requeued nor made claimable, since the resume is refused with 409.
A reply session already running when the owner pauses its ask writes no reply and gives its try back; after the resume the message gets
exactly one reply. One running when the owner stops the ask writes none and is never answered afterward. Bad input: a reply, session or
system, written through the queue for a stopped ask is refused and nothing is inserted.
The comments the API serves and returns say replyOwed false for an unanswered message on a paused ask, a part of one or a stopped ask, whether it
was posted before or while held, and true again once the ask is resumed, with no worker running."""

import asyncio
from contextlib import closing
from datetime import UTC, datetime
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from time import monotonic_ns, sleep

import httpx

from http_oracle import require
from north_star_v2 import _asgi_client, ended_with, launched, post_messages, quick_worker, quiet_root, replies, replying, reply_script, tries, wait_for
from worker_plan import local_queue
from worker_scope import query

from lattice.localqueue.queue import LOCAL_AGENT
from lattice.state.comments import add_comment
from lattice.state.database import open_db
from lattice.state.workflow import Context

QUIET_SECONDS = 3  # many ticks of the quick worker (0.2 s idle wait)


async def call(root, method: str, path: str, body: dict) -> httpx.Response:
    client, _ = _asgi_client(root.path, root.path / "db/lattice.sqlite")
    async with client:
        return await client.request(method, path, content=json.dumps(body))


def part(root, ask: str, title: str, stage: str, status: str) -> str:
    """File a part under `ask` through the API; its identifier."""
    made = asyncio.run(call(root, "POST", "/api/issues", {"projectId": "LAT", "parentId": ask, "title": title, "stage": stage, "status": status}))
    require(made.status_code == 201, f"filing {title} answered {made.status_code} {made.text}")
    return made.json()["issue"]["identifier"]


def patch(root, ref: str, body: dict, expected: int = 200) -> None:
    answered = asyncio.run(call(root, "PATCH", f"/api/issues/{ref}", body))
    require(answered.status_code == expected, f"PATCH {ref} {body} answered {answered.status_code} {answered.text}, not {expected}")


def write(root, sql: str, params=()) -> None:
    with closing(sqlite3.connect(root.path / "db/lattice.sqlite")) as db, db:
        db.execute(sql, params)


def prompts(world) -> list[Path]:
    return sorted(world.claude.parent.glob(f"{world.claude.name}.prompt-*"))


def prove_replies(scratch: Path) -> None:
    world, root, ask = quiet_root(scratch, "hold-replies")
    inner = part(root, ask, "A part", "build", "backlog")
    patch(root, ask, {"paused": True})
    reply_script(world, replying("On the ask."), replying("On the part."))
    first, second = asyncio.run(post_messages(root, ask, "Is the ask moving?", "Is the part moving?"))
    part_message = asyncio.run(post_messages(root, inner, "And you, part?"))[0]
    require(first.status_code == second.status_code == part_message.status_code == 201, "a message was refused")
    worker = quick_worker(root)
    sleep(QUIET_SECONDS)
    require(not replies(root) and not prompts(world) and [count for _, count in tries(root)] == [0, 0, 0],
            f"a paused ask's message was answered or counted: {replies(root)} {tries(root)} {prompts(world)}")
    patch(root, ask, {"paused": False})
    wait_for(lambda: len(replies(root)) == 3, "the resumed ask's messages were not answered")
    require(sorted(answered for answered, _, _ in replies(root)) == sorted(["Is the ask moving?", "Is the part moving?", "And you, part?"]),
            f"the replies are {replies(root)}")

    # The owner stops a paused ask whose part is waiting to be built: nothing is claimed and nothing is answered.
    patch(root, ask, {"paused": True})
    todo = part(root, ask, "A part to build", "build", "todo")
    before = replies(root)
    reply_script(world, replying("Never sent."), replying("Never sent either."))
    (before_stop,) = asyncio.run(post_messages(root, ask, "Before the stop."))
    patch(root, ask, {"status": "canceled"})
    (after_stop,) = asyncio.run(post_messages(root, ask, "After the stop."))
    require(before_stop.status_code == after_stop.status_code == 201, "a message on the ask was refused")
    sleep(QUIET_SECONDS)
    statuses = query(root, "SELECT status FROM issues ORDER BY number")
    require(set(statuses) == {("canceled",)}, f"the stopped ask left open parts: {statuses}")
    require(replies(root) == before and len(prompts(world)) == 0 and query(root, "SELECT COUNT(*) FROM claims") == [(0,)],
            f"a stopped ask was answered or a part claimed: {replies(root)} {prompts(world)} {query(root, 'SELECT * FROM claims')}")
    require([count for body, count in tries(root) if body.endswith("stop.")] == [0, 0], f"a try was counted for a stopped ask: {tries(root)}")
    patch(root, ask, {"paused": False}, 409)
    sleep(1)
    require(query(root, "SELECT COUNT(*) FROM claims") == [(0,)] and query(root, f"SELECT status FROM issues WHERE number = {todo.split('-')[1]}") == [("canceled",)],
            "a part of the stopped ask was claimed after the refused resume")
    require(root.run("pause").returncode == 0, "pause")
    ended_with(worker, 3, "hold-replies")
    root.require_clean("hold-replies")


def prove_done_part(scratch: Path) -> None:
    """A message on a finished part of an unpaused ask is answered; the same message once the ask is stopped is not."""
    world, root, ask = quiet_root(scratch, "hold-done")
    live, stopped = part(root, ask, "A live done part", "build", "done"), asyncio.run(call(root, "POST", "/api/issues", {
        "projectId": "LAT", "title": "Stopped ask", "stage": "plan", "status": "backlog"}))
    require(stopped.status_code == 201, f"filing the second ask answered {stopped.status_code}")
    other = stopped.json()["issue"]["identifier"]
    done = part(root, other, "A done part", "build", "done")
    patch(root, other, {"status": "canceled"})
    require(status(root, done) == "done", "the stop did not leave the finished part done")
    reply_script(world, replying("Control answered."))
    (control,) = asyncio.run(post_messages(root, live, "Control on a done part."))
    (held,) = asyncio.run(post_messages(root, done, "On a done part of a stopped ask."))
    require(control.status_code == held.status_code == 201, "a message was refused")
    worker = quick_worker(root)
    wait_for(lambda: len(replies(root)) == 1, "the live ask's done part message was not answered")
    sleep(QUIET_SECONDS)
    require(replies(root) == [("Control on a done part.", "pm", "Control answered.")] and [c for b, c in tries(root) if b.startswith("On a done")] == [0],
            f"a stopped ask's done part was answered or counted: {replies(root)} {tries(root)}")
    require(root.run("pause").returncode == 0, "pause")
    ended_with(worker, 3, "hold-done")
    root.require_clean("hold-done")


def prove_held_denial(scratch: Path) -> None:
    world, root, ask = quiet_root(scratch, "hold-denied")
    denial = {"type": "result", "subtype": "error_during_execution", "is_error": True, "terminal_reason": "permission_denied"}
    reply_script(world, replying("", wait=True, raw=[denial], die=True), replying("Unexpected retry."))
    asyncio.run(post_messages(root, ask, "Check the file."))
    worker = quick_worker(root, "--until-idle")
    wait_for(launched(world, 0, "held", "-start").exists, "the reply session did not start")
    patch(root, ask, {"paused": True})
    launched(world, 0, "release", "-start").touch()
    ended_with(worker, 0, "denied while paused")
    require(not replies(root), f"a paused ask got a reply: {replies(root)}")
    patch(root, ask, {"paused": False})
    ended_with(quick_worker(root, "--until-idle"), 0, "resumed denial")
    require(len(prompts(world)) == 1 and tries(root) == [("Check the file.", 1)], f"the denied message ran again: {tries(root)}")
    ((_, role, body),) = replies(root)
    require(role == "system" and "permission" in body and "claude" in body, body)
    root.require_clean("hold-denied")


def prove_inflight(scratch: Path) -> None:
    """The owner pauses, then stops, an ask while a reply session for its message is running."""
    world, root, ask = quiet_root(scratch, "hold-inflight")
    reply_script(world, replying("Too late.", hold=True), replying("After the resume."), replying("Never sent.", hold=True))
    (paused,) = asyncio.run(post_messages(root, ask, "Asked before the pause."))
    worker = quick_worker(root)
    wait_for(launched(world, 0, "held", "-0").exists, "the reply session did not start")
    require(tries(root) == [("Asked before the pause.", 1)], f"the running session's try is not counted: {tries(root)}")
    patch(root, ask, {"paused": True})
    launched(world, 0, "release", "-0").touch()
    wait_for(lambda: tries(root) == [("Asked before the pause.", 0)], f"the refused reply kept its try: {tries(root)}")
    sleep(QUIET_SECONDS)
    require(not replies(root) and tries(root) == [("Asked before the pause.", 0)], f"a reply was written for a paused ask: {replies(root)} {tries(root)}")
    patch(root, ask, {"paused": False})
    wait_for(lambda: len(replies(root)) == 1, "the resumed ask's message was not answered")
    sleep(QUIET_SECONDS)
    require(replies(root) == [("Asked before the pause.", "pm", "After the resume.")] and tries(root) == [("Asked before the pause.", 1)],
            f"the resumed message was not answered exactly once: {replies(root)} {tries(root)}")

    asyncio.run(post_messages(root, ask, "Asked before the stop."))
    wait_for(launched(world, 2, "held", "-0").exists, "the second reply session did not start")
    patch(root, ask, {"status": "canceled"})
    launched(world, 2, "release", "-0").touch()
    wait_for(lambda: tries(root)[1] == ("Asked before the stop.", 0), f"the refused reply kept its try: {tries(root)}")
    sleep(QUIET_SECONDS)
    require(len(replies(root)) == 1 and not launched(world, 3).exists(), f"a reply was written or launched for a stopped ask: {replies(root)}")

    # Bad input: a reply for the stopped ask, from a session or the system's gave-up line, is refused and inserts nothing.
    (message,) = query(root, "SELECT id FROM issue_comments WHERE body = 'Asked before the stop.'")
    queue, comments = local_queue(root), query(root, "SELECT COUNT(*) FROM issue_comments")
    require(queue.reply(message[0], "From a session.", author_role="pm") is None and queue.reply(message[0], "Gave up.", author_role="system") is None
            and query(root, "SELECT COUNT(*) FROM issue_comments") == comments, "a reply was inserted for a stopped ask")
    require(root.run("pause").returncode == 0, "pause")
    ended_with(worker, 3, "hold-inflight")
    root.require_clean("hold-inflight")


def held_part(root, ask: str, title: str, claim: str) -> str:
    """A backlog merge part of `ask` that holds a released claim of the given kind, as a wait or a park leaves it."""
    identifier = part(root, ask, title, "merge", "backlog")
    kind, reason = {"wait": ("wait", "Waiting"), "park": ("owner", "Parked")}[claim]
    write(root, """INSERT INTO claims (id, issue_id, agent, token, request_id, state, end_reason, kind, stage, claimed_at, lease_expires_at, lease_seconds)
                   SELECT ?, i.id, ?, ?, ?, 'released', ?, ?, 'merge', '2026-10-01T23:00:00.000Z', '2026-10-01T23:01:00.000Z', 60
                   FROM issues i JOIN projects p ON p.id = i.project_id WHERE p.key || '-' || i.number = ?""",
          (f"{claim}-{identifier}", LOCAL_AGENT, f"token-{identifier}", f"request-{identifier}", reason, kind, identifier))
    return identifier


def status(root, identifier: str) -> str:
    return query(root, f"SELECT i.status FROM issues i JOIN projects p ON p.id = i.project_id WHERE p.key || '-' || i.number = '{identifier}'")[0][0]


def prove_queue(scratch: Path) -> None:
    world, root, ask = quiet_root(scratch, "hold-queue")
    queue = local_queue(root)
    waiting, parked = held_part(root, ask, "A wait", "wait"), held_part(root, ask, "A park", "park")
    groomed = part(root, ask, "A backlog part", "build", "backlog")
    with closing(open_db(root.path / "db/lattice.sqlite")) as db:
        add_comment(Context(db, lambda: datetime.now(UTC), "owner"), groomed, author_role="system", author="merge-watcher", body="A file it cites changed.")

    def claim():
        return asyncio.run(queue.claim("merge", LOCAL_AGENT, 60, f"hold-{monotonic_ns()}", repo="lattice"))

    def groomed_marks():
        return query(root, f"SELECT (SELECT review_after FROM issues i JOIN projects p ON p.id = i.project_id WHERE p.key || '-' || i.number = '{groomed}'), "
                           "(SELECT pm_reviewed_at FROM issue_comments WHERE body LIKE 'A file it cites%')")[0]

    park_claim = f"park-{parked}"
    patch(root, ask, {"paused": True})
    require(claim().job is None and status(root, waiting) == "backlog" and query(root, "SELECT COUNT(*) FROM claims WHERE requeued_at IS NOT NULL") == [(0,)],
            "a claim requeued a paused ask's wait")
    require(queue.requeue_cleared(parked, park_claim) is False and status(root, parked) == "backlog", "a paused ask's cleared park was requeued")
    require(queue.claim_backlog_due("LAT") == [] and groomed_marks() == (None, None), f"a paused ask's backlog part was groomed: {groomed_marks()}")

    patch(root, ask, {"paused": False})
    claim()
    require(status(root, waiting) == "todo", "the resumed ask's wait was not requeued by the next claim")
    require(queue.requeue_cleared(parked, park_claim) is True and status(root, parked) == "todo", "the resumed ask's cleared park was not requeued")
    due = queue.claim_backlog_due("LAT")
    require(groomed in [item["identifier"] for item in due] and None not in groomed_marks(), f"the resumed ask's backlog part is not due: {due} {groomed_marks()}")

    # Bad input: parts stopped while their ask was paused stay stopped, since the resume is refused.
    other = local_queue(root).file("LAT", stage="plan", title="Second ask", description="Nothing to run.", status="backlog")
    stopped_wait, stopped_park = held_part(root, other, "A stopped wait", "wait"), held_part(root, other, "A stopped park", "park")
    patch(root, other, {"paused": True})
    patch(root, other, {"status": "canceled"})
    patch(root, other, {"paused": False}, 409)
    taken = claim().job  # the resumed ask's two requeued parts may be claimed now: only the stopped ones may not
    require(taken is None or taken.issue.identifier not in (stopped_wait, stopped_park), f"a stopped part was claimed: {taken}")
    require(status(root, stopped_wait) == "canceled" and status(root, stopped_park) == "canceled", "a stopped part was requeued or claimed")
    require(queue.requeue_cleared(stopped_park, f"park-{stopped_park}") is False and status(root, stopped_park) == "canceled", "a stopped part's park was requeued")
    root.require_clean("hold-queue")


def owed(root, ref: str) -> list[bool]:
    """replyOwed of the owner's messages on `ref`, from the issue and from the comments list, which must agree."""
    listed = asyncio.run(call(root, "GET", f"/api/issues/{ref}/comments", {}))
    detail = asyncio.run(call(root, "GET", f"/api/issues/{ref}", {}))
    require(listed.status_code == detail.status_code == 200, f"reading {ref} answered {listed.status_code} and {detail.status_code}")
    from_list, from_issue = ([c["replyOwed"] for c in answer.json()["comments"] if c["authorRole"] == "owner"] for answer in (listed, detail))
    require(from_list == from_issue, f"{ref}: the list says {from_list}, the issue {from_issue}")
    return from_list


def prove_owed(scratch: Path) -> None:
    """No worker runs: a message is owed until its ask is paused (itself or by an ancestor) or stopped, and again after the resume."""
    _, root, ask = quiet_root(scratch, "hold-owed")
    inner = part(root, ask, "A part", "build", "backlog")
    (open_ask,) = asyncio.run(post_messages(root, ask, "Before the pause."))
    require(open_ask.json()["comment"]["replyOwed"] is True and owed(root, ask) == [True], "a message on a running ask was not owed")
    patch(root, ask, {"paused": True})
    require(owed(root, ask) == [False], f"a message on a paused ask was owed: {owed(root, ask)}")
    (while_paused,) = asyncio.run(post_messages(root, ask, "While paused."))
    (on_part,) = asyncio.run(post_messages(root, inner, "On the part."))
    require(while_paused.json()["comment"]["replyOwed"] is False and on_part.json()["comment"]["replyOwed"] is False,
            f"a message posted while held came back owed: {while_paused.text} {on_part.text}")
    require(owed(root, ask) == [False, False] and owed(root, inner) == [False], f"held messages were owed: {owed(root, ask)} {owed(root, inner)}")
    patch(root, ask, {"paused": False})
    require(owed(root, ask) == [True, True] and owed(root, inner) == [True], f"resumed messages are not owed: {owed(root, ask)} {owed(root, inner)}")
    patch(root, ask, {"paused": True})
    patch(root, ask, {"status": "canceled"})
    (after_stop,) = asyncio.run(post_messages(root, ask, "After the stop."))
    require(after_stop.json()["comment"]["replyOwed"] is False and owed(root, ask) == [False] * 3 and owed(root, inner) == [False],
            f"a stopped ask's messages were owed: {owed(root, ask)} {owed(root, inner)}")
    root.require_clean("hold-owed")


def main(scratch: Path) -> None:
    prove_owed(scratch)
    prove_replies(scratch)
    prove_done_part(scratch)
    prove_inflight(scratch)
    prove_held_denial(scratch)
    prove_queue(scratch)
    print("PASS a paused ask's messages, waits, cleared parks and backlog parts are left alone until its resume; a stopped ask's parts are canceled, "
          "claimed by nothing, its messages never answered or counted, and its resume is refused; a reply in flight when the ask is paused or stopped is refused and gives its try back; "
          "their replyOwed is false while held and true after a resume")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-hold-") as directory:
        main(Path(directory))
