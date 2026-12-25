"""Context entries: what a run leaves for later runs, and the brief a block's run reads."""

import json
from uuid import uuid4

from .events import iso_timestamp
from .ownership import workflows
from .queue import DispatchConfig, QueueScope, _assert_scoped_live, find_scoped_claim
from .queue_inputs import refuse
from .rows import get_issue, load_graph
from .workflow import Context, write

# An entry is live while no newer entry names it in supersedes. _INSERT and _BRIEF return the columns _entry unpacks.
_INSERT = """
INSERT INTO context_entries (id, project_id, issue_id, claim_id, kind, text, evidence, supersedes, created_at)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id, kind, text, evidence, claim_id, issue_id
"""
# A newer entry replaces a live one of its own scope and kind: a decision never hides a fact from a checker, and
# no entry has two live successors.
_SUPERSEDABLE = """
SELECT 1 FROM context_entries e WHERE id = ? AND project_id = ? AND issue_id IS ? AND kind = ?
  AND NOT EXISTS (SELECT 1 FROM context_entries newer WHERE newer.supersedes = e.id)
"""
_BRIEF = """
SELECT id, kind, text, evidence, claim_id, issue_id FROM context_entries e
WHERE (issue_id IN (SELECT value FROM json_each(:sources)) OR (issue_id IS NULL AND project_id = :project))
  AND kind IN (SELECT value FROM json_each(:kinds))
  AND (e.issue_id IS NOT NULL OR e.claim_id NOT IN (SELECT value FROM json_each(:apart)))
  AND NOT EXISTS (SELECT 1 FROM context_entries newer WHERE newer.supersedes = e.id
                  AND (newer.issue_id IS NOT NULL OR newer.claim_id NOT IN (SELECT value FROM json_each(:apart))))
  AND (e.issue_id IS NULL OR NOT EXISTS (SELECT 1 FROM claims c JOIN claims n ON n.issue_id = c.issue_id AND n.stage = c.stage
    AND n.state = 'completed' AND n.rowid > c.rowid WHERE c.id = e.claim_id))
ORDER BY rowid
"""


def _entry(row: tuple) -> dict:
    entry_id, kind, text, evidence, claim_id, issue_id = row
    return {"id": entry_id, "kind": kind, "text": text, "evidence": json.loads(evidence),
            "claimId": claim_id, "issueId": issue_id}


def _check_supersedes(tx: Context, entry: dict, project_id: str, issue_id: str | None) -> None:
    if "supersedes" not in entry:
        return
    if tx.db.execute(_SUPERSEDABLE, (entry["supersedes"], project_id, issue_id, entry["kind"])).fetchone() is None:
        raise refuse("supersedes", "must name a live entry of the same scope and kind")


def record_entry(ctx: Context, config: DispatchConfig, scope: QueueScope, ref: str, token: str, entry: dict) -> dict:
    """Store a validated entry from the live claim on ref, scoped to that issue or to its project."""
    def record(tx: Context) -> dict:
        claim, _ = find_scoped_claim(tx, config, scope, ref, token)
        _assert_scoped_live(tx, claim)
        project_id, = tx.db.execute("SELECT project_id FROM issues WHERE id = ?", (claim["issue_id"],)).fetchone()
        issue_id = claim["issue_id"] if entry["scope"] == "issue" else None
        _check_supersedes(tx, entry, project_id, issue_id)
        return _entry(tx.db.execute(_INSERT, (
            str(uuid4()), project_id, issue_id, claim["id"], entry["kind"], entry["text"],
            json.dumps(entry["evidence"]), entry.get("supersedes"), iso_timestamp(tx.now()),
        )).fetchone())

    return write(ctx, record)


def _runs_of_ask(ctx: Context, issue: str) -> list[str]:
    roots, groups = workflows(ctx.db, *load_graph(ctx.db))
    root = roots[issue]
    return [claim for claim, in ctx.db.execute("SELECT id FROM claims WHERE issue_id IN (SELECT value FROM json_each(?))", (json.dumps([root, *groups.get(root, ())]),))]


def assemble_brief(ctx: Context, ref: str, kinds: tuple[str, ...], *, apart: bool = False) -> list[dict]:
    """The entries of the issue's parent chain, its dependencies and its project, of these kinds, superseded ones dropped, and an issue's entries
    of a run a newer completed run of the same stage has replaced. With `apart`, the project's notes are as they stand without those of the ask itself:
    each says how its author sees the very change a checker is about to judge."""
    issue = get_issue(ctx.db, ref)
    graph, _ = load_graph(ctx.db)
    sources = [*graph.ancestors(issue["id"]), *graph.blockers(issue["id"])]
    rows = ctx.db.execute(_BRIEF, {"sources": json.dumps(sources), "project": issue["projectId"], "kinds": json.dumps(kinds),
                                   "apart": json.dumps(_runs_of_ask(ctx, issue["id"]) if apart else [])})
    return [_entry(row) for row in rows]
