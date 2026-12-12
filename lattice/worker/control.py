"""Canonical slot ownership."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from errno import EAGAIN, EWOULDBLOCK, errorcode
import fcntl
import os
from pathlib import Path
import stat
import sys


class LockBusy(RuntimeError):
    """Another dispatcher already holds this slot."""


class LockUnavailable(RuntimeError):
    """The singleton cannot safely be opened or acquired."""


class Superseded(RuntimeError):
    """`deploy` pointed the `current` link at another environment than the one this process runs from, or a worker serving every
    profile finds `repos/` changed since it loaded."""


_watched: list[tuple[Path, list[tuple[str, int, int]], Callable[[], str | None]]] = []


def _profiles(repos: Path) -> list[tuple[str, int, int]]:
    """What the loader judges: each profile file's name, ctime and size. ctime moves with the mode and links it also checks, not only the text."""
    found = []
    for path in sorted(repos.glob("*.json")):
        try:
            info = path.stat()
        except FileNotFoundError:
            continue
        found.append((path.name, info.st_ctime_ns, info.st_size))
    return found


def watch_repos(repos: Path, problem: Callable[[], str | None]) -> None:
    """Record `repos/` as the worker is about to load it, so `require_current` sees a later change. `problem` is the loader's
    check of the changed folder: why it does not load, or None."""
    _watched[:] = [(repos, _profiles(repos), problem)]


def pin_environment() -> None:
    """Run from the environment's real directory, not through the `current` link, so a later deploy cannot change what this
    process, or the session helper it starts from `sys.executable`, imports. Same pid: launchd sees nothing."""
    prefix = Path(sys.prefix)
    real = prefix.resolve()
    if real == prefix:
        return
    pinned = real / "bin/python"  # the environment's own interpreter: the link to the base one would name no environment
    os.execv(pinned, [str(pinned), *sys.orig_argv[1:]])


def require_current() -> None:
    """Between runs only: raise when a `current` link beside this environment names another one, or when the watched `repos/` changed."""
    for repos, loaded, problem in _watched:
        seen = _profiles(repos)
        if seen == loaded:
            continue
        if reason := problem():  # a restart would exit on it and be relaunched in a loop: keep serving, and look again only when it changes
            print(f"error: {repos} changed and does not load, still serving what it loaded: {reason}", file=sys.stderr, flush=True)
            _watched[:] = [(repos, seen, problem)]
            return
        raise Superseded(f"{repos} changed")
    prefix = Path(sys.prefix)
    current = prefix.parent / "current"
    if current.is_symlink() and current.resolve() != prefix.resolve():
        raise Superseded(f"{current} names {current.resolve()}")


def _realpath(path: Path) -> Path:
    return Path(os.path.realpath(path, strict=True))


def _canonical_ancestor(path: Path) -> Path:
    try:
        return _realpath(path)
    except FileNotFoundError:
        if path.parent == path:
            raise
        return _canonical_ancestor(path.parent) / path.name


def _state_path(private_root: str | os.PathLike[str], slot: int) -> Path:
    if type(slot) is not int or not 0 <= slot <= 3:
        raise ValueError("slot must be an integer from 0 to 3")
    base = _realpath(Path(private_root)) / "state"
    try:
        base = _realpath(base)
    except FileNotFoundError:
        pass  # An absent base is created beneath the canonical private root.

    expected = base if slot == 0 else base / "slots" / str(slot)
    state = _canonical_ancestor(expected)
    if state != expected:
        raise ValueError(f"slot {slot} state {expected} resolves to {state}: it must be that path itself")
    return state


def _unavailable(path: Path, error: OSError) -> LockUnavailable:
    return LockUnavailable(f"singleton lock {path} is unavailable ({errorcode.get(error.errno, 'unknown')})")


def _acquire(fd: int, path: Path) -> None:
    try:
        info = os.fstat(fd)
    except OSError as error:
        raise _unavailable(path, error) from None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
        raise LockUnavailable(f"singleton lock {path} is not an owned regular file with one link")
    try:
        # Darwin's lockf(1) and Linux's flock(1) both use BSD flock, not POSIX lockf.
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        if error.errno in (EAGAIN, EWOULDBLOCK):
            raise LockBusy("another dispatcher instance already holds the singleton lock") from None
        raise _unavailable(path, error) from None


@contextmanager  # ty: ignore[deprecated]
def locked_state(private_root: str | os.PathLike[str], slot: int) -> Iterator[Path]:
    """Yield the canonical state directory while holding its nonblocking singleton.

    Parent directories must be trusted and owner controlled. O_NOFOLLOW protects
    the lock leaf; it cannot protect against concurrent parent renames.
    """
    state = _state_path(private_root, slot)
    os.makedirs(state, mode=0o700, parent_mode=0o700, exist_ok=True)
    lock = state / "dispatcher.lock"
    try:
        fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    except OSError as error:
        raise _unavailable(lock, error) from None
    try:
        _acquire(fd, lock)
        yield state
    finally:
        # os.open returns a non-inheritable fd. Closing, never unlinking, releases it.
        os.close(fd)
