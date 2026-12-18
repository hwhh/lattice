"""Find the members of a project from the folders its file lists in `paths`, reading `.git` files only: no git runs. A `paths` entry that
is a work tree is one member; otherwise each child that is a work tree is one, keyed by its lowercased folder name. Every member is a folder,
`{local: <path>}`, whatever remote the repository has or has not: the remote is read when it is needed (lattice/runner/start.py), never to
decide membership, so a repository is the same member opened alone as inside a parent.

A child that cannot be a member is reported with its folder and the file at fault: one with no commit yet, one whose `.git/HEAD` cannot be
read, one whose folder name is no member key."""

import os
from pathlib import Path
import re
import stat

from lattice.worker.profile import NAME, NAME_RULE, ProfileError, member_problems

_BRANCH_HEAD = re.compile(r"ref: (refs/\S+)\s*")
_COMMIT = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\s*")
_HEAD_BYTES = 4096


def unusable(folder: Path) -> str | None:
    """Why a folder with a `.git` cannot be a member that is found or opened (an explicit `local` in a project file may still name a linked work tree), else None:
    one rule for the folders under a parent and the one opened alone."""
    git = folder / ".git"
    if git.is_symlink():
        return "its .git is a link"
    if git.is_file():
        return "a linked work tree or submodule (its .git is a file): open the repository it belongs to"
    if (git / "reftable").is_dir():
        return "its refs are stored as reftable, which Lattice cannot read yet"
    return None


def _regular(path: Path, limit: int | None = None) -> str:
    """The text of a regular file that is no link, never waiting on a pipe, no longer than `limit` bytes; OSError otherwise."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as opened:
        status = os.fstat(opened.fileno())
        if not stat.S_ISREG(status.st_mode) or (limit is not None and status.st_size > limit):
            raise OSError("not a plain file of a size git writes")
        return opened.read().decode("utf-8", errors="replace")


def _read(folder: Path, name: str) -> str:
    try:
        return _regular(folder / ".git" / name, _HEAD_BYTES)
    except OSError:
        raise ProfileError(f"{folder}: .git/{name} is missing or cannot be read") from None


def _committed(folder: Path) -> None:
    """Raise unless `.git/HEAD` names a commit, or a branch that has one (a loose ref, or a line of `packed-refs`)."""
    head = _read(folder, "HEAD")
    if _COMMIT.fullmatch(head):
        return
    branch = _BRANCH_HEAD.fullmatch(head)
    if branch is None:
        raise ProfileError(f"{folder}: .git/HEAD names neither a branch nor a commit")
    ref = branch.group(1)
    if (folder / ".git" / ref).is_file() or any(line.endswith(f" {ref}") for line in _packed(folder)):
        return
    raise ProfileError(f"{folder}: no commit yet: {ref} has none")


def _packed(folder: Path) -> list[str]:
    try:
        return _regular(folder / ".git" / "packed-refs").splitlines()
    except OSError:
        return []


def _work_tree(folder: Path) -> bool:
    return (folder / ".git").exists() or (folder / ".git").is_symlink()


def _checked(folder: Path, key: str) -> dict:
    """The member of a checkout whose folder is a member key and which has a commit, or why it is not one."""
    if not NAME.fullmatch(key):
        raise ProfileError(f"{folder}: the folder name, lowercased, must be a member key matching {NAME_RULE}")
    if reason := unusable(folder):
        raise ProfileError(f"{folder}: {reason}")
    _committed(folder)
    member = {"local": str(folder)}
    if problems := member_problems(member):
        raise ProfileError(f"{folder}: the folder's path is not valid: {'; '.join(problems)}")
    return member


def _folders(entry: str) -> tuple[list[Path], list[str]]:
    """The work trees at or under an entry, and a line for each other folder beside them. A link to a folder is left out: what it points to may be outside what was
    opened, or a member already."""
    root = Path(entry)
    if _work_tree(root):
        return [root], []
    try:
        children = sorted(child for child in root.iterdir() if child.is_dir() and not child.name.startswith("."))
    except OSError:
        return [], []
    real = [child for child in children if not child.is_symlink()]
    others = [f"{child}: a link: open the folder it points to" for child in children if child.is_symlink()]
    others += [f"{child}: not a git work tree (no .git folder)" for child in real if not _work_tree(child)]
    return [child for child in real if _work_tree(child)], others


def discover(paths: list[str]) -> tuple[dict[str, tuple[str, dict]], list[str]]:
    """The folder and member of each work tree under the entries of `paths`, by key, and a line for each child left out: a folder that is not a
    work tree, or one with no commit, an unreadable `.git/HEAD` or a name that is no member key. An entry with no work tree at or under it is refused naming
    `paths.<index>`."""
    found: dict[str, tuple[str, dict]] = {}
    skipped: list[str] = []
    for index, entry in enumerate(paths):
        folders, others = _folders(entry)
        if not folders:
            raise ProfileError(f"paths.{index}: no work tree at {entry} or in a folder of it")
        skipped += others
        for folder in folders:
            key = folder.name.lower()
            try:
                member = _checked(folder, key)
            except ProfileError as error:
                skipped.append(str(error))
                continue
            if key in found:
                raise ProfileError(f"paths.{index}: {folder} is a second member with the key {key}")
            found[key] = str(folder), member
    return found, skipped
