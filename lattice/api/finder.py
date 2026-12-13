"""Browse the folders inside the owner's home folder, one level at a time, to find one to open. A path is only ever in a request body."""

import os
from pathlib import Path

from ..cli.host import hidden_paths, within
from ..state.errors import invalid_request
from ..worker.profile import FOLDER_PATH
from .folders import host_of, located, private_to, refused

PAGE = 500


def order(name: str) -> tuple[str, str]:
    """Names sort ignoring case, then by exact name, so the order is total and `after` continues it."""
    return name.casefold(), name


def finder_input(value: object) -> tuple[str | None, str | None]:
    """`{path, after?}`: an absolute path or null for the home folder, and the name a longer list continues after."""
    if not isinstance(value, dict) or not {"path"} <= value.keys() <= {"path", "after"}:
        raise invalid_request("Expected path, and optionally after")
    path, after = value["path"], value.get("after")
    if path is not None and not (isinstance(path, str) and FOLDER_PATH.fullmatch(path)):
        raise invalid_request("Folder path must be an absolute path with no control character, or null")
    if after is not None and not isinstance(after, str):
        raise invalid_request("after must be a folder name")
    return path, after


def browse(root: Path, path: str | None, after: str | None) -> dict:
    """The folder at `path` (home when null), its parent, and up to PAGE of its sub-folders' names sorted after `after`. Only a real path
    inside home is browsed: a link, `..` or another spelling would name a folder the dialog did not list. Private folders are not listed."""
    home = Path(located(str(Path.home())))
    folder = home if path is None else Path(located(path))
    if str(folder) != (path or str(home)) or not within(folder, home):
        raise refused(f"{path} is not a folder inside your home folder")
    hiding = hidden_paths(root, host_of(root))
    if private_to(hiding, folder):
        raise refused(f"{folder} is private to Lattice or holds credentials")
    barred = {(seen.st_dev, seen.st_ino) for seen in (private.stat() for private in hiding.dirs if private.exists())}

    def listed(entry: os.DirEntry) -> bool:
        if entry.name.startswith(".") or not FOLDER_PATH.fullmatch(f"/{entry.name}") or not entry.is_dir(follow_symlinks=False):
            return False
        try:
            seen = entry.stat(follow_symlinks=False)
        except FileNotFoundError:  # gone since the scan began
            return False
        return (seen.st_dev, seen.st_ino) not in barred

    try:
        with os.scandir(folder) as entries:
            names = sorted((entry.name for entry in entries if listed(entry)), key=order)
    except OSError as error:
        raise refused(f"{folder} cannot be read: {error.strerror}") from None
    rest = [name for name in names if after is None or order(name) > order(after)]
    return {"path": str(folder), "parent": None if folder == home else str(folder.parent), "folders": rest[:PAGE], "after": rest[PAGE - 1] if len(rest) > PAGE else None}
