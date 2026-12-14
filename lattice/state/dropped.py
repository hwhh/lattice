"""Which open dependents of a cancelled planned child go back to planning, so none runs as if the child were done."""

from dataclasses import dataclass
import json
import sqlite3

from lattice.domain.graph import WorkGraph
from lattice.domain.scrub import named

from .rows import get_issue

NOTE = "cancelled before it was done; do not rely on its output"


def opened_pr(db: sqlite3.Connection, issue_id: str) -> bool:
    """A build of the issue completed and went on to verify: it produced a PR (or, locally, a branch) that stands."""
    return db.execute(
        "SELECT 1 FROM claims WHERE issue_id = ? AND stage = 'build' AND state = 'completed' AND next_stage = 'verify' LIMIT 1",
        (issue_id,),
    ).fetchone() is not None


@dataclass(frozen=True, slots=True)
class Dropped:
    replans: dict[str, list[dict]]  # each dependent to send back to plan, with the cancelled issues it depended on
    stuck: list[str]  # why a dependent cannot go back: the whole cancel must not happen


def dropped_dependents(db: sqlite3.Connection, graph: WorkGraph, canceled: list[str]) -> Dropped:
    """The open dependents outside `canceled` of each published issue in it. A sibling at stage plan or build with no sub-issues
    and, at build, no build that went on to verify goes back to plan; any other (another parent, sub-issues, such a build at build, or at any
    other stage) is stuck."""
    replans: dict[str, list[dict]] = {}
    stuck: list[str] = []
    for issue in (get_issue(db, issue_id) for issue_id in canceled):
        if issue["origin"] != "publication":
            continue
        for dependent_id in graph.dependents(issue["id"]):
            if dependent_id in canceled or graph.is_resolved(dependent_id):
                continue
            dependent = get_issue(db, dependent_id)
            if (dependent["parentId"] != issue["parentId"] or graph.children(dependent_id) or dependent["stage"] not in ("plan", "build")
                    or (dependent["stage"] == "build" and opened_pr(db, dependent_id))):
                stuck.append(f'{issue["identifier"]} cannot be cancelled: {dependent["identifier"]} depends on it and cannot go back to planning')
            else:
                replans.setdefault(dependent_id, []).append(issue)
    return Dropped(replans, stuck)


def noted(description: str, issues: list[dict]) -> str:
    """A published chunk's JSON description gains a `dropped` entry per issue (replacing a `dropped` that is not a list); any
    other text a closing paragraph."""
    entries = [{"issue": issue["identifier"], "title": issue["title"], "note": NOTE} for issue in issues]
    try:
        data = json.loads(description)
    except ValueError:
        data = None
    if isinstance(data, dict):
        earlier = data.get("dropped")
        data["dropped"] = [*earlier, *entries] if isinstance(earlier, list) else entries
        return json.dumps(data, indent=2)
    lines = "\n".join(f'Dropped: {named(issue["title"])} was {NOTE}.' for issue in issues)
    return f"{description.rstrip()}\n\n{lines}" if description.strip() else lines
