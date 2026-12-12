"""Project issue detail and accepted answers from the shared workspace."""

import json
from typing import Never

from .comments import list_comments
from .park import current_park, parse_park_record
from .projects import get_project
from .rows import get_issue, load_graph
from .similar import similar_issues
from .workflow import Context, refresh

def _park(ctx: Context, issue: dict) -> dict:
    park = current_park(ctx, issue)
    if park:
        stored, = ctx.db.execute("SELECT result FROM claims WHERE id = ?", (park["parkClaimId"],)).fetchone()
        record = parse_park_record(stored)
        if record and "answers" not in record:
            park["parkQuestions"] = record["questions"]
    return park


def _invalid_json_constant(_: str) -> Never:
    raise ValueError("Invalid JSON in completed answer result")


def stage_answers(ctx: Context, issue_id: str) -> list[dict] | None:
    """The answers of the issue's newest completed answer run."""
    # The legacy stable descending timestamp sort starts with runs in ascending rowid order.
    row = ctx.db.execute(
        """SELECT result FROM claims WHERE issue_id = ? AND stage = 'answer' AND state = 'completed'
           ORDER BY claimed_at DESC, rowid ASC LIMIT 1""",
        (issue_id,),
    ).fetchone()
    if not row or not row[0]:
        return None
    result = json.loads(row[0], parse_constant=_invalid_json_constant)
    if not isinstance(result, dict) or result.get("verdict") != "answered":
        return None
    items = result.get("answers")
    if not isinstance(items, list) or not items:
        return None

    answers = []
    for item in items:
        if not isinstance(item, dict):
            return None
        answer, evidence = item.get("answer"), item.get("evidence", [])
        if not isinstance(answer, str) or not answer:
            return None
        if not isinstance(evidence, list) or any(not isinstance(cite, str) or not cite for cite in evidence):
            return None
        answers.append({"answer": answer, "evidence": evidence})
    return answers


def get_issue_detail(ctx: Context, ref: str) -> dict:
    # Refresh commits first, so even a missing reference retains the legacy sweep effects.
    refresh(ctx)
    ctx.db.execute("BEGIN")
    try:
        issue = get_issue(ctx.db, ref)
        issue_id = issue["id"]
        graph, _ = load_graph(ctx.db)

        def view(value: dict) -> dict:
            ready = graph.readiness(value["id"])
            return {**value, "readiness": {
                "state": ready.state, "reasons": list(ready.reasons), "blockerIds": list(ready.blocker_ids),
            }}

        def related(ids: list[str]) -> list[dict]:
            return [view(get_issue(ctx.db, id_)) for id_ in ids]

        return {
            "issue": view(issue),
            **_park(ctx, issue),
            "project": get_project(ctx.db, issue["projectId"]),
            "ancestors": related(list(reversed(graph.ancestors(issue_id)))),
            "children": related(graph.children(issue_id)),
            "blockers": related(graph.blockers(issue_id)),
            "dependents": related(graph.dependents(issue_id)),
            "similar": similar_issues(ctx, issue_id),
            "answers": stage_answers(ctx, issue_id),
            "comments": list_comments(ctx.db, issue_id),
        }
    finally:
        ctx.db.execute("ROLLBACK")
