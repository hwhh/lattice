"""The merge stage's last word before its point of no return: land now, or not yet while the owner waits for a reply."""

from datetime import UTC, datetime, timedelta

from ..domain.merged import LANDING
from .comments import owes_reply
from .events import iso_timestamp
from .queue import DispatchConfig, QueueScope, _assert_scoped_live, find_scoped_claim
from .wake import last_wake
from .workflow import Context, write

# A reply held by a spent usage window must not hold a merge for ever: a message owed for longer than this holds none.
REPLY_WAIT = timedelta(minutes=20)


def begin_landing(ctx: Context, config: DispatchConfig, scope: QueueScope, issue_ref: str, token: str) -> bool:
    """Mark the live claim as landing and say True, so that a message from now on is too late (`planner._may_have_merged`); False, marking
    nothing, while an owner message on the issue or an ask that contains it has been owed a reply for less than `REPLY_WAIT`, counted from the
    Mac's last wake for one sent before it, so that its change can still stop the merge. A claim that is not live and this worker's is refused as fenced."""
    def mark(tx: Context) -> bool:
        claim, _ = find_scoped_claim(tx, config, scope, issue_ref, token)
        _assert_scoped_live(tx, claim)
        since, wake = tx.now() - REPLY_WAIT, last_wake()
        if wake is not None and since < wake <= tx.now():
            since = datetime.min.replace(tzinfo=UTC)  # no message has waited that long awake
        if owes_reply(tx.db, claim["issue_id"], iso_timestamp(since)):
            return False
        tx.db.execute("UPDATE claims SET code = ? WHERE id = ?", (LANDING, claim["id"]))
        return True

    return write(ctx, mark)
