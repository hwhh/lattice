"""Prove `python -m lattice gate` counts a multi ask's pass for `graph` only when the ask was split.

A private root holds three multi ask files, a thresholds file and a crafted eval record in which every ask passed but two were
not split (scope sent each to one build, so no graph was measured). Through the real command: `graph` counts one of three and
has no evidence, while `measured` counts all three; a row with no `split` key (written before the key) counts as split."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from http_oracle import require

from lattice.eval.asks import read_asks

IDS = ("m1", "m2", "m3")


def private(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))
    path.chmod(0o600)


def gate(root, name):
    result = subprocess.run([sys.executable, "-I", "-B", "-m", "lattice", "--root", str(root), "gate", name], capture_output=True, text=True,
                            env={"PATH": os.defpath}, timeout=60)
    return result.returncode, result.stdout


def record(root, started, digest, splits):
    """A finished run where every ask passed; `splits` is each ask's `split` value, or None for a row without the key."""
    rows = [{"id": id_, "kind": "multi", "planted": id_ == "m1", "verdict": "pass", **({} if split is None else {"split": split})}
            for id_, split in zip(IDS, splits, strict=True)]
    private(root / "eval/runs" / f"{started}.json", {"started": started, "stop": 0, "asksSha256": digest, "asks": rows})


def main(directory):
    root = Path(directory).resolve() / "root"
    root.mkdir(mode=0o700)
    for id_ in IDS:
        private(root / f"eval/asks/{id_}.json", {"id": id_, "kind": "multi", "repo": "lattice", "text": "t", "acceptance": "true", "plantedDefect": id_ == "m1"})
    private(root / "eval/thresholds.json", {"graph": 2, "measured": 3})
    digest = read_asks(root)[1]

    record(root, "20260101T000000.000000Z", digest, (True, False, False))
    code, out = gate(root, "graph")
    require(code == 3 and out.startswith("graph: no evidence (1 of 3 asks passed, 0 failed, 2 without a result; threshold 2)"), f"graph: {code} {out!r}")
    code, out = gate(root, "measured")
    require(code == 0 and out.startswith("measured: pass (3 of 3 asks passed"), f"measured: {code} {out!r}")

    record(root, "20260101T000001.000000Z", digest, (True, None, False))  # a newer record: the row with no key counts as split
    code, out = gate(root, "graph")
    require(code == 0 and out.startswith("graph: pass (2 of 3 asks passed, 0 failed, 1 without a result; threshold 2)"), f"no split key: {code} {out!r}")
    print("PASS graph counts a multi ask's pass only when it was split (1 of 3, no evidence), measured counts all three, "
          "and a row with no split key counts as split")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-gate-graph-") as directory:
        main(directory)
