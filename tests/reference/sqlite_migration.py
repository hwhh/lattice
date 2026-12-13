"""Prove open_db refuses bad versions, rolls back failed migrations, survives racing openers and upgrades old data."""

from contextlib import closing, ExitStack
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import time

from lattice.state.comments import list_comments
from lattice.state.database import open_db
from lattice.state.migrations import MIGRATIONS, apply_migrations

SCRIPT = Path(__file__).resolve()
CURRENT = len(MIGRATIONS)
FTS_VERSION = next(i for i, sql in enumerate(MIGRATIONS) if "CREATE VIRTUAL TABLE issues_fts" in sql)
SCHEMA = "SELECT type, name, tbl_name, sql FROM sqlite_schema ORDER BY type, name"

VERSION_NINE_ROWS = """
    INSERT INTO projects (id,key,name,color,created_at,updated_at) VALUES ('p','LAT','Synthetic','#000','now','now');
    INSERT INTO issues (id,project_id,number,title,status,stage,origin,created_at,updated_at) VALUES
      ('i','p',1,'Quokka habitat','todo','build','ordinary','now','now'),
      ('j','p',2,'Active work','in_progress','build','ordinary','now','now');
    INSERT INTO claims (id,issue_id,agent,token,state,end_reason,claimed_at,lease_seconds,lease_expires_at,ended_at,stage,result) VALUES
      ('park','i','w','t1','released','parked:planning-blocked:critic:x','2026-01-01T00:00:00.000Z',900,'x','2026-01-01T00:00:30.000Z','build','{"answeredBy":"oracle"}'),
      ('usage','i','w','t2','released','usage-blocked: x','2026-01-01T00:00:00.000Z',900,'x','2026-01-01T00:00:31.000Z','build','{"overridden":{}}'),
      ('blocked','i','w','t3','released','blocked@x','2026-01-01T00:00:00.000Z',900,'x','2026-01-01T00:00:32.000Z','build','{malformed'),
      ('old','i','w','t4','released','legacy','2026-01-01T00:00:00.000Z',900,'x','2026-01-01T00:00:30.000Z',NULL,NULL),
      ('live','j','w','t5','active',NULL,'2026-01-01T00:00:00.000Z',900,'x',NULL,'build',NULL);
    INSERT INTO outbox (topic,key,type,payload,created_at) VALUES ('queue','i','job.released','{"park":true}','2026-01-01T00:00:30.000Z');
    INSERT INTO run_spans (claim_id,span_id,kind,name,start_ms,end_ms,status) VALUES
      ('park','root','run','build',0,NULL,'open'), ('park','phase','phase','agent',5,9,'ok'),
      ('old','root','run','build',0,NULL,'open'), ('live','root','run','build',0,NULL,'open');
"""


def rows(db, sql):
    return [list(row) for row in db.execute(sql)]


def historical(file, version):
    """A database exactly as the repo's own first `version` migrations leave it."""
    with closing(sqlite3.connect(file)) as db:
        db.execute("PRAGMA foreign_keys = ON")
        apply_migrations(db, 0, version)
        db.execute(f"PRAGMA user_version = {version}")


def schema_of(file):
    with closing(sqlite3.connect(file)) as db:
        return rows(db, SCHEMA)


def version_nine_with_rows(file):
    historical(file, 9)
    with closing(sqlite3.connect(file)) as db:
        db.executescript(VERSION_NINE_ROWS)


def verify_every_version_upgrades(root, fresh):
    for version in range(CURRENT):
        file = root / f"from-{version}.db"
        historical(file, version)
        with closing(open_db(file)) as db:
            assert rows(db, "PRAGMA user_version") == [[CURRENT]], version
            assert rows(db, SCHEMA) == fresh, version
    print(f"PASS a database at each version from 0 to {CURRENT - 1} is brought to version {CURRENT} and the full schema")


def verify_upgrade_keeps_data(root, fresh):
    old = root / "version-nine.db"
    version_nine_with_rows(old)
    with closing(open_db(old)) as db:
        assert rows(db, "PRAGMA journal_mode") == [["wal"]]
        assert rows(db, "PRAGMA user_version") == [[CURRENT]]
        assert rows(db, SCHEMA) == fresh
        assert rows(db, "SELECT id, issue_id, stage FROM claims ORDER BY id") == [
            ["blocked", "i", "build"], ["live", "j", "build"], ["park", "i", "build"], ["usage", "i", "build"],
        ]
        assert rows(db, "SELECT claim_id, span_id, end_ms, status FROM run_spans ORDER BY claim_id, span_id") == [
            ["live", "root", None, "open"], ["park", "phase", 9, "ok"], ["park", "root", 30_000, "interrupted"],
        ]
        assert rows(db, "SELECT id, kind, code, oracle_verdict FROM claims ORDER BY id") == [
            ["blocked", "blocked", "blocked", None], ["live", None, None, None],
            ["park", "owner", "planning-blocked:critic", "answered"], ["usage", "usage", None, "answered"],
        ]
        assert rows(db, "SELECT title FROM issues ORDER BY id") == [["Quokka habitat"], ["Active work"]]
        assert rows(db, "SELECT filed_by FROM issues") == [["agent"], ["agent"]]
        assert rows(db, "SELECT name FROM stages ORDER BY name") == [
            ["answer"], ["build"], ["close"], ["merge"], ["plan"], ["verify"],
        ]
        assert rows(db, "SELECT rowid FROM issues_fts WHERE issues_fts MATCH 'quokka'") == [[1]]
        assert rows(db, "PRAGMA foreign_key_check") == []
    print("PASS a version-9 database with rows upgrades to the fresh schema, keeps its rows, and applies the data repairs")


def verify_provenance_backfill(root):
    """Version 27 records each published child's filing: a version-26 database's published leaf gets its row, a re-scoped binding of it
    (plan_claim differing from chunk_plan) and an ordinary issue's binding get none."""
    file = root / "version-26.db"
    historical(file, 26)
    with closing(sqlite3.connect(file)) as db:
        db.executescript(VERSION_NINE_ROWS.split("INSERT INTO claims")[0])
        db.executescript("""
            INSERT INTO claims (id,issue_id,agent,token,state,claimed_at,lease_seconds,lease_expires_at,stage) VALUES
              ('plan','i','w','t1','completed','2026-01-01T00:00:00.000Z',900,'x','plan'),
              ('again','j','w','t2','completed','2026-01-01T00:01:00.000Z',900,'x','plan');
            INSERT INTO leaf_assignments (plan_claim,leaf,project,github,source_issue,chunk_plan,chunk,title,description,scope) VALUES
              ('plan','j','p','o/r','i','plan','one','t','d','{}'), ('again','j','p','o/r','i','plan','one','t','d','{}'),
              ('again','i','p','o/r','i',NULL,NULL,'t','d','{}');
        """)
    with closing(open_db(file)) as db:
        assert rows(db, "PRAGMA user_version") == [[CURRENT]]
        assert rows(db, "SELECT leaf, plan_claim, project, source_issue, chunk FROM leaf_provenance") == [["j", "plan", "p", "i", "one"]]
    print("PASS a version-26 database's published leaf is given its provenance row and its re-scoped and ordinary bindings are not")


def verify_old_messages_owe_nothing(root):
    """Version 30 owes a version-29 database's owner comments no reply, and reopening it changes nothing; one message has one reply."""
    file = root / "version-29.db"
    historical(file, 29)
    with closing(sqlite3.connect(file)) as db:
        db.executescript(VERSION_NINE_ROWS.split("INSERT INTO claims")[0])
        db.executescript("INSERT INTO issue_comments (id, issue_id, author_role, author, body, created_at) VALUES ('c', 'i', 'owner', 'owner', 'Hello?', 'now')")
    for _ in range(2):
        with closing(open_db(file)) as db:
            assert rows(db, "PRAGMA user_version") == [[CURRENT]]
            assert rows(db, "SELECT body, reply_tries, reply_to FROM issue_comments") == [["Hello?", None, None]]
    reply = "INSERT INTO issue_comments (id, issue_id, author_role, author, body, created_at, reply_to) VALUES (?, 'i', 'pm', 'lattice', 'Hi.', 'now', 'c')"
    with closing(open_db(file)) as db:
        db.execute(reply, ("r1",))
        try:
            db.execute(reply, ("r2",))
        except sqlite3.IntegrityError:
            pass
        else:
            raise AssertionError("stored a second reply to one message")
    print("PASS a version-29 database's comments are owed no reply after the upgrade or a reopen, and a message takes one reply")


def verify_old_replies_offer_nothing(root):
    """Version 31 leaves a version-30 database's message and its reply as they were, offering no change, and reopening it changes nothing."""
    file = root / "version-30.db"
    historical(file, 30)
    stored = "SELECT id, author_role, body, reply_tries, reply_to, created_at FROM issue_comments ORDER BY rowid"
    with closing(sqlite3.connect(file)) as db:
        db.executescript(VERSION_NINE_ROWS.split("INSERT INTO claims")[0])
        db.executescript("""
            INSERT INTO issue_comments (id, issue_id, author_role, author, body, created_at, reply_tries) VALUES ('m', 'i', 'owner', 'owner', 'CSV?', 'now', 1);
            INSERT INTO issue_comments (id, issue_id, author_role, author, body, created_at, reply_to) VALUES ('r', 'i', 'pm', 'lattice', 'JSON.', 'now', 'm');
        """)
        before = rows(db, stored)
    for _ in range(2):
        with closing(open_db(file)) as db:
            assert rows(db, "PRAGMA user_version") == [[CURRENT]]
            assert rows(db, stored) == before
            assert [(row["id"], row["change"]) for row in list_comments(db, "i")] == [("m", None), ("r", None)]
    print("PASS a version-30 database's message and reply are unchanged after the upgrade and a reopen, and the reply offers no change")


def verify_negative_version_refused(root):
    file = root / "negative.db"
    version_nine_with_rows(file)
    with closing(sqlite3.connect(file)) as db:
        db.execute("PRAGMA user_version = -1")
    before = file.read_bytes()
    try:
        open_db(file).close()
    except ValueError:
        pass
    else:
        raise AssertionError("accepted a negative schema version")
    assert file.read_bytes() == before
    assert list(root.glob("negative.db*")) == [file]
    print("PASS a negative schema version is refused and the file and its sidecars are left unchanged")


def verify_failed_migration_rolls_back(root):
    file = root / "conflict.db"
    start = FTS_VERSION - 1  # one migration applies cleanly before the conflict
    historical(file, start)
    with closing(sqlite3.connect(file)) as db:
        db.execute("CREATE TRIGGER issues_fts_delete AFTER DELETE ON issues BEGIN SELECT 1; END")
    before = schema_of(file)
    try:
        open_db(file).close()
    except sqlite3.OperationalError as exc:
        assert "trigger issues_fts_delete already exists" in str(exc)
    else:
        raise AssertionError("migration did not fail")
    with closing(sqlite3.connect(file)) as db:
        assert rows(db, "PRAGMA user_version") == [[start]]
    assert schema_of(file) == before
    print(f"PASS a migration that fails partway leaves version {start} and the schema as it was before any migration of that open")


def verify_v25_rollback(root):
    file = root / "v24-conflict.db"
    historical(file, 24)
    with closing(sqlite3.connect(file)) as db, db:
        db.execute("UPDATE model_tiers SET model = 'haiku' WHERE difficulty = 'low'")
        # This conflicts after v25 has rebuilt the first table and changed its default.
        db.execute("CREATE TABLE executor_tiers_v24 (existing TEXT)")
        original = rows(db, "SELECT * FROM model_tiers ORDER BY difficulty")
    before = schema_of(file)
    try:
        open_db(file).close()
    except sqlite3.OperationalError as error:
        assert "executor_tiers_v24" in str(error)
    else:
        raise AssertionError("v25 migrated past a conflicting table")
    with closing(sqlite3.connect(file)) as db:
        assert rows(db, "PRAGMA user_version") == [[24]]
        assert rows(db, "SELECT * FROM model_tiers ORDER BY difficulty") == original
    assert schema_of(file) == before
    print("PASS v25 rolls back the first rebuilt table, custom rows, defaults and version after the second table conflicts")


def race_worker(file):
    print("ready", flush=True)
    if sys.stdin.readline() != "open\n":
        return
    try:
        open_db(file).close()
    except sqlite3.OperationalError as exc:
        assert exc.sqlite_errorcode == sqlite3.SQLITE_BUSY, exc
        print("SQLITE_BUSY")
    else:
        print("opened")


def paired_opens(file, hold_write=False):
    with ExitStack() as stack:
        workers = []
        for _ in range(2):
            worker = subprocess.Popen(
                [sys.executable, SCRIPT, "--open", file], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
            )
            stack.callback(worker.kill)
            workers.append(worker)
        for worker in workers:
            assert worker.stdout.readline() == "ready\n"
        if hold_write:
            holder = stack.enter_context(closing(sqlite3.connect(file, autocommit=True)))
            holder.execute("BEGIN IMMEDIATE")
            holder.execute("DELETE FROM projects WHERE 0")
        for worker in workers:
            worker.stdin.write("open\n")
            worker.stdin.flush()
        if hold_write:
            time.sleep(0.5)  # far below open_db's 5 second busy timeout, so correct code never fails on it
            holder.execute("COMMIT")
        outcomes = []
        for worker in workers:
            output, _ = worker.communicate(timeout=15)
            assert worker.returncode == 0
            outcomes.append(output.strip())
        return sorted(outcomes)


def verify_racing_openers(root, fresh):
    wal = root / "race-wal.db"
    version_nine_with_rows(wal)
    with closing(sqlite3.connect(wal)) as db:
        assert rows(db, "PRAGMA journal_mode = WAL") == [["wal"]]
    assert paired_opens(wal, hold_write=True) == ["opened", "opened"]
    assert schema_of(wal) == fresh
    print("PASS two processes opening one already-WAL version-9 database while a third holds the write lock both wait it out, succeed and leave the complete schema")

    new = root / "race-fresh.db"
    outcomes = paired_opens(new)
    assert outcomes in (["opened", "opened"], ["SQLITE_BUSY", "opened"]), outcomes
    assert schema_of(new) == fresh
    print(f"PASS two processes opening one new database leave one complete schema and honour the busy timeout ({', '.join(outcomes)})")


def main():
    with tempfile.TemporaryDirectory(prefix="lattice-sqlite-migration-") as directory:
        root = Path(directory)
        with closing(open_db(root / "fresh.db")) as db:
            assert rows(db, "PRAGMA journal_mode") == [["wal"]]
            fresh = rows(db, SCHEMA)
        historical(root / "history.db", CURRENT)
        assert fresh == schema_of(root / "history.db")
        print("PASS a new database has exactly the schema the migration list builds")
        verify_every_version_upgrades(root, fresh)
        verify_upgrade_keeps_data(root, fresh)
        verify_provenance_backfill(root)
        verify_old_messages_owe_nothing(root)
        verify_old_replies_offer_nothing(root)
        verify_negative_version_refused(root)
        verify_failed_migration_rolls_back(root)
        verify_v25_rollback(root)
        verify_racing_openers(root, fresh)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--open":
        race_worker(sys.argv[2])
    else:
        main()
