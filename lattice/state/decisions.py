"""Answered park records across the workspace."""

from itertools import islice

from .board import history_by_issue, parked_at
from .park import park_priority, park_remedy, parse_park_record
from .rows import load_graph
from .worker_history import decided_pairs, decided_whys
from .workflow import Context

_DECIDED_SHOWN = 50
_PRIORITIES = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}


def _answered(ctx: Context):
    rows = ctx.db.execute(
        """SELECT c.id, c.issue_id, p.key || '-' || i.number, c.stage, CAST(c.result AS BLOB)
           FROM claims c JOIN issues i ON i.id = c.issue_id JOIN projects p ON p.id = i.project_id
           WHERE c.state = 'released'
             AND (CASE WHEN json_valid(c.result) THEN json_extract(c.result, '$.answeredAt') END) IS NOT NULL
           ORDER BY json_extract(c.result, '$.answeredAt') DESC, c.rowid DESC""",
    )
    for claim_id, issue_id, identifier, stage, stored in rows:
        try:
            decoded = stored.decode("utf-8")
        except UnicodeDecodeError:
            continue
        record = parse_park_record(decoded)
        if not record or "answers" not in record or "answeredAt" not in record:
            continue
        yield {
            "claimId": claim_id, "issueId": issue_id, "identifier": identifier, "stage": stage,
            "questions": record["questions"], "answers": record["answers"], "answeredAt": record["answeredAt"],
            "answeredBy": record.get("answeredBy", "owner"), "evidence": record.get("evidence", []),
            "overridden": record.get("overridden"),
        }


def list_decisions(ctx: Context, limit: int) -> dict:
    return {"decisions": list(islice(_answered(ctx), limit))}


def _open_parks(ctx: Context) -> list[dict]:
    _, rows = load_graph(ctx.db)
    backlog = [id_ for id_, row in rows.items() if row["status"] == "backlog"]
    histories = history_by_issue(ctx.db, backlog)
    summary = []
    for id_ in backlog:
        row, runs = rows[id_], histories[id_]
        if not runs or not parked_at(row, runs[0]):
            continue
        latest = runs[0]
        label, remedy, question = park_remedy(latest["code"], parse_park_record(latest["result"]), latest["end_reason"])
        summary.append({
            "priority": park_priority(latest["code"], latest["stage"], latest["end_reason"]), "identifier": f'{row["project_key"]}-{row["number"]}',
            "issueId": id_, "stage": latest["stage"], "decision": label or latest["code"] or remedy,
            "why": question or latest["end_reason"] or remedy, "at": latest["ended_at"],
        })
    return summary


def _decided_parks(ctx: Context) -> list[dict]:
    summary = []
    for decision in _answered(ctx):
        pairs = decided_pairs(decision)
        if not pairs:
            continue
        index, _, answer = pairs[0]
        summary.append({
            "priority": "P2", "identifier": decision["identifier"], "issueId": decision["issueId"], "stage": decision["stage"],
            "decision": answer, "why": decided_whys(decision)[index], "at": decision["answeredAt"],
        })
        if len(summary) == _DECIDED_SHOWN:
            break
    return summary


def decision_summary(ctx: Context) -> list[dict]:
    """What the owner would decide, most pressing first: the open parks, then the newest parks Lattice's own decision answered.
    P0 needs the owner, P1 stopped, P2 decided, P3 waits on its own cause. Newest first within a priority."""
    rows = sorted([*_open_parks(ctx), *_decided_parks(ctx)], key=lambda row: row["at"] or "", reverse=True)
    return sorted(rows, key=lambda row: _PRIORITIES[row["priority"]])
