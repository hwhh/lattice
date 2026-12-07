"""Evidence records for the gates that no eval run measures: one private JSON file each under `<root>/eval/evidence/<gate>`, written
by the production code that made the fact true (never by a session: the directory is held out) and read by `gate`."""

from datetime import UTC, datetime
import json
from pathlib import Path
import sys

from lattice.runner.session import EVIDENCE_DIR
from lattice.worker.journal import _write_durable
from lattice.worker.profile import ProfileError, read_private_file

TIME_FORMAT = "%Y%m%dT%H%M%S.%fZ"  # the eval record's
ERROR_CHARS = 300


def parse_time(text: object) -> datetime | None:
    if not isinstance(text, str) or not text.isascii():
        return None
    try:
        parsed = datetime.strptime(text, TIME_FORMAT).replace(tzinfo=UTC)
    except ValueError:
        return None
    return parsed if parsed.strftime(TIME_FORMAT) == text else None  # strptime takes `202611T000000.0Z`; the string sort needs one form


def write_evidence(root: Path, gate: str, name: str, record: dict) -> bool:
    """Write the record; True when the write returned. Every record follows a state change that already committed, so a failed write
    is reported on stderr and the caller's outcome stays as it is; the line says only that the write failed, since the directory sync
    after the publish can fail with the record already in place."""
    path = root / EVIDENCE_DIR / gate / f"{name}.json"
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _write_durable(path, record)
    except OSError as error:
        line = " ".join("".join(char if char.isprintable() else " " for char in f"{path}: {error}").split())  # not lattice.cli.printable: the stages write
        print(f"evidence write failed: {line[:ERROR_CHARS]}", file=sys.stderr)
        return False
    return True


def read_evidence(root: Path, gate: str) -> list[tuple[Path, dict | None]]:
    """Every published record of the gate, by file name, each with its content (None when it cannot be read). A write in progress
    or left by a crash is `<name>.json.<random>.tmp`, which `*.json` does not match."""
    directory = root / EVIDENCE_DIR / gate
    paths = sorted(directory.glob("*.json")) if directory.is_dir() else []
    records = []
    for path in paths:
        try:
            record = json.loads(read_private_file(path, "evidence record"))
        except (ProfileError, ValueError, RecursionError):
            record = None
        records.append((path, record if isinstance(record, dict) else None))
    return records
