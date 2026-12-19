"""Load and validate worker repo profiles."""

from collections.abc import Callable
from dataclasses import dataclass
import errno
import os
from pathlib import Path
import posixpath
import re
import stat

NAME_RULE = "[a-z][a-z0-9-]{0,31}"  # a project file's stem and a member key
NAME = re.compile(NAME_RULE)
_GITHUB = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_SEGMENT = r"(?![-.])(?![^/]*\.lock(?:/|\Z))[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*"
_BRANCH = rf"{_SEGMENT}(?:/{_SEGMENT})*"
BRANCH_PREFIX = re.compile(rf"{_BRANCH}/?")
_PATH_DIR = re.compile(r"/[A-Za-z0-9._@+ /-]*")
# A folder may have any name a disk gives it, but no control character (it would split a line or a request) and no lone surrogate (no text holds it).
FOLDER_PATH = re.compile(r"/(?!/)[^\x00-\x1f\x7f-\x9f\ud800-\udfff]*")
_OWNER_PATH = re.compile(r"(?!-)[A-Za-z0-9._@+-]+(?:/[A-Za-z0-9._@+-]+)*")
# ECMAScript trim includes BOM and excludes U+0085 and U+001C–U+001F.
_JS_SPACE = "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
_TEXT_FIELDS = ("installCmd", "gateCheck", "reviewerCheck", "mainJob", "toolchainCheck")
_PATTERNS = {
    "github": (_GITHUB, "must be owner/name"),
    "baseBranch": (rf"(?!HEAD\Z){_BRANCH}", "must be a branch name"),  # git refuses HEAD as a branch name
    "mainWorkflow": (r"\.github/workflows/[A-Za-z0-9._-]+\.ya?ml", "must be .github/workflows/<file>.yml"),
}
MEMBER_FIELDS = {*_PATTERNS, *_TEXT_FIELDS, "pathPrepend", "ownerPaths", "evalFixture",
                 "goalFile", "hostedReviewRepoId", "local", "gateCmd"}  # gateCmd is no setting: it stays here so `member_problems` refuses it by name
# What any member may leave out: only a member the worker delivers to needs them. What a member does set is checked all the same.
_DELIVERY = frozenset({"installCmd", "gateCheck", "reviewerCheck", "mainWorkflow", "mainJob", "pathPrepend"})
# Folder and hosted fixtures share evalFixture. Only GitHub members carry the hosted gate contract.
_GITHUB_ONLY = ("github", "gateCheck", "reviewerCheck", "mainWorkflow", "mainJob", "hostedReviewRepoId")

# Where a PR changes the checks it is judged by: `pr-ready` merges one only on the owner's approval, so a profile with no `ownerPaths` asks about these.
GATE_FILES = (".github/workflows", ".github/actions", ".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")


# Lattice delivers to a folder and GitHub is reached only when the owner presses Publish: a repository named by `github` is no member.
GITHUB_REFUSED = "Lattice no longer merges on GitHub: open its folder on this Mac and give that folder as `local`"


class ProfileError(ValueError):
    """The selected profile cannot be used."""


@dataclass(frozen=True)
class GithubSettings:
    """The values only a GitHub repo has. `gate_check`, `main_workflow` and `main_job` are all "" for a repo that names no gate: what GitHub
    requires of its pull requests is then what holds a merge."""

    repo: str
    gate_check: str
    reviewer_check: str | None  # none when the repo enrols no CI review: the local verifier and `evidence/verified` stand in
    main_workflow: str
    main_job: str


@dataclass(frozen=True, repr=False)
class RepoProfile:
    origin: str  # what `rundir` clones from: owner/name, or the absolute path of a local folder
    base_branch: str  # "" for a folder delivered to `by_branch`, until a stage runs for an ask: then the ask's branch
    install_cmd: str  # "" when none is set: a session finds the repo's own
    path_prepend: tuple[str, ...]
    branch_prefix: str
    toolchain_check: str | None
    name: str  # the project file's stem, which is the queue's repo name; see lattice/state/queue_inputs.py
    live: bool
    hub: GithubSettings | None
    project: str | None = None
    ask_token_budget: int | None = None
    hosted_review_repo_id: int | None = None
    goal_file: str | None = None
    eval_fixture: bool = False  # a folder Lattice owns for the eval, which `eval reset` may put back to its tag
    owner_paths: tuple[str, ...] = GATE_FILES

    def owner_path(self, path: str) -> bool:
        """Match paths and directory descendants in any letter case, as pr-ready and the host file system do."""
        path = path.casefold()
        if self.goal_file and path == self.goal_file.casefold():
            return True
        return any(path == entry or path.startswith(f"{entry}/") for entry in (entry.casefold() for entry in self.owner_paths))

    @property
    def local(self) -> bool:
        return self.hub is None

    @property
    def by_branch(self) -> bool:
        """A folder: each ask's change is delivered to a branch of its own there, and no gate runs."""
        return self.local

    def _github(self) -> GithubSettings:
        if self.hub is None:
            raise ProfileError(f"profile {self.name} names a local folder, which has no GitHub settings")
        return self.hub

    @property
    def github(self) -> str:
        return self._github().repo

    @property
    def gate_check(self) -> str:
        return self._github().gate_check

    @property
    def reviewer_check(self) -> str | None:
        """The hosted review's check, required only by a repo that enrols one: none, and the gate check alone, otherwise."""
        return self._github().reviewer_check

    @property
    def main_workflow(self) -> str:
        return self._github().main_workflow

    @property
    def main_job(self) -> str:
        return self._github().main_job


def read_private_file(path: Path, label: str) -> str:
    if not path.is_absolute():
        raise ProfileError(f"{label} must be an absolute path: {path}")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        reason = {errno.ENOENT: "missing", errno.ELOOP: "must be a regular file"}.get(
            error.errno, "cannot be opened",
        )
        raise ProfileError(f"{label} {reason} at {path}") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ProfileError(f"{label} must be a regular file at {path}")
        if info.st_nlink != 1:
            raise ProfileError(f"{label} must have exactly one link at {path}")
        if info.st_mode & 0o077:
            raise ProfileError(f"{label} must not be group/world accessible at {path}")
        if info.st_uid != os.getuid():
            raise ProfileError(f"{label} must be owned by the current user at {path}")
        with os.fdopen(fd, encoding="utf-8", errors="replace", closefd=False, newline="") as file:
            raw = file.read().strip(_JS_SPACE)
    except OSError:
        raise ProfileError(f"{label} cannot be read at {path}") from None
    finally:
        os.close(fd)
    if not raw:
        raise ProfileError(f"{label} is empty at {path}")
    return raw


def _owner_path(entry: object) -> bool:
    """Plain path parts joined by single `/`, none `.` or `..`: one a changed file's path can equal or sit under, never a glob."""
    return isinstance(entry, str) and bool(_OWNER_PATH.fullmatch(entry)) and not {".", ".."} & set(entry.split("/"))


def _list_problems(data: dict, key: str, valid: Callable[[object], bool], message: str) -> list[str]:
    """An absent key is an empty list; each entry that is not valid is one problem, named by its index."""
    entries = data.get(key, [])
    if not isinstance(entries, list):
        return [f"{key}: must be an array"]
    return [f"{key}.{index}: {message}" for index, entry in enumerate(entries) if not valid(entry)]


def _normalized_dir(path: str) -> str:
    normalized = posixpath.normpath("/" + path.lstrip("/"))
    if normalized != "/" and path.endswith("/"):
        return normalized + "/"
    return normalized


def _flag_problems(data: dict) -> list[str]:
    """The boolean `evalFixture` and the positive integer `hostedReviewRepoId`."""
    problems = []
    if not isinstance(data.get("evalFixture", False), bool):
        problems.append("evalFixture: must be true or false")
    if "hostedReviewRepoId" in data and (type(data["hostedReviewRepoId"]) is not int or data["hostedReviewRepoId"] < 1):
        problems.append("hostedReviewRepoId: must be a positive integer repository ID")
    if "hostedReviewRepoId" in data and "reviewerCheck" not in data:
        problems.append("reviewerCheck: required with hostedReviewRepoId, whose review is that check")
    return problems


def _local_problems(data: dict) -> list[str]:
    """`local` is a normalised absolute path, and nothing about GitHub goes with it."""
    problems = []
    path = data["local"]
    if not isinstance(path, str) or not FOLDER_PATH.fullmatch(path) or posixpath.normpath(path) != path:
        problems.append("local: must be a normalised absolute folder path with no control character")
    problems += [f"{key}: not allowed with local" for key in _GITHUB_ONLY[1:] if key in data]
    return problems


def _pattern_problems(data: dict, local: bool, absent: frozenset[str]) -> list[str]:
    problems = []
    for key, (pattern, message) in _PATTERNS.items():
        if (local and key in _GITHUB_ONLY) or key in absent or key == "github":  # `github` is refused by name, never matched
            continue
        entry = data.get(key)
        if not isinstance(entry, str) or not re.fullmatch(pattern, entry):
            problems.append(f"{key}: {message}")
    return problems


def member_problems(data: dict) -> list[str]:
    """What is wrong with one member's fields, each as `field: reason`; the stripped text values are written back into `data`. A
    member may leave out what only delivering to it needs, which for a local folder includes its base branch."""
    local = "local" in data
    absent = (_DELIVERY | {"baseBranch"} if local else _DELIVERY) - data.keys()
    problems = _local_problems(data) if local else []
    if "github" in data:
        problems.append(f"github: {GITHUB_REFUSED}")
    elif not local:
        problems.append("local: must be the absolute path of a folder on this Mac")
    if "gateCmd" in data:
        problems.append("gateCmd: Lattice no longer runs a gate in a folder. Delete this setting: "
                        "each change now waits on a branch in the folder until you press Publish")
    problems += _pattern_problems(data, local, absent)
    for key in ("installCmd", "toolchainCheck") if local else _TEXT_FIELDS:
        if (key == "toolchainCheck" and key not in data) or key in absent:
            continue
        entry = data.get(key)
        if not isinstance(entry, str) or not (entry := entry.strip(_JS_SPACE)):
            problems.append(f"{key}: must be a non-empty string")
        elif re.search(r"[\x00-\x1f\x7f]", entry):
            problems.append(f"{key}: must be one line")
        else:
            data[key] = entry
    paths = data.get("pathPrepend", [] if "pathPrepend" in absent else None)
    if not isinstance(paths, list):
        problems.append("pathPrepend: must be an array")
    else:
        for index, entry in enumerate(paths):
            if not isinstance(entry, str) or not _PATH_DIR.fullmatch(entry):
                problems.append(f"pathPrepend.{index}: entries must be absolute directories of letters, digits and . _ @ + space - /, with no placeholder or ':'")
            elif _normalized_dir(entry) != entry:
                problems.append(f"pathPrepend.{index}: entries must be normalized absolute directories")
    problems += _list_problems(data, "ownerPaths", _owner_path,
                               "entries must be plain relative paths of letters, digits and . _ @ + - joined by '/', with no '.' or '..' part")
    if "goalFile" in data and not _owner_path(data["goalFile"]):
        problems.append("goalFile: must be a plain repository-relative file path")
    return problems + _flag_problems(data)


def member_profile(data: dict, name: str, project: str, branch_prefix: str, ask_token_budget: int | None) -> RepoProfile:
    """The profile of one member that `member_problems` found nothing wrong with, in the project file `name` of key `project`, whose
    top level gives the ask token budget."""
    local = "local" in data
    hub = None if local else GithubSettings(
        repo=data["github"], gate_check=data["gateCheck"], reviewer_check=data.get("reviewerCheck"), main_workflow=data["mainWorkflow"],
        main_job=data["mainJob"],
    )
    return RepoProfile(
        origin=data["local"] if local else data["github"], base_branch=data["baseBranch"], install_cmd=data["installCmd"],
        path_prepend=tuple(data["pathPrepend"]), branch_prefix=branch_prefix, toolchain_check=data.get("toolchainCheck"), name=name,
        owner_paths=GATE_FILES + tuple(data.get("ownerPaths", ())) if local else tuple(data.get("ownerPaths", GATE_FILES)),
        live=True, hub=hub, project=project,
        ask_token_budget=ask_token_budget, goal_file=data.get("goalFile"), hosted_review_repo_id=data.get("hostedReviewRepoId"),
        eval_fixture=data.get("evalFixture", False),
    )


def branch_for(profile: RepoProfile, identifier: str) -> str:
    return profile.branch_prefix + identifier.lower()
