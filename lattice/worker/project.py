"""Load and validate the project files of a root: `repos/<name>.json`, one project of one or more members, and what holds across
the files. `{project, branchPrefix, askTokenBudget?, members: {<key>: {github, baseBranch, ...}}}`; every repo field belongs to a member. A file may give `paths`
beside `members`: the members are the work trees found there (lattice/worker/discovery.py), and `members` then holds only what to set on
each, keyed by the folder's key."""

from collections.abc import Callable
from dataclasses import dataclass, replace
import hashlib
import json
from pathlib import Path
import posixpath
import re

from lattice.state.input_text import TRIM
from lattice.worker.discovery import discover
from lattice.worker.profile import (
    BRANCH_PREFIX, MEMBER_FIELDS, NAME, NAME_RULE, ProfileError, RepoProfile, member_problems, member_profile, read_private_file)

# A file's stem is the queue's repo name, so NAME follows REPO_NAME in lattice/state/queue_inputs.py; a member key follows it too.
_PROJECT_KEY = re.compile(r"[A-Za-z][A-Za-z0-9]{1,9}")
_TOP = {"project", "name", "branchPrefix", "askTokenBudget", "members", "paths"}
# What discovery decides for a member under `paths`, so an override may not set it.
_IDENTITY = {"github", "baseBranch", "local"}
# What a member needs for the worker to deliver a change to it: every setting the worker uses, which a local folder takes from
# `gateCmd` where a GitHub repo takes the checks and workflow. `reviewerCheck` is not one: a repo with no CI review has none. A local
# folder that sets none of its own is delivered to on a branch of each ask (`RepoProfile.by_branch`).
_HUB_DELIVERY = ("installCmd", "gateCheck", "mainWorkflow", "mainJob", "pathPrepend")
_LOCAL_DELIVERY = ("baseBranch", "installCmd", "gateCmd", "pathPrepend")


@dataclass(frozen=True)
class Member:
    """What every member has: its repo (owner/name, or a local folder's path) and what is read of it."""

    origin: str
    base_branch: str | None  # none for a local folder that states none: the commit it has checked out is read
    local: bool
    undeliverable: str | None  # why the worker cannot deliver to it; none for a member it can
    profile: RepoProfile | None  # what delivering to it uses; none exactly when it is undeliverable
    goal_file: str | None = None  # the member's own goalFile: a read-only member keeps it, though it has no profile
    folder: str | None = None  # where it is on this Mac; none for a GitHub repo the file names
    reading: RepoProfile | None = None  # a GitHub member as `onboard` reads it: the delivery settings it lacks are empty text


@dataclass(frozen=True)
class Project:
    name: str  # the file's stem
    title: str | None  # the `name` the file gives, which init writes as the project's name; none leaves a name set elsewhere alone
    key: str
    path: Path
    members: dict[str, Member]
    paths: tuple[str, ...]  # the folders its members were found in; none when the file names the members
    skipped: tuple[str, ...]  # what was left out of the members, each with its reason
    ask_token_budget: int | None  # the file's top-level askTokenBudget, which a project with no member that can deliver has no profile to carry
    fault: str | None = None  # why its folders give it no member, so its asks park; only a project with no member has one

    @property
    def folders(self) -> list[str]:
        """Every folder on this Mac the project is of, the one it was opened by first."""
        return [*self.paths, *(member.folder for member in self.members.values() if member.folder is not None)]

    @property
    def served(self) -> RepoProfile | None:
        """The profile of the one member when the project has just that one and it can deliver: what a command on one repo works on."""
        return next(iter(self.members.values())).profile if len(self.members) == 1 else None

    @property
    def unserved(self) -> str | None:
        """Why a worker does not serve the project: no member of it can deliver; none when one can."""
        if self.profiles:
            return None
        return f"no member can deliver ({'; '.join(f'{key}: {member.undeliverable}' for key, member in self.members.items())})"

    @property
    def profiles(self) -> list[RepoProfile]:
        """The profile of each member that can deliver, which is what a worker serves."""
        return [member.profile for member in self.members.values() if member.profile is not None]

    @property
    def profile(self) -> RepoProfile:
        """The one member a command on one repo works on."""
        if self.served is None:
            why = self.unserved or f"{len(self.members)} members ({', '.join(self.members)}); this command works on one repo"
            raise ProfileError(f"project {self.name} needs one member that can deliver for this command: {why}")
        return self.served


def _reject_constant(_value: str) -> None:
    raise ValueError


def _member_problems(key: str, member: object) -> list[str]:
    at = f"members.{key}"
    if not NAME.fullmatch(key):
        return [f"{at}: the member key must match {NAME_RULE}"]
    if not isinstance(member, dict):
        return [f"{at}: must be an object"]
    unknown = [f"{at}.{field}: unknown key" for field in sorted(member.keys() - MEMBER_FIELDS)]
    return [f"{at}.{problem}" for problem in member_problems(member)] + unknown


_UNSET = {"installCmd": "", "gateCheck": "", "mainWorkflow": "", "mainJob": "", "pathPrepend": []}
_BY_BRANCH = {"baseBranch": "", "installCmd": "", "pathPrepend": []}


def _member(member: dict, folder: str | None, many: bool, profile: Callable[[dict], RepoProfile]) -> Member:
    local = "local" in member
    by_branch = local and member.keys().isdisjoint(_LOCAL_DELIVERY)
    missing = [] if by_branch else [field for field in (_LOCAL_DELIVERY if local else _HUB_DELIVERY) if field not in member]
    why = f"missing {', '.join(missing)}" if missing else "local member in a multi-member project" if local and many else None
    return Member(member.get("local") or member["github"], member.get("baseBranch"), local, why, None if why else profile({**(_BY_BRANCH if by_branch else {}), **member}), member.get("goalFile"),
                  folder, None if local else profile({**_UNSET, **member}))


def _override_problems(key: str, override: object) -> list[str]:
    at = f"members.{key}"
    if not NAME.fullmatch(key):
        return [f"{at}: the member key must match {NAME_RULE}"]
    if not isinstance(override, dict):
        return [f"{at}: must be an object"]
    problems = [f"{at}.{field}: comes from discovery, not an override" for field in sorted(override.keys() & _IDENTITY)]
    return problems + [f"{at}.{field}: unknown key" for field in sorted(override.keys() - MEMBER_FIELDS)]


def _paths_problems(data: dict) -> list[str]:
    paths, overrides = data["paths"], data.get("members", {})
    if not isinstance(paths, list) or not paths:
        return ["paths: must be an array of at least one folder"]
    problems = [f"paths.{index}: must be an absolute folder path" for index, entry in enumerate(paths)
                if not isinstance(entry, str) or not entry.startswith("/")]
    if not isinstance(overrides, dict):
        return [*problems, "members: must be an object of overrides keyed by member"]
    for key, override in overrides.items():
        problems += _override_problems(key, override)
    return problems


def _problems(data: dict) -> list[str]:
    key, prefix, members = data.get("project"), data.get("branchPrefix"), data.get("members")
    problems = []
    if not isinstance(key, str) or not _PROJECT_KEY.fullmatch(key):
        problems.append("project: must be a project key of 2-10 letters and digits starting with a letter")
    if "name" in data and (not isinstance(data["name"], str) or not 1 <= len(data["name"].strip(TRIM)) <= 100):
        problems.append("name: must be text of 1 to 100 characters")
    if not isinstance(prefix, str) or not BRANCH_PREFIX.fullmatch(prefix):
        problems.append("branchPrefix: must be a branch-name prefix")
    if "askTokenBudget" in data and (type(data["askTokenBudget"]) is not int or data["askTokenBudget"] < 1):
        problems.append("askTokenBudget: must be an integer of 1 or more")
    if "paths" in data:
        return problems + _paths_problems(data)
    if not isinstance(members, dict) or not members:
        return [*problems, "members: must be an object of at least one member"]
    for member_key, member in members.items():
        problems += _member_problems(member_key, member)
    return problems


def _discovered(paths: list[str], overrides: dict[str, dict], label: str) -> tuple[dict[str, tuple[str | None, dict]], list[str], str | None]:
    """The members found under `paths`, each with its folder and its overrides on, each as valid as a member the file gives (one the worker cannot
    serve), what was left out, and why the folders themselves cannot be read as members: a fault of this project alone."""
    try:
        found, skipped = discover(paths)
    except ProfileError as error:
        return {}, [], str(error)
    skipped += [f"members.{key}: no member with this key was found under paths" for key in sorted(overrides.keys() - found.keys())]
    merged: dict[str, tuple[str | None, dict]] = {key: (folder, {**member, **overrides.get(key, {})}) for key, (folder, member) in found.items()}
    if problems := [problem for key, (_, member) in merged.items() for problem in _member_problems(key, member)]:
        raise ProfileError(f"{label}: {'; '.join(problems)}")
    return merged, skipped, None


def read_project(path: Path) -> Project:
    name = path.stem
    if not NAME.fullmatch(name):
        raise ProfileError(f"project file {path} must be named {NAME_RULE}.json")
    label = f"project {name} at {path}"
    raw = read_private_file(path, f"project {name}")
    try:
        data = json.loads(raw, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        raise ProfileError(f"{label} is not valid JSON") from None
    return parse_project(path, data)


def parse_project(path: Path, data: object) -> Project:
    """The project that `data` at `path` makes, on its own; `catalogue` holds it against the others."""
    name = path.stem
    label = f"project {name} at {path}"
    if not isinstance(data, dict):
        raise ProfileError(f"{label}: <root> must be an object")
    if old := sorted(data.keys() & MEMBER_FIELDS):
        raise ProfileError(f"{path.name}: old form: move the repo fields under members.<key>, at {path}: {', '.join(old)}")
    if data.keys() - _TOP:
        raise ProfileError(f"{label}: <root>: unknown key")
    if problems := _problems(data):
        raise ProfileError(f"{label}: {'; '.join(problems)}")
    paths = data.get("paths", [])
    raw, skipped, fault = _discovered(paths, data.get("members", {}), label) if paths else (
        {key: (member.get("local"), member) for key, member in data["members"].items()}, [], None)

    def profile(member: dict) -> RepoProfile:
        return member_profile(member, name, data["project"], data["branchPrefix"], data.get("askTokenBudget"))

    members = {key: _member(member, folder, len(raw) > 1, profile) for key, (folder, member) in raw.items()}
    title = data["name"].strip(TRIM) if "name" in data else None
    return Project(name, title, data["project"], path, members, tuple(paths), tuple(skipped), data.get("askTokenBudget"), fault)


def folder_hash(folder: str) -> str:
    return hashlib.sha256(folder.encode()).hexdigest()[:12]


def clone_name(origin: str) -> str:
    """The folder under `clones/` that holds the controller's bare clone of an origin: a local folder's by the start of its
    name, which the disk lets be as long as a whole clone name, and a hash of its path."""
    if origin.startswith("/"):
        return f"local-{posixpath.basename(origin)[:48]}-{folder_hash(origin)}"
    return origin.replace("/", "@", 1)


def _holders(projects: list[Project]) -> dict[str, tuple[Project, str]]:
    """Which member each repo or folder is, where several are the same one: one a file names itself, else a found one that can deliver, else the
    first by file and key."""
    held = [(bool(project.paths), member.profile is None, member.origin.casefold(), project, key) for project in projects for key, member in sorted(project.members.items())]
    holders: dict[str, tuple[Project, str]] = {}
    for *_, origin, project, key in sorted(held, key=lambda entry: entry[:2]):
        holders.setdefault(origin, (project, key))
    return holders


def _with_its_own(project: Project, holders: dict[str, tuple[Project, str]]) -> Project:
    """A project whose members were found, without those another member is already, as of a second clone of a repo. One left with none has a fault."""
    if not project.paths or project.fault is not None:
        return project
    members, left = {}, []
    for key, member in project.members.items():
        holder, held_as = holders[member.origin.casefold()]
        if (holder, held_as) == (project, key):
            members[key] = member
        else:
            left.append(f"members.{key}: {member.origin} is already members.{held_as} in {holder.path.name}")
    skipped = (*project.skipped, *left)
    return replace(project, members=members, skipped=skipped, fault=None if members else f"paths: no member is left ({'; '.join(skipped)})")


def read_projects(repos_dir: str | Path) -> list[Project]:
    """Every project file in the directory, each valid on its own."""
    return [read_project(path) for path in sorted(Path(repos_dir).glob("*.json"))]


def load_projects(repos_dir: str | Path) -> list[Project]:
    """Every project file in the directory, each valid beside the others."""
    return catalogue(read_projects(repos_dir))


def catalogue(projects: list[Project]) -> list[Project]:
    """The projects as they stand beside each other; one whose folders give it no member has a `fault`, which is not the others'. A
    project key may belong to one file, and one repo or folder to one member (letter case aside, as on the Mac's disk), which `_holders` picks where
    they were found under `paths`. Folders are
    compared by path, not by what the disk holds there: two paths of one folder do no harm, as a delivery only ever moves a branch forward,
    while a link made later must not stop the worker. A repeat names both files before their directory: a message is cut at 300 characters,
    and the cut must leave the cause."""
    holders = _holders(projects)
    projects = [_with_its_own(project, holders) for project in projects]
    keys: dict[str, Project] = {}
    repos: dict[str, tuple[Project, str]] = {}
    for project in projects:
        file = project.path.name
        if (other := keys.setdefault(project.key.upper(), project)) is not project:
            raise ProfileError(f"{file}: project: the key is also in {other.path.name}, at {project.path.parent}")
        for key, member in project.members.items():
            first_project, first_key = repos.setdefault(member.origin.casefold(), (project, key))
            if (first_project, first_key) != (project, key):
                raise ProfileError(f"{file}: members.{key}: {member.origin} is also members.{first_key} in "
                                   f"{first_project.path.name}, at {project.path.parent}")
    return projects


def project_named(name: str, repos_dir: str | Path) -> Project:
    """The named project of a directory whose every project file is valid, refused when it has a fault."""
    found = next((project for project in load_projects(repos_dir) if project.name == name), None)
    if found is None:
        raise ProfileError(f"project {name} is missing at {Path(repos_dir) / f'{name}.json'}")
    if found.fault is not None:
        raise ProfileError(f"{found.path.name}: {found.fault}, at {found.path.parent}")
    return found
