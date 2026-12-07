"""A whole-database row snapshot, to prove a refused request wrote nothing."""

QUERIES = {
    "projects": "SELECT * FROM projects ORDER BY id",
    "issues": "SELECT * FROM issues ORDER BY project_id, number",
    "claims": "SELECT * FROM claims ORDER BY claimed_at, rowid",
    "spans": "SELECT * FROM run_spans ORDER BY claim_id, span_id",
    "dependencies": "SELECT * FROM dependencies ORDER BY issue_id, depends_on_id",
    "discovery": "SELECT * FROM discovery_reports ORDER BY source_claim_id, ordinal",
    "stages": "SELECT * FROM stages ORDER BY name",
    "relay": "SELECT * FROM relay_lock ORDER BY id",
    "dispatchers": "SELECT * FROM dispatcher_status ORDER BY id",
    "outbox": "SELECT * FROM outbox ORDER BY seq",
    "sequence": "SELECT * FROM sqlite_sequence ORDER BY name",
    "fts": "SELECT rowid FROM issues_fts WHERE issues_fts MATCH 'Café' ORDER BY rowid",
}


def snapshot(db):
    return {name: db.execute(sql).fetchall() for name, sql in QUERIES.items()}

