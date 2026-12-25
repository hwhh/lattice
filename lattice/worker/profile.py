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
_SEGMENT = r"(?![-.])(?![^/]*\.lock(?:/|\Z))[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*"
_BRANCH = rf"{_SEGMENT}(?:/{_SEGMENT})*"
BRANCH_PREFIX = re.compile(rf"{_BRANCH}/?")
_PATH_DIR = re.compile(r"/[A-Za-z0-9._@+ /-]*")
# A folder may have any name a disk gives it, but no control character (it would split a line or a request) and no lone surrogate (no text holds it).
FOLDER_PATH = re.compile(r"/(?!/)[^\x00-\x1f\x7f-\x9f\ud800-\udfff]*")
_OWNER_PATH = re.compile(r"(?!-)[A-Za-z0-9._@+-]+(?:/[A-Za-z0-9._@+-]+)*")
# ECMAScript trim includes BOM and excludes U+0085 and U+001C–U+001F.
_JS_SPACE = "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
_BASE_BRANCH = rf"(?!HEAD\Z){_BRANCH}"  # git refuses HEAD as a branch name
# Settings of the GitHub merge route, which is gone: a member that sets one is refused by name. `github` and `gateCmd` are refused with their own words.
_REFUSED = ("gateCheck", "reviewerCheck", "mainWorkflow", "mainJob", "hostedReviewRepoId")
MEMBER_FIELDS = {"baseBranch", "installCmd", "toolchainCheck", "pathPrepend", "ownerPaths", "evalFixture", "goalFile", "local",
                 "github", "gateCmd", *_REFUSED}  # the last three are no settings: they stay here so `member_problems` refuses them by name

# Where a PR changes the checks it is judged by: a change to one is the owner's to approve, so a profile with no `ownerPaths` asks about these.
GATE_FILES = (".github/workflows", ".github/actions", ".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")


# Lattice delivers to a folder and GitHub is reached only when the owner presses Publish: a repository named by `github` is no member.
GITHUB_REFUSED = "Lattice no longer merges on GitHub: open its folder on this Mac and give that folder as `local`"


class ProfileError(ValueError):
    """The selected profile cannot be used."""


@dataclass(frozen=True, repr=False)
class RepoProfile:
    origin: str  # what `rundir` clones from: the absolute path of the owner's folder
    base_branch: str  # "" until a stage runs for an ask: then the ask's branch
    install_cmd: str  # "" when none is set: a session finds the repo's own
    path_prepend: tuple[str, ...]
    branch_prefix: str
    toolchain_check: str | None
    name: str  # the project file's stem, which is the queue's repo name; see lattice/state/queue_inputs.py
    live: bool
    project: str | None = None
    ask_token_budget: int | None = None
    goal_file: str | None = None
    eval_fixture: bool = False  # a folder Lattice owns for the eval, which `eval reset` may put back to its tag
    owner_paths: tuple[str, ...] = GATE_FILES

    def owner_path(self, path: str) -> bool:
        """Match paths and directory descendants in any letter case, as the host file system does."""
        path = path.casefold()
        if self.goal_file and path == self.goal_file.casefold():
            return True
        return any(path == entry or path.startswith(f"{entry}/") for entry in (entry.casefold() for entry in self.owner_paths))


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
    """The boolean `evalFixture`."""
    return [] if isinstance(data.get("evalFixture", False), bool) else ["evalFixture: must be true or false"]


def _local_problems(data: dict) -> list[str]:
    """`local` is a normalised absolute path, and nothing about GitHub goes with it."""
    problems = []
    path = data["local"]
    if not isinstance(path, str) or not FOLDER_PATH.fullmatch(path) or posixpath.normpath(path) != path:
        problems.append("local: must be a normalised absolute folder path with no control character")
    problems += [f"{key}: not allowed with local" for key in _REFUSED if key in data]
    return problems


def member_problems(data: dict) -> list[str]:
    """What is wrong with one member's fields, each as `field: reason`; the stripped text values are written back into `data`. A
    folder may leave out its base branch, install command and path prepend."""
    problems = _local_problems(data) if "local" in data else ["local: must be the absolute path of a folder on this Mac"]
    if "github" in data:
        problems.append(f"github: {GITHUB_REFUSED}")
    if "gateCmd" in data:
        problems.append("gateCmd: Lattice no longer runs a gate in a folder. Delete this setting: "
                        "each change now waits on a branch in the folder until you press Publish")
    if "baseBranch" in data and not (isinstance(data["baseBranch"], str) and re.fullmatch(_BASE_BRANCH, data["baseBranch"])):
        problems.append("baseBranch: must be a branch name")
    for key in ("installCmd", "toolchainCheck"):
        if key not in data:
            continue
        entry = data[key]
        if not isinstance(entry, str) or not (entry := entry.strip(_JS_SPACE)):
            problems.append(f"{key}: must be a non-empty string")
        elif re.search(r"[\x00-\x1f\x7f]", entry):
            problems.append(f"{key}: must be one line")
        else:
            data[key] = entry
    paths = data.get("pathPrepend", [])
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
    return RepoProfile(
        origin=data["local"], base_branch=data["baseBranch"], install_cmd=data["installCmd"], path_prepend=tuple(data["pathPrepend"]),
        branch_prefix=branch_prefix, toolchain_check=data.get("toolchainCheck"), name=name,
        owner_paths=GATE_FILES + tuple(data.get("ownerPaths", ())), live=True, project=project,
        ask_token_budget=ask_token_budget, goal_file=data.get("goalFile"), eval_fixture=data.get("evalFixture", False),
    )


def branch_for(profile: RepoProfile, identifier: str) -> str:
    return profile.branch_prefix + identifier.lower()


def accepted_name(profile: RepoProfile, identifier: str, issue_id: str) -> str:
    """What the controller's clone keeps an issue's accepted work as. An identifier comes back when a project is removed and opened again; the id never does."""
    return f"{branch_for(profile, identifier)}-{issue_id}"
