"""Spend and the last observed verification cost for one ask, read in a single snapshot."""

from dataclasses import dataclass
import sqlite3

from .ownership import OWNER_LINK
from .token_counts import priced_counts

OVER_BUDGET = "over-budget"
# Every issue with the issue whose ask pays for it: as `OWNED`, and a prerequisite an agent filed for the part that needs it.
_PAID = f"""paid(id, parent_id) AS (SELECT i.id, coalesce(i.parent_id, {OWNER_LINK}, (SELECT b.source_issue_id FROM discovery_reports b
              WHERE b.target_issue_id = i.id AND b.kind = 'blocker' AND b.created = 1 LIMIT 1)) FROM issues i)"""
# UNION ends the walk even if the owner put an ask beneath its own repair.
_ASK = f"""WITH RECURSIVE {_PAID}, up(id, parent_id) AS (
               SELECT id, parent_id FROM paid WHERE id = ?
               UNION SELECT i.id, i.parent_id FROM paid i JOIN up ON i.id = up.parent_id),
             ask(id) AS (
               SELECT id FROM up
               UNION SELECT i.id FROM paid i JOIN ask ON i.parent_id = ask.id)"""


def allowance(budget: int, answered: int) -> int:
    """Each answered over-budget park lets the ask spend one more budget."""
    return budget * (1 + answered)


@dataclass(frozen=True, slots=True)
class AskSpend:
    members: frozenset[str]
    tokens: int
    answered: int
    verification: int | None

    def tight(self, budget: int) -> bool:
        return self.verification is not None and allowance(budget, self.answered) - self.tokens < self.verification


def ask_spend(db: sqlite3.Connection, issue_id: str) -> AskSpend:
    """Include repairs, publish parts and the prerequisites agents filed."""
    rows = db.execute(
        f"""{_ASK}, latest(id) AS (
               SELECT id FROM claims WHERE issue_id IN ask AND stage = 'verify' AND state = 'completed'
               ORDER BY ended_at DESC, rowid DESC LIMIT 1)
           SELECT a.id, (SELECT COUNT(*) FROM claims WHERE issue_id IN ask AND code = '{OVER_BUDGET}'
                         AND json_extract(result, '$.answers') IS NOT NULL),
                  c.id IN latest,
                  CASE WHEN json_valid(s.attrs) AND json_type(s.attrs, '$.model') = 'text'
                       THEN CAST(json_extract(s.attrs, '$.model') AS BLOB) END,
                  s.input_tokens, s.output_tokens, s.cache_read_tokens, s.cache_creation_tokens
             FROM ask a LEFT JOIN claims c ON c.issue_id = a.id
                        LEFT JOIN run_spans s ON s.claim_id = c.id AND s.kind = 'session'""",
        (issue_id,),
    )
    members = set()
    spend = answered = verification = 0
    complete = True
    for member, answered, latest, model, *counts in rows:
        members.add(member)
        inputs, output, cached, written = priced_counts(model, counts)
        tokens = sum(n for n in (inputs, output, written) if type(n) is int)
        spend += tokens
        if latest:
            # Actual spend includes partial reports. Never forecast from one, or substitute an older verify.
            complete &= all(type(n) is int for n in (inputs, output, cached, written))
            verification += tokens
    return AskSpend(frozenset(members), spend, answered, verification if complete and verification else None)


def paid_under(db: sqlite3.Connection, issue_id: str) -> list[str]:
    """The issue and everything filed for it: its parts, their repairs and the prerequisites agents filed for them."""
    return [id_ for id_, in db.execute(f"""WITH RECURSIVE {_PAID}, under(id) AS (
               SELECT ? UNION SELECT i.id FROM paid i JOIN under ON i.parent_id = under.id) SELECT id FROM under""", (issue_id,))]


def ask_members(db: sqlite3.Connection, issue_id: str) -> set[str]:
    """Every issue of the ask this one belongs to, as its budget counts them."""
    return {member for member, in db.execute(f"{_ASK} SELECT id FROM ask", (issue_id,))}


def awaiting_budget(db: sqlite3.Connection) -> set[str]:
    """Every issue of an ask whose over-budget question is open: none starts another session until it is answered."""
    asked = db.execute(
        """SELECT c.issue_id FROM claims c JOIN issues i ON i.id = c.issue_id
           WHERE c.code = ? AND c.kind = 'owner' AND i.status = 'backlog' AND json_extract(c.result, '$.answers') IS NULL
             AND c.rowid = (SELECT max(rowid) FROM claims WHERE issue_id = c.issue_id)""", (OVER_BUDGET,)).fetchall()
    return {member for issue_id, in asked for member in ask_members(db, issue_id)}


def budget_asked(db: sqlite3.Connection, issue_id: str, claimed_at: str) -> bool:
    """Whether another part's over-budget question already speaks for this claim: it is open, or was answered after the claim was taken."""
    return issue_id in awaiting_budget(db) or db.execute(
        f"""{_ASK} SELECT 1 FROM claims WHERE issue_id IN ask AND code = ? AND json_extract(result, '$.answeredAt') > ? LIMIT 1""",
        (issue_id, OVER_BUDGET, claimed_at)).fetchone() is not None
