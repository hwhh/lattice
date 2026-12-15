"""Prove the PM's triage leaves a paused ask's backlog parts alone, over the local queue the PM grooms through.
Parts of an ask are claimed for grooming; the owner then pauses the ask. Every triage action on a claimed part answers stale and changes
no status, priority, resolution, review_after or comment, with or without expected_updated_at, while an unpaused ask's part in the same
batch is still triaged. After the resume the same parts are triaged normally."""

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from http_oracle import require
from north_star_v2 import _asgi_client, quiet_root
from worker_plan import local_queue
from worker_scope import query

ACTIONS = ("promote", "close", "defer", "comment")


async def call(root, method: str, path: str, body: dict):
    client, _ = _asgi_client(root.path, root.path / "db/lattice.sqlite")
    async with client:
        return await client.request(method, path, content=json.dumps(body))


def part(root, ask: str, title: str) -> str:
    made = asyncio.run(call(root, "POST", "/api/issues", {"projectId": "LAT", "parentId": ask, "title": title, "stage": "build", "status": "backlog"}))
    require(made.status_code == 201, f"filing {title} answered {made.status_code} {made.text}")
    return made.json()["issue"]["identifier"]


def pause(root, ref: str, paused: bool) -> None:
    answered = asyncio.run(call(root, "PATCH", f"/api/issues/{ref}", {"paused": paused}))
    require(answered.status_code == 200, f"pausing {ref} answered {answered.status_code} {answered.text}")


def snapshot(root) -> list:
    return query(root, "SELECT p.key || '-' || i.number, i.status, i.priority, i.resolution, i.review_after, "
                       "(SELECT COUNT(*) FROM issue_comments c WHERE c.issue_id = i.id) "
                       "FROM issues i JOIN projects p ON p.id = i.project_id ORDER BY i.number")


def main(scratch: Path) -> None:
    _, root, ask = quiet_root(scratch, "triage-paused")
    queue = local_queue(root)
    other = queue.file("LAT", stage="plan", title="Second ask", description="Nothing to run.", status="backlog")
    parts = [part(root, ask, f"Part {action}") for action in ACTIONS]
    free = part(root, other, "Unpaused part")
    due = {item["identifier"]: item["updatedAt"] for item in queue.claim_backlog_due("LAT", limit=20)}
    require({*parts, free} <= set(due), f"the parts are not claimed for grooming: {sorted(due)}")

    pause(root, ask, True)  # the owner pauses while the PM session is in flight
    before = snapshot(root)
    for ident, action in zip(parts, ACTIONS):
        for revision in (due[ident], None):
            res = queue.triage(ident, action, "why", priority=1, resolution="stale", expected_updated_at=revision)
            require(res["action"] == "stale" and res["comment"] is None, f"{action} on paused {ident} answered {res['action']}")
    require(snapshot(root) == before, "a stale triage changed a paused part")
    res = queue.triage(free, "promote", "ready", expected_updated_at=due[free])
    require(res["promoted"] is True, "an unpaused part was not promoted beside the paused ones")

    pause(root, ask, False)
    res = queue.triage(parts[0], "promote", "ready")
    require(res["promoted"] is True, "a resumed ask's part was not promoted")
    res = queue.triage(parts[1], "close", "gone", resolution="stale")
    require(res["action"] == "close", "a resumed ask's part was not closed")
    root.require_clean("triage-paused")
    print("PASS a paused ask's claimed backlog parts are stale for every triage action while an unpaused part is triaged, and triage works after the resume")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-triage-") as directory:
        main(Path(directory))
