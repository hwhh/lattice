"""Local deliveries in landing order. A publication keeps its source even when a fix changes the approved or merged commit."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
import json
import sqlite3
from typing import Any

from .budget import paid_under
from .events import ISSUES_TOPIC
from .ownership import LIVE_CHECK_FAILED


def _audit_listed(result: dict) -> tuple[str, ...]:
    blocked = result.get("blocked", {})
    return tuple(blocked["listed"]) if blocked.get("audit") is True else ()


def audit_obligations(runs: Iterable[Mapping[str, Any]]) -> tuple[str, ...]:
    """The audit criteria the parent must prove again, whichever of its repairs the audit asked for."""
    return next((listed for run in runs if run.get("kind") == "blocked" and run.get("endReason") == LIVE_CHECK_FAILED
                 and (listed := _audit_listed(run.get("result") or {}))), ())


def repairs(db: sqlite3.Connection, ask: str) -> tuple[list[str], tuple[str, ...]]:
    """The repairs the ask's failed live checks filed, and the criteria its audit asked for, from the settlement record rather than an editable description."""
    filed = [(repair, _audit_listed(json.loads(result))) for repair, result in db.execute(
        """SELECT d.target_issue_id, c.result FROM discovery_reports d JOIN claims c ON c.id = d.source_claim_id
           WHERE d.source_issue_id = ? AND c.kind = 'blocked' AND c.end_reason = ? ORDER BY c.rowid""", (ask, LIVE_CHECK_FAILED))]
    return [repair for repair, _ in filed], next((listed for _, listed in filed if listed), ())


def part_branch(branch: str, source: str) -> str:
    return f"{branch}-{source[:12]}"


@dataclass
class Part:
    id: str
    status: str
    stage: str | None
    origin: str | None
    source: str
    approved: str
    verified: str | None
    sent: str | None
    result: dict
    filed: dict

    @property
    def open(self) -> bool:
        return self.status not in ("done", "canceled")

    @property
    def merged(self) -> bool:
        return "pr" in self.result and self.result["head"] == (self.verified or self.source)


@dataclass
class Landing:
    origin: str | None
    source: str
    branch: str
    leaf: str
    assignment: int | None
    previous: str | None = None
    final: bool = True
    parts: list[Part] = field(default_factory=list)

    @property
    def head(self) -> str:
        return next((part.verified for part in reversed(self.parts) if part.verified), self.source)

    @property
    def merged(self) -> bool:
        return any(part.merged for part in self.parts)


def created(db: sqlite3.Connection, issue: str) -> dict:
    row = db.execute("SELECT payload FROM outbox WHERE key = ? AND topic = ? AND type = 'issue.created'", (issue, ISSUES_TOPIC)).fetchone()
    return json.loads(row[0])["issue"] if row else {}


def publications(db: sqlite3.Connection, ask: str) -> list[Part]:
    """Read the immutable creation record, never an edited description. Before separate parts, the first publishHead update recorded the aggregate source."""
    parts = []
    for issue, status, stage, origin, approved, verified, sent, result in db.execute(
        """SELECT i.id, i.status, i.stage, a.github, i.publish_head,
                  (SELECT json_extract(c.result, '$.head') FROM claims c WHERE c.issue_id = i.id AND c.state = 'completed' AND c.stage = 'verify'
                   AND c.next_stage = 'merge' ORDER BY c.rowid DESC LIMIT 1),
                  (SELECT json_extract(c.result, '$.head') FROM claims c WHERE c.issue_id = i.id AND c.state = 'completed' AND c.stage = 'merge'
                   AND c.next_stage = 'build' ORDER BY c.rowid DESC LIMIT 1),
                  (SELECT c.result FROM claims c WHERE c.issue_id = i.id AND c.state = 'completed' AND c.stage = 'merge'
                   AND (json_extract(c.result, '$.pr') IS NOT NULL OR json_extract(c.result, '$.kept') IS NOT NULL) ORDER BY c.rowid DESC LIMIT 1)
           FROM issues i LEFT JOIN leaf_assignments a ON a.leaf = i.id WHERE i.publish_for = ? ORDER BY i.number""", (ask,)):
        description = created(db, issue).get("description", "")
        filed = json.loads(description) if description.startswith("{") else {}
        source = filed.get("source")
        if not source:
            first = db.execute("SELECT json_extract(payload, '$.issue.publishHead') FROM outbox WHERE key = ? AND topic = ? AND type = 'issue.updated' ORDER BY rowid LIMIT 1",
                               (issue, ISSUES_TOPIC)).fetchone()
            source = (first and first[0]) or approved
        parts.append(Part(issue, status, stage, origin, source, approved, verified or filed.get("resume"), sent, json.loads(result) if result else {}, filed))
    return parts


def deliveries(db: sqlite3.Connection, issues: list[str], parts: list[Part]) -> list[Landing]:
    """A branch advances once per distinct source. An old aggregate publication covers all earlier deliveries on that branch."""
    landings: dict[tuple[str | None, str], Landing] = {}
    for origin, leaf, assignment, source, branch in db.execute(
        """SELECT a.github, c.issue_id, a.id, json_extract(c.result, '$.merge'), json_extract(c.result, '$.branch')
           FROM claims c JOIN issues i ON c.issue_id = i.id
           LEFT JOIN leaf_assignments a ON a.id = (SELECT k.assignment_id FROM claims k WHERE k.issue_id = c.issue_id AND k.assignment_id IS NOT NULL
                                                    AND k.rowid <= c.rowid ORDER BY k.rowid DESC LIMIT 1)
           WHERE c.issue_id IN (SELECT value FROM json_each(?)) AND c.state = 'completed' AND c.stage = 'merge' AND i.publish_for IS NULL
           ORDER BY c.rowid""", (json.dumps(issues),)):
        if source and branch:
            landings.setdefault((origin, source), Landing(origin, source, branch, leaf, assignment))
    for part in parts:
        if landing := landings.get((part.origin, part.source)):
            landing.parts.append(part)
    ordered = list(landings.values())
    if len(ordered) > 1:
        ordered = _fold_repairs(ordered, {issue for checked in issues for repair in repairs(db, checked)[0] for issue in paid_under(db, repair)})
    return _sequence(ordered)


def _fold_repairs(landings: list[Landing], repair: set[str]) -> list[Landing]:
    """Keep the identity and place of the last planned part of the repaired folder, advancing its source through the repairs, so no commit that failed
    its live check is published alone. A previously filed source keeps its own boundary, including after cancellation or a merge."""
    folded: list[Landing] = []
    for landing in landings:
        prior = next((one for one in reversed(folded) if (one.origin, one.branch) == (landing.origin, landing.branch)), None)
        if landing.leaf in repair and prior is not None and not prior.parts:
            landing.leaf = prior.leaf
            folded[folded.index(prior)] = landing
        else:
            folded.append(landing)
    return folded


def _sequence(landings: list[Landing]) -> list[Landing]:
    covered = set()
    remaining = []
    for landing in reversed(landings):
        if landing.origin in covered:
            continue
        remaining.append(landing)
        if any("source" not in part.filed and (part.open or part.merged) for part in landing.parts):
            covered.add(landing.origin)
    landings = remaining[::-1]
    last: dict[str | None, Landing] = {}
    for landing in landings:
        if prior := last.get(landing.origin):
            prior.final = False
            landing.previous = prior.source
        last[landing.origin] = landing
    return landings
