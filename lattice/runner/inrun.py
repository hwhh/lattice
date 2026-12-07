"""The owner's reads and writes below a run directory. An agent can write anywhere in its run and plant a link where the owner
will write or read next, so every path is walked through descriptors, each component opened without following a link:
a link where a real directory or file is expected is a refusal, never followed. `base` (the run directory, which only the owner
can create) is the one path trusted as given."""

from collections.abc import Generator
from contextlib import contextmanager
import errno
import os
from pathlib import Path
import shutil
import stat

_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_LINKED = (errno.ELOOP, errno.ENOTDIR)
_TAKEN = (*_LINKED, errno.EEXIST, errno.EISDIR)
_DENIED = (errno.EACCES, errno.EPERM)


class InRunError(OSError):
    """A path below a run holds a link, or another kind of entry, where the owner needs a real directory or file."""


def _refuse(error: OSError, path: Path) -> InRunError:
    return InRunError(error.errno, f"{path.name}: a link or another entry is where a real one is expected")


def _open(name: str, parent: int, *, make: bool, mode: int) -> int:
    try:
        return os.open(name, _DIRECTORY, dir_fd=parent)
    except FileNotFoundError:
        if not make:
            raise
    os.mkdir(name, mode, dir_fd=parent)
    return os.open(name, _DIRECTORY, dir_fd=parent)


@contextmanager
def _walk(base: Path, parts: tuple[str, ...], *, make: bool, mode: int) -> Generator[int]:
    fds: list[int] = []
    try:
        fds.append(os.open(base, _DIRECTORY))
        for part in parts:
            fds.append(_open(part, fds[-1], make=make, mode=mode))
        yield fds[-1]
    except OSError as error:
        if error.errno in _LINKED:
            raise _refuse(error, base / Path(*parts)) from error
        if error.errno in _DENIED:  # a session stripped its own permissions: this run's failure, like a link
            raise InRunError(error.errno, f"{(base / Path(*parts)).name}: the owner cannot open it") from error
        raise
    finally:
        for fd in reversed(fds):
            os.close(fd)


def _parts(base: Path, path: Path) -> tuple[str, ...]:
    parts = path.relative_to(base).parts
    if not parts or ".." in parts:
        raise InRunError(errno.EINVAL, f"{path}: not a path below {base}")
    return parts


def make_dir(base: Path, path: Path, mode: int = 0o700) -> None:
    """`path` below `base` as a real directory of this mode, with every missing parent made (an existing one is kept and given the mode)."""
    with _walk(base, _parts(base, path), make=True, mode=mode) as fd:
        os.fchmod(fd, mode)


def write_file(base: Path, path: Path, data: bytes, mode: int = 0o600) -> None:
    """`path` below `base` as a new file holding `data`: what is there (a link included) is unlinked first, never written through."""
    *parents, name = _parts(base, path)
    with _walk(base, tuple(parents), make=True, mode=0o700) as fd:
        try:
            os.unlink(name, dir_fd=fd)
        except FileNotFoundError:
            pass
        except OSError as error:  # a directory is not replaced
            raise _refuse(error, path) from error
        try:
            file = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode, dir_fd=fd)
        except OSError as error:
            raise (_refuse(error, path) if error.errno in _TAKEN else error) from error
        with os.fdopen(file, "wb") as out:
            out.write(data)
            os.fchmod(out.fileno(), mode)


def make_link(base: Path, path: Path, target: Path) -> None:
    """`path` below `base` as a link to `target`, replacing what is there (a link or file; never a directory's contents)."""
    *parents, name = _parts(base, path)
    with _walk(base, tuple(parents), make=True, mode=0o700) as fd:
        try:
            os.unlink(name, dir_fd=fd)
        except FileNotFoundError:
            pass
        except OSError as error:
            raise _refuse(error, path) from error
        os.symlink(target, name, dir_fd=fd)


def remove(base: Path, path: Path) -> None:
    """`path` below `base` removed (a directory with its contents; nothing if it is not there), through its parent's descriptor: a link on the way is refused, a link at `path` is only unlinked."""
    *parents, name = _parts(base, path)
    try:
        with _walk(base, tuple(parents), make=False, mode=0o700) as fd:
            if stat.S_ISDIR(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                shutil.rmtree(name, dir_fd=fd)
            else:
                os.unlink(name, dir_fd=fd)
    except FileNotFoundError:  # a parent or the path is not there: nothing to remove
        pass


@contextmanager
def open_dir(base: Path, path: Path) -> Generator[int]:
    """A descriptor of the existing directory `path` below `base`, reached without following a link: one on the way is refused."""
    with _walk(base, _parts(base, path), make=False, mode=0o700) as fd:
        yield fd


def read_file(base: Path, path: Path, limit: int = 1 << 20) -> bytes:
    """The bytes of the regular file `path` below `base`, at most `limit` of them; a link anywhere on the path is refused."""
    *parents, name = _parts(base, path)
    with _walk(base, tuple(parents), make=False, mode=0o700) as fd:
        try:
            file = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        except OSError as error:
            raise (_refuse(error, path) if error.errno in _TAKEN else error) from error
        with os.fdopen(file, "rb") as source:
            if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                raise InRunError(errno.EINVAL, f"{path.name}: not a regular file")
            return source.read(limit)
