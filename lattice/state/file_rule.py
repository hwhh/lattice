"""The file rule: which files an issue declares, and whether two declarations overlap."""

from collections.abc import Collection
import json
import posixpath
import unicodedata

# The stages whose claims the rule keeps apart.
RULED_STAGES = ("build", "verify", "merge")
# The most entries a declaration may have; `overlaps` is quadratic in them, and it runs inside the queue's write lock.
MAX_ENTRIES = 200


def declared_files(description: str) -> frozenset[str] | None:
    """The normalised repo paths a description's `files` list declares. None, which overlaps nothing, for a missing or
    non-list `files`, for more than MAX_ENTRIES entries, and for a path that is empty, not printable, absolute, the repo root or
    outside it."""
    try:
        block = json.loads(description)
    except (ValueError, RecursionError):
        return None
    files = block.get("files") if isinstance(block, dict) else None
    if not isinstance(files, list) or not files or len(files) > MAX_ENTRIES:
        return None
    if not all(isinstance(path, str) and path and path.isprintable() for path in files):
        return None
    paths = {posixpath.normpath(path) for path in files}
    if any(path in (".", "..") or path.startswith(("/", "../")) for path in paths):
        return None
    return frozenset(paths)


def snapshot(files: frozenset[str] | None) -> str | None:
    """What `claims.files` stores: the sorted paths as JSON, NULL for undeclared."""
    return None if files is None else json.dumps(sorted(files))


def stored_files(snapshot: str | None) -> frozenset[str] | None:
    return None if snapshot is None else frozenset(json.loads(snapshot))


def _within(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder + "/")


def _caseless(path: str) -> str:
    """The canonical caseless form: NFD, casefold, NFD again (casefolding can leave a string unnormalised)."""
    decomposed = unicodedata.normalize("NFD", path)
    return unicodedata.normalize("NFD", decomposed.casefold())


def overlaps(a: Collection[str] | None, b: Collection[str] | None) -> bool:
    """Whether two declarations share a path, or one names a folder holding the other's file, ignoring case and Unicode
    canonical equivalence (two spellings can be one file on a case-insensitive or normalising filesystem). None overlaps
    nothing: an issue that declares no files would otherwise hold off every other change in its repo. A clash is caught before
    the later change lands, since a change merges only on the base it was checked on: a moved base is merged in and checked again,
    and a conflict sends the change back to build."""
    if a is None or b is None:
        return False
    a, b = {_caseless(path) for path in a}, {_caseless(path) for path in b}
    return any(_within(x, y) or _within(y, x) for x in a for y in b)
