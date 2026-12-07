"""Prove the worker journal survives write faults and process kills, and bounds its reads."""

from errno import EIO
import json
import os
from pathlib import Path
import select
import signal
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from lattice.worker.journal import JournalReadError, clear_pause, read_journal, resume_if, write_journal

# A liveness bound: it only matters when a child hangs, so it must not encode machine speed.
CHILD_WAIT_SECONDS = 60
MARKER = "synthetic-journal-private-marker"
LIMIT = 2 * 1024 * 1024
EMPTY = {"infraStreak": 0}
CLAIM = {
    "requestId": "0b8c3a52-5c1e-4f7e-9a51-1d2e3f4a5b6c", "stage": "build",
    "issueId": "issue-1", "identifier": "LAT-1", "claimId": "claim-1", "token": MARKER,
}
NO_IDENTIFIER = {key: value for key, value in CLAIM.items() if key != "identifier"}
RUNS = {
    "request only": {"requestId": CLAIM["requestId"]},
    "preclaim": {"requestId": CLAIM["requestId"], "stage": "verify"},
    "preclaim with repo": {"requestId": CLAIM["requestId"], "stage": "verify", "repo": "lattice"},
    "claimed": CLAIM,
    "unlaunched without identifier": dict(NO_IDENTIFIER, unlaunched=True),
    "unlaunched with identifier": dict(CLAIM, unlaunched=True),
    "armed merge": dict(CLAIM, stage="merge", mergeArmed=True),
    "both flags and empty identifier": dict(CLAIM, mergeArmed=True, unlaunched=True, identifier=""),
}


def disk(path):
    return json.loads(path.read_bytes())


def paused(streak, reason=None, **fields):
    state = {"infraStreak": streak, "paused": True, **fields}
    if reason is not None:
        state["pauseReason"] = reason
    return state


OLD = paused(2, "infra-streak: prior", run=CLAIM)
NEW = paused(3, "main-red: replacement", run=dict(CLAIM, stage="merge", mergeArmed=True))


def bad_files(root):
    compact = b'{"infraStreak":0}'
    raw = {
        "empty object": b"{}", "bare string": b'"x"', "empty array": b"[]",
        "top-level array": json.dumps([dict(EMPTY, token=MARKER)]).encode(),
        "null root": b"null", "empty file": b"", "truncated": b'{"infraStreak":0,"pauseReason":',
        "bad JSON": b'{"infraStreak":' + MARKER.encode(),
        "NaN": b'{"infraStreak":NaN}', "Infinity": b'{"infraStreak":Infinity}',
        "overflow": b'{"infraStreak":1e400}',
        "exactly 2 MiB": compact.ljust(LIMIT), "above 2 MiB": compact.ljust(LIMIT + 1),
    }
    invalid = {
        "string streak": {"infraStreak": MARKER}, "negative streak": {"infraStreak": -1},
        "fractional streak": {"infraStreak": 0.5}, "boolean streak": {"infraStreak": True},
        "unsafe streak": {"infraStreak": 9007199254740992},
        "unknown root key": dict(EMPTY, **{MARKER: True}),
        "prototype key": dict(EMPTY, __proto__={"paused": True}),
        "null streak": {"infraStreak": None}, "null paused": dict(EMPTY, paused=None),
        "null reason": dict(EMPTY, pauseReason=None), "null run": dict(EMPTY, run=None),
        "numeric paused": dict(EMPTY, paused=1), "numeric reason": dict(EMPTY, pauseReason=1),
    }
    runs = {
        "run without requestId": {"stage": "build"}, "traversal ID": dict(CLAIM, requestId="../x"),
        "overlong ID": dict(CLAIM, requestId="a" * 71), "newline ID": dict(CLAIM, requestId="valid\n"),
        "null ID": dict(CLAIM, requestId=None),
        "partial claim": {"requestId": "r", "stage": "build", "token": MARKER},
        "invalid stage": dict(CLAIM, stage="close"), "null stage": {"requestId": "r", "stage": None},
        "non-string stage": dict(CLAIM, stage=["build"]),
        "null identifier": dict(CLAIM, identifier=None), "unknown run key": dict(CLAIM, unknown=MARKER),
        "identifier on preclaim": {"requestId": "r", "identifier": "LAT-1"},
    }
    for key in ("token", "issueId", "claimId", "stage"):
        runs[f"missing {key}"] = {k: v for k, v in CLAIM.items() if k != key}
    runs["missing token"]["claimId"] = MARKER
    for key in ("token", "issueId", "claimId"):
        runs[f"empty {key}"] = {**CLAIM, "identifier": MARKER, key: ""}
    for flag in ("unlaunched", "mergeArmed"):
        for value in (False, 1, None):
            runs[f"{flag} is {value}"] = {**CLAIM, flag: value}
    invalid.update({label: dict(EMPTY, run=run) for label, run in runs.items()})
    raw.update({label: json.dumps(value).encode() for label, value in invalid.items()})
    files = []
    for i, (label, data) in enumerate(raw.items()):
        path = root / f"invalid-{i}"
        path.write_bytes(data)
        files.append((label, path))
    target = root / "valid-target"
    target.write_text(json.dumps(dict(EMPTY, run=CLAIM)), encoding="utf-8")
    link = root / "link"
    link.symlink_to(target)
    folder = root / "directory"
    folder.mkdir()
    fifo = root / "fifo"
    os.mkfifo(fifo)
    return [*files, ("symlink", link), ("directory", folder), ("FIFO", fifo)]


def py_refusals(path):
    result = []
    for op in (lambda: read_journal(path), lambda: write_journal(path, EMPTY)):
        try:
            op()
        except JournalReadError as error:
            result.append({"name": type(error).__name__, "error": str(error)})
        else:
            result.append({})
    return result


def fingerprint(path):
    mode = path.lstat().st_mode
    if stat.S_ISLNK(mode):
        target = path.readlink()
        return mode, target, target.read_bytes()
    if stat.S_ISREG(mode):
        return mode, path.read_bytes()
    return (mode,)


def rejected(root):
    missing = root / "absent"
    assert read_journal(missing) == EMPTY
    assert not missing.exists(), "read created an absent journal"
    files = bad_files(root)
    before = [fingerprint(path) for _, path in files]
    for (label, path), original in zip(files, before, strict=True):
        if label == "FIFO":
            child = subprocess.run([sys.executable, __file__, "fifo", path], capture_output=True, timeout=CHILD_WAIT_SECONDS)
            assert child.returncode == 0 and not child.stderr, "Python FIFO probe failed"
            actual = json.loads(child.stdout)
        else:
            actual = py_refusals(path)
        for outcome in actual:
            error = outcome.get("error", "")
            kind = "unreadable" if label == "symlink" else "malformed"
            assert outcome.get("name") == "JournalReadError" and f"journal {path} is {kind}" in error, f"{label}: expected named refusal"
            assert MARKER not in error, f"{label}: private value escaped"
        assert fingerprint(path) == original, f"{label}: Python refusal changed state"
    print(f"journal refusals: absent read plus {len(files)} refused reads and writes")


def refused_writes(root):
    # A state every later read would refuse is refused before the file is touched, absent or present.
    states = {
        "unknown root key": dict(EMPTY, **{MARKER: True}),
        "unknown run key": dict(EMPTY, run=dict(CLAIM, unknown=MARKER)),
        "boolean streak": {"infraStreak": True},
        "unsafe streak": {"infraStreak": 9007199254740992},
    }
    existing = {"absent": None, "idle": json.dumps(EMPTY, indent=2).encode(), "paused": json.dumps(OLD, indent=2).encode()}
    for index, (label, state) in enumerate(states.items()):
        for name, before in existing.items():
            directory = root / f"refused-{index}-{name}"
            directory.mkdir()
            path = directory / "journal.json"
            if before is not None:
                path.write_bytes(before)
            try:
                write_journal(path, state)
            except ValueError as error:
                assert str(error) == f"journal {path} write refused: the next state is malformed", f"{label}: wrong refusal"
            else:
                raise AssertionError(f"{label} over {name}: write accepted a state no read accepts")
            if before is None:
                assert not path.exists(), f"{label}: refused write created the journal"
            else:
                assert path.read_bytes() == before, f"{label} over {name}: refused write changed the bytes"
            assert [p.name for p in directory.iterdir()] == ([] if before is None else ["journal.json"]), f"{label}: temp left"
    print(f"journal write refusals: {len(states)} states over absent, idle and paused journals")


def writing(value, expected=None):
    return "write", {"value": value}, None, value if expected is None else expected


def resuming(reason, result, expected):
    return "resume", {"reason": reason}, result, expected


CLEAR = ("clear", {}, None, EMPTY)


def apply_python(op, path, fields):
    if op == "write":
        return write_journal(path, fields["value"])
    if op == "resume":
        return resume_if(path, fields["reason"])
    assert op == "clear", "unknown Python operation"
    return clear_pause(path)


def transitions(root):
    infra = "infra-streak: x"
    main = "main-unproven: x"
    owner = "pinned-files-changed: x"
    streak = {"infraStreak": 2}
    sequences = {
        "omitted pause, explicit false, and raw reset": [
            writing(paused(1, "why", run=CLAIM)),
            writing({"infraStreak": 5}, paused(5, "why")),
            writing({"infraStreak": 5, "paused": False, "pauseReason": "newer"}, paused(5, "newer")),
            CLEAR, writing(streak),
        ],
        "pause escalation and equal rank": [
            writing(paused(1, infra)), writing(paused(2, "infra-streak: y")), writing(paused(2, main)),
            writing(paused(3, infra), paused(3, main)), writing(paused(3, "main-red: x")),
            writing(paused(3, main)), writing(paused(4, owner)), writing(paused(4, main), paused(4, owner)),
        ],
        "reasonless pause then explicit manual reason": [
            writing(paused(0)), writing(paused(1, infra), paused(1)), writing(paused(2, main), paused(2)),
            writing(paused(3, owner)), writing(paused(4, infra), paused(4, owner)),
        ],
        "resume eligibility and streak": [
            writing(streak), resuming(None, False, streak), writing(paused(2, infra)),
            resuming("infra-streak: stale", False, paused(2, infra)), resuming(infra, True, streak),
            writing(paused(2, main)), resuming(main, True, streak),
            writing(paused(2, owner)), resuming(owner, True, streak),
            writing(paused(2)), resuming(None, True, streak),
        ],
        "raw reset discards run and streak": [writing(paused(2, owner, run=CLAIM)), CLEAR, writing(streak)],
    }
    for manual in (owner, "why", "mystery: x"):
        sequences[f"manual beats probes ({manual})"] = [
            writing(paused(0, manual)), writing(paused(1, infra), paused(1, manual)),
            writing(paused(1, main), paused(1, manual)),
        ]
    for label, run in RUNS.items():
        held = paused(2, infra, run=run)
        sequences[f"resume refuses held {label}"] = [
            writing(held), resuming(infra, False, held), writing(paused(2, infra)), resuming(infra, True, streak),
        ]
    for index, (label, steps) in enumerate(sequences.items()):
        path = root / f"py-sequence-{index}"
        for step, (op, fields, result, state) in enumerate(steps):
            actual = apply_python(op, path, fields)
            assert actual is result and disk(path) == read_journal(path) == state, f"{label}: Python step {step}"

    # clear_pause is a raw reset even when ordinary writes would refuse the existing bytes.
    path = root / "py-raw-reset"
    path.write_bytes(b"{")
    clear_pause(path)
    assert read_journal(path) == disk(path) == EMPTY, "Python raw reset of corrupt state"
    print(f"journal transitions: {len(sequences)} sequences and raw reset")


def fault_child(path, fault):
    real_write, real_sync, real_replace, real_close = os.write, os.fsync, os.replace, os.close
    events = []
    opened = {}
    closed = []
    failure = OSError(EIO, "injected journal I/O error")

    def halt():
        print("ready", flush=True)
        sys.stdin.read(1)
        raise AssertionError("parent did not terminate child at the checkpoint")

    def writing_bytes(fd, data):
        opened[fd] = "file"
        events.append("write")
        if fault == "write":
            if events.count("write") == 1:
                return real_write(fd, data[:1])
            raise failure
        return real_write(fd, data)

    def syncing(fd):
        info = os.fstat(fd)
        if stat.S_ISDIR(info.st_mode):
            assert os.path.samestat(info, path.parent.stat()), "fsync must reach the destination directory"
            opened[fd] = "dir"
            events.append("fsync dir")
            if fault == "dir fsync":
                raise failure
        else:
            events.append("fsync file")
            assert stat.S_IMODE(info.st_mode) == 0o600, "temporary journal is not private"
        return real_sync(fd)

    def replacing(src, dst):
        assert Path(src).parent == path.parent and Path(dst) == path, "replacement must use a sibling temp"
        events.append("replace")
        if fault == "replace":
            raise failure
        if fault == "pre-replace kill":
            halt()
        real_replace(src, dst)
        if fault == "post-replace kill":
            halt()

    def closing(fd):
        if fd in opened:
            events.append(f"close {opened.pop(fd)}")
            closed.append(fd)
        real_close(fd)

    with patch.multiple(os, write=writing_bytes, fsync=syncing, replace=replacing, close=closing):
        try:
            write_journal(path, NEW)
        except OSError as error:
            assert error is failure, "unexpected writer error"
            failed = True
        else:
            failed = False
    assert not opened, "writer did not close every descriptor"
    for fd in closed:
        try:
            os.fstat(fd)
        except OSError:
            continue
        raise AssertionError("writer descriptor is still open")
    print(json.dumps({"events": events, "failed": failed}))


def durable(root):
    before_replace = ["write", "fsync file", "close file", "replace"]
    ordered = [*before_replace, "fsync dir", "close dir"]
    cases = {
        "write": (["write", "write", "close file"], OLD),
        "replace": (before_replace, OLD),
        "dir fsync": (ordered, NEW),
        "success": (ordered, NEW),
        "pre-replace kill": (None, OLD),
        "post-replace kill": (None, NEW),
    }
    for index, (fault, (events, state)) in enumerate(cases.items()):
        directory = root / f"fault-{index}"
        directory.mkdir()
        path = directory / "journal.json"
        # Deliberately noncanonical bytes distinguish preserving the old file from rewriting it.
        before = json.dumps(OLD, indent=2).encode()
        path.write_bytes(before)
        command = [sys.executable, __file__, "fault", path, fault]
        if events is None:
            with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
                try:
                    assert select.select([child.stdout], [], [], CHILD_WAIT_SECONDS)[0], f"{fault}: no checkpoint"
                    assert child.stdout.readline() == b"ready\n", f"{fault}: child exited before checkpoint"
                    child.kill()
                    assert child.wait(timeout=CHILD_WAIT_SECONDS) == -signal.SIGKILL, f"{fault}: child was not killed"
                finally:
                    if child.poll() is None:
                        child.kill()
                        child.wait(timeout=CHILD_WAIT_SECONDS)
        else:
            child = subprocess.run(command, capture_output=True, timeout=CHILD_WAIT_SECONDS)
            assert child.returncode == 0 and not child.stderr, f"{fault}: fault child failed"
            assert json.loads(child.stdout) == {"events": events, "failed": fault != "success"}, f"{fault}: wrong order or error propagation"
        temps = list(directory.glob("journal.json.*.tmp"))
        assert len(temps) == int(fault == "pre-replace kill"), f"{fault}: wrong number of temporary files"
        if temps:
            assert stat.S_IMODE(temps[0].stat().st_mode) == 0o600, "crash left an exposed temp"
        if state == OLD:
            assert path.read_bytes() == before, f"{fault}: old bytes were changed"
        else:
            assert stat.S_IMODE(path.stat().st_mode) == 0o600, f"{fault}: journal is not private"
        assert disk(path) == read_journal(path) == state, f"{fault}: Python read the wrong state"
    print("journal durability: short write failure, replace failure, directory fsync failure, sync order, two process kills")


def growing_file(root):
    path = root / "growing"
    path.write_bytes(b'{"infraStreak":0}')
    real_fstat = os.fstat

    def fstat_then_grow(fd):
        info = real_fstat(fd)
        with path.open("ab") as handle:
            handle.write(b" " * LIMIT)
        return info

    with patch.object(os, "fstat", fstat_then_grow):
        try:
            read_journal(path)
        except JournalReadError as error:
            assert str(error) == f"journal {path} is malformed", "unexpected grown-file refusal"
        else:
            raise AssertionError("Python accepted a file that grew past the limit after fstat")
    print("journal read bound: rejects growth after fstat")


if __name__ == "__main__":
    if len(sys.argv) > 1:
        command, path, *args = sys.argv[1:]
        if command == "fifo":
            print(json.dumps(py_refusals(Path(path))))
        else:
            assert command == "fault", "unknown journal proof child"
            fault_child(Path(path), *args)
    else:
        with TemporaryDirectory(prefix="lattice-journal-proof-") as temp:
            root = Path(temp)
            rejected(root)
            refused_writes(root)
            transitions(root)
            durable(root)
            growing_file(root)
