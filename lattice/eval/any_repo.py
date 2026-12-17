"""The Any repo gate's measure: two distinct fixture folders, each with a `change` ask that passed and whose change was delivered as a branch in the
newest finished eval run. Two profiles of one folder count once."""

from pathlib import Path

from lattice.eval.record import word
from lattice.worker.profile import ProfileError
from lattice.worker.project import project_named

NEEDED = 2


def _qualifies(row: dict) -> bool:
    return row["kind"] == "change" and bool(row["verdict"]) and word(row["verdict"]) == "pass" and row["delivered"]


def measure(root: Path, record: dict) -> tuple[str, str]:
    """`(word, detail)` for a finished eval record the gate has found usable. A row that names no repo and delivery result is no evidence (a
    run made before they were recorded); so is a profile that cannot be loaded now; two distinct folders that qualify pass."""
    rows = record["asks"]
    if bad := next((row for row in rows if not isinstance(row.get("repo"), str) or type(row.get("delivered")) is not bool), None):
        return "no evidence", f"ask {bad['id']} names no repo and delivery result: the run was made before they were recorded"
    folders: dict[str, str] = {}  # each folder, by the first profile that names it
    counted: set[str] = set()
    for row in rows:
        try:
            folder = project_named(row["repo"], root / "repos").profile.origin
        except ProfileError as error:
            return "no evidence", f"profile {row['repo']} cannot be loaded: {error}"
        folders.setdefault(folder, row["repo"])
        if _qualifies(row):
            counted.add(folder)
    names = sorted(folders[folder] for folder in counted)
    if len(counted) >= NEEDED:
        return "pass", f"{', '.join(names)} each have a passed change ask delivered as a branch"
    return "no evidence", f"{len(counted)} of {NEEDED} distinct repos qualify ({', '.join(names) or 'none'}); a repo needs a passed change ask delivered as a branch"
