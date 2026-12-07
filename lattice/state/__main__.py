"""Create the issue database at a path, or upgrade an older one in place."""

import argparse
from contextlib import closing
import os
import sqlite3
import stat

from ..auth.__main__ import private_parent
from .database import open_db


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m lattice.state", allow_abbrev=False)
    parser.add_argument("path", help="issue database file in an owner-private directory")
    args = parser.parse_args()

    try:
        path = private_parent(args.path)
        try:
            info = path.lstat()
        except FileNotFoundError:
            before = 0
            os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600))
        else:
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("database path must be a regular file")
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                before = db.execute("PRAGMA user_version").fetchone()[0]
        with closing(open_db(path)) as db:
            after = db.execute("PRAGMA user_version").fetchone()[0]
    except (ValueError, OSError, sqlite3.Error) as error:
        parser.error(str(error))
    print(f"before {before}\nafter {after}")


if __name__ == "__main__":
    main()
