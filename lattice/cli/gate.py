"""The gate command: `gate [name]` prints `pass`, `fail` or `no evidence` for the owner's MVP gates, with a value and the record
read. Exit 0 pass, 1 fail, 2 refused, 3 no evidence; for the listing, 1 if any fails, else 3 if any has no evidence, else 0.
It takes no lock, opens no database and writes nothing."""

import argparse
from collections.abc import Sequence
from pathlib import Path

from lattice.cli.host import Refused, check_root
from lattice.cli.printable import printable_line
from lattice.eval.gates import GATES, ThresholdError, judge, load_thresholds
from lattice.eval.record import latest_record

EXIT = {"pass": 0, "fail": 1, "no evidence": 3}


def gate_lines(root: Path, names: Sequence[str], paths: bool = True) -> tuple[list[str], list[int]]:
    """The lines `gate` prints for the named gates and each one's exit code; without `paths` the record's path is left off and the
    root's path in a detail reads `<root>`. ThresholdError when the thresholds file is refused."""
    thresholds, found = load_thresholds(root), latest_record(root)
    lines, codes = [], []
    for name in names:
        verdict = judge(root, name, thresholds, found)
        detail = printable_line(verdict.detail if paths else verdict.detail.replace(str(root), "<root>"))  # a record's file name is one line
        lines.append(f"{name}: {verdict.word} ({detail})" + (f"  {printable_line(str(verdict.path))}" if paths and verdict.path else ""))
        codes.append(EXIT[verdict.word])
    return lines, codes


def listing(root: Path, paths: bool) -> list[str]:
    """The lines of every gate, or the one `gates: <refusal>` line when the thresholds file is refused."""
    try:
        return gate_lines(root, tuple(GATES), paths)[0]
    except ThresholdError as error:
        return [f"gates: {printable_line(str(error) if paths else str(error).replace(str(root), '<root>'))}"]


def _gate(args: argparse.Namespace) -> int:
    root = check_root(args.root)
    try:
        lines, codes = gate_lines(root, (args.name,) if args.name else tuple(GATES))
    except ThresholdError as error:
        raise Refused(str(error)) from None
    print("\n".join(lines))
    return 1 if 1 in codes else 3 if 3 in codes else 0


def add_gate(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    gate = commands.add_parser("gate", allow_abbrev=False)
    gate.add_argument("name", nargs="?", choices=tuple(GATES), help="one gate (default: all, in order)")
    gate.set_defaults(run=_gate)
