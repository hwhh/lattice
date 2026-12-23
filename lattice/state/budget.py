"""Spend and the last observed verification cost for one ask, read in a single snapshot."""

from dataclasses import dataclass
import sqlite3

from .ownership import OWNED
from .token_counts import session_counts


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
    """Include repairs and publish parts. UNION ends the walk even if the owner put an ask beneath its own repair."""
    rows = db.execute(
        f"""WITH RECURSIVE {OWNED}, up(id, parent_id) AS (
               SELECT id, parent_id FROM owned WHERE id = ?
               UNION SELECT i.id, i.parent_id FROM owned i JOIN up ON i.id = up.parent_id),
             ask(id) AS (
               SELECT id FROM up
               UNION SELECT i.id FROM owned i JOIN ask ON i.parent_id = ask.id),
             latest(id) AS (
               SELECT id FROM claims WHERE issue_id IN ask AND stage = 'verify' AND state = 'completed'
               ORDER BY ended_at DESC, rowid DESC LIMIT 1)
           SELECT a.id, (SELECT COUNT(*) FROM claims WHERE issue_id IN ask AND code = 'over-budget'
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
        inputs, output, cached, written = session_counts(model, counts)
        tokens = sum(n for n in (inputs, output, written) if type(n) is int)
        spend += tokens
        if latest:
            # Actual spend includes partial reports. Never forecast from one, or substitute an older verify.
            complete &= all(type(n) is int for n in (inputs, output, cached, written))
            verification += tokens
    return AskSpend(frozenset(members), spend, answered, verification if complete and verification else None)
