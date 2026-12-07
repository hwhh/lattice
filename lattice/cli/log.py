"""The log command: prints each decision the controller made for the owner, oldest first. `log --replay` re-derives each
verdict from its logged raw output and exits 1 when any differs from the logged one. It takes no lock and writes nothing."""

import argparse

from lattice.cli.host import check_root
from lattice.cli.printable import printable_line
from lattice.team.decide import replays
from lattice.team.log import records


def _ask_line(record: dict) -> str:
    asked = record.get("question", "(none)")
    outcome = record["answer"] if "answer" in record else f"blocked: {record['blocked']}"
    return printable_line(f"{record['id']} {record['at']} ask {asked} -> {outcome}")


def _line(record: dict) -> str:
    if record["kind"] == "ask":
        return _ask_line(record)
    decided = record["verdict"]
    text = f"{record['id']} {record['at']} {record['question']} -> {decided['option']} ({decided['confidence']})"
    return printable_line(text + (f" refused: {decided['refused']}" if decided["refused"] else ""))


def _log(args: argparse.Namespace) -> int:
    found = records(check_root(args.root))
    if not args.replay:
        for record in found:
            print(_line(record))
        return 0
    decides = [record for record in found if record["kind"] == "decide"]
    differ = [record["id"] for record in decides if not replays(record)]
    for identifier in differ:
        print(f"differs {identifier}")
    print(f"replayed {len(decides)}, {len(differ)} differ")
    return 1 if differ else 0


def add_log(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    log = commands.add_parser("log", allow_abbrev=False)
    log.add_argument("--replay", action="store_true", help="re-derive each verdict from its logged output; exit 1 if any differs")
    log.set_defaults(run=_log)
