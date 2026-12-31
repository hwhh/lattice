"""Local folder registration for a new private root or an existing host."""

from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
import sqlite3

from lattice.cli.folders import Folders, located
from lattice.cli.host import Refused, check_root, create_host, load_host, root_lock, session_runner, within
from lattice.cli.worker import _controller
from lattice.runner.check import configured
from lattice.runner.service import AgentService
from lattice.state.database import open_db
from lattice.state.executors import PROVIDERS, set_executor_tier
from lattice.state.workflow import Context, write


def private_database(database: Path) -> None:
    database.parent.mkdir(mode=0o700, exist_ok=True)
    database.parent.chmod(0o700)
    database.touch(mode=0o600)
    database.chmod(0o600)


def _select(tx: Context, provider: str) -> None:
    for name in PROVIDERS:
        set_executor_tier(tx, name, None, None, None, name == provider)


def _register(root: Path, database: Path, folder: str, provider: str | None) -> str:
    host_file = root / "host.json"
    new = not database.exists()
    if new and not host_file.exists():
        create_host(root, provider)
    host = load_host(root)
    runner = session_runner(root, host, (), _controller(root, host))
    binaries = configured(runner)
    if provider and provider not in binaries:
        raise Refused(f"--provider: configure {provider}Bin in host.json first")
    # Only the first init can distinguish a provider's default-off setting from a deliberate pause.
    selection = provider or (next(iter(binaries)) if len(binaries) == 1 else None)
    first = selection if new else None
    enabled = (first,) if first else AgentService(runner).configured_providers("read")
    if not enabled or provider and provider not in enabled:
        raise Refused("No eligible provider. Check host.json and enable a configured CLI with 'provider NAME on'.")
    if provider and len(enabled) > 1:
        raise Refused("--provider: this host routes between several providers. Use 'provider NAME off' or omit --provider.")
    repos = root / "repos"
    repos.mkdir(mode=0o700, exist_ok=True)
    private_database(database)
    try:
        connection = open_db(database)
    except ValueError as error:  # the database is newer than this installation
        raise Refused(str(error)) from None
    with closing(connection) as db:
        ctx = Context(db, lambda: datetime.now(UTC), "owner")
        if first:
            write(ctx, lambda tx: _select(tx, first))
        opened = Folders(repos, host_file, {}, {}).open(ctx, folder)
        return opened["project"]["repo"]


def init_folder(root: Path, database: Path, path: str, provider: str | None) -> str:
    if not root.is_absolute():
        raise Refused("--root: use an absolute path outside the project")
    if not path:
        raise Refused("--folder: supply a path or use '.' for the current directory")
    folder = located(path)
    try:
        existing = next(parent for parent in (root, *root.parents) if parent.exists())
        if within(existing.resolve(), Path(folder)):
            raise Refused("--root: keep Lattice's private files outside the project")
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        check_root(str(root))
        with root_lock(root, "Another command is setting up this root"):
            return _register(root, database, folder, provider)
    except OSError as error:
        raise Refused(f"Cannot set up the private root: {error.strerror}") from None
    except sqlite3.DatabaseError as error:
        raise Refused(f"Cannot open the local queue: {error.sqlite_errorname}") from None
