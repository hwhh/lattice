"""Provision the first owner from a trusted local operator session."""

import argparse
import os
from pathlib import Path
import re
import sqlite3
import stat

from .store import AuthStore, AuthStoreRejected


def github_id(value: str) -> int:
    if re.fullmatch(r"[1-9][0-9]{0,18}", value) and (number := int(value)) < 2**63:
        return number
    raise argparse.ArgumentTypeError("expected a canonical positive decimal GitHub ID below 2^63")


def private_parent(value: str) -> Path:
    """Return the resolved file path under a parent directory private to the effective user."""
    folder, name = os.path.split(value)
    if name in ("", ".", ".."):
        raise ValueError("expected a database file path")

    parent = Path(folder)
    info = parent.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("database parent must be a private directory owned by the effective user")
    return parent.resolve(strict=True) / name


def new_database(value: str) -> Path:
    path = private_parent(value)
    try:
        path.lstat()
    except FileNotFoundError:
        return path
    raise ValueError("database path already exists")


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m lattice.auth", allow_abbrev=False)
    commands = parser.add_subparsers(required=True)
    bootstrap = commands.add_parser(
        "bootstrap-owner", allow_abbrev=False,
        description="Provision the first owner in a new database. Choose a trusted, stable local path.",
    )
    bootstrap.add_argument("--db", required=True, help="new file in an owner-private directory")
    bootstrap.add_argument("--github-id", required=True, type=github_id, help="canonical decimal GitHub ID")
    args = parser.parse_args()

    try:
        path = new_database(args.db)
        owner = AuthStore(path).bootstrap_owner(args.github_id)
    except (ValueError, OSError, sqlite3.Error, AuthStoreRejected) as error:
        bootstrap.error(str(error))
    if owner is None:
        bootstrap.error("database path already exists")


if __name__ == "__main__":
    main()
