"""The team log: `<root>/state/team.jsonl` (another `name` is another file, as the PM's `pm.jsonl`), one JSON object per decision, append-only. It lives under the held-out `state`
directory, so no session can read or write it; one O_APPEND write per line keeps concurrent slots' lines whole."""

from datetime import UTC, datetime
import json
import os
from pathlib import Path
import secrets
from typing import Any


def log_path(root: Path, name: str = "team") -> Path:
    return root / "state" / f"{name}.jsonl"


def append(root: Path, record: dict[str, Any], name: str = "team") -> str:
    """Write `record` as one line, owner-private, and return the id it was given."""
    entry = {"id": secrets.token_hex(6), "at": datetime.now(UTC).isoformat(timespec="seconds"), **record}
    line = json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
    fd = os.open(log_path(root, name), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        data = line.encode("utf-8")
        if os.write(fd, data) != len(data):
            raise OSError(f"short write to {log_path(root, name)}")
    finally:
        os.close(fd)
    return entry["id"]


def records(root: Path, name: str = "team") -> list[dict[str, Any]]:
    """Every line, oldest first; none when nothing was ever logged."""
    try:
        text = log_path(root, name).read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    if text and not text.endswith("\n"):
        raise ValueError(f"{log_path(root, name)} does not end in a newline: its last line was cut short")
    # Split on the newline `append` wrote, not splitlines(): a logged reason may hold U+2028 or U+0085, which are not line ends here.
    return [json.loads(line) for line in text.split("\n") if line]
