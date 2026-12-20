"""The file rule: which files an issue declares, and whether two declarations overlap."""

from collections.abc import Collection
import json
import posixpath
import unicodedata

# The stages whose claims the rule keeps apart.
RULED_STAGES = ("build", "verify", "merge")
# The most entries a declaration may have; `overlaps` is quadratic in them, and it runs inside the queue's write lock.
MAX_ENTRIES = 200
# Only the controller can reserve the whole repo, when an exact diff would exceed the count or byte limit.
WHOLE_REPO = "."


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


def snapshot(files: frozenset[str] | None, changed: frozenset[str] = frozenset()) -> str | None:
    """A new claim replaces only the declaration, an accepted build replaces only the edits."""
    if not changed:
        return None if not files else json.dumps(sorted(files))
    return json.dumps({"declared": sorted(files or ()), "changed": sorted(changed)})


def stored_files(snapshot: str | None) -> tuple[frozenset[str], frozenset[str]]:
    """A declaration alone is a list (or NULL when undeclared)."""
    paths = json.loads(snapshot) if snapshot else []
    if isinstance(paths, dict):
        return frozenset(paths["declared"]), frozenset(paths["changed"])
    return frozenset(paths), frozenset()


def built_snapshot(files: str | None, result: object) -> str | None:
    """Add the controller's diff to the declaration frozen when the build was claimed."""
    changed = result.get("changedFiles") if isinstance(result, dict) else None
    if not isinstance(changed, list) or len(changed) > MAX_ENTRIES or not all(isinstance(path, str) for path in changed):
        return files
    return snapshot(stored_files(files)[0], frozenset(changed))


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
    if not a or not b:
        return False
    if WHOLE_REPO in a or WHOLE_REPO in b:
        return True
    a, b = {_caseless(path) for path in a}, {_caseless(path) for path in b}
    return any(_within(x, y) or _within(y, x) for x in a for y in b)
