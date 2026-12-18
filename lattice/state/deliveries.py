"""Local deliveries in landing order. A publication keeps its source even when a fix changes the approved or merged commit."""

from dataclasses import dataclass, field
import json
import sqlite3

from .events import ISSUES_TOPIC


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
    return _sequence(list(landings.values()))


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
