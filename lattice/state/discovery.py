"""File evidenced discoveries inside an existing settlement transaction."""

import re
from typing import Literal, TypedDict

from ..worker.profile import _JS_SPACE
from .dependencies import insert_dependency
from .errors import conflict
from .events import ISSUES_TOPIC, emit, iso_timestamp, sqlite_text
from .issues import MAX_DISCOVERY_DEPTH, assert_acyclic, insert_issue, raise_discovery_depth
from .result_json import iter_result_json
from .rows import get_issue, get_issues_by_id, load_graph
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


def _describe(item: DiscoveryItem, source: str) -> str:
    lines = [
        f"{evidence['path']}:{_json(evidence['line'])}: {evidence['observation']}" if evidence["kind"] == "file"
        else f"{evidence['command']}: {evidence['result']}"
        for evidence in item["evidence"]
    ]
    return f"Done when: {item['done_when']}\n\nEvidence:\n" + "\n".join(lines) + f"\n\nDiscovered from {source}."


def file_discoveries(
    tx: Context, source: dict, claim_id: str, items: list[DiscoveryItem], *, parent_verify: bool = False,
) -> list[dict]:
    """File evidenced targets without changing the dependency graph."""
    issue_id, project_id, identifier = source["id"], source["projectId"], source["identifier"]
    graph, _ = load_graph(tx.db)
    ancestors = get_issues_by_id(tx.db, graph.ancestors(issue_id))
    source_depth = max(source["discoveryDepth"], 0, *(issue["discoveryDepth"] for issue in ancestors.values()))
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
            built = parent_verify and blocker
            stage = "build" if built else "plan" if blocker else None
            target = insert_issue(tx, {
                "projectId": project_id, "title": sqlite_text(item["title"].strip(_JS_SPACE)),
                "description": sqlite_text(_describe(item, identifier)), "status": "todo" if blocker else "backlog",
                "stage": stage,
            }, "publication" if built else "ordinary", depth)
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


def file_blockers(
    tx: Context, source: dict, claim_id: str, items: list[DiscoveryItem], *, parent_verify: bool,
) -> list[dict]:
    """File discoveries and link the evidenced blocker before settlement."""
    reports = file_discoveries(tx, source, claim_id, items, parent_verify=parent_verify)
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
