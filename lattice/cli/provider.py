"""`provider`: list which providers the worker may use, turn one on or off, as Settings -> Models does, or `check` them."""

import argparse

from lattice.cli.host import Refused, check_root, load_host, session_runner
from lattice.cli.worker import SLOT, _controller
from lattice.localqueue.queue import LOCAL_AGENT, ONE_SLOT_EACH, LocalQueue
from lattice.runner.check import configured, run_check
from lattice.state.executors import PROVIDERS
from lattice.state.queue import DEFAULT_REPO, DispatchConfig, QueueScope
from lattice.worker.control import locked_state

SWITCHES = {"on": True, "off": False}


def check(root, name: str | None) -> int:
    """Real CLIs, one record each under `<root>/check`; the worker's slot lock, so it never runs beside a worker."""
    if name is not None and name not in PROVIDERS:
        raise Refused(f"provider check: unknown {name!r}; one of {', '.join(PROVIDERS)}")
    host = load_host(root)
    runner = session_runner(root, host, (), _controller(root, host))
    found = configured(runner)
    if name is not None and name not in found:
        raise Refused(f"provider check: {name!r} has no executable in host.json")
    if not found:
        raise Refused("provider check: no CLI configured")
    failed = False
    with locked_state(root, SLOT):
        for provider in [name] if name else found:
            version = run_check(runner, provider, found[provider])
            print(f"{provider} at {found[provider]}: {version or '--version failed'}")
            if not version:
                failed = True
    return int(failed)


def provider(args: argparse.Namespace) -> int | None:
    root = check_root(args.root)
    if args.name == "check":
        return check(root, args.state)
    database = root / "db" / "lattice.sqlite"
    if not database.is_file():
        raise Refused("--root: no database here; run init first")
    queue = LocalQueue(database, DispatchConfig(ONE_SLOT_EACH, {}, None), QueueScope(LOCAL_AGENT, DEFAULT_REPO))
    if args.name is None:
        for row in queue.executors():
            print(row["provider"], "on" if row["enabled"] else "paused")
        return
    if args.name not in PROVIDERS:
        raise Refused(f"provider: unknown {args.name!r}; one of {', '.join(PROVIDERS)}")
    if args.state not in SWITCHES:
        raise Refused("provider: say on or off")
    queue.switch_provider(args.name, SWITCHES[args.state])
    print(f"{args.name} -> {args.state}")
