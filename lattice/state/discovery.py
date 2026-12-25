"""File evidenced discoveries inside an existing settlement transaction."""

import re
import sqlite3
from typing import Literal, TypedDict

from ..domain.scrub import named, one_line, scrub_all
from ..worker.profile import _JS_SPACE
from .dependencies import insert_dependency
from .errors import conflict
from .events import ISSUES_TOPIC, emit, iso_timestamp, sqlite_text
from .issues import MAX_DISCOVERY_DEPTH, assert_acyclic, insert_issue, raise_discovery_depth
from .result_json import iter_result_json
from .rows import get_issue, get_issues_by_id, load_graph
from .ownership import LIVE_CHECK_FAILED
from .publish import ask_scope
from .workflow import Context, emit_issue_updated

_WHITESPACE = re.compile("[" + re.escape(_JS_SPACE) + "]+")


class DiscoveryFile(TypedDict):
    kind: Literal["file"]
    path: str
    line: int
    observation: str


class DiscoveryCommand(TypedDict):
    kind: Literal["command"]
    command: str
    result: str


class DiscoveryItem(TypedDict):
    kind: Literal["blocker", "follow-up"]
    title: str
    done_when: str
    evidence: list[DiscoveryFile | DiscoveryCommand]


def _json(value: object) -> str:
    return "".join(iter_result_json(value))


def _title(value: str) -> str:
    return _WHITESPACE.sub(" ", value.strip(_JS_SPACE)).lower()


def _duplicate(tx: Context, project_id: str, title: str, keys: list[str]) -> dict | None:
    matches = set()
    if keys:
        matches = {target for target, in tx.db.execute(
            """SELECT DISTINCT r.target_issue_id FROM discovery_reports r
               JOIN issues i ON i.id = r.target_issue_id
               JOIN json_each(CASE WHEN json_valid(r.file_keys) THEN r.file_keys ELSE '[]' END) k
               WHERE i.project_id = ? AND k.value IN (SELECT value FROM json_each(?))""",
            (project_id, _json(keys)),
        )}
    normalized = _title(title)
    for target_id, previous_title in tx.db.execute(
        """SELECT id, title FROM issues WHERE project_id = ? AND status NOT IN ('done','canceled')
           ORDER BY created_at, id""", (project_id,),
    ):
        if target_id in matches or _title(previous_title) == normalized:
            return get_issue(tx.db, target_id)
    return None


def _describe(item: DiscoveryItem, source_title: str) -> str:
    lines = [
        f"{evidence['path']}:{_json(evidence['line'])}: {evidence['observation']}" if evidence["kind"] == "file"
        else f"{evidence['command']}: {evidence['result']}"
        for evidence in item["evidence"]
    ]
    return f"Done when: {item['done_when']}\n\nEvidence:\n" + "\n".join(lines) + f"\n\nDiscovered from {named(source_title)}."


def _source_depth(tx: Context, source: dict) -> int:
    """The source's discovery depth: the greatest of its own and its ancestors'."""
    graph, _ = load_graph(tx.db)
    ancestors = get_issues_by_id(tx.db, graph.ancestors(source["id"]))
    return max(source["discoveryDepth"], 0, *(issue["discoveryDepth"] for issue in ancestors.values()))


def file_discoveries(tx: Context, source: dict, claim_id: str, items: list[DiscoveryItem]) -> list[dict]:
    """File evidenced targets without changing the dependency graph."""
    issue_id, project_id, identifier = source["id"], source["projectId"], source["identifier"]
    source_depth = _source_depth(tx, source)
    evidenced_blocker = any(item["kind"] == "blocker" and item["evidence"] for item in items)
    if source_depth + int(evidenced_blocker) > MAX_DISCOVERY_DEPTH:
        raise conflict("discovery_depth_cap", f"Discovery chain exceeds {MAX_DISCOVERY_DEPTH}")

    empty = [ordinal for ordinal, item in enumerate(items) if not item["evidence"]]
    if empty:
        emit(tx, ISSUES_TOPIC, issue_id, "issue.discovered_dropped", {
            "issueId": issue_id, "claimId": claim_id, "ordinals": empty, "reason": "empty-evidence",
        })
    reports = []
    for ordinal, item in enumerate(items):
        evidence = item["evidence"]
        if not evidence:
            continue
        blocker = item["kind"] == "blocker"
        depth = source_depth + int(blocker)
        keys = [_json([proof["path"], proof["line"]]) for proof in evidence if proof["kind"] == "file"]
        target = _duplicate(tx, project_id, item["title"], keys)
        created = target is None
        if created:
            target = insert_issue(tx, {
                "projectId": project_id, "title": sqlite_text(item["title"].strip(_JS_SPACE)),
                "description": sqlite_text(_describe(item, source["title"])), "status": "todo" if blocker else "backlog",
                "stage": "plan" if blocker else None,
            }, "ordinary", depth)
        else:
            raise_discovery_depth(tx, target["id"], depth)
        tx.db.execute(
            """INSERT INTO discovery_reports
               (source_claim_id, ordinal, source_issue_id, source_identifier, target_issue_id, target_identifier,
                kind, created, evidence, file_keys) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (claim_id, ordinal, issue_id, identifier, target["id"], target["identifier"],
             item["kind"], int(created), _json(evidence), _json(keys)),
        )
        if created:
            emit_issue_updated(tx, target["id"], ["discovery"])
        reports.append({"ordinal": ordinal, "targetIssueId": target["id"], "targetIdentifier": target["identifier"],
                        "kind": item["kind"], "created": created})

    return reports


def file_blockers(tx: Context, source: dict, claim_id: str, items: list[DiscoveryItem]) -> list[dict]:
    """File discoveries and link the evidenced blocker before settlement."""
    reports = file_discoveries(tx, source, claim_id, items)
    target_report = next(report for report in reports if report["kind"] == "blocker")
    issue_id = source["id"]
    target_id = target_report["targetIssueId"]
    if insert_dependency(tx, issue_id, target_id)["inserted"]:
        assert_acyclic(tx)
    prerequisite = get_issue(tx.db, target_id)
    if (not target_report["created"] and prerequisite["stage"] is None
            and prerequisite["status"] in ("backlog", "todo")):
        tx.db.execute("UPDATE issues SET status = 'todo', stage = 'plan', updated_at = ? WHERE id = ?",
                      (iso_timestamp(tx.now()), target_id))
        emit_issue_updated(tx, target_id, ["status", "stage"])
    raise_discovery_depth(tx, issue_id, prerequisite["discoveryDepth"])
    return reports


def file_repair(tx: Context, source: dict, claim_id: str, repair: dict) -> list[dict]:
    """File a `change` that repairs a failed live check, as `lattice change` files one, at the source's own discovery depth
    (so a chain of blockers and repairs ends at the depth cap), and make the source wait on it: a done repair, by any route, sends
    the source back to its live check. `repair` holds the admitted findings (`listed`) and how many did not fit (`omitted`). It is told why
    the repairs before it were given up."""
    name = named(source["title"])
    listed = "\n".join(f"{number}) {text}" for number, text in enumerate(repair["listed"], 1))
    omitted = f"\n\n{repair['omitted']} more finding(s) did not fit here: read them on the live check of {name}." if repair["omitted"] else ""
    text = f"Fix forward {name}: its live check found defects\n\n{listed}{omitted}"
    if given_up := tx.db.execute(
            """SELECT m.body FROM discovery_reports d JOIN claims c ON c.id = d.source_claim_id JOIN issue_comments m ON m.issue_id = d.target_issue_id
               WHERE d.source_issue_id = ? AND c.kind = 'blocked' AND c.end_reason = ? AND m.kind = 'closure' ORDER BY m.rowid""",
            (source["id"], LIVE_CHECK_FAILED)).fetchall():
        text += "\n\nEarlier repairs of it were given up. Do not repeat them:\n" + "\n".join(f"- {one_line(body, 600)}" for body, in given_up)
    if scope := ask_scope(tx.db, source["id"]):
        bounds = {key: scope[key] for key in ("scope", "done_when", "out_of_scope")}
        text += f"\n\nStay within the original scope and preserve its criteria and exclusions. {_json(bounds)}"
    text = scrub_all(text)
    filed = insert_issue(tx, {"projectId": source["projectId"], "title": text.splitlines()[0], "description": text, "stage": "plan", "status": "todo"},
                         "ordinary", _source_depth(tx, source))
    tx.db.execute(
        """INSERT INTO discovery_reports
           (source_claim_id, ordinal, source_issue_id, source_identifier, target_issue_id, target_identifier,
            kind, created, evidence, file_keys) VALUES (?, 0, ?, ?, ?, ?, 'follow-up', 1, '[]', '[]')""",
        (claim_id, source["id"], source["identifier"], filed["id"], filed["identifier"]),
    )
    insert_dependency(tx, source["id"], filed["id"])
    emit_issue_updated(tx, filed["id"], ["discovery"])
    return [{"ordinal": 0, "targetIssueId": filed["id"], "targetIdentifier": filed["identifier"], "kind": "follow-up", "created": True}]


def repair_source(db: sqlite3.Connection, issue_id: str) -> str | None:
    """The id of the issue whose failed live check filed this issue as its repair; else None."""
    row = db.execute(
        """SELECT d.source_issue_id FROM discovery_reports d JOIN claims c ON c.id = d.source_claim_id
            WHERE d.target_issue_id = ? AND c.kind = 'blocked' AND c.end_reason = ? LIMIT 1""",
        (issue_id, LIVE_CHECK_FAILED),
    ).fetchone()
    return None if row is None else row[0]


def repair_of(db: sqlite3.Connection, issue_id: str) -> str | None:
    """The title of the issue whose failed live check filed this issue, or an ancestor of it, as its repair; else None. Only
    a failed live check's claim counts: no other follow-up or blocker is a repair."""
    row = db.execute(
        """WITH RECURSIVE up(id, parent_id) AS (
               SELECT id, parent_id FROM issues WHERE id = ?
               UNION ALL SELECT i.id, i.parent_id FROM issues i JOIN up ON i.id = up.parent_id)
           SELECT s.title FROM discovery_reports d JOIN claims c ON c.id = d.source_claim_id JOIN issues s ON s.id = d.source_issue_id
            WHERE d.target_issue_id IN (SELECT id FROM up) AND c.kind = 'blocked' AND c.end_reason = ? LIMIT 1""",
        (issue_id, LIVE_CHECK_FAILED),
    ).fetchone()
    return None if row is None else row[0]
