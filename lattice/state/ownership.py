"""Which issue's ask an issue is part of: its parent, or for a failed live check's repair the issue that check judged, or for a publish part
the finished ask it publishes."""

# The reason of a failed live check's release (lattice/stages/verify.py). It is the controller's own: an agent's reason is
# `parked:<its status>`, so no agent can make its release pass for a failed live check.
LIVE_CHECK_FAILED = "live check failed"

# The id of the issue that issue `i` belongs to with no parent: the issue whose failed live check filed it as its repair, or the ask it
# publishes; NULL for any other issue.
OWNER_LINK = f"""coalesce(i.publish_for, (SELECT d.source_issue_id FROM discovery_reports d JOIN claims c ON c.id = d.source_claim_id
         WHERE d.target_issue_id = i.id AND c.kind = 'blocked' AND c.end_reason = '{LIVE_CHECK_FAILED}'))"""

# Every issue with the issue whose ask it is part of.
OWNED = f"owned(id, parent_id) AS (SELECT i.id, coalesce(i.parent_id, {OWNER_LINK}) FROM issues i)"
