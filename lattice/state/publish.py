"""Publishing a finished ask: the owner's press files one publish part per local delivery, and the worker pushes, opens, waits for and
merges each (lattice/gate/publish.py). A part is linked to its ask by `issues.publish_for`, never a child of it: filing a child under a finished
ask would reopen it. Nothing is stored for "finished, not published": it is a done ask whose delivered repos have no part that merged."""

from collections import Counter
import json
from pathlib import Path
import re
import sqlite3

from lattice.domain.graph import WorkGraph
from lattice.domain.scrub import named
from lattice.worker.project import folder_hash

from .deliveries import Landing, Part, audit_repair, created, deliveries, part_branch, publications
from .errors import conflict
from .issues import insert_issue
from .dependencies import insert_dependency
from .park import GITHUB_REPO, PUBLISH_CHECKS, current_park, park_kind, park_priority, parse_park_record
from .ownership import workflows
from .rows import get_issue, load_graph
from .workflow import Context, emit_issue_updated, return_to_todo, write

LISTED = 5  # the unpublished changes a start comment names


def _ask_scope(db: sqlite3.Connection, ask: str) -> dict | None:
    """What the whole ask is judged by, for a rework of a part to be verified against: the part's own leaf's scope would let a fix break an earlier part's criterion."""
    from lattice.worker.scope import whole_scope  # here: scope.py reaches state.settlement, which imports this module
    runs = [{"stage": stage, "state": state, "nextStage": following, "result": json.loads(result) if result else None} for stage, state, following, result in db.execute(
        "SELECT stage, state, next_stage, result FROM claims WHERE issue_id = ? AND stage = 'plan' ORDER BY rowid", (ask,))]
    scope = whole_scope(runs)
    if scope is None:
        return None
    wire = scope.as_wire()
    wire["done_when"].extend(audit_repair(db, ask)[1])
    return wire


def _file_part(tx: Context, ask: dict, landing: Landing, previous: str | None) -> dict:
    assignment = landing.assignment
    title = ask["title"] if landing.final else get_issue(tx.db, landing.leaf)["title"]
    scope = _ask_scope(tx.db, ask["id"] if landing.final else landing.leaf)
    if not landing.final and scope is None:  # a planned child carries its scope in the description it was filed with
        scope = json.loads(created(tx.db, landing.leaf)["description"])["scope"]
    prior = landing.parts[-1] if landing.parts else None
    description = json.dumps({"scope": scope, "source": landing.source, "previous": landing.previous,
                              "split": not landing.final or bool(landing.previous), "resume": prior.verified if prior else None})
    part = insert_issue(tx, {"projectId": ask["projectId"], "title": title, "description": description, "stage": "merge"})
    # A canceled rework may have stopped for gate-file approval before its push. Refiling must not approve that unseen commit.
    approved = prior.approved if prior and prior.verified != prior.sent else landing.head
    tx.db.execute("UPDATE issues SET publish_for = ?, publish_head = ? WHERE id = ?", (ask["id"], approved, part["id"]))
    if assignment is not None:  # bound as the repo's last delivering leaf was, so the member router and the wait probe find the same member
        tx.db.execute(
            """INSERT INTO leaf_assignments (plan_claim, leaf, project, github, source_issue, chunk_plan, chunk, title, description, scope)
               SELECT plan_claim, ?, project, github, ?, plan_claim, NULL, ?, ?, coalesce(?, scope) FROM leaf_assignments WHERE id = ?""",
            (part["id"], ask["id"], part["title"], part["description"], json.dumps(scope) if scope is not None else None, assignment),
        )
    if previous is not None:
        insert_dependency(tx, part["id"], previous)
    emit_issue_updated(tx, part["id"], ["publishFor", "publishHead"])
    return part


def _again(tx: Context, graph: WorkGraph, ask: str, open_parts: list[Part], claim_id: str | None) -> list[str]:
    """Only the first part can be stopped. A new press approves its own verified fix and leaves every later approval alone."""
    first = open_parts[0]
    state, stop = _open_state(tx, graph, first.id, first.stage)
    if stop.get("parkClaimId") != claim_id:
        raise conflict("stale_park", "Publishing changed. Review the latest state before pressing Publish again.")
    if state != "stopped":
        raise conflict("publishing", f"{graph.label(ask)} is being published")
    for part in open_parts:
        if not part.verified or (part is first and stop.get("gateFiles")):
            tx.db.execute("UPDATE issues SET publish_head = ? WHERE id = ?", (part.verified or part.source, part.id))
    return_to_todo(tx, first.id, previous="backlog")
    return [graph.label(part.id) for part in open_parts]


def _press(tx: Context, ref: str, claim_id: str | None) -> list[str]:
    db, ask = tx.db, get_issue(tx.db, ref)
    graph, rows = load_graph(db)
    roots, groups = workflows(db, graph, rows)
    label = ask["identifier"]
    if (owner := roots[ask["id"]]) != ask["id"]:
        raise conflict("not_an_ask", f"{label} is delivered with {graph.label(owner)}: publish {graph.label(owner)} instead")
    if ask["status"] != "done":
        raise conflict("not_finished", f"{label} is {ask['status']}: only a finished ask can be published")
    parts = publications(db, ask["id"])
    if open_parts := [part for part in parts if part.open]:
        return _again(tx, graph, ask["id"], open_parts, claim_id)
    if claim_id is not None:
        raise conflict("stale_park", "This publish attempt has ended.")
    landings = deliveries(db, [ask["id"], *groups.get(ask["id"], ())], parts)
    if not landings:
        raise conflict("nothing_to_publish", f"{label} left no change on a branch to publish")
    filed: list[dict] = []
    for landing in landings:
        if not landing.merged:
            filed.append(_file_part(tx, ask, landing, filed[-1]["id"] if filed else None))
    return [part["identifier"] for part in filed]


def publish(ctx: Context, ref: str, claim_id: str | None) -> list[str]:
    """Publish a finished ask in delivery order. Resume a stopped publication, refuse a running one and skip merged deliveries."""
    return write(ctx, lambda tx: _press(tx, ref, claim_id))


def unpublished(db: sqlite3.Connection, project_id: str) -> list[dict]:
    """The finished asks of the project whose change sits on a branch no part has merged to every repo it was delivered to, newest first:
    what a change started now does not contain."""
    graph, rows = load_graph(db)
    roots, groups = workflows(db, graph, rows)
    found = []
    for issue_id, row in rows.items():
        if row["project_id"] != project_id or row["status"] != "done" or roots[issue_id] != issue_id:
            continue
        landings = deliveries(db, [issue_id, *groups.get(issue_id, ())], publications(db, issue_id))
        if any(not landing.merged for landing in landings):
            found.append(get_issue(db, issue_id))
    return sorted(found, key=lambda issue: issue["completedAt"] or "", reverse=True)


def unpublished_note(db: sqlite3.Connection, project_id: str) -> str:
    """The sentence a start comment adds for the finished changes not published yet, or nothing."""
    found = unpublished(db, project_id)
    if not found:
        return ""
    listed = ", ".join(f"{issue['identifier']} {named(issue['title'])}" for issue in found[:LISTED])
    more = f" and {len(found) - LISTED} more" if len(found) > LISTED else ""
    return f" Finished but not published from Lattice, so it may not be included: {listed}{more}."


def _check_name(text: str) -> str:
    """A check as the gate wrote it (`check-run ci / gate failure`) in plain words: its name."""
    return found.group(1) if (found := re.fullmatch(r"check-run (.+) \S+", text)) else text


def _pull(result: dict) -> dict | None:
    """The merged pull request's number and link, only when it names a GitHub repository the way one is written."""
    github, number = result.get("github"), result.get("pr")
    if type(number) is not int or not isinstance(github, str) or GITHUB_REPO.fullmatch(github) is None:
        return None
    return {"number": number, "url": f"https://github.com/{github}/pull/{number}"}


def _open_state(ctx: Context, graph: WorkGraph, part: str, stage: str | None) -> tuple[str, dict]:
    """How an open part stands in one word and what its park says: for one the owner must settle, its reason and the files to approve; for any park, the
    pull request it is about. Only a part at the publish step that waits for GitHub's checks reads so: in plan, build or verify the part is being fixed."""
    if not (parked := current_park(ctx, get_issue(ctx.db, part))):
        if stage in ("plan", "build", "verify"):  # a fix for a red check, a conflict or a note: the part goes through them and back to publish
            return "fixing", {}
        return ("waiting" if graph.readiness(part).blocker_ids else "publishing"), {}
    code, stored = ctx.db.execute("SELECT code, result FROM claims WHERE id = ?", (parked["parkClaimId"],)).fetchone()
    record = parse_park_record(stored) or {"questions": [{"q": ""}]}
    pull = record.get("pull")
    shown = {"pr": _pull({"github": pull["github"], "pr": pull["number"]}) if pull else None}
    if park_kind(code).cls == "owner":
        return "stopped", {**shown, "parkClaimId": parked["parkClaimId"], "reason": record["questions"][0]["q"], "gateFiles": record.get("gateFiles"), "gateMore": record.get("gateMore", 0)}
    if stage in ("plan", "build", "verify"):
        return "fixing", shown
    if code == PUBLISH_CHECKS and park_priority(code, stage, parked["parkReason"]) == "P0":
        shown["reason"] = record["questions"][0]["q"]
    return ("checks" if code == PUBLISH_CHECKS else "publishing"), shown


def _repo_card(ctx: Context, graph: WorkGraph, name: str, landing: Landing, commits: list[str], unpushed: int | None) -> dict:
    """One card per delivery, with its own approval, stop or merged PR."""
    card = {"name": name, "branch": landing.branch, "head": landing.head[:7], "state": "unpublished", "pr": None, "reason": None, "gateFiles": None, "gateMore": 0, "mainChecks": [],
            "commits": [], "moreCommits": 0, "commitsUnknown": False, "halted": False}
    last = next((part for part in reversed(landing.parts) if part.status != "canceled"), None)
    if last and last.merged:
        result = last.result
        return {**card, "state": "published", "pr": _pull(result), "mainChecks": [_check_name(text) for text in result.get("mainChecks", []) if isinstance(text, str)]}
    card |= {"commits": commits, "moreCommits": max((unpushed or 0) - len(commits), 0), "commitsUnknown": unpushed is None}
    if last is None:
        return {**card, "halted": bool(landing.parts)}
    if last.open:
        card["state"], stop = _open_state(ctx, graph, last.id, last.stage)
        if stop.get("gateFiles") and last.filed.get("split"):
            card["branch"] = part_branch(landing.branch, last.source)
        return {**card, **stop}
    return {**card, "state": "kept"} if "kept" in last.result else card


def _started(db: sqlite3.Connection, ask: str) -> dict[str, tuple[str, list[str], int | None]]:
    """The commits of the owner's own that each folder's start included, by origin hash or, for a single folder and older plans, name: the first lines of the newest, and how many there were in all (None
    where the start could not tell), as the ask's latest plan recorded them."""
    stored = db.execute("SELECT result FROM claims WHERE issue_id = ? AND stage = 'plan' AND state = 'completed' ORDER BY rowid DESC LIMIT 1", (ask,)).fetchone()
    result = json.loads(stored[0]) if stored and stored[0] else {}
    listed = result.get("start") if isinstance(result, dict) else None
    found = {}
    for item in listed or []:
        if isinstance(item, dict) and isinstance(item.get("folder"), str) and isinstance(item.get("commits"), list):
            subjects = [text for text in item["commits"] if isinstance(text, str)]
            counted = item.get("unpushed", 0)
            key = item.get("originHash") or item["folder"]
            if isinstance(key, str):
                total = None if counted is None else max(counted if type(counted) is int else 0, len(subjects))
                found[key] = ("", [], None) if key in found else (item.get("member", ""), subjects, total)
    return found


def publish_card(ctx: Context, ask: dict, project_name: str) -> dict | None:
    """What the ask's page shows of publishing, for a finished ask that delivered to a branch: each delivery in order. None
    for any other issue (a question, an ask with no delivery, a part, an ask still open)."""
    db = ctx.db
    if ask["status"] != "done":
        return None
    graph, rows = load_graph(db)
    roots, groups = workflows(db, graph, rows)
    if roots[ask["id"]] != ask["id"]:
        return None
    parts = publications(db, ask["id"])
    landings = deliveries(db, [ask["id"], *groups.get(ask["id"], ())], parts)
    if not landings:
        return None
    started = _started(db, ask["id"])
    cards = []
    names = Counter(Path(origin).name for origin in {item.origin for item in landings} if origin)
    sent = {part.origin for part in parts if part.merged}
    for landing in landings:
        origin = landing.origin
        name = Path(origin).name if origin else project_name
        start = started.get(folder_hash(origin)) if origin else next(iter(started.values()), None)
        if names[name] > 1:
            # An older plan with only a basename cannot say whose commits they were.
            member, commits, unpushed = start or (None, [], None)
            name = f"{name} ({member or len(cards) + 1})"
        else:
            _, commits, unpushed = start or started.get(name) or ("", [], 0)
        if landing.previous or origin in sent:
            commits, unpushed = [], 0
        if not landing.final or landing.previous:
            name = f"{name} · {graph.label(landing.leaf)}"
        cards.append(_repo_card(ctx, graph, name, landing, commits, unpushed))
    running = next((graph.label(part.id) for part in parts if part.open), None)
    return {"repos": cards, "stop": running}
