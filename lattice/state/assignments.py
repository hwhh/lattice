"""Private native planning and PR receipts. Worker-supplied result JSON never creates a binding."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import json
import sqlite3
from typing import Any

from lattice.domain.goal import pinned_goal
from lattice.domain.merged import is_merge

from .events import ISSUES_TOPIC
from .workflow import ask_tree


def origins_of(github: str | None, members: Mapping[str, str] | None) -> tuple[str, ...]:
    """The origins a queue serves: its member's, or every deliverable member's of a project of several."""
    if members is not None:
        return tuple(members.values())
    return () if github is None else (github,)


@dataclass(frozen=True)
class NativeCompletion:
    """`github` is the origin of a one-member project; `members` (key to origin) is set for a project of several, whose
    plan chunks name the member they are bound to."""

    github: str | None
    project: str
    title: str
    description: str
    assignment_id: int | None
    members: Mapping[str, str] | None = None

    @property
    def origins(self) -> tuple[str, ...]:
        return origins_of(self.github, self.members)

    def origin_of(self, repo: str | None) -> str | None:
        """The origin a chunk naming `repo` is bound to: a one-member project's own, else that member's."""
        return self.github if self.members is None else self.members.get(repo or "")


@dataclass(frozen=True)
class LeafAssignment:
    id: int
    title: str
    description: str
    scope: dict
    goal: dict | None
    filed: dict | None
    published: bool
    github: str  # the member origin the leaf is bound to, whether or not the project still has that member


@dataclass(frozen=True)
class Landed:
    """A descendant leaf whose change landed. `origin` is the member on its claim chain's binding, None for a leaf never bound."""

    leaf: str  # its identifier
    origin: str | None
    merge: str  # the commit its merge recorded


def landed_members(db: sqlite3.Connection, issue: str) -> tuple[Landed, ...]:
    """Landed descendants through splits and live-check repairs. The issue's own merge comes from its run history,
    and a publish part's merge does not deliver to the ask's branch."""
    rows = db.execute(
        """SELECT p.key || '-' || i.number,
                  (SELECT result FROM claims WHERE issue_id = i.id AND stage = 'merge' AND state = 'completed' ORDER BY rowid DESC LIMIT 1),
                  (SELECT a.github FROM claims c JOIN leaf_assignments a ON a.id = c.assignment_id
                    WHERE c.issue_id = i.id ORDER BY c.rowid DESC LIMIT 1)
             FROM issues i JOIN projects p ON p.id = i.project_id
            WHERE i.id IN (SELECT value FROM json_each(?)) AND i.id <> ? AND i.publish_for IS NULL ORDER BY i.number""",
        (json.dumps(ask_tree(db, issue)), issue),
    )
    return tuple(Landed(leaf, origin, result["merge"]) for leaf, merged, origin in rows
                 if merged and is_merge("merge", "completed", result := json.loads(merged)))


def record_assignment(
    db: sqlite3.Connection, project: str, github: str, plan_claim: str, leaf: str,
    source_issue: str, chunk_plan: str | None, chunk: str | None, title: str, description: str, scope: dict,
) -> None:
    db.execute(
        """INSERT INTO leaf_assignments(plan_claim, leaf, project, github, source_issue, chunk_plan, chunk, title, description, scope)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (plan_claim, leaf, project, github, source_issue, chunk_plan, chunk, title, description, json.dumps(scope)),
    )


def record_provenance(db: sqlite3.Connection, project: str, plan_claim: str, leaf: str, source_issue: str, chunk: str) -> None:
    db.execute(
        "INSERT INTO leaf_provenance(leaf, plan_claim, project, source_issue, chunk) VALUES (?, ?, ?, ?, ?)",
        (leaf, plan_claim, project, source_issue, chunk),
    )


def published_origin(db: sqlite3.Connection, leaf: str, native: NativeCompletion) -> tuple[str, str, str] | None:
    """The plan that actually created this leaf, including when the owner sends the leaf back for a new scope, and
    including a split child, which is never bound."""
    return db.execute(
        "SELECT source_issue, plan_claim, chunk FROM leaf_provenance WHERE leaf = ? AND project = ?", (leaf, native.project),
    ).fetchone()


def _goal(raw: str | None, origin: str) -> dict | None:
    """The bound member's goal: a one-member project records its one goal, a project of several one per origin."""
    goal = json.loads(raw) if raw else None
    return pinned_goal(goal.get(origin) if isinstance(goal, dict) and "path" not in goal else goal)


def for_stage(db: sqlite3.Connection, issue: str, projects: Sequence[str], stage: str, runs: Sequence[Mapping[str, Any]]) -> LeafAssignment | None:
    """The leaf's current binding when its project is one of `projects` (keys). The binding names its origin even when the
    project no longer has that member: refusing it is the member router's, which names the origin."""
    if stage not in ("build", "verify", "merge"):
        return None
    # Build reads the latest scoping claim, or its own publication when it has never been scoped.
    # Verify/merge inherit only the binding on the exact preceding build, refresh or verifier.
    if stage == "build":
        prior = next((r for r in reversed(runs) if r["state"] == "completed" and r["stage"] == "plan"), None)
    else:
        prior = next((r for r in reversed(runs) if r["state"] == "completed" and r["nextStage"] == stage
                      and r["stage"] in (("build", "merge", "verify") if stage == "verify" else ("verify",))), None)
        # A publish part has no earlier claim: it is bound by the assignment its press recorded for it.
        if prior is None and not _is_part(db, issue):
            return None
    row = db.execute(
        """SELECT id, title, description, scope, project_goal, source_issue, project, plan_claim = chunk_plan, github,
                  id = (SELECT max(id) FROM leaf_assignments WHERE leaf = :leaf)
           FROM assignment_sources
           WHERE leaf = :leaf AND project IN (SELECT id FROM projects WHERE upper(key) IN (SELECT upper(value) FROM json_each(:projects))) AND CASE
               WHEN :from_publication THEN plan_claim = chunk_plan
               WHEN :stage = 'build' THEN plan_claim = :prior
               ELSE id = (SELECT assignment_id FROM claims WHERE id = :prior) END""",
        {"leaf": issue, "projects": json.dumps(list(projects)), "from_publication": prior is None,
         "stage": stage, "prior": prior["id"] if prior else None},
    ).fetchone()
    if row is None:
        return None
    id_, title, description, scope, goal, source, project, published, github, current = row
    # Only an exact, current native verification may disclose the original creation event.
    filed = _filed(db, source, project) if stage == "verify" and current else None
    return LeafAssignment(id_, title, description, json.loads(scope), _goal(goal, github), filed, bool(published), github)


def _is_part(db: sqlite3.Connection, issue: str) -> bool:
    return db.execute("SELECT 1 FROM issues WHERE id = ? AND publish_for IS NOT NULL", (issue,)).fetchone() is not None


def _filed(db: sqlite3.Connection, issue: str, project: str) -> dict | None:
    records = db.execute(
        """SELECT payload FROM outbox WHERE key = ? AND topic = ? AND type = 'issue.created' LIMIT 2""",
        (issue, ISSUES_TOPIC),
    ).fetchall()
    if len(records) != 1:
        return None
    try:
        value = json.loads(records[0][0])["issue"]
        if value["id"] == issue and value["projectId"] == project and value["origin"] == "ordinary":
            if isinstance(value["title"], str) and value["title"].strip() and isinstance(value["description"], str):
                return {"title": value["title"], "description": value["description"]}
    except (KeyError, TypeError, ValueError, RecursionError):
        pass
    return None


def claim_repos(db: sqlite3.Connection, issue_ids: Sequence[str]) -> dict[str, str]:
    """The repository each claim of these issues was bound to by the native binding; an unbound claim is absent."""
    rows = db.execute(
        """SELECT c.id, a.github FROM claims c JOIN leaf_assignments a ON a.id = c.assignment_id AND c.issue_id = a.leaf
           WHERE c.issue_id IN (SELECT value FROM json_each(?))""", (json.dumps(list(issue_ids)),),
    )
    return dict(rows)


def human_receipts(db: sqlite3.Connection, issue: str) -> dict[str, dict]:
    records = db.execute(
        """SELECT c.id, a.plan_claim, a.plan_issue, a.chunk, a.chunk_plan, publisher.id, a.source_issue,
                  a.project, a.github, a.project_goal
           FROM assignment_sources a
           JOIN claims c ON c.assignment_id = a.id AND c.issue_id = a.leaf
           LEFT JOIN claims pub ON pub.id = a.chunk_plan
           LEFT JOIN issues publisher ON publisher.id = pub.issue_id AND publisher.project_id = a.project
           WHERE c.issue_id = ? AND (a.chunk_plan IS NULL OR publisher.id IS NOT NULL)""", (issue,),
    )
    receipts, filed = {}, {}
    for claim, plan, planner, chunk, chunk_plan, publisher, root, project, github, goal in records:
        if root not in filed:
            filed[root] = _filed(db, root, project)
        receipts[claim] = {"sourceIssue": root, "planRun": plan, "planIssue": planner,
                           "published": {"issue": publisher, "run": chunk_plan, "chunk": chunk} if chunk else None,
                           "filed": filed[root], "github": github, "projectGoal": _goal(goal, github)}
    return receipts
