"""The run directory of a build that stopped before its result was accepted, kept with its files so the ask's next build carries on
in it. `<root>/state/kept/<run name>.json` is written before the session starts; while it exists no cleanup or sweep deletes that
directory, though both still prove its processes gone. `state/` is denied to every session."""

from collections.abc import Mapping
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import shutil

from lattice.worker.journal import _write_durable


@dataclass(frozen=True, slots=True)
class Kept:
    issue: str
    claim: str  # the build claim that last worked in the directory
    origin: str  # the build claim that started its conversation
    resumed: bool  # whether `claim` resumed that conversation
    branch: str
    base: str
    captured: str  # the remote branch's commit when the directory was made; "" for none


def _file(root: Path, name: str) -> Path:
    return root / "state" / "kept" / f"{name}.json"


def is_kept(root: Path, name: str) -> bool:
    return _file(root, name).exists()


def keep(root: Path, name: str, kept: Kept) -> None:
    path = _file(root, name)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _write_durable(path, asdict(kept))


def drop(root: Path, name: str) -> None:
    """Stop keeping the directory: its next cleanup or sweep deletes it."""
    _file(root, name).unlink(missing_ok=True)


def records(root: Path) -> Mapping[str, Kept]:
    """Every kept directory's record by run name. One that cannot be read keeps nothing."""
    found = {}
    for path in sorted((root / "state" / "kept").glob("*.json")):
        try:
            found[path.stem] = Kept(**json.loads(path.read_bytes()))
        except FileNotFoundError:  # another slot let it go since the listing
            continue
        except (ValueError, TypeError):
            path.unlink(missing_ok=True)
    return found


def move(root: Path, runs: Path, old: str, new: str, kept: Kept) -> None:
    """Hand the directory `old` to run `new`, with its note of which directory this root made. The pictures are written again."""
    keep(root, new, kept)
    notes = root / "state" / "runs"
    (notes / new).write_text((notes / old).read_text())
    (runs / old).rename(runs / new)
    (notes / old).unlink()
    shutil.rmtree(runs / new / "pictures", ignore_errors=True)
    shutil.rmtree(root / "state" / "conversations" / old, ignore_errors=True)
    drop(root, old)
