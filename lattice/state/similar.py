"""The existing FTS5 similarity query over older, open issues."""

from unicodedata import category

from lattice.domain.graph import RESOLVED_STATUSES

from .rows import get_issue, load_graph
from .workflow import Context

_MIN_RATIO = 0.48
_MAX_SIMILAR = 3

# Materialize MATCH once so both scores come from the same unconstrained FTS scan.
_MATCH = """WITH hits AS MATERIALIZED (
    SELECT rowid, bm25(issues_fts, 10.0, 1.0) AS score FROM issues_fts WHERE issues_fts MATCH ?
)
SELECT c.id, h.score / s.score AS ratio
FROM issues me
JOIN hits s ON s.rowid = me.rowid
JOIN hits h
JOIN issues c ON c.rowid = h.rowid
WHERE me.id = ? AND c.created_at < me.created_at AND c.status NOT IN (?, ?)
ORDER BY ratio DESC, c.created_at, c.id"""


def _tokens(title: str) -> dict[str, None]:
    words = "".join(char if char == "_" or category(char)[0] in "LN" else " " for char in title.lower())
    return dict.fromkeys(words.split())


def _round_ratio(ratio: float) -> float:
    whole, fraction = divmod(ratio * 100, 1)
    return (whole + (fraction >= 0.5)) / 100


def similar_issues(ctx: Context, ref: str) -> list[dict]:
    graph, issues = load_graph(ctx.db)
    issue = get_issue(ctx.db, ref)
    if issue["status"] in RESOLVED_STATUSES or not (tokens := _tokens(issue["title"])):
        return []

    issue_id = issue["id"]
    linked = {
        issue_id, *graph.ancestors(issue_id), *graph.descendants(issue_id),
        *graph.blockers(issue_id), *graph.dependents(issue_id),
    }
    query = " OR ".join(f'"{token}"' for token in tokens)
    candidates = []
    for candidate_id, ratio in ctx.db.execute(_MATCH, (query, issue_id, *RESOLVED_STATUSES)):
        if candidate_id in linked:
            continue
        # Matching title words count as a full match even when a long description dilutes BM25.
        if _tokens(issues[candidate_id]["title"]) == tokens:
            ratio = 1.0
        if ratio >= _MIN_RATIO:
            candidates.append((candidate_id, ratio))

    candidates.sort(key=lambda hit: hit[1], reverse=True)
    return [
        {
            "id": candidate_id,
            "identifier": graph.label(candidate_id),
            "title": issues[candidate_id]["title"],
            "status": issues[candidate_id]["status"],
            "ratio": _round_ratio(ratio),
        }
        for candidate_id, ratio in candidates[:_MAX_SIMILAR]
    ]
