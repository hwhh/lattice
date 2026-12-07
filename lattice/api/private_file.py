"""The owner-private file rule, shared by API startup and per-request reads."""

import os
from pathlib import Path
import stat


class PrivateFileError(ValueError):
    """Safe diagnostic naming the file's label, never its path or contents."""


def require_private_file(info: os.stat_result, label: str) -> None:
    if (
        not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
        or info.st_uid != os.geteuid() or info.st_mode & 0o077
    ):
        raise PrivateFileError(f"{label} must be an existing owner-private regular file with one link")


def read_private_file(path: Path, label: str, limit: int) -> bytes:
    """At most limit + 1 bytes, so the caller sees an oversized file. O_NONBLOCK keeps a FIFO from hanging the open."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            require_private_file(os.fstat(fd), label)
            with os.fdopen(fd, "rb", closefd=False) as file:
                return file.read(limit + 1)
        finally:
            os.close(fd)
    except OSError:
        raise PrivateFileError(f"{label} could not be read") from None
