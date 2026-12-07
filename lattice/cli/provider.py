"""`provider`: list which providers the worker may use, turn one on or off, as Settings -> Models does, or `check` them."""

import argparse
import asyncio
from contextlib import closing
from datetime import UTC, datetime

from lattice.cli.host import Refused, check_root, load_host, session_runner
from lattice.cli.worker import SLOT, _controller
from lattice.runner.check import FAIL, configured, render, run_check
from lattice.state.database import open_db
from lattice.state.executors import PROVIDERS, list_executors, set_executor_tier
from lattice.state.workflow import Context, write
from lattice.worker.control import locked_state
from lattice.worker.skills import PinError, require_pinned_skills

SWITCHES = {"on": True, "off": False}


def check(root, name: str | None) -> int:
    """Real CLIs, one record each under `<root>/check`; the worker's slot lock, so it never runs beside a worker."""
    if name is not None and name not in PROVIDERS:
        raise Refused(f"provider check: unknown {name!r}; one of {', '.join(PROVIDERS)}")
    try:
        require_pinned_skills()
    except PinError as error:
        raise Refused(f"the pinned skills: {error}") from None
    host = load_host(root)
    controller = _controller(root, host)
    runner = session_runner(root, host, (), controller)
    if name is not None and name not in configured(runner):
        raise Refused(f"provider check: {name!r} has no executable in host.json")
    with locked_state(root, SLOT) as state:
        controller.home.mkdir(mode=0o700, exist_ok=True)
        records = asyncio.run(run_check(root, state, runner, controller, [name] if name else list(PROVIDERS)))
    for record in records:
        print("\n".join(render(record)))
    return int(any(level["verdict"] == FAIL for record in records for level in record["levels"].values()))


def provider(args: argparse.Namespace) -> int | None:
    root = check_root(args.root)
    if args.name == "check":
        return check(root, args.state)
    database = root / "db" / "lattice.sqlite"
    if not database.is_file():
        raise Refused("--root: no database here; run init first")
    if args.name is None:
        with closing(open_db(database)) as db:
            for row in list_executors(db):
                print(row["provider"], "on" if row["enabled"] else "paused")
        return
    if args.name not in PROVIDERS:
        raise Refused(f"provider: unknown {args.name!r}; one of {', '.join(PROVIDERS)}")
    if args.state not in SWITCHES:
        raise Refused("provider: say on or off")
    with closing(open_db(database)) as db:
        write(Context(db, lambda: datetime.now(UTC), "owner"),
              lambda tx: set_executor_tier(tx, args.name, None, None, None, SWITCHES[args.state]))
    print(f"{args.name} -> {args.state}")
