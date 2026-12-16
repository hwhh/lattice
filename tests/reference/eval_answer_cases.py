"""Exercise the example acceptance commands with rendered answers and valid citations."""

import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from http_oracle import require

from lattice.cli.listing import outcome_lines
from lattice.eval.asks import load_ask
from lattice.worker.oracle import FOLLOWUP_CHARS, Checkout, Records, judge_oracle

FIXTURES = Path(__file__).parent / "fixtures" / "eval-answers"
HEAD = "a" * 40
CASES = (
    ("q-truncate-length-unit", "src/truncate.js", 5, 'return text.slice(0, max - 1) + "…";',
     (("UTF-16 code units", 0), ("Unicode code points", 1))),
    ("q-semver-build-precedence", "src/semver.js", 53, "comparePrerelease(x.prerelease, y.prerelease)",
     (("No.", 0), ("Yes.", 1))),
    ("q-semver-build-precedence", "src/semver.js", 54, ");", (("No.", 1),)),
)


def prove(directory):
    worktree = directory / "repo"
    (worktree / "src").mkdir(parents=True)
    answer_file = directory / "answer.txt"
    records = Records(lambda _: False, lambda _: False, lambda _: None, frozenset())
    checkouts = {None: Checkout(HEAD, worktree, records)}
    for ask_id, source, line, excerpt, grades in CASES:
        fixture = FIXTURES / f"{ask_id}.json"
        ask = load_ask(fixture, fixture.read_text(encoding="utf-8"))
        (worktree / source).write_text("\n" * (line - 1) + excerpt + "\n", encoding="utf-8")
        citation = f"{source}:{line}@{HEAD}"
        for answer, expected in grades:
            result = {"verdict": "answered", "findings": [],
                      "answers": [{"index": 0, "answer": answer, "evidence": [citation]}]}
            decision = judge_oracle(json.dumps(result).encode(), checkouts=checkouts, question_indexes=(0,), receipts=())
            require(decision.verdict == "answered", f"{ask_id}: fixture citation was refused")
            displayed = outcome_lines({"result": result, "state": "completed", "kind": None})
            answer_file.write_text("\n".join(displayed), encoding="utf-8")
            grade = subprocess.run(("/bin/bash", "-c", ask.acceptance), cwd=worktree, capture_output=True, timeout=10)
            require(grade.returncode == expected,
                    f"{ask_id}: {answer!r} citing {source}:{line} returned {grade.returncode}, expected {expected}")
        print(f"PASS {ask_id} grades answers citing {source}:{line} as expected")
    citation = f"src/truncate.js:5@{HEAD}"
    base = {"verdict": "answered", "findings": [], "answers": [{"index": 0, "answer": "UTF-16", "evidence": [citation]}]}
    good = judge_oracle(json.dumps({**base, "followup": "  Switch truncate() to code points.  "}).encode(),
                        checkouts=checkouts, question_indexes=(0,), receipts=())
    require(good.verdict == "answered" and good.followup == "Switch truncate() to code points.",
            f"valid followup was not preserved: {good.followup!r}")
    for bad in ("", "   ", "a\x00b", "x" * (FOLLOWUP_CHARS + 1), 5, ["Cap retries."]):
        dropped = judge_oracle(json.dumps({**base, "followup": bad}).encode(),
                               checkouts=checkouts, question_indexes=(0,), receipts=())
        require(dropped.verdict == "answered" and dropped.followup is None,
                f"invalid followup {str(bad)[:20]!r} was not dropped cleanly: {dropped!r}")
    print("PASS oracle followup is preserved when valid and dropped cleanly without failing the answer when blank, oversized, not text or containing control chars")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-eval-answer-") as directory:
        prove(Path(directory))
