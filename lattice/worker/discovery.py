"""Find the members of a project from the folders its file lists in `paths`, reading `.git` files only: no git runs, so a clone's
config and refs are the whole input. A `paths` entry that is a work tree is one member; otherwise each child that is a work tree is
one, keyed by its lowercased folder name. A member is `{github, baseBranch}`, from `remote.origin.url` and `refs/remotes/origin/HEAD`.

A child that cannot be a member is reported with its folder and the file at fault, never the URL: it may hold a token, and only
`owner/name` is kept."""

from pathlib import Path
import re

from lattice.worker.profile import NAME, NAME_RULE, ProfileError, member_problems

# https://github.com/owner/name(.git), with the user and password a token clone leaves in it, or git@github.com:owner/name(.git).
_ORIGIN = re.compile(r"(?:https://(?:[^/@\s]+@)?github\.com/|git@github\.com:)([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?")
_ORIGIN_SECTION = re.compile(r'\[remote "origin"\]\s*')
_URL = re.compile(r"\s*url\s*=\s*(.*?)\s*", re.IGNORECASE)
_HEAD = re.compile(r"ref: refs/remotes/origin/(.+)\n")


def _work_tree(folder: Path) -> bool:
    return (folder / ".git").is_dir()


def _read(folder: Path, name: str) -> str:
    try:
        return (folder / ".git" / name).read_text(encoding="utf-8", errors="replace")
    except OSError:
        hint = " (run `git remote set-head origin --auto`)" if name == "refs/remotes/origin/HEAD" else ""
        raise ProfileError(f"{folder}: .git/{name} is missing or cannot be read{hint}") from None


def _origin_urls(config: str) -> list[str]:
    urls, inside = [], False
    for line in config.splitlines():
        if line.lstrip().startswith("["):
            inside = bool(_ORIGIN_SECTION.fullmatch(line.strip()))
        elif inside and (url := _URL.fullmatch(line)):
            urls.append(url.group(1))
    return urls


def _member(folder: Path) -> dict:
    urls = _origin_urls(_read(folder, "config"))
    if not urls:
        raise ProfileError(f"{folder}: no origin remote")
    origin = _ORIGIN.fullmatch(urls[0]) if len(urls) == 1 else None
    if origin is None:
        raise ProfileError(f"{folder}: remote.origin.url must be one github.com URL")
    head = _HEAD.fullmatch(_read(folder, "refs/remotes/origin/HEAD"))
    if head is None:
        raise ProfileError(f"{folder}: refs/remotes/origin/HEAD must name the base branch (run `git remote set-head origin --auto`)")
    member = {"github": f"{origin.group(1)}/{origin.group(2)}", "baseBranch": head.group(1)}
    if problems := member_problems(member):
        raise ProfileError(f"{folder}: remote.origin.url or refs/remotes/origin/HEAD is not valid: {'; '.join(problems)}")
    return member


def _checked(folder: Path, key: str) -> dict:
    """The member of a checkout whose folder is a member key and whose identity is valid, or why it is not one."""
    if not NAME.fullmatch(key):
        raise ProfileError(f"{folder}: the folder name, lowercased, must be a member key matching {NAME_RULE}")
    return _member(folder)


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
    work tree, or one whose folder name, origin or base branch is not valid. An entry with no work tree at or under it is refused naming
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
