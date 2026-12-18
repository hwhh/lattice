"""Publishing a finished ask: the owner's press files one publish part per repo the ask delivered to, and the worker pushes, opens, waits for and
merges each (lattice/gate/publish.py). A part is linked to its ask by `issues.publish_for`, never a child of it: filing a child under a finished
ask would reopen it. Nothing is stored for "finished, not published": it is a done ask whose delivered repos have no part that merged."""

from collections import Counter
import json
from pathlib import Path
import re
import sqlite3
from typing import NamedTuple

from lattice.domain.graph import WorkGraph
from lattice.domain.scrub import named
from lattice.worker.project import folder_hash

from .errors import conflict
from .issues import insert_issue
from .dependencies import insert_dependency
from .park import GITHUB_REPO, PUBLISH_CHECKS, current_park, park_kind, parse_park_record
from .queue import prerequisite_of
from .rows import get_issue, load_graph
from .workflow import Context, ask_tree, emit_issue_updated, return_to_todo, write

LISTED = 5  # the unpublished changes a start comment names


class Landing(NamedTuple):
    head: str  # the commit the latest delivery left on the branch
    assignment: int | None
    branch: str | None  # the ask's branch there; None for a repo only a rework delivered to


def _root(graph: WorkGraph, issue_id: str) -> str:
    return (graph.ancestors(issue_id) or [issue_id])[-1]


def _belongs_to(db: sqlite3.Connection, graph: WorkGraph, rows: dict[str, sqlite3.Row], issue_id: str) -> str | None:
    """The ask whose branch this issue delivers to, when it is not an ask of its own: the root of a part, the issue a repair or a publish part
    is for, or the ask a prerequisite was filed to unblock."""
    if graph.ancestors(issue_id):
        return _root(graph, issue_id)
    if (owner := rows[issue_id]["repair_for"]) is not None:
        return _root(graph, owner)
    return prerequisite_of(db, graph, issue_id)


def _branch_issues(db: sqlite3.Connection, graph: WorkGraph, ask: str) -> list[str]:
    """Every issue that delivers to the ask's branch: the ask's own tree, and the tree of each prerequisite its work was blocked on."""
    found: list[str] = []
    roots = [ask]
    while roots:
        if (root := roots.pop()) in found:
            continue
        tree = ask_tree(db, root)
        found += tree
        blocked_on = db.execute(
            "SELECT target_issue_id FROM discovery_reports WHERE kind = 'blocker' AND created = 1 AND source_issue_id IN (SELECT value FROM json_each(?))",
            (json.dumps(tree),),
        )
        roots += [_root(graph, target) for target, in blocked_on]
    return found


def _landings(db: sqlite3.Connection, issue_ids: list[str]) -> dict[str | None, Landing]:
    """Each repo the issues delivered to a branch, in the order of its first delivery, with the commit its latest delivery left there and the
    assignment that bound it. A repo is the origin of the delivering leaf's binding; None for a leaf never bound, which is the one member of a
    one-folder project. A publish part's own merge is no delivery, but a rework of it that a verify passed is one: the branch holds it from then on."""
    rows = db.execute(
        """SELECT a.github, a.id, c.stage, c.result FROM claims c JOIN issues i ON i.id = c.issue_id
           LEFT JOIN leaf_assignments a ON a.id = (SELECT k.assignment_id FROM claims k WHERE k.issue_id = c.issue_id AND k.assignment_id IS NOT NULL
                                                    ORDER BY k.rowid DESC LIMIT 1)
           WHERE c.state = 'completed' AND ((c.issue_id IN (SELECT value FROM json_each(:ids)) AND i.publish_for IS NULL AND c.stage = 'merge')
                                            OR (i.publish_for IN (SELECT value FROM json_each(:ids)) AND c.stage = 'verify' AND c.next_stage = 'merge'))
           ORDER BY c.rowid""",
        {"ids": json.dumps(issue_ids)},
    )
    repos: dict[str | None, Landing] = {}
    for origin, assignment, stage, stored in rows:
        result = json.loads(stored) if stored else None
        if not isinstance(result, dict):
            continue
        if stage == "verify" and result.get("head"):  # a rework of a publish part Lattice verified, then delivered to the branch
            repos[origin] = Landing(result["head"], assignment, repos[origin].branch if origin in repos else None)
        elif stage == "merge" and result.get("merge") and result.get("branch"):
            repos[origin] = Landing(result["merge"], assignment, result["branch"])
    return repos


def _parts(db: sqlite3.Connection, ask: str) -> list[tuple[str, str | None, bool, str | None]]:
    """The status of each publish part of the ask, the repo it publishes (None where it was never bound), whether it merged a pull request (a part
    that ended kept on its branch, with no GitHub remote then, published nothing) and the commit it merged, which is a verified rework of the commit the press
    approved when Lattice fixed the change, and the approved one else."""
    return [(status, origin, bool(merged), merged or head) for status, origin, merged, head in db.execute(
        """SELECT i.status, (SELECT a.github FROM leaf_assignments a WHERE a.leaf = i.id),
                  (SELECT json_extract(c.result, '$.head') FROM claims c WHERE c.issue_id = i.id AND c.state = 'completed' AND json_extract(c.result, '$.pr') IS NOT NULL
                   ORDER BY c.rowid DESC LIMIT 1),
                  i.publish_head
           FROM issues i WHERE i.publish_for = ? ORDER BY i.number""", (ask,))]


def _unpublished(db: sqlite3.Connection, ask: str, repos: dict[str | None, Landing]) -> list[str | None]:
    """The repos whose latest landing no merged part published: an ask reopened to deliver a newer commit there is not published by the merge of an
    older one."""
    merged = {(origin, head) for _, origin, did_merge, head in _parts(db, ask) if did_merge}
    return [origin for origin, landing in repos.items() if (origin, landing.head) not in merged]


def _ask_scope(db: sqlite3.Connection, ask: str) -> dict | None:
    """What the whole ask is judged by, for a rework of a part to be verified against: the part's own leaf's scope would let a fix break an earlier part's criterion."""
    from lattice.worker.scope import whole_scope  # here: scope.py reaches state.settlement, which imports this module
    runs = [{"stage": stage, "state": state, "nextStage": following, "result": json.loads(result) if result else None} for stage, state, following, result in db.execute(
        "SELECT stage, state, next_stage, result FROM claims WHERE issue_id = ? AND stage = 'plan' ORDER BY rowid", (ask,))]
    scope = whole_scope(runs)
    return scope.as_wire() if scope is not None else None


def _file_part(tx: Context, ask: dict, head: str, assignment: int | None, previous: str | None) -> dict:
    scope = _ask_scope(tx.db, ask["id"])
    description = json.dumps({"scope": scope}) if scope is not None else f"Publish {ask['identifier']}."
    part = insert_issue(tx, {"projectId": ask["projectId"], "title": ask["title"], "description": description, "stage": "merge"})
    tx.db.execute("UPDATE issues SET publish_for = ?, publish_head = ? WHERE id = ?", (ask["id"], head, part["id"]))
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


def _stopped(tx: Context, part: str) -> str | None:
    """The claim that parked the part for the owner. A part waiting for GitHub clears by itself, and one that runs has no park."""
    parked = current_park(tx, get_issue(tx.db, part))
    code = tx.db.execute("SELECT code FROM claims WHERE id = ?", (parked["parkClaimId"],)).fetchone()[0] if parked else None
    return parked["parkClaimId"] if parked and park_kind(code).cls == "owner" else None


def _again(tx: Context, graph: WorkGraph, ask: str, open_parts: list[tuple[str, str | None]]) -> list[str]:
    """The press on parts that are not all resolved: the first open part must be stopped (only it can run, so no other is), and it and the parts behind it
    take the commit the ask has delivered since, then it goes back to the queue. A part really running, or waiting for GitHub, is refused."""
    repos = _landings(tx.db, _branch_issues(tx.db, graph, ask))
    for part, origin in open_parts:
        if origin in repos:
            tx.db.execute("UPDATE issues SET publish_head = ? WHERE id = ?", (repos[origin].head, part))
    return_to_todo(tx, open_parts[0][0], previous="backlog")
    return [graph.label(part) for part, _ in open_parts]


def _press(tx: Context, ref: str, claim_id: str | None) -> list[str]:
    db, ask = tx.db, get_issue(tx.db, ref)
    graph, rows = load_graph(db)
    label = ask["identifier"]
    if (owner := _belongs_to(db, graph, rows, ask["id"])) is not None:
        raise conflict("not_an_ask", f"{label} is delivered with {graph.label(owner)}: publish {graph.label(owner)} instead")
    if ask["status"] != "done":
        raise conflict("not_finished", f"{label} is {ask['status']}: only a finished ask can be published")
    open_parts = db.execute(
        "SELECT i.id, (SELECT a.github FROM leaf_assignments a WHERE a.leaf = i.id) FROM issues i "
        "WHERE i.publish_for = ? AND i.status NOT IN ('done', 'canceled') ORDER BY i.number", (ask["id"],)).fetchall()
    stopped = _stopped(tx, open_parts[0][0]) if open_parts else None
    if stopped != claim_id:
        raise conflict("stale_park", "Publishing changed. Review the latest state before pressing Publish again.")
    if open_parts:
        if not stopped:
            raise conflict("publishing", f"{label} is being published")
        return _again(tx, graph, ask["id"], [tuple(part) for part in open_parts])
    repos = _landings(db, _branch_issues(db, graph, ask["id"]))
    if not repos:
        raise conflict("nothing_to_publish", f"{label} left no change on a branch to publish")
    filed: list[dict] = []
    for origin in _unpublished(db, ask["id"], repos):
        filed.append(_file_part(tx, ask, repos[origin].head, repos[origin].assignment, filed[-1]["id"] if filed else None))
    return [part["identifier"] for part in filed]


def publish(ctx: Context, ref: str, claim_id: str | None) -> list[str]:
    """File one publish part for each repo the finished ask delivered to that has none merged yet, in the order the ask first delivered to them,
    each waiting for the one before; the identifiers filed, none when everything is published. Only a finished ask that is no other's
    prerequisite, repair or part can be pressed. With parts open, the press is refused unless the first is stopped by the claim the owner saw: it
    and those behind it then take the newest delivered commit of their repos, and it is queued again."""
    return write(ctx, lambda tx: _press(tx, ref, claim_id))


def unpublished(db: sqlite3.Connection, project_id: str) -> list[dict]:
    """The finished asks of the project whose change sits on a branch no part has merged to every repo it was delivered to, newest first:
    what a change started now does not contain."""
    graph, rows = load_graph(db)
    found = []
    for issue_id, row in rows.items():
        if row["project_id"] != project_id or row["status"] != "done" or _belongs_to(db, graph, rows, issue_id) is not None:
            continue
        repos = _landings(db, _branch_issues(db, graph, issue_id))
        if _unpublished(db, issue_id, repos):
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


def _finished(db: sqlite3.Connection, part: str) -> dict:
    """What a finished part recorded: the pull request it merged, or the branch it kept because its folder has no GitHub remote."""
    stored = db.execute(
        "SELECT result FROM claims WHERE issue_id = ? AND state = 'completed' AND (json_extract(result, '$.pr') IS NOT NULL OR json_extract(result, '$.kept') IS NOT NULL) "
        "ORDER BY rowid DESC LIMIT 1", (part,)).fetchone()
    result = json.loads(stored[0]) if stored else {}
    return result if isinstance(result, dict) else {}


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
    return ("checks" if code == PUBLISH_CHECKS else "publishing"), shown


def _repo_card(ctx: Context, graph: WorkGraph, name: str, landing: Landing, published: bool, parts: list[dict], commits: list[str], unpushed: int | None) -> dict:
    """One repo of a finished ask as the page shows it: where the change is and how its publishing stands. The newest part that was not canceled
    says: one still open by how far it is, a done one by what it merged or kept. The owner's unpushed commits the change was built on are named only
    until a part has merged: a merge sent them, and a later delivery on the branch carries none of them."""
    card = {"name": name, "branch": landing.branch, "head": landing.head[:7], "state": "unpublished", "pr": None, "reason": None, "gateFiles": None, "gateMore": 0, "mainChecks": [],
            "commits": [], "moreCommits": 0, "commitsUnknown": False, "halted": False}
    last = next((part for part in reversed(parts) if part["status"] != "canceled"), None)
    if published:
        result = next((found for part in reversed(parts) if "pr" in (found := _finished(ctx.db, part["id"]))), {})
        return {**card, "state": "published", "pr": _pull(result), "mainChecks": [_check_name(text) for text in result.get("mainChecks", []) if isinstance(text, str)]}
    if not any("pr" in _finished(ctx.db, part["id"]) for part in parts):
        card |= {"commits": commits, "moreCommits": max((unpushed or 0) - len(commits), 0), "commitsUnknown": unpushed is None}
    if last is None:
        return {**card, "halted": bool(parts)}
    if last["status"] != "done":
        card["state"], stop = _open_state(ctx, graph, last["id"], last["stage"])
        return {**card, **stop}
    return {**card, "state": "kept"} if "kept" in _finished(ctx.db, last["id"]) else card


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
    """What the ask's page shows of publishing, for a finished ask that delivered to a branch: each repo in the order of its first delivery. None
    for any other issue (a question, an ask with no delivery, a part, an ask still open)."""
    db = ctx.db
    if ask["status"] != "done":
        return None
    graph, rows = load_graph(db)
    if _belongs_to(db, graph, rows, ask["id"]) is not None:
        return None
    repos = _landings(db, _branch_issues(db, graph, ask["id"]))
    if not repos:
        return None
    unpublished = _unpublished(db, ask["id"], repos)
    started = _started(db, ask["id"])
    parts = [dict(zip(("id", "status", "stage", "origin"), row, strict=True)) for row in db.execute(
        "SELECT i.id, i.status, i.stage, (SELECT a.github FROM leaf_assignments a WHERE a.leaf = i.id) FROM issues i WHERE i.publish_for = ? ORDER BY i.number", (ask["id"],))]
    cards = []
    names = Counter(Path(origin).name for origin in repos if origin)
    for origin, landing in repos.items():
        name = Path(origin).name if origin else project_name
        start = started.get(folder_hash(origin)) if origin else next(iter(started.values()), None)
        if names[name] > 1:
            # An older plan with only a basename cannot say whose commits they were.
            member, commits, unpushed = start or (None, [], None)
            name = f"{name} ({member or len(cards) + 1})"
        else:
            _, commits, unpushed = start or started.get(name) or ("", [], 0)
        cards.append(_repo_card(ctx, graph, name, landing, origin not in unpublished, [part for part in parts if part["origin"] == origin], commits, unpushed))
    running = next((graph.label(part["id"]) for part in parts if part["status"] not in ("done", "canceled")), None)
    return {"repos": cards, "stop": running}
