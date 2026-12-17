"""Load and validate the project files of a root: `repos/<name>.json`, one project of one or more members, and what holds across
the files. `{project, branchPrefix, askTokenBudget?, members: {<key>: {github, baseBranch, ...}}}`; every repo field belongs to a member. A file may give `paths`
beside `members`: the members are the work trees found there (lattice/worker/discovery.py), and `members` then holds only what to set on
each, keyed by the folder's key."""

from collections.abc import Callable, Collection
from dataclasses import dataclass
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
# A GitHub repo needs no setting to be delivered to: the checks GitHub requires of a pull request hold its merge. One that names its gate
# (or a reviewer, which is read beside it) names all three of these. A local folder that names a base branch or a gate sets all of
# `_LOCAL_DELIVERY` or is refused; one that names neither is delivered to on a branch of each ask (`RepoProfile.by_branch`), also among several
# plain folders, and may carry `installCmd` and `pathPrepend`. Its own gate runs only when it is the project's one member, and a folder beside a GitHub repository is refused.
_GATE = ("gateCheck", "mainWorkflow", "mainJob")
_LOCAL_DELIVERY = ("baseBranch", "installCmd", "gateCmd", "pathPrepend")
_GATED = ("baseBranch", "gateCmd")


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
    reading: RepoProfile | None = None  # a GitHub member as `onboard` reads it: the settings it lacks are empty text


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
    fault: str | None = None  # why its folders give it no member, or a member's goal file is not one the folder holds, so its asks park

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


def _member(member: dict, folder: str | None, many: bool, hosted: bool, profile: Callable[[dict], RepoProfile]) -> Member:
    local = "local" in member
    needed = _LOCAL_DELIVERY if local else _GATE
    bare = member.keys().isdisjoint(_GATED if local else (*_GATE, "reviewerCheck"))
    missing = [] if bare else [field for field in needed if field not in member]
    why = (f"missing {', '.join(missing)}" if missing else "a folder with its own gate in a multi-member project" if "gateCmd" in member and many
           else "a local folder beside a GitHub repository" if local and hosted else None)
    made = None if local and why else profile({**(_BY_BRANCH if local else _UNSET), **member})
    return Member(member.get("local") or member["github"], member.get("baseBranch"), local, why, None if why else made, member.get("goalFile"), folder, None if local else made)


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


def _goal_problem(folder: str, goal: str) -> str | None:
    """Why `goal`, a path in the folder, is not a file the folder holds: it is missing, or a link takes it out of the folder."""
    root = Path(folder).resolve()
    found = (root / goal).resolve()
    if not found.is_relative_to(root):
        return f"{goal} leads outside the folder"
    return None if found.is_file() else f"{goal} is not a file in the folder"


def _again(members: dict[str, Member], set_up: Collection[str]) -> dict[str, str]:
    """The members that are a repo or folder another member is already (letter case aside, as on the Mac's disk), each with that reason: the one
    that can deliver is the member, then the one the file sets something on, else the first by key."""
    held: dict[str, str] = {}
    again = {}
    for key, member in sorted(members.items(), key=lambda item: (item[1].profile is None, item[0] not in set_up, item[0])):
        if (first := held.setdefault(member.origin.casefold(), key)) != key:
            again[key] = f"members.{key}: {member.origin} is already members.{first}"
    return again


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

    hosted = any("local" not in member for _, member in raw.values())
    members = {key: _member(member, folder, len(raw) > 1, hosted, profile) for key, (folder, member) in raw.items()}
    again = _again(members, data.get("members", {}))
    if paths:
        skipped += again.values()
        members = {key: member for key, member in members.items() if key not in again}
        if not members and fault is None:
            fault = f"paths: no member is left ({'; '.join(skipped)})"
    elif again:
        raise ProfileError(f"{path.name}: {'; '.join(again.values())}, at {path.parent}")
    fault = fault or next((f"members.{key}.goalFile: {problem}" for key, member in members.items()
                           if member.local and member.goal_file and (problem := _goal_problem(member.origin, member.goal_file))), None)
    title = data["name"].strip(TRIM) if "name" in data else None
    return Project(name, title, data["project"], path, members, tuple(paths), tuple(skipped), data.get("askTokenBudget"), fault)


def folder_hash(folder: str) -> str:
    return hashlib.sha256(folder.encode()).hexdigest()[:12]


def clone_name(origin: str) -> str:
    """The folder under `clones/` that holds the controller's bare clone of an origin: a local folder's by the start of its
    name, which the disk lets be as long as a whole clone name, and a hash of its path."""
    if origin.startswith("/"):
        return f"local-{posixpath.basename(origin)[:48]}-{folder_hash(origin)}"
    return origin.replace("/", "@", 1).lower()  # GitHub ignores letter case, and two projects may spell one repo differently


def read_projects(repos_dir: str | Path) -> list[Project]:
    """Every project file in the directory, each valid on its own."""
    return [read_project(path) for path in sorted(Path(repos_dir).glob("*.json"))]


def load_projects(repos_dir: str | Path) -> list[Project]:
    """Every project file in the directory, each valid beside the others."""
    return catalogue(read_projects(repos_dir))


def catalogue(projects: list[Project]) -> list[Project]:
    """The projects as they stand beside each other: a project key belongs to one file. A repo or folder may be a member of several, as a folder
    has whatever is in it: a run works in its own clone, a branch carries its issue's key, and the controller's clones are locked per use. A
    repeat names both files before their directory: a message is cut at 300 characters, and the cut must leave the cause."""
    keys: dict[str, Project] = {}
    for project in projects:
        if (other := keys.setdefault(project.key.upper(), project)) is not project:
            raise ProfileError(f"{project.path.name}: project: the key is also in {other.path.name}, at {project.path.parent}")
    return projects


def project_named(name: str, repos_dir: str | Path) -> Project:
    """The named project of a directory whose every project file is valid, refused when it has a fault."""
    found = next((project for project in load_projects(repos_dir) if project.name == name), None)
    if found is None:
        raise ProfileError(f"project {name} is missing at {Path(repos_dir) / f'{name}.json'}")
    if found.fault is not None:
        raise ProfileError(f"{found.path.name}: {found.fault}, at {found.path.parent}")
    return found
