"""The Any repo gate's measure: two distinct repos, each with a `change` ask that passed and whose own merge completed in the
newest finished eval run, and each onboarded with the current contract before that run. The onboard records are the ones `onboard`
writes under `eval/evidence/any-repo`; the eval rows name their repo and contract. A merge is not attributed to a login."""

from datetime import UTC, datetime
from pathlib import Path

from lattice.domain.merged import is_merge
from lattice.eval.evidence import parse_time, read_evidence
from lattice.eval.record import word
from lattice.worker.profile import ProfileError, RepoProfile
from lattice.worker.project import project_named

CONTRACT_KEYS = ("github", "baseBranch", "gateCheck", "reviewerCheck")  # what `check_contract` reads of a profile
NEEDED = 2


def contract(profile: RepoProfile) -> dict[str, str]:
    return {"github": profile.github, "baseBranch": profile.base_branch, "gateCheck": profile.gate_check, "reviewerCheck": profile.reviewer_check or ""}


def merged(runs: list[dict]) -> bool:
    """The ask's own merge completed: a merge run holds the merge at the verified head."""
    return any(is_merge(run["stage"], run["state"], run["result"]) for run in runs)


def _shaped(value: object) -> bool:
    return isinstance(value, dict) and value.keys() == set(CONTRACT_KEYS) and all(isinstance(text, str) for text in value.values())


def _key(value: dict) -> tuple[str, ...]:
    return tuple(value[name] for name in CONTRACT_KEYS)


def _row_ok(row: dict) -> bool:
    return isinstance(row.get("repo"), str) and _shaped(row.get("contract")) and type(row.get("merged")) is bool


def _onboard(path: Path, record: dict | None, now: datetime) -> tuple[dict, datetime] | None:
    """The record and its time when it is one `onboard` could have written: named `onboard-*`, a contract, `ok` a bool, `problems`
    strings and empty exactly when `ok`, and `at` a time that has passed."""
    if record is None or not path.name.startswith("onboard-") or not _shaped(record.get("contract")):
        return None
    ok, problems, at = record.get("ok"), record.get("problems"), parse_time(record.get("at"))
    if (type(ok) is bool and isinstance(problems, list) and all(isinstance(text, str) for text in problems)
            and bool(problems) != ok and at is not None and at <= now):
        return record, at
    return None


def _lack(row: dict, newest: dict[tuple[str, ...], tuple[dict, datetime]], started: datetime) -> str | None:
    """Why this row's repo is not counted, None when it is."""
    if row["kind"] != "change" or not row["verdict"] or word(row["verdict"]) != "pass" or not row["merged"]:
        return "no passed change ask that merged"
    if (found := newest.get(_key(row["contract"]))) is None:
        return "no matching onboarding"
    return None if found[1] < started else "onboarded again after the run"


def measure(root: Path, record: dict) -> tuple[str, str]:
    """`(word, detail)` for a finished eval record the gate has found usable. Flat, the first rule that applies wins: a row, a
    start time, a profile or an onboard record that cannot be used is no evidence; a newest matching onboarding that was refused
    fails; two distinct repos that qualify pass; anything less is no evidence naming what each repo lacks."""
    rows = record["asks"]
    if bad := next((row for row in rows if not _row_ok(row)), None):
        return "no evidence", f"ask {bad['id']} names no repo, contract and merge result: the run was made before they were recorded"
    names = sorted({row["repo"] for row in rows})
    profiles = {}
    for name in names:
        try:
            profiles[name] = contract(project_named(name, root / "repos").profile)
        except ProfileError as error:
            profiles[name] = str(error)
    onboards = read_evidence(root, "any-repo")
    now = datetime.now(UTC)  # after every read, so a record published just before it is never later than now
    if (started := parse_time(record.get("started"))) is None or started > now:
        return "no evidence", f"the run's start time {record.get('started')!r} is not a time that has passed"
    for row in rows:
        if profiles[row["repo"]] != row["contract"]:
            return "no evidence", f"profile {row['repo']} cannot be loaded or changed since the run: run onboard and the eval again"
    parsed = [(path, _onboard(path, found, now)) for path, found in onboards]
    if invalid := next((path for path, onboard in parsed if onboard is None), None):
        return "no evidence", f"{invalid.name} is not a valid onboard record"
    return _decide(rows, started, [onboard for _, onboard in parsed if onboard])


def _decide(rows: list[dict], started: datetime, onboards: list[tuple[dict, datetime]]) -> tuple[str, str]:
    """Rules 7 to 9 over valid records, oldest first."""
    newest = {_key(found["contract"]): (found, at) for found, at in sorted(onboards, key=lambda item: item[1])}  # a tie keeps the later file
    for row in rows:
        if (found := newest.get(_key(row["contract"]))) and not found[0]["ok"]:
            return "fail", f"{row['contract']['github']} was refused at onboarding: {found[0]['problems'][0]}"
    lacks: dict[str, str | None] = {}
    for row in rows:
        identity, lack = row["contract"]["github"].casefold(), _lack(row, newest, started)
        if lack is None or identity not in lacks:  # a repo counts when any of its rows qualifies
            lacks[identity] = lack
    counted = sorted(name for name, lack in lacks.items() if lack is None)
    if len(counted) >= NEEDED:
        return "pass", f"{', '.join(counted)} each have a passed change ask whose merge completed, and were onboarded before the run"
    others = "".join(f"; {name}: {lack}" for name, lack in sorted(lacks.items()) if lack)
    return "no evidence", f"{len(counted)} of {NEEDED} distinct repos qualify ({', '.join(counted) or 'none'}){others}"
