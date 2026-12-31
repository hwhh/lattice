"""Open a folder on this Mac as a project by its path alone, and take it out again. A project is a profile file in the root's `repos/`
and a row: both or neither, and never a file whose row is gone."""

from collections.abc import Iterable
from dataclasses import dataclass, field
import fcntl
import json
import os
from pathlib import Path
import re
import sys
from threading import Lock
import unicodedata
from uuid import uuid4

from ..cli.host import HostConfig, Refused, hidden_paths, load_host, within
from ..runner.confined import Hidden
from ..state.errors import DomainError, conflict, invalid_request
from ..state.input_text import TRIM
from ..state.projects import ProjectInput, create_project, delete_project, insert_project, list_projects
from ..state.workflow import Context, reconcile_expiry, writer_transaction
from ..worker.control import profile_files
from ..worker.discovery import discover, unusable
from ..worker.profile import FOLDER_PATH, ProfileError
from ..worker.project import Project, catalogue, load_projects, parse_project, read_project, read_projects

_NAME_CHARS, _KEY_CHARS, _STEM_CHARS = 100, 10, 32  # what project_inputs.py and the loader take


def folder_input(value: object) -> str:
    """`{path}`: an absolute path, as text. The disk is not asked here, which runs on the event loop."""
    if not isinstance(value, dict) or value.keys() != {"path"}:
        raise invalid_request("Expected exactly path")
    path = value["path"]
    if not isinstance(path, str) or not FOLDER_PATH.fullmatch(path):
        raise invalid_request("Folder path must be an absolute path with no control character")
    return path


def refused(reason: str) -> DomainError:
    return DomainError(422, "invalid_folder", reason)


def _on_disk(path: str) -> str:
    """The folder itself, links followed, spelled as the disk does: its name becomes the project's. `..` after a link means the link's
    target's parent, and `missing/..` names nothing, so it does not open the folder around it."""
    real = os.path.realpath(path, strict=True)
    fd = os.open(real, os.O_RDONLY | os.O_DIRECTORY)
    try:
        if not os.access(real, os.R_OK | os.X_OK):
            raise PermissionError
        if hasattr(fcntl, "F_GETPATH"):  # macOS, where a volume may ignore case
            return os.fsdecode(fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).rstrip(b"\0"))
        return real
    finally:
        os.close(fd)


def located(path: str) -> str:
    try:
        folder = _on_disk(path)
    except FileNotFoundError:
        raise refused(f"There is no folder at {path}") from None
    except NotADirectoryError:
        raise refused(f"{path} is not a folder") from None
    except PermissionError:
        raise refused(f"Lattice has no permission to read {path}") from None
    except OSError as error:
        raise refused(f"{path} cannot be opened: {error.strerror}") from None
    if not FOLDER_PATH.fullmatch(folder):
        raise refused("The folder's path holds a control character or is not valid text")
    return folder


def host_of(root: Path) -> HostConfig:
    try:
        return load_host(root)
    except Refused as error:
        raise refused("; ".join(error.args)) from None


def private_to(hiding: Hidden, folder: Path) -> bool:
    """Whether `folder` is, or is inside, a path excluded from folder copies."""
    return any(within(folder, path) for path in (*hiding.dirs, *hiding.files) if path.exists())


def _allow(root: Path, folder: Path) -> None:
    """Refuse the home folder, the Lattice root and the runs folder and whatever holds one of them, and anything in a path excluded from folder copies."""
    host = host_of(root)
    if any(within(kept.resolve(), folder) for kept in (Path.home(), root, Path(host.runsDir))):
        raise refused(f"{folder} holds your home folder or Lattice's own files: open a folder inside it")
    if private_to(hidden_paths(root, host), folder):
        raise refused(f"{folder} is private to Lattice or holds credentials, so it cannot be opened")


def _holds_repositories(folder: Path) -> bool:
    try:
        found, _ = discover([str(folder)])
    except ProfileError:
        return False
    return bool(found)


def _contents(folder: Path, stem: str) -> dict:
    """What a profile says of the folder: `paths` for one with no git that holds git folders, else one local member."""
    local = {"members": {stem: {"local": str(folder)}}}
    if (folder / ".git").exists() or (folder / ".git").is_symlink():
        if reason := unusable(folder):
            raise refused(f"{folder}: {reason}")
        return local
    if _holds_repositories(folder):
        return {"paths": [str(folder)]}
    if repo := next((parent for parent in folder.parents if (parent / ".git").exists()), None):
        raise refused(f"{folder} is inside the git repository {repo}: open that folder instead")
    return local


def _title(folder: Path) -> str:
    return folder.name.strip(TRIM)[:_NAME_CHARS].strip(TRIM) or "Folder"


def _free(base: str, limit: int, joint: str, taken: set[str]) -> str:
    """`base` cut to `limit`, or the first of base2, base3… that is not taken, cut before the number."""
    name, number = base[:limit].rstrip("-"), 1
    while name in taken:
        number += 1
        suffix = f"{joint}{number}"
        name = base[:limit - len(suffix)].rstrip("-") + suffix
    return name


def _slug(title: str) -> str:
    """The title in lowercase ASCII words joined by `-`, starting with a letter."""
    ascii_text = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode().lower()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_text).strip("-") or "folder"
    return slug if slug[0].isalpha() else f"f-{slug}"


def _new(repos_dir: Path, folder: Path, keys: set[str], stems: set[str]) -> tuple[Project, dict]:
    title = _title(folder)
    slug = _slug(title)
    key = _free(slug.replace("-", "").upper().ljust(2, "X"), _KEY_CHARS, "", keys)
    stem = _free(slug, _STEM_CHARS, "-", stems)
    data = {"project": key, "name": title, "branchPrefix": "lattice", **_contents(folder, stem)}
    return parse_project(repos_dir / f"{stem}.json", data), data


def _same(folder: Path, place: str) -> bool:
    try:
        return folder.samefile(place)
    except OSError:  # that one is gone
        return False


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


def _profile_of(repos_dir: Path, key: str) -> Path | None:
    """The file of the project `key`, though another file beside it does not load: one that loads, else the first that says it is."""
    broken = None
    for path in sorted(repos_dir.glob("*.json")):
        try:
            data = json.loads(path.read_bytes())
        except (OSError, ValueError, RecursionError):
            continue
        if not isinstance(data, dict) or str(data.get("project")).upper() != key:
            continue
        try:
            return read_project(path).path
        except ProfileError:
            broken = broken or path
    return broken


def _retired(repos_dir: Path, folder: Path | None) -> tuple[set[str], set[str]]:
    """The keys and file names of the projects removed, but those of `folder` alone. A run in flight goes on with the project it started on, so a
    project of another folder that took one of them would have its asks answered from the removed folder."""
    keys, stems = set(), set()
    for path in repos_dir.glob("*.removed"):
        stem = path.name.split(".")[0]
        try:
            project = parse_project(repos_dir / f"{stem}.json", json.loads(path.read_bytes()))
        except (ProfileError, OSError, ValueError, RecursionError):  # edited by hand since, so its key is not known
            continue
        if (list(project.paths) or [member.folder for member in project.members.values()]) != [str(folder)]:
            keys.add(project.key.upper())
            stems.add(stem.casefold())
    return keys, stems


@dataclass
class Folders:
    """The projects that have a file: each key's file stem, and its folder when it is of one on this Mac."""

    repos_dir: Path | None
    host_config: Path | None
    repos: dict[str, str]
    paths: dict[str, str]
    # Held through the commit, the undoing of a failed one and the two maps: SQLite's lock ends at the commit or the rollback.
    _turn: Lock = field(default_factory=Lock)
    _seen: list[tuple[str, int, int]] | None = None

    def root(self) -> Path:
        if self.repos_dir is None or self.host_config is None or self.host_config.resolve() != self.repos_dir.resolve().with_name("host.json"):
            raise refused("Opening a folder needs the API started with --repos-dir <root>/repos and --host-config <root>/host.json")
        return self.repos_dir.parent

    def create(self, ctx: Context, fields: ProjectInput) -> dict:
        """A project with no folder, under a key no removed project had."""
        with self._turn:
            if self.repos_dir is not None and fields["key"].upper() in _retired(self.repos_dir, None)[0]:
                raise conflict("key_taken", f"Project key {fields['key'].upper()} was a removed project's")
            return create_project(ctx, fields)

    def open(self, ctx: Context, path: str) -> dict:
        """The project of the folder at `path`: the one that has it already, else a new one. The worker sees the new
        file before its next claim."""
        root = self.root()
        folder = Path(located(path))
        _allow(root, folder)
        with self._turn:
            return self._open(ctx, root, folder)

    def _open(self, ctx: Context, root: Path, folder: Path) -> dict:
        written = None
        try:
            with writer_transaction(ctx) as tx:  # held first, so opens take turns and a busy database fails before any file shows; committed last
                files = read_projects(root / "repos")
                rows = {row["key"]: row for row in list_projects(tx.db)}
                project = next((project for project in catalogue(files) if any(_same(folder, place) for place in project.folders)), None)
                data = None
                if project is None:
                    keys, stems = _retired(root / "repos", folder)
                    project, data = _new(root / "repos", folder, {*rows, *keys, *(other.key.upper() for other in files)},
                                         {*stems, *(path.stem.casefold() for path in (root / "repos").iterdir())})
                    if project.fault is not None:
                        raise ProfileError(project.fault)
                # A file with no row is what a kill before the commit leaves: opening the folder again finishes it.
                row = rows.get(project.key.upper()) or insert_project(tx, {"name": project.title or project.name, "key": project.key})
                if data is not None:
                    _write(project.path, data)
                    written = project.path
                reconcile_expiry(tx)
        except BaseException as error:
            if written is not None:
                written.unlink()
            if isinstance(error, ProfileError):
                raise refused(f"{folder} cannot be opened: {error}") from None
            raise
        self.remember([project])
        return {"project": self._shown(row, owner=True)}

    def remove(self, ctx: Context, ref: str) -> None:
        """Delete the project and set its file aside, where no loader looks: it may hold settings written by hand. The file goes
        first, so a kill in between leaves a project nobody serves, which can be removed again, and never a file without its project."""
        with self._turn:
            self._remove(ctx, ref)

    def _remove(self, ctx: Context, ref: str) -> None:
        keys: list[str] = []
        moved: list[tuple[Path, Path]] = []

        def set_aside(project: dict) -> None:
            key = project["key"].upper()
            file = _profile_of(self.repos_dir, key) if self.repos_dir is not None else None
            if file is not None:
                aside = file.with_name(f"{file.stem}.{project['id']}.removed")
                file.rename(aside)
                moved.append((file, aside))
            keys.append(key)

        try:
            delete_project(ctx, ref, set_aside)
        except BaseException:
            for file, aside in moved:
                aside.rename(file)
            raise
        for key in keys:
            self.repos.pop(key, None)
            self.paths.pop(key, None)

    def remember(self, projects: Iterable[Project]) -> None:
        for project in projects:
            self.repos[project.key.upper()] = project.name
            if project.folders:
                self.paths[project.key.upper()] = project.folders[0]

    def _refresh(self) -> None:
        """Another process can register a folder. Like the worker, keep the last valid catalogue while a file is broken."""
        if self.repos_dir is None:
            return
        try:
            files = profile_files(self.repos_dir)
        except OSError:
            raise DomainError(503, "profiles_unavailable", "Cannot inspect project profiles") from None
        if files == self._seen:
            return
        self._seen = files
        try:
            projects = load_projects(self.repos_dir)
        except ProfileError:
            print("Cannot reload project profiles, keeping the last valid catalogue", file=sys.stderr)
            return
        self.repos.clear()
        self.paths.clear()
        self.remember(projects)

    def repo_map(self) -> dict[str, str]:
        with self._turn:
            self._refresh()
            return self.repos.copy()

    def listed(self, rows: list[dict], *, owner: bool, default_repo: str) -> list[dict]:
        with self._turn:
            self._refresh()
            return [self._shown(row, owner=owner, default_repo=default_repo) for row in rows]

    def _shown(self, project: dict, *, owner: bool, default_repo: str | None = None) -> dict:
        """A project as a list shows it. Only the owner's browser is told where the folder is."""
        key = project["key"].upper()
        place = {"folder": self.paths[key]} if owner and key in self.paths else {}
        return {**project, "repo": self.repos.get(key, default_repo), **place}
