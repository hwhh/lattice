"""Add a local folder as a project: a profile file in the root's `repos/`, checked by the worker's own loader before a row is made."""

from collections.abc import MutableMapping
import json
import os
from pathlib import Path
import re
from uuid import uuid4

from ..cli.host import _within
from ..state.errors import DomainError, conflict, invalid_request
from ..state.projects import insert_project
from ..state.workflow import Context, reconcile_expiry, writer_transaction
from ..worker.profile import NAME, ProfileError
from ..worker.discovery import discover
from ..worker.project import project_named
from .project_inputs import project_create

_MAX_PATH = 4096


def _encodable(path: str) -> bool:
    try:
        path.encode("utf-8")  # strictly: fsencode lets a lone low surrogate through, and the error reply that names it could not be sent
    except UnicodeEncodeError:
        return False
    return True


def folder_input(value: object) -> dict[str, str]:
    """`{path, name, key}`: an absolute path, and the project's name and key under the project rules."""
    if not isinstance(value, dict) or value.keys() != {"path", "name", "key"}:
        raise invalid_request("Expected exactly path, name and key")
    path = value["path"]
    if not isinstance(path, str) or not os.path.isabs(path) or "\0" in path or len(path) > _MAX_PATH or not _encodable(path):
        raise invalid_request("Folder path must be an absolute path")
    try:
        path = os.path.realpath(path, strict=True)  # the folder itself: `..` after a link means the link's target's parent, and a link may lead into the root
    except OSError as error:  # strictly: `missing/..` names no folder, and must not add the one around it
        raise DomainError(422, "invalid_folder", f"No folder at {path}: {error.strerror}") from None
    if not _encodable(path):
        raise invalid_request("Folder path must lead to a folder whose name is valid text")
    project = project_create({"name": value["name"], "key": value["key"]})
    return {"path": path, "name": project["name"], "key": project["key"]}


def _stem(name: str) -> str:
    stem = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:32].rstrip("-")
    if not NAME.fullmatch(stem):
        raise invalid_request("Name must start with a letter, to name the project's file")
    return stem


def _outside(root: Path, path: str) -> None:
    try:
        folder, root = Path(path), root.resolve()
        inside = _within(folder, root) or _within(root, folder)
    except OSError:
        return  # no such folder: `_members` refuses it
    if inside:
        raise invalid_request("Folder must not be inside the Lattice root or hold it")


def _members(path: str) -> None:
    """Refuse a folder discovery finds no GitHub clone in, with its own reason for each folder left out."""
    try:
        found, skipped = discover([path])
    except ProfileError as error:
        raise DomainError(422, "invalid_folder", str(error)) from None
    if not found:
        raise DomainError(422, "invalid_folder", "; ".join(skipped))


def _write(target: Path, profile: dict) -> None:
    """Complete before it has its name. A rename, not a link: the loader refuses a file with two names."""
    temp = target.with_name(f".{target.stem}.{uuid4().hex}.tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w") as file:
            json.dump(profile, file)
        temp.replace(target)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def add_folder(
    ctx: Context, repos_dir: Path | None, repos: MutableMapping[str, str], fields: dict[str, str],
) -> dict:
    """The profile, the project row and the API's repo map, all or none. The worker serving every profile sees the new file between runs and restarts."""
    if repos_dir is None or repos_dir.name != "repos":
        raise conflict("no_repos_dir", "Adding a folder needs the API started with --repos-dir <root>/repos")
    root, key = repos_dir.parent, fields["key"].upper()
    stem = _stem(fields["name"])
    _outside(root, fields["path"])
    _members(fields["path"])
    if key in repos:
        raise conflict("key_taken", f"Project key {key} is already in use")
    target = repos_dir / f"{stem}.json"
    profile = {"project": fields["key"], "branchPrefix": "lattice", "paths": [fields["path"]], "name": fields["name"]}
    written = False
    try:
        with writer_transaction(ctx) as tx:  # held first, so adds take turns and a busy database fails before any file shows; committed last
            if os.path.lexists(target):  # a link that leads nowhere is someone's file too
                raise conflict("profile_exists", f"A project file named {stem} already exists")
            project = insert_project(tx, {"name": fields["name"], "key": fields["key"]})
            _write(target, profile)
            written = True
            project_named(stem, repos_dir)
            reconcile_expiry(tx)
    except BaseException as error:
        if written:
            target.unlink()
        if isinstance(error, ProfileError):
            raise DomainError(422, "invalid_folder", str(error)) from None
        raise
    repos[key] = stem
    return {"project": {**project, "repo": stem}}
