"""Copy the files of a folder that has no git, for the controller to commit. The limits hold while it reads, no link is followed and no
special file opened, and what may be private is left out by its name or because it is a path no session may read."""

from collections.abc import Iterable
from dataclasses import dataclass
import fnmatch
import os
from pathlib import Path
import re
import stat

MAX_FILES, MAX_BYTES, MAX_ENTRIES = 20_000, 200_000_000, 100_000
_CHUNK = 1 << 20
# Names in lower case, matched whatever the case on disk: of a file or a folder, and of a folder alone.
_PRIVATE = re.compile("|".join(map(fnmatch.translate, (
    ".git", ".hg", ".svn",
    ".env*", "*.env", ".netrc", "_netrc", ".npmrc", ".pypirc", ".pgpass", ".my.cnf", ".htpasswd", ".git-credentials", ".vault-token",
    ".ssh", ".aws", ".azure", ".gnupg", ".kube", ".docker", ".codex", ".password-store",
    "*.pem", "*.key", "*.p8", "*.p12", "*.pfx", "*.ppk", "*.jks", "*.keystore", "*.kdbx", "*.keychain*", "*.tfstate*",
    "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*", "credentials", "credentials.*", "secrets", "secrets.*", "client_secret*.json", "service-account*.json",
))))
_BUILT = {"node_modules", "bower_components", "venv", ".venv", "__pycache__", ".tox", ".gradle", ".next", ".cache", "target", "build", "dist"}


class SnapshotError(RuntimeError):
    """The folder cannot be copied, or not within the limits."""


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def identities(paths: Iterable[Path]) -> set[tuple[int, int]]:
    """What each path is on disk, which another name or a link to it shares."""
    found = set()
    for path in paths:
        try:
            found.add(_identity(path.stat()))
        except (FileNotFoundError, NotADirectoryError):  # not on this Mac; any other failure leaves it unprotected, so it is raised
            continue
    return found


def within(path: Path, protected: set[tuple[int, int]]) -> bool:
    """Whether the place `path` leads to, links followed, is one of `protected` or inside one."""
    place = path.resolve()
    return any(_identity(step.stat()) in protected for step in (place, *place.parents))


def _elsewhere(entry: os.DirEntry[str]) -> bool:
    """Whether macOS keeps only the name here, as of a file in iCloud: to read it waits for a download, while every other folder waits for this."""
    try:
        info = entry.stat(follow_symlinks=False)
    except FileNotFoundError:  # gone since it was listed: what opens it says so
        return False
    return bool(getattr(info, "st_flags", 0) & stat.SF_DATALESS)


@dataclass
class _Copy:
    protected: set[tuple[int, int]]
    entries: int = 0
    files: int = 0
    size: int = 0

    def _listed(self, folder: int) -> list[os.DirEntry[str]]:
        found = []
        with os.scandir(folder) as entries:
            for entry in entries:
                self.entries += 1
                if self.entries > MAX_ENTRIES:
                    raise SnapshotError(f"it holds more than {MAX_ENTRIES:,} files and folders, too many to copy")
                found.append(entry)
        return found

    def folder(self, name: str | Path, target: Path, parent: int | None = None) -> None:
        source = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        try:
            if _identity(os.fstat(source)) in self.protected:
                return
            for entry in self._listed(source):
                key, is_folder = entry.name.casefold(), entry.is_dir(follow_symlinks=False)
                if _PRIVATE.match(key) or (is_folder and key in _BUILT) or _elsewhere(entry):
                    continue
                if is_folder:
                    self.folder(entry.name, target / entry.name, source)
                elif entry.is_file(follow_symlinks=False):
                    self.file(entry.name, target / entry.name, source)
        finally:
            os.close(source)

    def file(self, name: str, target: Path, parent: int) -> None:
        try:  # not blocking: a FIFO can take the file's place after it was listed
            opened = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        except FileNotFoundError:  # a program's temporary file, gone since it was listed
            return
        try:
            info = os.fstat(opened)
            if not stat.S_ISREG(info.st_mode) or _identity(info) in self.protected:
                return
            self.files += 1
            if self.files > MAX_FILES:
                raise SnapshotError(f"it holds more than {MAX_FILES:,} files, too many to copy")
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as copy:
                while chunk := os.read(opened, _CHUNK):
                    self.size += len(chunk)
                    if self.size > MAX_BYTES:
                        raise SnapshotError(f"it holds more than {MAX_BYTES // 1_000_000} MB, too much to copy")
                    copy.write(chunk)
        finally:
            os.close(opened)


def copy_folder(folder: Path, target: Path, protected: set[tuple[int, int]]) -> None:
    """Copy the folder's regular files to `target`, but none in `protected`."""
    try:
        _Copy(protected).folder(folder, target)
    except OSError as error:  # named without the folders around it: an ask's readers are told no path
        raise SnapshotError(f"{os.path.basename(error.filename or folder)!r} cannot be copied: {error.strerror}") from error
    except RecursionError:
        raise SnapshotError("its folders are nested too deep to copy") from None
