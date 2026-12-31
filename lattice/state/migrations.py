"""Immutable migration history: versions 1 to 18 are the TypeScript server's (d9efbca:src/server/db.ts), version 19
on are Python's own.

The TypeScript server's openDb refuses a database past version 18, so it cannot open one this history has upgraded.
"""

from collections.abc import Callable
import sqlite3

from .migrate_tiers import migrate_five_tiers


def apply_migrations(db: sqlite3.Connection, start: int, end: int | None = None) -> None:
    """Apply versions after start through end in the caller’s transaction."""
    for migration in MIGRATIONS[start:end]:
        if isinstance(migration, str):
            db.executescript(migration)
        else:
            migration(db)


# Keep the first 18 SQL strings identical to their TypeScript originals. Append new versions.
MIGRATIONS: tuple[str | Callable[[sqlite3.Connection], None], ...] = (
    """
  CREATE TABLE projects (
    id TEXT PRIMARY KEY,
    key TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    color TEXT NOT NULL,
    issue_seq INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
  );

  CREATE TABLE issues (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    parent_id TEXT REFERENCES issues(id) ON DELETE CASCADE,
    number INTEGER NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK (status IN ('backlog','todo','in_progress','in_review','done','canceled')),
    priority INTEGER NOT NULL DEFAULT 0 CHECK (priority BETWEEN 0 AND 4),
    assignee TEXT,
    estimate_days REAL,
    start_date TEXT,
    due_date TEXT,
    ready_at TEXT,
    completed_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (project_id, number)
  );
  CREATE INDEX issues_project ON issues(project_id);
  CREATE INDEX issues_parent ON issues(parent_id);

  CREATE TABLE dependencies (
    issue_id TEXT NOT NULL REFERENCES issues(id) ON DELETE CASCADE,
    depends_on_id TEXT NOT NULL REFERENCES issues(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    PRIMARY KEY (issue_id, depends_on_id),
    CHECK (issue_id <> depends_on_id)
  );
  CREATE INDEX dependencies_depends_on ON dependencies(depends_on_id);

  CREATE TABLE claims (
    id TEXT PRIMARY KEY,
    issue_id TEXT NOT NULL REFERENCES issues(id) ON DELETE CASCADE,
    agent TEXT NOT NULL,
    token TEXT NOT NULL UNIQUE,
    request_id TEXT,
    state TEXT NOT NULL CHECK (state IN ('active','completed','released','expired','revoked')),
    end_reason TEXT,
    claimed_at TEXT NOT NULL,
    lease_seconds INTEGER NOT NULL,
    lease_expires_at TEXT NOT NULL,
    ended_at TEXT
  );
  CREATE UNIQUE INDEX claims_one_active_per_issue ON claims(issue_id) WHERE state = 'active';
  CREATE UNIQUE INDEX claims_request ON claims(agent, request_id) WHERE request_id IS NOT NULL;

  CREATE TABLE outbox (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    topic TEXT NOT NULL,
    key TEXT NOT NULL,
    type TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL,
    published_at TEXT
  );
  CREATE INDEX outbox_unpublished ON outbox(seq) WHERE published_at IS NULL;

  CREATE TABLE relay_lock (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    owner TEXT NOT NULL,
    expires_at TEXT NOT NULL
  );
  """,
    """
  CREATE TABLE stages (name TEXT PRIMARY KEY, paused INTEGER NOT NULL DEFAULT 0 CHECK (paused IN (0, 1)));
  INSERT INTO stages (name) VALUES ('build'), ('verify'), ('merge');
  ALTER TABLE issues ADD COLUMN stage TEXT REFERENCES stages(name);
  ALTER TABLE claims ADD COLUMN stage TEXT REFERENCES stages(name);
  ALTER TABLE claims ADD COLUMN outcome TEXT CHECK (outcome IN ('advanced', 'done'));
  ALTER TABLE claims ADD COLUMN next_stage TEXT REFERENCES stages(name);
  ALTER TABLE claims ADD COLUMN result TEXT;
  """,
    """
  INSERT INTO stages (name) VALUES ('plan');
  """,
    """
  INSERT INTO stages (name) VALUES ('close');
  """,
    """
  CREATE TABLE run_spans (
    claim_id TEXT NOT NULL REFERENCES claims(id) ON DELETE CASCADE,
    span_id TEXT NOT NULL CHECK (span_id GLOB '[a-z0-9]*' AND length(span_id) BETWEEN 1 AND 64),
    parent_id TEXT,
    kind TEXT NOT NULL CHECK (kind IN ('run','phase','session','gate','tool')),
    name TEXT NOT NULL CHECK (length(name) BETWEEN 1 AND 32),
    program TEXT CHECK (program IS NULL OR length(program) <= 16),
    start_ms INTEGER CHECK (start_ms IS NULL OR start_ms BETWEEN 0 AND 86400000),
    end_ms INTEGER CHECK (end_ms IS NULL OR (start_ms IS NOT NULL AND end_ms BETWEEN start_ms AND 86400000)),
    status TEXT NOT NULL CHECK (status IN ('open','ok','error','interrupted')),
    input_tokens INTEGER CHECK (input_tokens IS NULL OR input_tokens >= 0),
    output_tokens INTEGER CHECK (output_tokens IS NULL OR output_tokens >= 0),
    cache_read_tokens INTEGER CHECK (cache_read_tokens IS NULL OR cache_read_tokens >= 0),
    cache_creation_tokens INTEGER CHECK (cache_creation_tokens IS NULL OR cache_creation_tokens >= 0),
    attrs TEXT NOT NULL DEFAULT '{}' CHECK (length(attrs) <= 1024),
    PRIMARY KEY (claim_id, span_id)
  ) WITHOUT ROWID;
  CREATE TABLE dispatcher_status (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('idle','running','usage-hold','paused')),
    reason TEXT CHECK (reason IS NULL OR reason GLOB '[a-z0-9]*' AND length(reason) <= 64),
    hold_until TEXT CHECK (hold_until IS NULL OR length(hold_until) <= 64),
    usage_remaining REAL CHECK (usage_remaining IS NULL OR usage_remaining BETWEEN 0 AND 100),
    current TEXT CHECK (current IS NULL OR length(current) <= 512),
    interval_seconds INTEGER NOT NULL CHECK (interval_seconds BETWEEN 15 AND 600),
    since TEXT NOT NULL,
    seen_at TEXT NOT NULL
  );
  CREATE INDEX dispatcher_status_agent ON dispatcher_status(agent, id);
  CREATE INDEX outbox_key ON outbox(key, seq);
  """,
    """ALTER TABLE dispatcher_status ADD COLUMN push INTEGER CHECK (push IS NULL OR push IN (0,1));""",
    """
  ALTER TABLE projects ADD COLUMN execution_settings TEXT;
  ALTER TABLE projects ADD COLUMN execution_revision INTEGER NOT NULL DEFAULT 0;
  ALTER TABLE issues ADD COLUMN execution_settings TEXT;
  ALTER TABLE issues ADD COLUMN execution_revision INTEGER NOT NULL DEFAULT 0;
  ALTER TABLE claims ADD COLUMN execution_snapshot TEXT;
  """,
    """ALTER TABLE issues ADD COLUMN origin TEXT CHECK (origin IN ('ordinary', 'publication'));""",
    """
  ALTER TABLE issues ADD COLUMN discovery_depth INTEGER NOT NULL DEFAULT 0 CHECK (discovery_depth BETWEEN 0 AND 2);
  -- IDs are retained snapshots: cascading foreign keys would erase provenance and replay targets.
  CREATE TABLE discovery_reports (
    source_claim_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL CHECK (ordinal BETWEEN 0 AND 3),
    source_issue_id TEXT NOT NULL,
    source_identifier TEXT NOT NULL,
    target_issue_id TEXT NOT NULL,
    target_identifier TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('blocker','follow-up')),
    created INTEGER NOT NULL CHECK (created IN (0,1)),
    evidence TEXT NOT NULL,
    file_keys TEXT NOT NULL,
    PRIMARY KEY (source_claim_id, ordinal)
  ) WITHOUT ROWID;
  CREATE INDEX discovery_reports_target ON discovery_reports(target_issue_id);
  """,
    """
  -- Spans left open on claims that have since ended: close them as endClaim now does.
  UPDATE run_spans SET status = 'interrupted',
    end_ms = (SELECT CASE WHEN run_spans.start_ms IS NULL THEN NULL
                          ELSE MAX(run_spans.start_ms, MIN(86400000, CAST(ROUND((julianday(c.ended_at) - julianday(c.claimed_at)) * 86400000) AS INTEGER))) END
              FROM claims c WHERE c.id = run_spans.claim_id)
  WHERE status = 'open' AND claim_id IN (SELECT id FROM claims WHERE state <> 'active' AND ended_at IS NOT NULL);
  """,
    """
  -- Every writer sets claims.stage; the retired stage-null protocol wrote the only rows without one. Readers no longer filter them.
  DELETE FROM claims WHERE stage IS NULL;
  """,
    """
  ALTER TABLE claims ADD COLUMN kind TEXT CHECK (kind IS NULL OR kind IN ('retry','owner','usage','blocked','wait'));
  ALTER TABLE claims ADD COLUMN code TEXT CHECK (code IS NULL OR length(code) BETWEEN 1 AND 64);
  -- A released run's kind: a park per the job.released event written on the same frozen clock, else what its reason says.
  UPDATE claims SET kind = CASE
      WHEN EXISTS (SELECT 1 FROM outbox o WHERE o.type = 'job.released' AND o.key = claims.issue_id AND o.created_at = claims.ended_at
                     AND CASE WHEN json_valid(o.payload) THEN json_type(o.payload, '$.park') END = 'true') THEN 'owner'
      WHEN end_reason GLOB 'usage-blocked*' THEN 'usage'
      WHEN end_reason GLOB 'blocked@*' THEN 'blocked'
      ELSE 'retry' END
  WHERE state = 'released';
  -- Its code, from the reason without its parked: prefix: a planner gate, a whole tier-not-T1 variant, else the leading token.
  UPDATE claims SET code = NULLIF(substr(CASE
      WHEN r.s GLOB 'planning-blocked:*' THEN 'planning-blocked' || CASE WHEN r.gate IN ('critic','plan-check','output','admission','needs-input') THEN ':' || r.gate ELSE '' END
      WHEN r.s GLOB 'tier-not-T1*' THEN r.s
      ELSE substr(r.s, 1, min(instr(r.s || ':', ':'), instr(r.s || '@', '@'), instr(r.s || ' ', ' ')) - 1) END, 1, 64), '')
  FROM (SELECT id, s, substr(s, 18, instr(substr(s, 18) || ':', ':') - 1) AS gate
        FROM (SELECT id, CASE WHEN end_reason GLOB 'parked:*' THEN substr(end_reason, 8) ELSE end_reason END AS s FROM claims WHERE kind IN ('owner','blocked'))) AS r
  WHERE claims.id = r.id;
  """,
    """
  -- When a released wait sent its issue back to Todo: each wait requeues once.
  ALTER TABLE claims ADD COLUMN requeued_at TEXT;
  """,
    """INSERT INTO stages (name) VALUES ('answer');""",
    """
  -- What the oracle came to on a park's questions, carried by its release.
  ALTER TABLE claims ADD COLUMN oracle_verdict TEXT CHECK (oracle_verdict IS NULL OR oracle_verdict IN ('answered','owner-only','unknown','failed'));
  -- Before this column, an oracle answer was recorded on the parked run: answeredBy oracle, or kept as overridden once the owner replaced it.
  UPDATE claims SET oracle_verdict = 'answered'
  WHERE CASE WHEN json_valid(result) THEN json_extract(result, '$.answeredBy') = 'oracle' OR json_type(result, '$.overridden') = 'object' END;
  """,
    """
  -- Duplicate detection reads this index. It is keyed on issues' implicit rowid: after any manual VACUUM, run
  -- INSERT INTO issues_fts(issues_fts) VALUES ('rebuild').
  CREATE VIRTUAL TABLE issues_fts USING fts5(title, description, content='issues', content_rowid='rowid');
  CREATE TRIGGER issues_fts_insert AFTER INSERT ON issues BEGIN
    INSERT INTO issues_fts(rowid, title, description) VALUES (new.rowid, new.title, new.description);
  END;
  CREATE TRIGGER issues_fts_delete AFTER DELETE ON issues BEGIN
    INSERT INTO issues_fts(issues_fts, rowid, title, description) VALUES ('delete', old.rowid, old.title, old.description);
  END;
  CREATE TRIGGER issues_fts_update AFTER UPDATE OF title, description ON issues BEGIN
    INSERT INTO issues_fts(issues_fts, rowid, title, description) VALUES ('delete', old.rowid, old.title, old.description);
    INSERT INTO issues_fts(rowid, title, description) VALUES (new.rowid, new.title, new.description);
  END;
  INSERT INTO issues_fts(issues_fts) VALUES ('rebuild');
  """,
    """
  CREATE TABLE session_transcript (
    claim_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    seq INTEGER NOT NULL CHECK (seq >= 1),
    kind TEXT NOT NULL CHECK (kind IN ('task','assistant','end','truncated')),
    text TEXT NOT NULL,
    PRIMARY KEY (claim_id, session_id, seq),
    FOREIGN KEY (claim_id, session_id) REFERENCES run_spans(claim_id, span_id) ON DELETE CASCADE
  );
  """,
    """
  CREATE TABLE attachments (
    id TEXT PRIMARY KEY,
    issue_id TEXT NOT NULL REFERENCES issues(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    content_type TEXT NOT NULL CHECK (content_type IN ('image/png','image/jpeg','image/gif','image/webp')),
    size INTEGER NOT NULL CHECK (size >= 1),
    data BLOB NOT NULL,
    created_at TEXT NOT NULL
  );
  CREATE INDEX attachments_issue ON attachments(issue_id);
  """,
    # Version 19: the first of Python's own.
    """
  -- What a run leaves for later runs: a typed entry with its evidence, scoped to an issue or, with no issue, to the
  -- project. An entry is never edited; a newer entry of the same scope and kind names the one it supersedes. claim_id
  -- is a retained snapshot, as in discovery_reports, so a project entry outlives the issue whose run wrote it.
  CREATE TABLE context_entries (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    issue_id TEXT REFERENCES issues(id) ON DELETE CASCADE,
    claim_id TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('finding','decision','interface','gotcha')),
    text TEXT NOT NULL,
    evidence TEXT NOT NULL,
    supersedes TEXT REFERENCES context_entries(id),
    created_at TEXT NOT NULL
  );
  CREATE INDEX context_entries_issue ON context_entries(issue_id);
  """,
    # Version 20: the files each claim was granted with, so a later edit of the description cannot move a running claim's hold.
    """
  -- The claim's declaration, normalised, as a JSON list of paths; NULL means undeclared (or claimed before this column).
  ALTER TABLE claims ADD COLUMN files TEXT;
  """,
    # Version 21: bind the accepted native assignment to its planning and PR claims.
    """
  CREATE TABLE leaf_assignments (
    id INTEGER PRIMARY KEY,
    plan_claim TEXT NOT NULL REFERENCES claims(id) ON DELETE CASCADE,
    leaf TEXT NOT NULL REFERENCES issues(id) ON DELETE CASCADE,
    project TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    github TEXT NOT NULL,
    source_issue TEXT NOT NULL REFERENCES issues(id) ON DELETE CASCADE,
    chunk_plan TEXT REFERENCES claims(id) ON DELETE CASCADE,
    chunk TEXT,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    scope TEXT NOT NULL,
    UNIQUE(leaf, plan_claim)
  );
  ALTER TABLE claims ADD COLUMN assignment_id INTEGER REFERENCES leaf_assignments(id) ON DELETE SET NULL;
  -- A source is visible only while the filed issue, planning issue and assigned leaf belong to its original project.
  CREATE VIEW assignment_sources AS
    SELECT a.*, p.issue_id AS plan_issue, json_extract(p.result, '$.projectGoal') AS project_goal
      FROM leaf_assignments a
      JOIN claims p ON p.id = a.plan_claim
      JOIN issues root ON root.id = a.source_issue AND root.project_id = a.project
      JOIN issues planner ON planner.id = p.issue_id AND planner.project_id = a.project
      JOIN issues leaf ON leaf.id = a.leaf AND leaf.project_id = a.project;
  """,
    # Version 22: a transcript row may be a tool call, stored by name only.
    """
  ALTER TABLE session_transcript ADD COLUMN tool TEXT CHECK (tool IS NULL OR length(tool) BETWEEN 1 AND 64);
  """,
    # Version 23: the owner's Claude model and effort per difficulty tier. The checks are shape only; lattice.state.model_tiers holds the allowlists.
    """
  CREATE TABLE model_tiers (
    difficulty TEXT PRIMARY KEY CHECK (difficulty IN ('low', 'medium', 'high')),
    model TEXT NOT NULL CHECK (length(model) BETWEEN 1 AND 64),
    effort TEXT NOT NULL CHECK (length(effort) BETWEEN 1 AND 16)
  );
  INSERT INTO model_tiers VALUES ('low', 'sonnet', 'medium'), ('medium', 'sonnet', 'high'), ('high', 'opus', 'high');
  """,
    # Version 24: multi-provider executor tiers (Claude, Codex, Antigravity) and SWE backlog comments & triage metadata.
    """
  CREATE TABLE executor_tiers (
    provider TEXT NOT NULL CHECK (provider IN ('claude', 'codex', 'antigravity')),
    difficulty TEXT NOT NULL CHECK (difficulty IN ('low', 'medium', 'high')),
    model TEXT NOT NULL CHECK (length(model) BETWEEN 1 AND 64),
    effort TEXT NOT NULL CHECK (length(effort) BETWEEN 1 AND 16),
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    PRIMARY KEY (provider, difficulty)
  ) WITHOUT ROWID;
  INSERT INTO executor_tiers (provider, difficulty, model, effort, enabled)
    SELECT 'claude', difficulty, model, effort, 1 FROM model_tiers;
  INSERT INTO executor_tiers (provider, difficulty, model, effort, enabled) VALUES
    ('claude', 'low', 'sonnet', 'medium', 1),
    ('claude', 'medium', 'sonnet', 'high', 1),
    ('claude', 'high', 'opus', 'high', 1),
    ('codex', 'low', 'gpt-6.1-terra', 'medium', 1),
    ('codex', 'medium', 'gpt-6.1-sol', 'high', 1),
    ('codex', 'high', 'gpt-6-astra', 'high', 1),
    ('antigravity', 'low', 'gemini-flash', 'medium', 0),
    ('antigravity', 'medium', 'gemini-pro', 'high', 0),
    ('antigravity', 'high', 'gemini-pro', 'xhigh', 0)
    ON CONFLICT (provider, difficulty) DO NOTHING;

  CREATE TABLE issue_comments (
    id TEXT PRIMARY KEY,
    issue_id TEXT NOT NULL REFERENCES issues(id) ON DELETE CASCADE,
    author_role TEXT NOT NULL CHECK (author_role IN ('owner', 'pm', 'auditor', 'planner', 'builder', 'verifier', 'system')),
    author TEXT NOT NULL CHECK (length(author) BETWEEN 1 AND 64),
    kind TEXT NOT NULL DEFAULT 'comment' CHECK (kind IN ('comment', 'triage', 'closure', 'rebuttal')),
    body TEXT NOT NULL CHECK (length(body) BETWEEN 1 AND 16000),
    notify_pm INTEGER NOT NULL DEFAULT 0 CHECK (notify_pm IN (0, 1)),
    pm_reviewed_at TEXT,
    created_at TEXT NOT NULL
  );
  CREATE INDEX issue_comments_issue ON issue_comments(issue_id, created_at);
  CREATE INDEX issue_comments_unreviewed ON issue_comments(notify_pm) WHERE notify_pm = 1 AND pm_reviewed_at IS NULL;

  ALTER TABLE issues ADD COLUMN review_after TEXT;
  ALTER TABLE issues ADD COLUMN resolution TEXT CHECK (resolution IS NULL OR resolution IN ('completed', 'duplicate', 'superseded', 'stale', 'wontfix'));
  """,
    migrate_five_tiers,
    # Version 26: who filed an issue. Every earlier row is agent work; only the owner's New request box writes owner.
    """
  ALTER TABLE issues ADD COLUMN filed_by TEXT NOT NULL DEFAULT 'agent' CHECK (filed_by IN ('owner', 'agent'));
  """,
    # Version 27: where each published child came from, kept apart from its binding, so a split child (never bound) still
    # has its filing. One row per child, build or split, written when its plan settles; backfilled from the bound children.
    """
  CREATE TABLE leaf_provenance (
    leaf TEXT PRIMARY KEY REFERENCES issues(id) ON DELETE CASCADE,
    plan_claim TEXT NOT NULL REFERENCES claims(id) ON DELETE CASCADE,
    project TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    source_issue TEXT NOT NULL REFERENCES issues(id) ON DELETE CASCADE,
    chunk TEXT NOT NULL
  );
  INSERT INTO leaf_provenance (leaf, plan_claim, project, source_issue, chunk)
    SELECT leaf, chunk_plan, project, source_issue, chunk FROM leaf_assignments WHERE plan_claim = chunk_plan;
  """,
    # Version 28: agy 1.5.20 dropped these Antigravity models, so a row naming one can never launch.
    """
  UPDATE executor_tiers SET model = 'gemini-4-neon-low', effort = 'low'
    WHERE provider = 'antigravity' AND model = 'gemini-3.8-flash-medium';
  UPDATE executor_tiers SET model = 'gemini-4-neon-medium', effort = 'medium'
    WHERE provider = 'antigravity' AND model = 'gemini-4-argon-medium';
  UPDATE executor_tiers SET model = 'gemini-4-neon-high', effort = 'high'
    WHERE provider = 'antigravity' AND model = 'gemini-4-argon-high';
  """,
    # Version 29: local Ollama fallback executor (paused by default).
    """
  ALTER TABLE executor_tiers RENAME TO executor_tiers_v28;
  CREATE TABLE executor_tiers (
    provider TEXT NOT NULL CHECK (provider IN ('claude', 'codex', 'antigravity', 'ollama')),
    difficulty TEXT NOT NULL CHECK (difficulty IN ('low', 'medium', 'high', 'xhigh', 'max')),
    model TEXT NOT NULL CHECK (length(model) BETWEEN 1 AND 64),
    effort TEXT NOT NULL CHECK (length(effort) BETWEEN 1 AND 16),
    enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    PRIMARY KEY (provider, difficulty)
  ) WITHOUT ROWID;
  INSERT INTO executor_tiers SELECT * FROM executor_tiers_v28;
  DROP TABLE executor_tiers_v28;
  INSERT INTO executor_tiers (provider, difficulty, model, effort, enabled) VALUES
    ('ollama', 'low', 'qwen3-coder-next', 'medium', 0),
    ('ollama', 'medium', 'qwen3-coder-next', 'high', 0),
    ('ollama', 'high', 'qwen3-coder-next', 'high', 0),
    ('ollama', 'xhigh', 'qwen3-coder-next', 'xhigh', 0),
    ('ollama', 'max', 'qwen3-coder-next', 'max', 0)
    ON CONFLICT (provider, difficulty) DO NOTHING;
  """,
    # Version 30: the reply each owner message gets. reply_tries counts the sessions started for it; NULL owes no reply, so
    # every earlier comment stays unanswered.
    """
  ALTER TABLE issue_comments ADD COLUMN reply_tries INTEGER;
  ALTER TABLE issue_comments ADD COLUMN reply_to TEXT;
  CREATE UNIQUE INDEX issue_comments_reply ON issue_comments(reply_to) WHERE reply_to IS NOT NULL;
  """,
    # Version 31: the change a reply offers the owner, as {"part", "direction", "appliedAt"}; NULL offers none.
    "ALTER TABLE issue_comments ADD COLUMN change TEXT;",
    # Version 32: when the owner paused an ask; NULL is running. A paused ask and its parts are not claimed.
    "ALTER TABLE issues ADD COLUMN paused_at TEXT;",
    # Version 33: the ask a publish part belongs to and the commit the owner's press approved. A part is never a child: filing one under a
    # finished ask would reopen it. Both are NULL for every other issue.
    """
  ALTER TABLE issues ADD COLUMN publish_for TEXT REFERENCES issues(id) ON DELETE CASCADE;
  ALTER TABLE issues ADD COLUMN publish_head TEXT;
  """,
    # Version 34: the receipt survives deletion of the issue or its project so a replay cannot file it again.
    """
  CREATE TABLE issue_submissions (
    owner TEXT NOT NULL,
    submission_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    issue_id TEXT NOT NULL,
    PRIMARY KEY (owner, submission_id)
  ) WITHOUT ROWID;
  """,
    # Version 35: a terminal system reply deferred by an owner pause survives worker restarts.
    "ALTER TABLE issue_comments ADD COLUMN pending_reply TEXT;",
    # Version 36: a reply can point at a new ask. Keep its quoted evidence separate from the owner's editable request.
    """
  ALTER TABLE issue_comments ADD COLUMN followup_id TEXT REFERENCES issues(id) ON DELETE SET NULL;
  CREATE INDEX issue_comments_followup ON issue_comments(followup_id) WHERE followup_id IS NOT NULL;
  ALTER TABLE issues ADD COLUMN continuation_context TEXT;
  CREATE INDEX outbox_pm_redirect ON outbox(json_extract(payload, '$.comment.change.part'), seq)
    WHERE type = 'issue.commented' AND json_extract(payload, '$.comment.authorRole') = 'pm'
      AND json_extract(payload, '$.comment.change.appliedAt') IS NOT NULL;
  """,
)
