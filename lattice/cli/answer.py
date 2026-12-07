"""`answer`: the owner's one text answers an issue's park and puts the issue back in the queue. `redirect`: the owner's direction
answers it and sends the unmerged leaf back to planning. `decisions` lists the parks by priority; `dismiss` cancels a parked issue."""

import argparse
from datetime import UTC, datetime
from pathlib import Path

from lattice.cli.host import Refused, check_root
from lattice.cli.printable import printable_line
from lattice.eval.evidence import TIME_FORMAT, write_evidence
from lattice.localqueue.queue import LOCAL_AGENT, ONE_SLOT_EACH, LocalQueue
from lattice.state.queue import DEFAULT_REPO, DispatchConfig, QueueScope


def _queue(args: argparse.Namespace) -> tuple[Path, LocalQueue]:
    root = check_root(args.root)
    database = root / "db" / "lattice.sqlite"
    if not database.is_file():
        raise Refused("--root: no database here; run init first")
    return root, LocalQueue(database, DispatchConfig(ONE_SLOT_EACH, {}, None), QueueScope(LOCAL_AGENT, DEFAULT_REPO))


def answer(args: argparse.Namespace) -> None:
    root, queue = _queue(args)
    if receipt := queue.answer(args.identifier, args.text):
        identifier = receipt["identifier"]
        time = datetime.now(UTC).strftime(TIME_FORMAT)
        write_evidence(root, "parks", f"answer-{identifier}-{time}", {"issue": identifier, "time": time})
        print(f"answered {identifier} -> {printable_line(receipt['status'])} at {printable_line(receipt['stage'] or 'none')}")
        if "filed" in receipt:
            print(f"filed {printable_line(receipt['filed'])}")


def redirect(args: argparse.Namespace) -> None:
    root, queue = _queue(args)
    issue = queue.redirect(args.identifier, args.text)
    identifier = issue["identifier"]
    time = datetime.now(UTC).strftime(TIME_FORMAT)
    write_evidence(root, "parks", f"redirect-{identifier}-{time}", {"issue": identifier, "time": time})
    print(f"redirected {identifier} -> {printable_line(issue['status'])} at {printable_line(issue['stage'] or 'none')}")


def decisions(args: argparse.Namespace) -> None:
    _, queue = _queue(args)
    rows = queue.decisions()
    for row in rows:
        print(" ".join(printable_line(str(row[key])) for key in ("priority", "identifier", "stage", "decision", "why")))
    if not rows:
        print("no decisions")


def dismiss(args: argparse.Namespace) -> None:
    _, queue = _queue(args)
    print(f"dismissed {printable_line(queue.dismiss(args.identifier))} -> canceled")
