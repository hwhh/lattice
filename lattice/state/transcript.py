"""One run's transcript: what each of its agent sessions said and the names of the tools it used. Owner-only."""

from .board import refreshed_snapshot
from .errors import not_found
from .events import iso_timestamp
from .rows import get_issue
from .workflow import KEPT_EXPIRY, Context, wake_param

_ROWS = """
    SELECT s.span_id, s.name, s.status, t.kind, t.text, t.tool
      FROM run_spans s JOIN session_transcript t ON t.claim_id = s.claim_id AND t.session_id = s.span_id
     WHERE s.claim_id = ? AND s.kind = 'session' AND t.kind IN ('assistant', 'truncated')
     ORDER BY s.start_ms, CAST(substr(s.span_id, 8) AS INTEGER), s.span_id, t.seq"""


def _row(kind: str, text: str, tool: str | None) -> dict:
    if tool is not None:
        return {"kind": "tool", "name": tool, **({"detail": text} if text else {})}
    return {"kind": "truncated" if kind == "truncated" else "text", "text": text}


def read_transcript(ctx: Context, ref: str, claim_id: str) -> dict:
    with refreshed_snapshot(ctx, refresh_leases=False) as frozen:
        db = frozen.db
        issue_id = get_issue(db, ref)["id"]
        claim = db.execute(f"SELECT stage, state, {KEPT_EXPIRY} FROM claims WHERE id = :claim AND issue_id = :issue",
                           {"claim": claim_id, "issue": issue_id, **wake_param(frozen.now())}).fetchone()
        if claim is None:
            raise not_found("No such run on this issue")
        stage, state, lease_expires_at = claim
        live = state == "active" and lease_expires_at > iso_timestamp(frozen.now())  # the rule of assert_live, after the next write keeps it
        sessions: dict[str, dict] = {}
        for span_id, name, status, kind, text, tool in db.execute(_ROWS, (claim_id,)):
            status = "interrupted" if status == "open" and not live else status
            sessions.setdefault(span_id, {"id": span_id, "name": name, "status": status, "rows": []})["rows"].append(_row(kind, text, tool))
        return {"claimId": claim_id, "stage": stage, "live": live, "sessions": list(sessions.values())}
