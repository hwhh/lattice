"""Publishing a finished ask: the owner's press files one publish part per repo the ask delivered to, and the worker pushes, opens, waits for and
merges each (lattice/gate/publish.py). A part is linked to its ask by `issues.publish_for`, never a child of it: filing a child under a finished
ask would reopen it. Nothing is stored for "finished, not published": it is a done ask whose delivered repos have no part that merged."""

import json
import sqlite3

from lattice.domain.graph import WorkGraph
from lattice.domain.scrub import named

from .errors import conflict
from .issues import insert_issue
from .dependencies import insert_dependency
from .park import current_park, park_kind
from .queue import prerequisite_of
from .rows import get_issue, load_graph
from .workflow import Context, ask_tree, emit_issue_updated, return_to_todo, write

LISTED = 5  # the unpublished changes a start comment names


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


def _landings(db: sqlite3.Connection, issue_ids: list[str]) -> dict[str | None, tuple[str, int | None]]:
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
    repos: dict[str | None, tuple[str, int | None]] = {}
    for origin, assignment, stage, stored in rows:
        result = json.loads(stored) if stored else None
        if not isinstance(result, dict):
            continue
        if stage == "verify" and result.get("head"):  # a rework of a publish part Lattice verified, then delivered to the branch
            repos[origin] = (result["head"], assignment)
        elif stage == "merge" and result.get("merge") and result.get("branch"):
            repos[origin] = (result["merge"], assignment)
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


def _unpublished(db: sqlite3.Connection, ask: str, repos: dict[str | None, tuple[str, int | None]]) -> list[str | None]:
    """The repos whose latest landing no merged part published: an ask reopened to deliver a newer commit there is not published by the merge of an
    older one."""
    merged = {(origin, head) for _, origin, did_merge, head in _parts(db, ask) if did_merge}
    return [origin for origin, (head, _) in repos.items() if (origin, head) not in merged]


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


def _stopped(tx: Context, part: str) -> bool:
    """Whether the part is parked for the owner. A part waiting for GitHub clears by itself, and one that runs has no park."""
    parked = current_park(tx, get_issue(tx.db, part))
    code = tx.db.execute("SELECT code FROM claims WHERE id = ?", (parked["parkClaimId"],)).fetchone()[0] if parked else None
    return bool(parked) and park_kind(code).cls == "owner"


def _again(tx: Context, graph: WorkGraph, ask: str, open_parts: list[tuple[str, str | None]]) -> list[str]:
    """The press on parts that are not all resolved: the first open part must be stopped (only it can run, so no other is), and it and the parts behind it
    take the commit the ask has delivered since, then it goes back to the queue. A part really running, or waiting for GitHub, is refused."""
    if not _stopped(tx, open_parts[0][0]):
        raise conflict("publishing", f"{graph.label(ask)} is being published")
    repos = _landings(tx.db, _branch_issues(tx.db, graph, ask))
    for part, origin in open_parts:
        if origin in repos:
            tx.db.execute("UPDATE issues SET publish_head = ? WHERE id = ?", (repos[origin][0], part))
    return_to_todo(tx, open_parts[0][0], previous="backlog")
    return [graph.label(part) for part, _ in open_parts]


def _press(tx: Context, ref: str) -> list[str]:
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
    if open_parts:
        return _again(tx, graph, ask["id"], [tuple(part) for part in open_parts])
    repos = _landings(db, _branch_issues(db, graph, ask["id"]))
    if not repos:
        raise conflict("nothing_to_publish", f"{label} left no change on a branch to publish")
    filed: list[dict] = []
    for origin in _unpublished(db, ask["id"], repos):
        head, assignment = repos[origin]
        filed.append(_file_part(tx, ask, head, assignment, filed[-1]["id"] if filed else None))
    return [part["identifier"] for part in filed]


def publish(ctx: Context, ref: str) -> list[str]:
    """File one publish part for each repo the finished ask delivered to that has none merged yet, in the order the ask first delivered to them,
    each waiting for the one before; the identifiers filed, none when everything is published. Only a finished ask that is no other's
    prerequisite, repair or part can be pressed. With parts open, the press is refused unless the first of them is stopped for the owner: it
    and those behind it then take the newest delivered commit of their repos, and it is queued again."""
    return write(ctx, lambda tx: _press(tx, ref))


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
