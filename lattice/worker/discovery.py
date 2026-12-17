"""Find the members of a project from the folders its file lists in `paths`, reading `.git` files only: no git runs. A `paths` entry that
is a work tree is one member; otherwise each child that is a work tree is one, keyed by its lowercased folder name. Every member is a folder,
`{local: <path>}`, whatever remote the repository has or has not: the remote is read when it is needed (lattice/runner/start.py), never to
decide membership, so a repository is the same member opened alone as inside a parent.

A child that cannot be a member is reported with its folder and the file at fault: one with no commit yet, one whose `.git/HEAD` cannot be
read, one whose folder name is no member key."""

from pathlib import Path
import re

from lattice.worker.profile import NAME, NAME_RULE, ProfileError, member_problems

_BRANCH_HEAD = re.compile(r"ref: (refs/\S+)\s*")
_COMMIT = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?\s*")


def _work_tree(folder: Path) -> bool:
    return (folder / ".git").is_dir()


def _read(folder: Path, name: str) -> str:
    try:
        return (folder / ".git" / name).read_text(encoding="utf-8", errors="replace")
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
        return (folder / ".git" / "packed-refs").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []


def _checked(folder: Path, key: str) -> dict:
    """The member of a checkout whose folder is a member key and which has a commit, or why it is not one."""
    if not NAME.fullmatch(key):
        raise ProfileError(f"{folder}: the folder name, lowercased, must be a member key matching {NAME_RULE}")
    _committed(folder)
    member = {"local": str(folder)}
    if problems := member_problems(member):
        raise ProfileError(f"{folder}: the folder's path is not valid: {'; '.join(problems)}")
    return member


def _folders(entry: str) -> tuple[list[Path], list[Path]]:
    """The work trees at or under an entry, and the other folders beside them."""
    root = Path(entry)
    if _work_tree(root):
        return [root], []
    try:
        children = sorted(child for child in root.iterdir() if child.is_dir() and not child.name.startswith("."))
    except OSError:
        return [], []
    return [child for child in children if _work_tree(child)], [child for child in children if not _work_tree(child)]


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
        skipped += [f"{folder}: not a git work tree (no .git folder)" for folder in others]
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
