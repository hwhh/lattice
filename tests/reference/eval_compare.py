"""Run the real read-only eval comparison against selected private records with equal pass totals."""

import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from http_oracle import require

from lattice.eval.asks import Ask
from lattice.eval.record import new_record, write_record

BASELINE = "20260101T000000.000000Z"
CANDIDATE = "20260101T000001.000000Z"
UNFINISHED = "20260101T000002.000000Z"
ASKS = [Ask(name, "question", "fixture", "question", "false", False)
        for name in ("bad-cite", "good-cite", "unavailable", "available")]
CONTRACT = {"fixture": {"github": "owner/fixture", "baseBranch": "main", "gateCheck": "ci", "reviewerCheck": "review"}}
COMMIT = "a" * 40


def record(started, outcomes):
    measured = new_record(ASKS, "b" * 64, CONTRACT)
    measured["started"] = started
    for row, verdict in zip(measured["asks"], outcomes, strict=True):
        row.update(verdict=verdict, fixtureCommit=COMMIT)
    return measured


def compare(root, baseline=BASELINE, candidate=CANDIDATE):
    return subprocess.run([sys.executable, "-I", "-B", "-m", "lattice", "--root", str(root), "eval", "compare", baseline, candidate],
                          capture_output=True, text=True, env={"PATH": os.defpath}, timeout=60)


def refused(result, detail):
    require(result.returncode == 2 and not result.stdout and detail in result.stderr,
            f"expected refusal mentioning {detail!r}: {result.returncode} {result.stdout!r} {result.stderr!r}")


def main(directory):
    root = Path(directory).resolve() / "root"
    root.mkdir(mode=0o700)
    baseline = record(BASELINE, ("pass", "fail (acceptance exit 1)", "pass", "no evidence (private signal)"))
    candidate = record(CANDIDATE, ("fail (acceptance exit 1)", "pass", "no evidence (private signal)", "pass"))
    candidate["asks"].reverse()
    baseline_path = write_record(root, baseline)
    candidate_path = write_record(root, candidate)
    unfinished = write_record(root, record(UNFINISHED, (None,) * len(ASKS)))
    snapshots = {path: path.read_bytes() for path in (baseline_path, candidate_path, unfinished)}

    result = compare(root, baseline=baseline_path.name)
    require(result.returncode == 0, f"comparison failed: {result.returncode} {result.stderr!r}")
    for line in ("passed: 2/4 -> 2/4", "bad-cite: pass -> fail (regression)", "good-cite: fail -> pass (improvement)",
                 "unavailable: pass -> no evidence", "available: no evidence -> pass"):
        require(line in result.stdout.splitlines(), f"missing {line!r} in {result.stdout!r}")
    require("private signal" not in result.stdout, "comparison printed a private verdict reason")
    require(all(path.read_bytes() == data for path, data in snapshots.items()) and list(root.iterdir()) == [root / "eval"],
            "comparison changed the private root")

    refused(compare(root, candidate=UNFINISHED), "completed verdict")
    refused(compare(root, candidate=str(candidate_path)), "run ID")
    write_record(root, {**candidate, "asksSha256": "c" * 64})
    refused(compare(root), "digest")
    ask = candidate["asks"][0]
    ask["fixtureCommit"] = "d" * 40
    write_record(root, candidate)
    refused(compare(root), "fixture commits differ")
    del ask["fixtureCommit"]
    write_record(root, candidate)
    refused(compare(root), "missing or invalid fixture commit")
    print("PASS eval compare finds offsetting case changes, separates no evidence, and refuses unfinished or incompatible records")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-eval-compare-") as directory:
        main(directory)
