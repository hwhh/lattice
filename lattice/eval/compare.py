"""Compare two explicitly selected eval records against the same measured inputs."""

from collections.abc import Iterable
from pathlib import Path
import re
from typing import NamedTuple

from lattice.eval.asks import ASK_ID, KINDS
from lattice.eval.evidence import parse_time
from lattice.eval.record import read_record, word
from lattice.runner.session import RUNS_DIR

_DIGEST = re.compile(r"[0-9a-f]{64}")
_COMMIT = re.compile(r"[0-9a-f]{40}")
_CHANGES = {("pass", "fail"): " (regression)", ("fail", "pass"): " (improvement)"}


class CompareError(ValueError):
    """The selected records do not establish a comparable measurement."""


class _Case(NamedTuple):
    context: tuple[str, bool, str]
    commit: str
    outcome: str
    row: dict


def _case(row: dict, where: str) -> _Case:
    """One ask's row. What an older record also holds (the GitHub `contract` and `merged`) says nothing about the measure and is not read."""
    kind, planted, repo = (row.get(key) for key in ("kind", "planted", "repo"))
    if kind not in KINDS or type(planted) is not bool or not isinstance(repo, str) or not ASK_ID.fullmatch(repo):
        raise CompareError(f"{where}: missing or invalid ask context")
    verdict = row.get("verdict")
    if not isinstance(verdict, str) or word(verdict) not in ("pass", "fail", "no evidence"):
        raise CompareError(f"{where}: missing or invalid completed verdict")
    commit = row.get("fixtureCommit")
    if not isinstance(commit, str) or not _COMMIT.fullmatch(commit):
        raise CompareError(f"{where}: missing or invalid fixture commit, run the eval again")
    return _Case((kind, planted, repo), commit, word(verdict), row)


def _cases(rows: list, label: str) -> dict[str, _Case]:
    cases = {}
    for row in rows:
        ask_id = row.get("id") if isinstance(row, dict) else None
        if not isinstance(ask_id, str) or not ASK_ID.fullmatch(ask_id) or ask_id in cases:
            raise CompareError(f"{label}: invalid or duplicate ask ID")
        cases[ask_id] = _case(row, f"{label} ask {ask_id}")
    return cases


def _run(directory: Path, selection: str, side: str) -> tuple[str, str, dict[str, _Case]]:
    started = selection.removesuffix(".json")
    if parse_time(started) is None:
        raise CompareError(f"{side}: expected a run ID or its JSON filename under {RUNS_DIR}")
    label = f"{side} {started}"
    record = read_record(directory / f"{started}.json")
    if record is None or record.get("started") != started:
        raise CompareError(f"{label}: cannot read a private eval record with this ID")
    stop, digest, rows = (record.get(key) for key in ("stop", "asksSha256", "asks"))
    if type(stop) is not int or stop or not isinstance(rows, list) or not rows:
        raise CompareError(f"{label}: run did not finish or its record is invalid")
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        raise CompareError(f"{label}: missing or invalid ask-set digest")
    return started, digest, _cases(rows, label)


def _total(values: Iterable[object]) -> int | None:
    total = None
    for value in values:
        if type(value) is not int or not 0 <= value < 2**53:
            return None
        total = (total or 0) + value
    return total


def _tokens_per_pass(rows: list[dict], passes: int) -> str:
    """Usage already excludes cache reads from input. Charge every attempt, even for asks that failed."""
    if not passes:
        return "n/a (no passes)"
    spent = missing = 0
    for row in rows:
        usage = row.get("usage")
        if not isinstance(usage, dict) or not usage:
            return "unknown"
        for counts in usage.values():
            if not isinstance(counts, dict):
                return "unknown"
            gap = _total([counts.get("missing", 0)])
            if gap is None:
                return "unknown"
            missing += gap
            if gap and counts.keys() == {"missing"}:
                continue
            tokens = _total(counts.get(key) for key in ("input", "output", "cacheCreation"))
            if tokens is None:
                return "unknown"
            spent += tokens
    if missing and not spent:
        return f"unknown ({missing} runs without usage)"
    return f"{spent / passes:.2f}" + (f" (partial, {missing} runs without usage)" if missing else "")


def _send_backs(stages: object) -> int | None:
    if not isinstance(stages, dict):
        return None
    return _total(counts.get("sendBacks") if isinstance(counts, dict) else None for counts in stages.values())


def _metrics(cases: dict[str, _Case], passes: int) -> dict[str, str]:
    rows = [case.row for case in cases.values()]
    seconds = _total(row.get("seconds") for row in rows)
    backs = _total(_send_backs(row.get("stages")) for row in rows)
    return {
        "total ask seconds": str(seconds) if seconds is not None else "unknown",
        "recorded tokens per pass (excluding cache reads)": _tokens_per_pass(rows, passes),
        "send-backs": str(backs) if backs is not None else "unknown",
    }


def compare_runs(root: Path, baseline: str, candidate: str) -> list[str]:
    directory = root / RUNS_DIR
    if directory.parent.is_symlink() or directory.is_symlink():
        raise CompareError(f"{RUNS_DIR}: eval run directories must not be symlinks")
    before_id, before_digest, before = _run(directory, baseline, "baseline")
    after_id, after_digest, after = _run(directory, candidate, "candidate")
    if before_digest != after_digest:
        raise CompareError("ask-set digests differ")
    if before.keys() != after.keys():
        raise CompareError("ask IDs differ")
    before_passes = sum(case.outcome == "pass" for case in before.values())
    after_passes = sum(case.outcome == "pass" for case in after.values())
    lines = [f"baseline {before_id} -> candidate {after_id}",
             f"passed: {before_passes}/{len(before)} -> {after_passes}/{len(after)}"]
    for ask_id in sorted(before):
        old, new = before[ask_id], after[ask_id]
        if old.context != new.context:
            raise CompareError(f"ask {ask_id}: ask context differs")
        if old.commit != new.commit:
            raise CompareError(f"ask {ask_id}: fixture commits differ")
        transition = (old.outcome, new.outcome)
        lines.append(f"{ask_id}: {old.outcome} -> {new.outcome}{_CHANGES.get(transition, '')}")
    previous, current = _metrics(before, before_passes), _metrics(after, after_passes)
    lines.extend(f"{name}: {value} -> {current[name]}" for name, value in previous.items())
    return lines
