"""The eval's run records: one private JSON file per run under `<root>/eval/runs`, which `gate` reads. A record is written when
a run starts (every ask listed, no verdict) and rewritten when it ends, so a run that dies leaves a record with no verdicts."""

from datetime import UTC, datetime
import json
from pathlib import Path

from lattice.runner.session import RUNS_DIR
from lattice.worker.journal import _write_durable
from lattice.worker.profile import ProfileError, read_private_file

def word(verdict: str) -> str:
    """`pass`, `fail` or `no evidence`: the verdict without its reason."""
    return verdict.split(" (")[0]


def new_record(asks: list, digest: str) -> dict:
    """Each row names the fixture it ran on (the profile) and, once run, the commit that fixture started from and whether the ask's
    change was delivered as a branch. A row of an older record has a `contract` and `merged` instead, which only `compare` still reads."""
    rows = [{"id": ask.id, "kind": ask.kind, "planted": ask.planted_defect, "issue": None, "verdict": None, "seconds": None, "usage": None, "stages": None,
             "repo": ask.repo, "fixtureCommit": None, "delivered": False, "split": True} for ask in asks]
    return {"started": datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ"), "stop": 0, "asksSha256": digest, "asks": rows}


def write_record(root: Path, record: dict) -> Path:
    directory = root / RUNS_DIR
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / f"{record['started']}.json"
    _write_durable(path, record)  # private, and a `gate` reading now sees the whole old file or the whole new one
    return path


def read_record(path: Path) -> dict | None:
    """A private eval record, or None when it cannot be read."""
    try:
        record = json.loads(read_private_file(path, "eval record"))
    except (ProfileError, ValueError, RecursionError):
        return None
    return record if isinstance(record, dict) else None


def latest_record(root: Path) -> tuple[Path, dict | None] | None:
    """The newest record and its content (None when it cannot be read), or None when no eval has run. Never an older one."""
    paths = sorted((root / RUNS_DIR).glob("*.json"))
    return (paths[-1], read_record(paths[-1])) if paths else None
