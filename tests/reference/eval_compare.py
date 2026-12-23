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
COMMIT = "a" * 40


def record(started, outcomes):
    measured = new_record(ASKS, "b" * 64)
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


def prove_costs(root):
    before, after = [record(start, ("pass", "fail", "pass", "fail")) for start in (BASELINE, CANDIDATE)]
    for extra, run in enumerate((before, after)):
        for ask in run["asks"]:
            ask.update(seconds=10 + extra, usage={"codex": {"input": 6, "output": 10 + extra, "cacheCreation": 4, "cacheRead": 100}},
                       stages={"verify": {"sendBacks": extra}})
        write_record(root, run)
    result = compare(root)
    require(result.returncode == 0 and all(pair in result.stdout for pair in ("40 -> 44", "40.00 -> 42.00", "0 -> 4")),
            "equal verdicts hid changes in time, non-cache-read tokens including failures, or send-backs")

    before["asks"][1]["usage"]["codex"]["missing"] = 1
    after["asks"][0].update(seconds=False, stages={"verify": {"sendBacks": -1}}, usage={"codex": {"input": 1}})
    for run in (before, after):
        write_record(root, run)
    result = compare(root)
    require(result.returncode == 0 and "partial" in result.stdout and result.stdout.count("-> unknown") == 3,
            "partial or invalid counters were presented as complete")
    write_record(root, record(CANDIDATE, ("fail",) * 4))
    result = compare(root)
    require(result.returncode == 0 and "-> n/a" in result.stdout, "a run with no passes returned a cost per pass")
    print("PASS eval compare charges failed work and distinguishes partial or unusable readings from zero")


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
    prove_costs(root)


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-eval-compare-") as directory:
        main(directory)
