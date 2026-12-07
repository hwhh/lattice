"""Prove the owner's model tiers: migration 23 seeds the table at every earlier version, the read-only reader returns the
defaults before migration and refuses a damaged table, the init check accepts an alias route's own family only, and
GET and PATCH /api/models through the installed API follow the owner-only rules and refuse bad bodies naming the field."""

from contextlib import closing
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import time

from http_oracle import LOOPBACK, require
from support.api_server import OWNER, args, available_port, request, serve
from support.project_http import install_wheel

from lattice.api import app
from lattice.auth.routes import SESSION_COOKIE
from lattice.auth.store import AuthStore
from lattice.state.database import open_db
from lattice.state.executors import read_executor_tiers
from lattice.state.migrations import MIGRATIONS, apply_migrations
from lattice.state.model_tiers import DEFAULTS, TierError, claude_tiers, stored, tiers
from lattice.worker.oracle import OracleProtocolError
from lattice.runner.claude import OracleStream
from lattice.worker.routing import provider_of

SCRIPT = Path(__file__).resolve()
MEMBER = 202
SECRET = "SECRET-canary-9f3"
SEED = [("high", "claude-opus-5-5", "high"), ("low", "sonnet", "medium"), ("max", "claude-opus-5-5", "max"),
        ("medium", "sonnet", "high"), ("xhigh", "claude-opus-5-5", "xhigh")]


def version(file, upto):
    """A database exactly as the repo's own first `upto` migrations leave it."""
    with closing(sqlite3.connect(file)) as db:
        db.execute("PRAGMA foreign_keys = ON")
        apply_migrations(db, 0, upto)
        db.execute(f"PRAGMA user_version = {upto}")


def rows(file):
    with closing(sqlite3.connect(Path(file).as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute("SELECT difficulty, model, effort FROM model_tiers ORDER BY difficulty").fetchall()


def root_with(scratch, name, upto=None):
    """A root directory whose database is at version `upto` (the current one when None)."""
    root = scratch / name
    (root / "db").mkdir(parents=True, mode=0o700)
    file = root / "db/lattice.sqlite"
    if upto is None:
        open_db(file).close()
    else:
        version(file, upto)
    file.chmod(0o600)
    return root, file


def prove_migration(scratch):
    require("model_tiers" in MIGRATIONS[22], "migration 23 is not the model_tiers table")
    for upto in range(25):
        _, file = root_with(scratch, f"up-{upto}", upto)
        with closing(open_db(file)) as db:
            require(db.execute("PRAGMA user_version").fetchone() == (len(MIGRATIONS),), f"version {upto} did not reach {len(MIGRATIONS)}")
        require(rows(file) == SEED, f"version {upto} upgraded to {rows(file)}")
    require({tier: (model, effort) for tier, model, effort in SEED} == DEFAULTS, "the seed is not the defaults")
    _, file = root_with(scratch, "checks")
    with closing(sqlite3.connect(file)) as db:
        db.execute("UPDATE model_tiers SET model = 'claude-opus-5-5', effort = 'xhigh' WHERE difficulty = 'low'")  # a control: the table takes good values
        for statement, row in (("INSERT INTO model_tiers (difficulty, model, effort) VALUES (?, ?, ?)", ("extreme", "opus", "high")),
                               ("UPDATE model_tiers SET model = ?, effort = ? WHERE difficulty = 'low'", ("", "high")),
                               ("UPDATE model_tiers SET model = ?, effort = ? WHERE difficulty = 'low'", ("m" * 65, "high")),
                               ("UPDATE model_tiers SET model = ?, effort = ? WHERE difficulty = 'low'", ("opus", "")),
                               ("UPDATE model_tiers SET model = ?, effort = ? WHERE difficulty = 'low'", ("opus", "e" * 17))):
            try:
                db.execute(statement, row)
            except sqlite3.IntegrityError:
                continue
            raise AssertionError(f"the table took {row}")
    print("PASS every version 0..24 upgrades to 25 with the seed, and the table's checks refuse a bad tier, an empty or 65-character model and an empty or long effort")


def prove_reader(scratch):
    absent = scratch / "absent"
    absent.mkdir()
    require(claude_tiers(absent) == DEFAULTS and not (absent / "db").exists(), "an absent database was not the defaults, or was created")
    root, file = root_with(scratch, "old", 22)
    before = hashlib.sha256(file.read_bytes()).hexdigest()
    require(claude_tiers(root) == DEFAULTS, "a version 22 database was not the defaults")
    require(hashlib.sha256(file.read_bytes()).hexdigest() == before and sorted(path.name for path in file.parent.iterdir()) == ["lattice.sqlite"],
            "reading a version 22 database changed it or left a file")
    with closing(sqlite3.connect(file)) as db:
        require(db.execute("PRAGMA user_version").fetchone() == (22,), "reading migrated the database")
    for number, (statement, named) in enumerate((("UPDATE model_tiers SET model = 'gpt-6' WHERE difficulty = 'medium'", "medium"),
                             ("UPDATE model_tiers SET effort = 'ultra' WHERE difficulty = 'high'", "high"),
                             ("DELETE FROM model_tiers WHERE difficulty = 'low'", "low"),
                             ("DROP TABLE model_tiers", "model_tiers"))):
        root, file = root_with(scratch, f"damaged-{number}")
        with closing(sqlite3.connect(file)) as db, db:
            db.execute(statement)
        try:
            claude_tiers(root)
        except TierError as error:
            require(named in str(error) and "gpt-6" not in str(error) and "ultra" not in str(error), f"{statement}: {error}")
            continue
        raise AssertionError(f"{statement}: a damaged table was read")
    print("PASS no database or a version 22 one reads as the defaults and is left untouched; a row outside the grammar, a missing tier or table raises naming the tier, never the value")


def prove_existing_tiers(scratch):
    for schema in (23, 24):
        root, file = root_with(scratch, f"readonly-{schema}", schema)
        with closing(sqlite3.connect(file)) as db, db:
            db.execute("UPDATE model_tiers SET model = 'fable' WHERE difficulty = 'low'")
            if schema == 24:
                db.execute("UPDATE executor_tiers SET enabled = (provider = 'antigravity')")
                db.execute("UPDATE executor_tiers SET effort = 'low' WHERE provider = 'codex' AND difficulty = 'medium'")
        before = file.read_bytes()
        state = read_executor_tiers(root)
        assert state["claude"][1] == {**DEFAULTS, "low": ("fable", "medium"), "high": ("opus", "high")}
        if schema == 23:
            assert state["codex"][1] == {
                "low": ("gpt-6.1-terra", "medium"), "medium": ("gpt-6.1-sol", "high"), "high": ("gpt-6-astra", "high"),
                "xhigh": ("gpt-6.2-astra", "xhigh"), "max": ("gpt-6.2-astra", "max")}
            assert state["antigravity"][1] == {
                "low": ("gemini-3.8-flash-medium", "medium"), "medium": ("gemini-4-argon-high", "high"),
                "high": ("gemini-4-neon-xhigh", "xhigh"), "xhigh": ("gemini-4-neon-high", "high"), "max": ("gemini-4-neon-xhigh", "xhigh")}
        if schema == 24:
            assert not state["claude"][0] and not state["codex"][0] and state["antigravity"][0]
            assert state["codex"][1]["medium"] == ("gpt-6.1-sol", "low")
            assert state["antigravity"][1]["medium"] == ("gemini-4-argon-high", "high")
        assert file.read_bytes() == before
        with closing(open_db(file)) as db:
            upgraded = read_executor_tiers(root)
            assert upgraded["claude"][1] == {**DEFAULTS, "low": ("fable", "medium")}
            if schema == 24:
                assert {p: v[0] for p, v in upgraded.items()} == {p: v[0] for p, v in state.items()}
                assert upgraded["codex"][1]["medium"] == ("gpt-6.1-sol", "low")
                assert upgraded["antigravity"][1]["medium"] == ("gemini-4-neon-medium", "medium")
                assert db.execute("SELECT COUNT(*) FROM executor_tiers").fetchone() == (20,)

    root, file = root_with(scratch, "vanished-agy", 27)
    with closing(sqlite3.connect(file)) as db, db:
        db.executemany("UPDATE executor_tiers SET model = ?, effort = ? WHERE provider = 'antigravity' AND difficulty = ?", [
            ("gemini-3.8-flash-medium", "medium", "low"), ("gemini-4-argon-medium", "medium", "medium"),
            ("gemini-4-argon-high", "high", "high"), ("gemini-4-hydrogen-xhigh", "xhigh", "xhigh")])
        db.execute("UPDATE executor_tiers SET model = 'gpt-6.2-sol' WHERE provider = 'codex' AND difficulty = 'low'")
    open_db(file).close()
    antigravity = read_executor_tiers(root)["antigravity"][1]
    assert [antigravity[d] for d in ("low", "medium", "high", "xhigh", "max")] == [
        ("gemini-4-neon-low", "low"), ("gemini-4-neon-medium", "medium"), ("gemini-4-neon-high", "high"),
        ("gemini-4-hydrogen-xhigh", "xhigh"), ("gemini-4-neon-xhigh", "xhigh")]
    assert read_executor_tiers(root)["codex"][1]["low"] == ("gpt-6.2-sol", "medium")

    root, file = root_with(scratch, "partial", 24)
    with closing(sqlite3.connect(file)) as db, db:
        db.execute("UPDATE executor_tiers SET enabled = 1 WHERE provider = 'antigravity'")
        db.execute("UPDATE executor_tiers SET enabled = 0 WHERE provider = 'codex' AND difficulty = 'medium'")
        db.execute("DELETE FROM executor_tiers WHERE difficulty = 'low'")
        db.execute("DELETE FROM model_tiers WHERE difficulty = 'high'")
    with closing(open_db(file)) as db:
        assert db.execute("SELECT provider, enabled FROM executor_tiers WHERE difficulty = 'max' ORDER BY provider").fetchall() == [
            ("antigravity", 0), ("claude", 1), ("codex", 0), ("ollama", 0)]
        assert stored(db)["high"] is None
    try:
        read_executor_tiers(root)
    except TierError as error:
        assert "high" in str(error)
    else:
        raise AssertionError("the worker accepted a missing old Claude tier after migration")
    print("PASS read-only v23/v24 keep custom tiers and old routes, v25 migrates exact defaults and preserves enabled states and missing-tier repair")


def prove_damaged_executor_flags(scratch):
    for mode in ("invalid", "blob", "absent", "disabled"):
        root, file = root_with(scratch, f"flags-{mode}", 24)
        with closing(sqlite3.connect(file)) as db, db:
            db.execute("UPDATE executor_tiers SET enabled = 1")
            if mode == "invalid":
                db.execute("UPDATE executor_tiers SET model = 'invalid', enabled = 0 WHERE difficulty = 'low'")
            elif mode == "blob":
                # v24 only accepted strings, even when a BLOB spells a catalog model exactly.
                db.execute("UPDATE executor_tiers SET model = CAST(model AS BLOB), enabled = 0 WHERE difficulty = 'low'")
            elif mode == "absent":
                db.execute("DELETE FROM executor_tiers")
            else:
                db.execute("""UPDATE executor_tiers SET enabled = 0, model = CASE provider
                           WHEN 'claude' THEN 'fable' WHEN 'codex' THEN 'o3' ELSE 'agy-custom' END WHERE difficulty = 'low'""")
        expected = {"claude": mode != "disabled", "codex": mode != "disabled", "antigravity": False, "ollama": False}
        assert {p: on for p, (on, _) in read_executor_tiers(root).items()} == expected
        with closing(open_db(file)) as db:
            for level in ("xhigh", "max"):
                assert dict(db.execute("SELECT provider, enabled FROM executor_tiers WHERE difficulty = ?", (level,))) == expected
        assert {p: on for p, (on, _) in read_executor_tiers(root).items()} == expected
    print("PASS missing, malformed and explicitly disabled v24 settings retain effective provider enablement through v25")


def prove_read_errors(scratch):
    """A dropped table is "missing"; a busy database propagates for the API's 503; an undecodable value is one damaged tier, never quoted."""
    for name, setup, said in (("drop", "DROP TABLE model_tiers", "missing"),):
        _, file = root_with(scratch, f"read-{name}")
        with closing(sqlite3.connect(file)) as db, db:
            db.execute(setup)
        with closing(sqlite3.connect(file)) as db:
            try:
                tiers(db)
            except TierError as error:
                require(said in str(error) and "SECRET" not in str(error), f"{name}: {error}")
            else:
                raise AssertionError(f"{name}: a damaged table was read")
    for column in ("model", "effort"):
        _, file = root_with(scratch, f"read-decode-{column}")
        with closing(sqlite3.connect(file)) as db, db:
            db.execute(f"UPDATE model_tiers SET {column} = CAST(x'534543524554ff' AS TEXT) WHERE difficulty = 'low'")
        with closing(sqlite3.connect(file)) as db:
            found = stored(db)
            require(found["low"] is None and found["medium"] == DEFAULTS["medium"] and found["high"] == DEFAULTS["high"], f"{column}: stored read {found}")
            try:
                tiers(db)
            except TierError as error:
                require("low" in str(error) and "SECRET" not in str(error), f"{column}: {error}")
            else:
                raise AssertionError(f"{column}: an undecodable tier was read")
    file = scratch / "busy.sqlite"
    with closing(sqlite3.connect(file)) as db, db:
        db.execute("CREATE TABLE model_tiers (difficulty TEXT, model TEXT, effort TEXT)")
    holder = sqlite3.connect(file, isolation_level=None)
    try:
        holder.execute("BEGIN EXCLUSIVE")
        with closing(sqlite3.connect(file, timeout=0)) as db:
            try:
                tiers(db)
            except sqlite3.OperationalError as error:
                require(error.sqlite_errorcode == sqlite3.SQLITE_BUSY, f"busy surfaced as {error.sqlite_errorcode}")
            except TierError:
                raise AssertionError("a busy database was turned into a TierError") from None
            else:
                raise AssertionError("a busy database was read")
    finally:
        holder.close()
    print("PASS a dropped table raises 'missing', an undecodable model or effort reads None from stored() and raises naming only that tier, and a busy database stays sqlite's own error")


def prove_locked(scratch):
    """A table another shared-cache connection is writing is SQLITE_LOCKED, which propagates like busy."""
    locked = scratch / "locked.sqlite"
    uri = f"{locked.as_uri()}?cache=shared"
    with closing(sqlite3.connect(locked)) as db, db:
        db.execute("CREATE TABLE model_tiers (difficulty TEXT, model TEXT, effort TEXT)")
    with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as writer, closing(sqlite3.connect(uri, uri=True)) as reader:
        writer.execute("BEGIN")
        writer.execute("INSERT INTO model_tiers VALUES ('low', 'opus', 'high')")
        try:
            tiers(reader)
        except sqlite3.OperationalError as error:
            require(error.sqlite_errorcode == sqlite3.SQLITE_LOCKED_SHAREDCACHE, f"locked surfaced as {error.sqlite_errorcode}")
        except TierError:
            raise AssertionError("a locked table was turned into a TierError") from None
        else:
            raise AssertionError("a locked table was read")
    print("PASS a table locked by another connection stays sqlite's own error")


def init(model):
    return json.dumps({"type": "system", "subtype": "init", "session_id": "s", "model": model, "tools": ["StructuredOutput"],
                       "mcp_servers": [], "permissionMode": "dontAsk"}) + "\n"


def reported(routed, model):
    stream = OracleStream(routed, ())
    try:
        stream.feed(init(model).encode(), observed_at=datetime.now(UTC))
    except OracleProtocolError:
        return False
    return True


def prove_init_check():
    for model in ("claude-opus-5-5", "claude-opus-6-0"):
        require(reported("opus", model), f"route opus refused {model}")
    for model in ("claude-sonnet-5-5", "opus", "claude-opus", "claude-opusx-1", "claude-opus-5-5[1m]", None):
        require(not reported("opus", model), f"route opus accepted {model!r}")
    require(reported("claude-opus-5-5", "claude-opus-5-5") and not reported("claude-opus-5-5", "claude-opus-5-6"), "a pinned id is not exact")
    for model, provider in (("opus", "claude"), ("claude-opus-6-0", "claude"), ("gpt-6-astra", "codex"), ("gpt-6.1-sol", "codex"),
                            ("llama-4", None), ("claude-", None)):
        require(provider_of(model) == provider, f"provider_of({model!r}) is {provider_of(model)!r}")
    print("PASS an alias route accepts its own family's ids only and a pinned id exactly; provider_of attributes by family")


def api(scratch, file, owner, member):
    """The installed API on `file`: owner, member and no session."""
    secret = scratch / "oauth"
    secret.touch(mode=0o600)
    secret.write_text("synthetic-oauth")
    port = available_port()
    command = [sys.executable, "-I", "-B", "-m", "lattice.api", *map(str, args(scratch / "auth.sqlite", file, secret, port, origin=f"https://{LOOPBACK}:{port}"))]
    env = {"PATH": str(Path(sys.executable).parent), "HOME": str(scratch), "TMPDIR": str(scratch)}
    host = f"{LOOPBACK}:{port}"
    callers = {"owner": {"host": host, "cookies": {SESSION_COOKIE: owner}}, "member": {"host": host, "cookies": {SESSION_COOKIE: member}},
               "anonymous": {"host": host}}
    return command, env, port, callers


def prove_executor_patches(call):
    call("anonymous", "GET", expected=401)
    executors = "/api/executors"
    for difficulty in ("xhigh", "max"):
        tier = {"difficulty": difficulty, "model": "haiku", "effort": "low"}
        call("owner", "PATCH", {"provider": "claude", **tier}, path=executors)
        assert tier in call("owner", "GET")["tiers"]
        changed = call("owner", "PATCH", {**tier, "model": "fable"})
        assert call("owner", "GET", path=executors)["executors"][0]["tiers"] == changed["tiers"]
    call("owner", "PATCH", {**tier, "provider": "claude", "difficulty": "extreme"}, 400, path=executors)


def prove_api(scratch, root, file, port, callers, canaries):
    def call(who, method, body=None, expected=200, origin=True, path="/api/models"):
        caller = callers[who]
        headers, raw = request(port, method, path, expected, **caller, body=body,
                               origin=f"https://{caller['host']}" if origin else "https://elsewhere.test")
        require(headers["Cache-Control"] == "no-store", f"{method} was not no-store")
        return json.loads(raw)

    for who in ("owner", "member"):
        got = call(who, "GET")
        require(got["tiers"] == [{"difficulty": tier, "model": model, "effort": effort} for tier, (model, effort) in DEFAULTS.items()],
                f"{who} read {got['tiers']}")
        require(set(got["aliases"]) >= {"opus", "sonnet", "fable", "haiku", "claude-opus-5-5"} and got["efforts"] == ["low", "medium", "high", "xhigh", "max"], f"{who} read {got}")
    prove_executor_patches(call)
    patched = call("owner", "PATCH", {"difficulty": "high", "model": "opus", "effort": "xhigh"})
    require({tier["difficulty"]: (tier["model"], tier["effort"]) for tier in patched["tiers"]}["high"] == ("opus", "xhigh"), f"PATCH answered {patched}")
    require(read_executor_tiers(root)["claude"][1]["high"] == ("opus", "xhigh") and call("member", "GET") == patched, "the change was not stored or not read back")
    call("owner", "PATCH", {"difficulty": "low", "model": "claude-opus-5-5", "effort": "max"})
    require(read_executor_tiers(root)["claude"][1]["low"] == ("claude-opus-5-5", "max"), "a pinned id was not stored")
    stored = rows(file)
    for who, expected, origin in (("member", 403, True), ("anonymous", 401, True), ("owner", 403, False)):
        call(who, "PATCH", {"difficulty": "high", "model": "fable", "effort": "low"}, expected, origin)
    ok = {"difficulty": "high", "model": "opus", "effort": "high"}
    for body, field in (
        ({**ok, "effort": "ultra"}, "effort"), ({**ok, "effort": ""}, "effort"), ({**ok, "effort": SECRET}, "effort"), ({**ok, "effort": 7}, "effort"),
        ({**ok, "model": ""}, "model"), ({**ok, "model": "gpt-6"}, "model"), ({**ok, "model": "claude-"}, "model"),
        ({**ok, "model": "claude-Opus-5"}, "model"), ({**ok, "model": "default"}, "model"), ({**ok, "model": "opus "}, "model"),
        ({**ok, "model": "claude-opus-5-5[1m]"}, "model"), ({**ok, "model": "claude-" + "a" * 58}, "model"), ({**ok, "model": 42}, "model"),
        ({**ok, "model": SECRET}, "model"), ({**ok, "difficulty": "extreme"}, "difficulty"), ({**ok, "difficulty": SECRET}, "difficulty"),
        ({**ok, "surprise": SECRET}, "surprise"), ({"model": "opus", "effort": "high"}, "difficulty"), ([SECRET], "expected an object"),
    ):
        error = call("owner", "PATCH", body, 400)["error"]
        require(error["code"] == "invalid_request" and field in error["message"] and SECRET not in json.dumps(error), f"{body} answered {error}")
    require(rows(file) == stored, "a refused request changed the table")
    call("owner", "PATCH", {**ok, "difficulty": "medium", "model": "claude-" + "a" * 57})  # 64 characters, the longest accepted
    with closing(sqlite3.connect(file)) as db, db:
        db.execute("UPDATE model_tiers SET model = 'gpt-6' WHERE difficulty = 'medium'")
        db.execute("DELETE FROM model_tiers WHERE difficulty = 'high'")
    broken = call("owner", "GET")
    assert call("owner", "GET", path="/api/executors")["executors"][0]["tiers"] == broken["tiers"]
    by_tier = {tier["difficulty"]: tier for tier in broken["tiers"]}
    require(by_tier["medium"] == {"difficulty": "medium", "model": None, "effort": None}
            and by_tier["high"] == {"difficulty": "high", "model": None, "effort": None}
            and by_tier["low"] == {"difficulty": "low", "model": "claude-opus-5-5", "effort": "max"}
            and "gpt-6" not in json.dumps(broken), f"GET over two damaged tiers answered {broken}")
    repaired = call("owner", "PATCH", {"difficulty": "medium", "model": "sonnet", "effort": "high"})
    by_tier = {tier["difficulty"]: tier for tier in repaired["tiers"]}
    require(by_tier["medium"]["model"] == "sonnet" and by_tier["high"]["model"] is None, f"a repair over another damaged tier answered {repaired}")
    with closing(sqlite3.connect(file)) as db:
        try:
            tiers(db)
        except TierError as error:
            require("high" in str(error), f"the strict reader named {error}")
        else:
            raise AssertionError("the strict reader accepted a missing tier")
    call("owner", "PATCH", {"difficulty": "high", "model": "fable", "effort": "max"})
    require(("high", "fable", "max") in rows(file) and len(rows(file)) == 5, f"a missing tier was not restored through PATCH: {rows(file)}")
    with closing(sqlite3.connect(file)) as db, db:
        db.execute("UPDATE model_tiers SET model = CAST(x'534543524554ff' AS TEXT) WHERE difficulty = 'low'")
    undecodable = call("owner", "GET")
    require(undecodable["tiers"][0] == {"difficulty": "low", "model": None, "effort": None} and "SECRET" not in json.dumps(undecodable),
            f"GET over an undecodable tier answered {undecodable}")
    call("owner", "PATCH", {"difficulty": "high", "model": "opus", "effort": "low"})
    with closing(sqlite3.connect(file)) as db:
        require(db.execute("SELECT model, effort FROM model_tiers WHERE difficulty = 'high'").fetchone() == ("opus", "low"), "a PATCH to another tier over an undecodable one was not stored")
    call("owner", "PATCH", {"difficulty": "low", "model": "haiku", "effort": "low"})
    require(("low", "haiku", "low") in rows(file), f"repairing an undecodable tier left {rows(file)}")
    canaries.append(SECRET)
    print("PASS GET /api/models answers owner and member no-store and 401 with no session; the owner's PATCH is stored and read back, a pinned id too; "
          "a member, no session and a cross-origin PATCH are refused; bad bodies are 400 naming the field, never the value, changing nothing; "
          "over a damaged and a deleted tier GET is 200 with both null and no stored value, a PATCH repairs one while the other stays null "
          "(the strict reader still names it), and a PATCH restores the deleted one; an undecodable tier reads null, a PATCH to another tier is stored and a PATCH to it repairs it")


def prove_schema_gate(scratch, launch, env):
    """The API refuses a database that is not at its own schema; once migrated it starts and answers."""
    root, file = root_with(scratch, "gate", 22)
    port = available_port()
    command = [*launch(file, port)]
    result = subprocess.run(command, cwd=scratch, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    require(result.returncode != 0 and f"schema version {len(MIGRATIONS)}".encode() in result.stderr + result.stdout,
            f"a version 22 database started the API: {result.returncode} {result.stderr[-200:]!r}")
    migrated = subprocess.run([sys.executable, "-I", "-B", "-m", "lattice.state", str(file)], cwd=scratch, env=env, capture_output=True, text=True, timeout=30)
    require(migrated.returncode == 0 and f"after {len(MIGRATIONS)}" in migrated.stdout, f"migration printed {migrated.stdout!r} {migrated.stderr[-200:]!r}")
    with serve(launch(file, port), scratch, env, port, []):
        request(port, "GET", "/api/models", 401, host=f"{LOOPBACK}:{port}")
    print("PASS the API started on a copy at version 22 exits refusing the schema; after `python -m lattice.state` it starts and answers")


def installed(scratch):
    require(Path(app.__file__).is_relative_to(sys.prefix), "API did not import from the installed wheel")
    prove_migration(scratch)
    prove_reader(scratch)
    prove_existing_tiers(scratch)
    prove_damaged_executor_flags(scratch)
    prove_read_errors(scratch)
    prove_locked(scratch)
    prove_init_check()
    folder = scratch / "api"
    folder.mkdir()
    store = AuthStore(folder / "auth.sqlite")
    require(store.bootstrap_owner(OWNER) is not None, "create owner fixture")
    owner = store.create_session(OWNER, now=int(time()), ttl=600)
    require(owner is not None and store.admit_member(owner, str(MEMBER), clock=time) is not None, "admit member")
    member = store.create_session(MEMBER, now=int(time()), ttl=600)
    root, file = root_with(folder, "root", 24)
    open_db(file).close()
    command, env, port, callers = api(folder, file, owner, member)
    canaries = [owner, member]
    with serve(command, folder, env, port, canaries):
        prove_api(folder, root, file, port, callers, canaries)

    def launch(db, at):
        return [sys.executable, "-I", "-B", "-m", "lattice.api", *map(str, args(folder / "auth.sqlite", db, folder / "oauth", at, origin=f"https://{LOOPBACK}:{at}"))]

    prove_schema_gate(scratch, launch, env)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--installed":
        installed(Path(sys.argv[2]))
    else:
        uv = shutil.which("uv")
        require(uv is not None, "uv is required to build the wheel proof")
        with TemporaryDirectory(prefix="lattice-tiers-") as directory:
            scratch = Path(directory).resolve()
            python = install_wheel(uv, scratch)
            env = {"PATH": os.defpath, "HOME": directory, "TMPDIR": directory}
            subprocess.run([python, "-B", SCRIPT, "--installed", scratch], cwd=scratch, env=env, check=True)
