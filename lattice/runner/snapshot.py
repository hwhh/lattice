"""Copy the files of a folder that has no git, for the controller to commit. The limits hold while it reads, no link is followed and no
special file opened, and what may be private is left out by its name or because it is a path no session may read."""

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
import errno
import fnmatch
import os
from pathlib import Path
import re
import stat

MAX_FILES, MAX_BYTES, MAX_ENTRIES = 20_000, 200_000_000, 100_000
MAX_DEPTH = 100  # each level holds a file open while it is read, of the 256 a macOS service may have
_FOLDER = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_CHUNK = 1 << 20
# Names in lower case, matched whatever the case on disk: of a file or a folder, and of a folder alone.
_PRIVATE = re.compile("|".join(map(fnmatch.translate, (
    ".git", ".hg", ".svn",
    ".env*", "*.env", ".netrc*", "_netrc", ".npmrc", ".pypirc", ".pgpass", ".my.cnf", ".htpasswd", ".git-credentials*", ".credentials*", ".dockercfg", ".vault-token",
    ".ssh", ".config", ".aws", ".azure", ".gnupg", ".kube", ".docker", ".codex", ".password-store",
    "*.pem", "*.key", "*.key.*", "*.p8", "*.p12", "*.pfx", "*.ppk", "*.jks", "*.keystore", "*.kdbx", "*.keychain*", "*.tfstate*",
    "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*", "credentials", "credentials.*", "secret", "secret.*", "secrets", "secrets.*", "client_secret*.json", "service-account*.json",
    ".claude.json", ".boto", ".s3cfg", ".terraformrc", ".gitconfig", ".*_history", "*.tfvars", "auth.json", "kubeconfig", "wallet.dat",
    "token", "token.json", "token.txt", "token.pickle", "tokens.json", "tokens.txt", "access_token.json", "api_key.txt", "password.txt", "passwords.*", "*firebase-adminsdk*.json",
    "service_account*.json", "serviceaccount*.json", "*credentials*.json", "*credentials*.csv", "*.gpg", "*.ovpn",
))))
_BUILT = {"node_modules", "bower_components", "venv", ".venv", "__pycache__", ".tox", ".gradle", ".next", ".cache", "target", "build", "dist"}


class SnapshotError(RuntimeError):
    """The folder cannot be copied, or not within the limits."""


def _is_repository(entries: Iterable[os.DirEntry[str]]) -> bool:
    """Whether a folder is git's own storage, as a bare repository is, also one that lost its empty `refs`: its config may hold a login, its
    objects what was deleted."""
    folders = {entry.name.casefold(): entry.is_dir(follow_symlinks=False) for entry in entries}
    return folders.get("head") is False and "objects" in folders and not folders.keys().isdisjoint(("refs", "packed-refs", "config"))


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


def _elsewhere(info: os.stat_result) -> bool:
    """Whether macOS keeps only the name here, as of a file in iCloud: to read it waits for a download, while every other folder waits for this."""
    return bool(getattr(info, "st_flags", 0) & stat.SF_DATALESS)


def _left_out(key: str, is_folder: bool, info: os.stat_result) -> bool:
    if key == ".gitignore" and _elsewhere(info):
        raise SnapshotError("a .gitignore in it is not downloaded from iCloud, so what it leaves out is not known")
    return bool(_PRIVATE.match(key)) or (is_folder and key in _BUILT) or _elsewhere(info)


def _around(folder: int) -> Iterator[tuple[int, int]]:
    """The open folder and every folder around it, asked of the folder itself: its path may lead elsewhere by now."""
    place, up = os.fstat(folder), ".."
    above = os.stat(up, dir_fd=folder)
    yield _identity(place)
    while not os.path.samestat(place, above):
        yield _identity(above)
        up += "/.."
        place, above = above, os.stat(up, dir_fd=folder)


@dataclass
class _Copy:
    protected: set[tuple[int, int]]
    entries: int = 0
    files: int = 0
    size: int = 0
    left_out: list[str] = field(default_factory=list)

    def _listed(self, folder: int) -> list[os.DirEntry[str]]:
        found = []
        with os.scandir(folder) as entries:
            for entry in entries:
                self.entries += 1
                if self.entries > MAX_ENTRIES:
                    raise SnapshotError(f"it holds more than {MAX_ENTRIES:,} files and folders, too many to copy")
                found.append(entry)
        return found

    def folder(self, source: int, place: Path, target: Path) -> None:
        """Copy what is in the open folder, which is at `place` in the one that is copied."""
        if len(place.parts) > MAX_DEPTH:
            raise SnapshotError("its folders are nested too deep to copy")
        entries = self._listed(source)
        if _is_repository(entries):
            if not place.parts:
                raise SnapshotError("it is a bare git repository, with no files of its own: open a clone of it instead")
            self.left_out.append(str(place))
            return
        for entry in entries:
            try:
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:  # a program's temporary one, gone since it was listed
                continue
            key, is_folder = entry.name.casefold(), stat.S_ISDIR(info.st_mode)
            if _identity(info) in self.protected or not (is_folder or stat.S_ISREG(info.st_mode)):
                continue
            if _left_out(key, is_folder, info):
                if key != ".git":  # no file of the owner's, and the files are the same before and after `git init`
                    self.left_out.append(str(place / entry.name))
            elif is_folder:
                self.inner(entry.name, source, place / entry.name, target)
            else:
                self.file(entry.name, target / place / entry.name, source)

    def inner(self, name: str, parent: int, place: Path, target: Path) -> None:
        try:
            source = os.open(name, _FOLDER, dir_fd=parent)
        except FileNotFoundError:  # gone, as above
            return
        try:
            if _identity(os.fstat(source)) not in self.protected:
                self.folder(source, place, target)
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


def copy_folder(folder: Path, target: Path, protected: set[tuple[int, int]]) -> list[str]:
    """Copy the folder's regular files to `target`, but none in `protected`. The paths left out by their names, or not on this Mac. A full
    disk is an OSError: it is where the copy goes, not the folder."""
    copy = _Copy(protected)
    try:
        source = os.open(folder, _FOLDER)
        try:
            if not protected.isdisjoint(_around(source)):
                raise SnapshotError("it is private to Lattice or holds credentials")
            copy.folder(source, Path(), target)
        finally:
            os.close(source)
    except OSError as error:
        if error.errno == errno.ENOSPC:
            raise
        # named without the folders around it: an ask's readers are told no path
        place = error.filename if isinstance(error.filename, str) else folder  # listing an open folder names only its number
        raise SnapshotError(f"{os.path.basename(place)!r} cannot be copied: {error.strerror}") from error
    return sorted(copy.left_out)
