"""The run directory of one phase: a throwaway clone, an empty GitHub config directory and room for settings."""

from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from enum import Enum
import errno
import fcntl
import hashlib
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
from time import time

from lattice.domain.scrub import cut
from lattice.worker.agent_user import AgentUser, open_to_owner
from lattice.worker.journal import REQUEST_ID, request_slot
from lattice.worker.oracle_process import OracleCleanupError, cleanup_oracle_process
from lattice.worker.processes import ProcessError, ProcessSpawnError, run_bounded
from lattice.worker.profile import NAME
from lattice.worker.project import clone_name, folder_hash

from .app_token import AppTokenError
from .inrun import InRunError, make_dir, open_dir, read_file, write_file
from .kept import is_kept
from .session import EVIDENCE_DIR, Controller, controller_env
from .snapshot import SnapshotError, copy_folder, identities, within

_COMMIT = re.compile(r"[0-9a-f]{40}")
_BRANCH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._/-]*")
_REPOSITORY = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]*)/([A-Za-z0-9][A-Za-z0-9._-]*)")
_GIT = ("git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false")
_GIT_DEADLINE_MS = 120_000
_GIT_OUTPUT_BYTES = 1024 * 1024
_NAMES_BYTES = 64 * 1024 * 1024  # a list of paths, which grows with the repository: a change may touch every file of a large one
_POINTER_BYTES = 4096  # four times the longest path macOS opens
_BUNDLE_BYTES = 64 * 1024 * 1024
_DELIVERY_ROOM = 2 * _BUNDLE_BYTES  # a delivery and what git unpacks of it
_CHECKED_OUT = "refs/lattice/HEAD"  # in the controller's clone: the commit a folder has checked out
_CAPTURED = "captured"  # under `clones`: the copies of the folders that have no git
_STAGING = "staging"  # beside them: what is being copied
_REBUILD = "rebuild-"  # beside the clones: one being made again
_UNFINISHED = ("clones/check-*", f"clones/{_REBUILD}*", "clones/tmp*", "state/*.json.*.tmp", "state/slots/*/*.json.*.tmp", f"{EVIDENCE_DIR}/*/*.json.*.tmp")
_LEFT_OUT_SHOWN = 20  # paths a capture's message names
_CAPTURE_KEPT_S = 24 * 60 * 60  # longer than any run, so no session still reads a capture deleted after it
PM_PREFIX = "pm-"  # the PM names its run directory this; no slot owns one
_REGULAR = {"100644", "100755"}
_EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}


class RunDirError(RuntimeError):
    """Controller git failed, or an input was not one the run directory accepts."""


class ControllerGitError(RunDirError):
    """Controller git could not start, or its disk is full: the worker's trouble, whatever it was about to read."""


class GitFailed(RunDirError):
    """Git ran to its end and refused: what it was asked or what it read is why."""


class MergeConflict(RunDirError):
    """Git merged two commits and they conflict: the work's trouble, not git's."""


class GitLoginError(ControllerGitError):
    """Controller git has no login to run with."""


class FolderError(RunDirError):
    """Git could not read a local folder. It is that folder's trouble alone, so its ask parks and the worker is not struck."""

    def __init__(self, folder: str, why: str):
        super().__init__(f"{folder}: {why}")
        self.folder = folder


class PushRefused(RunDirError):
    """GitHub's receive refused a push: an App without the `workflows` permission is refused a change to a workflow file. `text` is
    GitHub's whole refusal, for classifying it; the message is its first 300 characters, for showing."""

    def __init__(self, text: str):
        super().__init__(cut(text, 300))
        self.text = text


class PushResult(Enum):
    UPDATED = "updated"
    UP_TO_DATE = "up-to-date"
    STALE = "stale"


@dataclass(frozen=True, slots=True)
class Run:
    path: Path
    root: Path  # the private root, where the run's conversation bindings are kept
    empty: bool = False  # controller-created decision directory, with no checkout

    @property
    def repo(self) -> Path:
        return self.path / "repo"

    @property
    def build_git(self) -> Path:
        return self.path / "build.git"

    @property
    def gh(self) -> Path:
        return self.path / "gh"

    @property
    def cache(self) -> Path:
        return self.path / "cache"

    @property
    def settings(self) -> Path:
        return self.path / "settings.json"

    @property
    def pictures(self) -> Path:
        return self.path / "pictures"


def run_at(root: Path, runs: Path, request_id: str, *, empty: bool = False) -> Run:
    return Run(runs / request_id, root, empty)


def _identity(path: Path) -> str:
    info = path.lstat()
    return f"{info.st_dev}:{info.st_ino}"


def owns_run(run: Run) -> bool:
    """A kept build may outlive a change of runsDir. Never follow a same-name replacement."""
    try:
        info = run.path.lstat()
        return stat.S_ISDIR(info.st_mode) and (run.root / "state" / "runs" / run.path.name).read_text() == f"{info.st_dev}:{info.st_ino}"
    except FileNotFoundError:
        return False


def carries_build(run: Run) -> bool:
    """Whether a session can still work in a kept build's directory: its checkout is the one `prepare_branch` made, and no link or other entry is where
    a folder belongs. Its sessions could write all of it, so it is read through descriptors that follow no link, and git is not run in it."""
    linked = run.build_git / "worktrees" / run.repo.name
    try:
        for needed in (run.build_git / "objects", run.build_git / "refs"):
            with open_dir(run.path, needed):
                pass
        for folder, name in ((run.repo, ".git"), (run.build_git, "HEAD"), (linked, "HEAD")):
            with open_dir(run.path, folder) as fd:
                if not stat.S_ISREG(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                    return False
        for made in (run.path / "brief", run.gh, run.cache, run.path / "tmp", run.pictures):  # made again where they are missing
            if os.path.lexists(made):
                with open_dir(run.path, made):
                    pass
        pointer = read_file(run.path, run.repo / ".git", _POINTER_BYTES)
        return pointer.strip() == f"gitdir: ../{linked.relative_to(run.path)}".encode() and not run.settings.is_dir(follow_symlinks=False)
    except (InRunError, FileNotFoundError, PermissionError):  # any other failure is this Mac's, and says nothing of the work
        return False


def _make(run: Run) -> None:
    """Make the run directory and the root's note that it made this very one: the note holds the directory's device and
    inode, and `remove` deletes only a directory that matches. runsDir may hold anything else, and a note left by an
    older runsDir names no directory of this one. A crash before the identity is written leaves an empty note: a leaked
    directory, never a deleted foreign one."""
    notes = run.root / "state" / "runs"
    notes.mkdir(mode=0o700, parents=True, exist_ok=True)
    note = notes / run.path.name
    try:
        note.touch(exist_ok=False)
    except FileExistsError:
        raise RunDirError(f"run {run.path.name} is still pending cleanup") from None
    try:
        run.path.mkdir(mode=0o700)
    except FileExistsError:
        note.unlink()
        raise RunDirError(f"run {run.path.name} already exists in the runs directory") from None
    note.write_text(_identity(run.path))


def empty_run(root: Path, runs: Path, name: str) -> Run:
    """Create the empty work directory for a decision or provider probe."""
    run = run_at(root, runs, name, empty=True)
    _make(run)
    make_dir(run.path, run.repo)
    return run


def picture_paths(run: Run, pictures: Sequence[tuple[str, bytes]]) -> list[Path]:
    """`1.png`, `2.jpg`, ...: numbered, the extension from the stored type. The uploaded name is never used."""
    return [run.pictures / f"{number}.{_EXTENSIONS[kind]}" for number, (kind, _) in enumerate(pictures, 1)]


def write_pictures(run: Run, pictures: Sequence[tuple[str, bytes]]) -> None:
    """Beside the clone, never inside it: a private directory made with an exclusive mkdir, each file read-only."""
    if not pictures:
        return
    make_dir(run.path, run.pictures)
    for path, (_, data) in zip(picture_paths(run, pictures), pictures, strict=True):
        write_file(run.path, path, data, 0o400)


def _owner_name(github: str) -> tuple[str, str]:
    match = _REPOSITORY.fullmatch(github)
    if not match:
        raise RunDirError("repository must be owner/name")
    return match[1], match[2]


def github_url(github: str) -> str:
    _owner_name(github)
    return f"https://github.com/{github}.git"


@contextmanager
def _at_work(repository: Path | None) -> Generator[tuple[int, ...]]:
    """A shared lock on the directory of a repository for the git that writes there, which inherits it: it outlives a killed worker as that git does."""
    if repository is None:
        yield ()
        return
    try:
        descriptor = os.open(repository, os.O_RDONLY)
    except OSError as error:
        raise RunDirError(f"a repository cannot be opened: {error.strerror}") from error
    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH)
        yield (descriptor,)
    finally:
        os.close(descriptor)


def _abandoned(clone: Path) -> bool:
    """Whether no git writes in the clone any more, a killed worker's included. The caller holds the clones' lock, so none starts."""
    try:
        descriptor = os.open(clone, os.O_RDONLY)
    except OSError:  # git says why
        return False
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    finally:
        os.close(descriptor)
    return True


def _git(
    controller: Controller, cwd: Path, verb: str, *args: str, git_dir: Path | None = None, work_tree: Path | None = None,
    config: Sequence[str] = (), env: Mapping[str, str] | None = None, strip: bool = True, deadline_ms: int = _GIT_DEADLINE_MS, login: bool = False,
    max_bytes: int = _GIT_OUTPUT_BYTES,
) -> str:
    """Controller git with its own fixed environment. Given a repository, git is told which and never searches for one.
    `strip` False keeps the output byte for byte. `login` is for the call that really goes to GitHub: only it asks for the controller's token,
    so reading or fetching a folder on this Mac needs none."""
    where = tuple(part for entry in config for part in ("-c", entry))
    where += () if git_dir is None else (f"--git-dir={git_dir}",)
    where += () if work_tree is None else (f"--work-tree={work_tree}",)
    written = {"clone": cwd, "fetch": git_dir, "update-ref": git_dir}.get(verb)  # by the verbs that lock files there
    try:
        with _at_work(written) as held:
            result = run_bounded((*_GIT, *where, verb, *args), cwd=cwd, env={**controller_env(controller, login=login), **(env or {})},
                                 deadline_ms=deadline_ms, max_output_bytes=max_bytes, pass_fds=held)
    except AppTokenError as error:
        raise GitLoginError(f"git {verb} could not run: {error}") from error
    except ProcessSpawnError as error:
        raise ControllerGitError(f"git {verb} could not run: {error}") from error
    except ProcessError as error:
        raise RunDirError(f"git {verb} could not run: {error}") from error
    if verb == "merge-tree" and result.status == 1 and result.stdout:  # git also exits 1 for a commit it does not have, and prints no tree then
        raise MergeConflict("git merge-tree found a conflict")
    if result.timed_out or result.status != 0:
        full = os.strerror(errno.ENOSPC)  # or in git's own words; git deletes what it wrote as it fails, so the space may be back, and may say this after its first lines
        told = sorted(result.stderr.strip().splitlines(), key=lambda line: not line.startswith("remote: "))  # the side that read the repository says why, and either side may be heard first
        if any(line.rstrip(" .").endswith((full, "Out of diskspace")) for line in told):  # the reason ends a line; a folder's own name is quoted in one
            raise ControllerGitError(f"git {verb} failed: {full}")
        reason = "\n".join(line for line in told if not line.removeprefix("remote: ").startswith("warning: "))  # a partial clone's failure starts with one
        why = f"it was not done in {deadline_ms // 1000} seconds" if result.timed_out else cut(reason, 300)
        raise (GitFailed if result.status else RunDirError)(f"git {verb} failed: {why}")
    return result.stdout.strip() if strip else result.stdout


def is_folder(origin: str) -> bool:
    """Whether an origin is a local folder's absolute path, not GitHub's owner/name."""
    return origin.startswith("/")


def shown_origin(origin: str) -> str:
    """An origin as a session is told it: a folder's name alone, as what a session says is read by members."""
    return os.path.basename(origin) if is_folder(origin) else origin


def rename_paths(text: str, names: Mapping[str, str]) -> str:
    """`text` with each path of `names`, as spelled or with its links followed, replaced by its name."""
    spelled = {path: name for folder, name in names.items() for path in (folder, os.path.realpath(folder))}
    for path in sorted(spelled, key=len, reverse=True):
        text = re.sub(re.escape(path), lambda _, name=spelled[path]: name, text, flags=re.IGNORECASE)
    return text


def without_paths(text: str, folders: Iterable[str]) -> str:
    """`text` as an ask may record it, which members read: each of `folders` is its name alone, as spelled or with its links followed. Any
    other absolute path (a linked work tree's repository, or one a cut left short) goes, with what follows it: nothing says where it ends."""
    text = rename_paths(text, {folder: os.path.basename(folder) for folder in folders})
    return re.sub(r"(?<![\w.])/.*", "(path not shown)", text, flags=re.DOTALL)


def _location(root: Path, origin: str) -> tuple[str, Path]:
    """Where an origin is fetched from and where the controller keeps its bare clone."""
    if is_folder(origin):
        return origin, root / "clones" / clone_name(origin)
    _owner_name(origin)  # refuses what is not owner/name
    return github_url(origin), root / "clones" / clone_name(origin)


def clone_path(root: Path, origin: str) -> Path:
    return _location(root, origin)[1]


@contextmanager
def _clones_locked(folder: Path) -> Generator[None]:
    """A lock on the `clones` folder itself, so nothing is left on disk: slots share the controller clones, and a fetch
    (a refresh or a session's bundle) must not run beside another fetch or a clone from it. One lock serves every repo."""
    folder.mkdir(mode=0o700, exist_ok=True)
    descriptor = os.open(folder, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def takes_files(place: Path) -> bool:
    """Whether the disk still takes what git writes in `place`. The files already in there are not asked: only the controller writes them."""
    try:
        with tempfile.TemporaryFile(dir=place) as file:
            file.write(bytes(1024 * 1024))
    except OSError:
        return False
    return True


def disk_full(folder: str) -> bool:
    """Whether the disk that holds the objects of the owner's folder has no room for a delivery. Not when it cannot be read: a delivery says why."""
    try:
        return shutil.disk_usage(_git_dirs(Path(folder))[1]).free < _DELIVERY_ROOM
    except (OSError, IndexError, RunDirError):
        return False


@contextmanager
def folder_failures(origin: str, writes: Path | None = None) -> Generator[None]:
    """A failure of git while it reads a local folder is a FolderError naming it; GitHub's stays what it is, and so does
    the controller's own, as where `writes`, the place git writes to, takes no files."""
    try:
        yield
    except ControllerGitError:
        raise
    except RunDirError as error:
        if not is_folder(origin) or (writes is not None and not takes_files(writes)):
            raise
        raise FolderError(origin, str(error).splitlines()[0]) from error


def _adopt_old_clone(controller: Controller, clone: Path, folder: str) -> None:
    """Clones were once named by the folder's name alone. One of this very folder is renamed, so a change already built, whose
    commits only its refs hold, goes on; one of another folder of that name is left to it."""
    old = clone.with_name(f"local-{Path(folder).name}")
    if clone.exists() or not old.exists():
        return
    if _git(controller, old, "config", "--default", "", "--get", "remote.origin.url", git_dir=old, strip=False).removesuffix("\n") == folder:
        old.rename(clone)


def _pointed(file: Path, prefix: str = "") -> Path:
    """The place a file of git's names, read no further than a path can be: the folder's owner, or a program, may have made it any size.
    Refused unless it is found, as git may open what Python does not find: it reads a path up to a NUL, and follows one too long to open whole."""
    if not file.is_file():
        raise RunDirError(f"its {file.name} is not a regular file")
    with file.open("rb") as opened:
        text = opened.read(_POINTER_BYTES + 1)
    if len(text) > _POINTER_BYTES:
        raise RunDirError(f"its {file.name} is too long to name a git directory")
    if b"\0" in text:
        raise RunDirError(f"its {file.name} holds a NUL, so it names no git directory")
    try:
        return (file.parent / os.fsdecode(text).rstrip("\r\n").removeprefix(prefix)).resolve(strict=True)
    except OSError as error:
        raise RunDirError(f"its {file.name} names a place that cannot be read: {error.strerror}") from error


def _git_dirs(folder: Path) -> list[Path]:
    """Where a folder's `.git` leads: its git directory, which a file there may name, the one a linked work tree shares, and
    what either links to, as `git-new-workdir` does for commits and branches. None without one."""
    git_dir = folder / ".git"
    if not os.path.lexists(git_dir):
        return []
    git_dir = _pointed(git_dir, "gitdir: ") if git_dir.is_file() else git_dir.resolve(strict=True)
    if os.path.lexists(git_dir / ".git"):
        raise RunDirError("its git directory holds another .git, which git would read instead")
    shared = git_dir / "commondir"
    common = _pointed(shared) if os.path.lexists(shared) else git_dir
    return [git_dir, common, *(entry for place in {git_dir, common} for entry in place.iterdir() if entry.is_symlink() and entry.exists())]


def _protected(controller: Controller, folder: str) -> set[tuple[int, int]]:
    """What no session may read, once neither the folder nor its git directory is in it: either may lead elsewhere since it was opened.
    Git then opens the path itself, so a program that swaps the folder in between is not caught: one that runs as the owner can read those places without Lattice, and a folder
    that others may write is not one to open."""
    if controller.protected is None:
        raise RunDirError("what is private on this Mac is not known, so it is not read")
    try:
        protected = identities(controller.protected)
        private = any(within(place, protected) for place in (Path(folder), *_git_dirs(Path(folder))))
    except OSError as error:
        raise RunDirError(f"it cannot be read: {error.strerror}") from error
    if private:
        raise RunDirError("it is private to Lattice or holds credentials")
    return protected


def _has_git(controller: Controller, cwd: Path, folder: str, *, any_commit: bool) -> bool:
    """Whether there is a `.git`. With `any_commit`, whether there is a commit to read too: not in one that git reads and finds empty, its
    branch unborn. Git fails there on a damaged one, which a fetch can take for an empty one, and on any broken ref, so a base branch is
    asked only whether git can read the place at all: told to clone one it cannot, git reads `<folder>.git` beside it."""
    git_dir = Path(folder) / ".git"
    try:
        git_dir.lstat()
    except FileNotFoundError:
        return False
    except OSError as error:
        raise RunDirError(f".git cannot be read: {error.strerror}") from error
    if not any_commit:
        _git(controller, cwd, "rev-parse", "--git-dir", git_dir=git_dir)
        return True
    if _git(controller, cwd, "rev-list", "--all", "--max-count=1", git_dir=git_dir):
        return True
    _git(controller, cwd, "symbolic-ref", "HEAD", git_dir=git_dir)  # fails on branches it may not read, which rev-list passes over
    return False


def _drop_old_captures(root: Path) -> None:
    """Delete the captures of any folder that were not returned for a day, and what a kill left. The caller holds the lock."""
    captured = root / "clones" / _CAPTURED
    for capture in captured.glob("*/*"):
        if is_capture(capture) and capture.stat().st_mtime < time() - _CAPTURE_KEPT_S:
            # Whole or not there: a kill leaves no half of one to be returned later. Each to its own place: folders of the same files have captures of one name.
            capture.rename(Path(tempfile.mkdtemp(dir=captured, prefix=_STAGING)) / capture.name)
    for left in captured.glob(f"{_STAGING}*"):  # one that cannot be deleted is in nobody's way
        shutil.rmtree(left, ignore_errors=True)


def _capture(root: Path, controller: Controller, folder: str, protected: set[tuple[int, int]]) -> Path:
    """The copy of a folder that has no git as it is now: a bare repository of one commit, named for it, and made only when there is none
    of these files. Each is apart, so a session's clone never holds what another capture held. Being returned sets its time.
    The caller holds the lock."""
    captured = root / "clones" / _CAPTURED
    captures = captured / folder_hash(folder)
    captures.mkdir(mode=0o700, parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(dir=captured, prefix=_STAGING))
    files = staging / "files"
    files.mkdir()
    try:
        left_out = copy_folder(Path(folder), files, protected)
        capture = _commit_files(controller, files, staging / "repo", captures, _capture_message(left_out))
        os.utime(capture)
    except SnapshotError as error:
        raise RunDirError(str(error)) from error
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return capture


def _capture_message(left_out: Sequence[str]) -> str:
    """What the answer session's brief says of the copy, in one line: what is left out is not for it to call missing."""
    named = ", ".join(repr(cut(path, 100)) for path in left_out[:_LEFT_OUT_SHOWN]) or "nothing"
    more = f" and {len(left_out) - _LEFT_OUT_SHOWN} more" if len(left_out) > _LEFT_OUT_SHOWN else ""
    return (f"A copy of the folder's files made when the ask started, with no history; its date means nothing. Left out by name or as not downloaded "
            f"from iCloud: {named}{more}. Also left out: links, what .gitignore names and places no session may read.")


def _commit_files(controller: Controller, files: Path, repo: Path, captures: Path, message: str) -> Path:
    """The capture of these files: the one there is, else `repo` moved in among the captures. The date is fixed, so the commit, which names it,
    follows from the files and the message alone."""
    _git(controller, files, "init", "--bare", "--quiet", "--template=", str(repo))
    _git(controller, files, "add", "--all", git_dir=repo, work_tree=files, config=("core.safecrlf=false",))  # else a warning for each file
    tree = _git(controller, files, "write-tree", git_dir=repo)
    commit = _git(controller, files, "commit-tree", "-m", message, tree, git_dir=repo, config=("user.name=Lattice", "user.email=lattice@localhost"),
                  env={"GIT_AUTHOR_DATE": "@0 +0000", "GIT_COMMITTER_DATE": "@0 +0000"})
    capture = captures / commit
    if not capture.exists():
        _git(controller, files, "update-ref", _CHECKED_OUT, commit, git_dir=repo)
        repo.rename(capture)
    return capture


def is_capture(clone: Path) -> bool:
    return _COMMIT.fullmatch(clone.name) is not None  # no clone of a repo or a git folder has such a name (clone_name)


def _clear_locks(clone: Path) -> None:
    """Delete the lock files a killed git left in the controller's clone, which git never does. The clone is `_abandoned`."""
    for lock in clone.rglob("*.lock"):
        lock.unlink()


def _clone(controller: Controller, url: str, clone: Path) -> None:
    # Quiet, so the first line of a failure is its reason. A folder is read as a remote is: linking its objects takes what was never committed
    # too, and fails on one the folder's own maintenance packs away meanwhile, as it does after a large commit.
    try:
        clone.mkdir()  # first, for git to hold its lock on
    except OSError as error:
        raise RunDirError(f"git clone failed: {error.strerror}") from error
    try:
        _git(controller, clone, "clone", "--quiet", "--bare", "--no-local", url, ".", login=not is_folder(url))
    except BaseException:
        shutil.rmtree(clone, ignore_errors=True)
        raise


def _fetch(controller: Controller, url: str, clone: Path) -> None:
    """The caller holds the clones' lock."""
    if not clone.exists():
        _clone(controller, url, clone)
        return
    abandoned = _abandoned(clone)
    if abandoned:
        _clear_locks(clone)
    try:
        remote = _git(controller, clone, "config", "--get", "remote.origin.url", git_dir=clone, strip=False).removesuffix("\n")  # a folder's name may end in a space
        ours = remote == url or (not is_folder(url) and remote.lower() == url.lower())
        if ours:
            _git(controller, clone, "fetch", "--update-shallow", "--prune", "origin", "+refs/heads/*:refs/heads/*", git_dir=clone, login=not is_folder(url))  # else git keeps the old commit of a shallow folder, and says nothing
    except ControllerGitError:
        raise
    except RunDirError as error:
        if not abandoned or not is_folder(url):
            raise
        try:
            _rebuild(controller, url, clone, error)
        except OSError as failed:
            raise ControllerGitError(f"a clone cannot be made again: {failed.strerror}") from failed
        return
    if not ours:
        raise RunDirError(f"clone {clone} has origin {remote}, not {url}")


def _rebuild(controller: Controller, folder: str, clone: Path, failure: RunDirError) -> None:
    """Make the clone again after `failure`, which was its own when the folder can be cloned afresh and is the folder's when not. It is a copy of the
    folder but for Lattice's refs: each one that can still be read is kept, else the clone stays as it was; work that is lost is built again (`results.rebuilt`)."""
    with tempfile.TemporaryDirectory(dir=clone.parent, prefix=_REBUILD) as scratch:
        fresh = Path(scratch) / clone.name
        try:
            _clone(controller, folder, fresh)
        except ControllerGitError:
            raise
        except RunDirError:
            raise failure from None
        print(f"making {clone.name} again: {cut(str(failure), 300)}", file=sys.stderr, flush=True)
        _keep_refs(controller, _readable(clone, fresh, Path(scratch) / "readable"), fresh)
        clone.rename(Path(scratch) / "damaged")
        fresh.rename(clone)


def _readable(damaged: Path, fresh: Path, view: Path) -> Path:
    """A view of the damaged clone with the fresh one's HEAD and config, so damage to those two alone loses nothing."""
    view.mkdir()
    for name in ("objects", "refs", "packed-refs", "shallow"):
        if (damaged / name).exists():
            (view / name).symlink_to(damaged / name)
    for name in ("HEAD", "config"):
        shutil.copyfile(fresh / name, view / name)
    return view


def _keep_refs(controller: Controller, damaged: Path, fresh: Path) -> None:
    """Fetch Lattice's refs, together or else one by one. One is left behind only when the damaged clone cannot walk it: any other failure ends this."""

    def fetch(refs: str) -> None:
        _git(controller, fresh, "fetch", "--quiet", "--update-shallow", "--no-tags", "--no-write-fetch-head", str(damaged), f"+{refs}:{refs}", git_dir=fresh)

    try:
        fetch("refs/lattice*")
        return
    except ControllerGitError:
        raise
    except RunDirError:
        pass
    try:
        listed = _git(controller, damaged, "for-each-ref", "--format=%(refname)", git_dir=damaged).splitlines()
    except GitFailed:
        return  # it holds no ref that git can name
    for ref in listed:
        if not ref.startswith("refs/lattice"):
            continue
        try:
            fetch(ref)
        except ControllerGitError:
            raise
        except RunDirError as error:
            if _walks(controller, damaged, ref):
                raise ControllerGitError(f"a clone cannot be made again: {error}") from error


def _walks(controller: Controller, clone: Path, ref: str) -> bool:
    """Whether the clone holds every object of `ref`, whole. Git names a damaged one but may still exit 0, or crash on it; a walk that ran out of time, or
    was killed with nothing said, tells nothing against it."""
    argv = (*_GIT, f"--git-dir={clone}", "rev-list", "--objects", "--verify-objects", "--quiet", ref)
    try:
        result = run_bounded(argv, cwd=clone, env=controller_env(controller, login=False), deadline_ms=_GIT_DEADLINE_MS, max_output_bytes=_GIT_OUTPUT_BYTES)
    except ProcessError as error:
        raise ControllerGitError(f"git rev-list could not run: {error}") from error
    return result.timed_out or not (result.status or result.stderr)


def refresh_clone(root: Path, controller: Controller, origin: str, *, checked_out: bool = False) -> Path:
    """The controller's own bare clone of the branches: clone it when absent, else fetch. `checked_out` also fetches the commit a
    folder has checked out, which no branch need hold, as `refs/lattice/HEAD`. With it a folder that has no git gives its capture, whose
    commit has that ref."""
    url, clone = _location(root, origin)
    with _clones_locked(clone.parent), folder_failures(origin, clone.parent):
        if is_folder(origin):
            protected = _protected(controller, origin)
            has_git = _has_git(controller, clone.parent, origin, any_commit=checked_out)
            if not has_git and not checked_out:
                raise RunDirError("it has no git repository with a commit")  # git would read one beside it, of its name and `.git`
            try:
                _drop_old_captures(root)
                if not has_git:
                    return _capture(root, controller, origin, protected)
            except OSError as error:
                raise ControllerGitError(f"a folder's copy cannot be kept: {error.strerror}") from error
            if _git(controller, clone.parent, "config", "--default", "sha1", "--get", "extensions.objectFormat", git_dir=Path(origin) / ".git") != "sha1":
                raise RunDirError("its repository names objects by SHA-256, which Lattice does not read: use a clone or copy of it that uses SHA-1")
            _adopt_old_clone(controller, clone, origin)
        _fetch(controller, url, clone)
        if checked_out:
            _git(controller, clone, "fetch", "--update-shallow", "origin", f"+HEAD:{_CHECKED_OUT}", git_dir=clone)
    return clone


def require_git(root: Path, controller: Controller) -> None:
    """Controller git starts, whatever it is then asked to read."""
    _git(controller, root, "version")


def base_head(clone: Path, controller: Controller, branch: str, *, cwd: Path | None = None) -> str:
    """The head of `branch` in a repository. `cwd` is where git starts: not in a folder of the owner's, so that one it may not enter is the
    folder's failure, not git's."""
    ref = f"refs/heads/{branch}"
    if not _git(controller, cwd or clone, "for-each-ref", f"--format=%(if:equals={ref})%(refname)%(then)x%(end)", ref, git_dir=clone):
        raise RunDirError(f"base branch {branch} not found")
    head = _git(controller, cwd or clone, "rev-parse", "--verify", f"{ref}^{{commit}}", git_dir=clone)
    if not _COMMIT.fullmatch(head):
        raise RunDirError("base branch head is not a commit")
    return head


def refreshed_base(root: Path, controller: Controller, origin: str, branch: str) -> tuple[Path, str]:
    """The refreshed clone and the head of `branch`. A folder with no branch named starts as `start_base` says."""
    clone = refresh_clone(root, controller, origin)
    with folder_failures(origin):
        return clone, base_head(clone, controller, branch)


def _entry(clone: Path, controller: Controller, head: str, path: str) -> tuple[str, str]:
    """The mode and size of the entry at this commit; a missing one is ("", "")."""
    listed = _git(controller, clone, "ls-tree", "--format=%(objectmode) %(objectsize)", head, "--", path, git_dir=clone)
    mode, _, size = listed.partition(" ")
    return mode, size


def regular_file(clone: Path, controller: Controller, head: str, path: str) -> bool:
    """Ask Git for the literal entry at this commit. A tree, symlink, gitlink or missing entry supplies no document."""
    return _entry(clone, controller, head, path)[0] in _REGULAR


def blob_lines(clone: Path, controller: Controller, head: str, path: str) -> int | None:
    """The number of lines of the regular file at `path` in commit `head`; None when there is none, or it is too large to
    read. The caller passes only a plain repository path (anchors.plain), which git can read only as itself."""
    mode, size = _entry(clone, controller, head, path)
    if mode not in _REGULAR or int(size) >= _GIT_OUTPUT_BYTES:
        return None
    body = _git(controller, clone, "cat-file", "blob", f"{head}:{path}", git_dir=clone, strip=False)
    return body.count("\n") + int(bool(body) and not body.endswith("\n"))


@dataclass(frozen=True, slots=True)
class UiFile:
    """A changed file at the head, as text, and its text at the merge-base (None: it was added, or had no regular file there)."""

    path: str
    head: str
    base: str | None


def _blob_text(clone: Path, controller: Controller, sha: str, limit: int) -> str | None:
    """The text of the blob `sha`; None past `limit` bytes or when it is not valid UTF-8 (git's output is decoded with replacement)."""
    if int(_git(controller, clone, "cat-file", "-s", sha, git_dir=clone)) > limit:
        return None
    text = _git(controller, clone, "cat-file", "blob", sha, git_dir=clone, strip=False)
    return None if "\N{REPLACEMENT CHARACTER}" in text else text


def ui_changes(
    clone: Path, controller: Controller, base: str, head: str, suffixes: Sequence[str], *, limit: int, max_files: int,
) -> tuple[list[UiFile], list[str]]:
    """The files with one of `suffixes` that `head` adds, edits or renames since its merge-base with `base`, read from the controller's
    clone, and `path: reason` for each such file that is not read: a mode other than a plain file (a symlink or gitlink), a blob over
    `limit` bytes or not UTF-8 text (at the head, or at the merge-base when it had a regular file there), or one past `max_files`. A pure rename (the same blob) is no change."""
    fork = _git(controller, clone, "merge-base", base, head, git_dir=clone)
    raw = _git(controller, clone, "diff", "--raw", "-z", "-M", "--no-abbrev", "--diff-filter=AMRT", "--no-ext-diff", "--no-textconv",
               fork, head, "--", *(f"*{suffix}" for suffix in suffixes), git_dir=clone, strip=False, max_bytes=_NAMES_BYTES)
    tokens = raw.split("\0")
    files, skipped = [], []
    at = 0
    while at + 1 < len(tokens):
        old_mode, new_mode, old_sha, new_sha, status = tokens[at].removeprefix(":").split(" ")
        step = 3 if status[0] == "R" else 2  # a rename names two paths, the new one last
        path = tokens[at + step - 1]
        at += step
        if old_sha == new_sha:
            continue
        if new_mode not in _REGULAR:
            skipped.append(f"{path}: not a regular file")
        elif len(files) >= max_files:
            skipped.append(f"{path}: past the first {max_files} files")
        elif (text := _blob_text(clone, controller, new_sha, limit)) is None:
            skipped.append(f"{path}: over {limit // 1024} KiB or not UTF-8 text")
        elif old_mode in _REGULAR and (before := _blob_text(clone, controller, old_sha, limit)) is None:
            skipped.append(f"{path}: its merge-base version is over {limit // 1024} KiB or not UTF-8 text")
        else:
            files.append(UiFile(path, text, before if old_mode in _REGULAR else None))
    return files, skipped


def diff_text(clone: Path, controller: Controller, base: str, head: str) -> str | None:
    """`git diff base head` of the controller's clone, as plain text with no diff driver run; None when git cannot give it
    (a commit is missing, or the diff is past the output bound), so the caller treats the text as unavailable."""
    try:
        return _git(controller, clone, "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames", base, head,
                    git_dir=clone, strip=False)
    except RunDirError:
        return None


def history(clone: Path, controller: Controller, head: str) -> tuple[str, ...]:
    """The last 20 first-parent commits of `head`, one `sha date subject` line each, for the answer session's brief. A subject is
    cut but for a capture's, which says what the copy lacks."""
    log = _git(controller, clone, "log", "--first-parent", "--max-count=20", "--format=%H %cs %s", head, git_dir=clone)
    return (log,) if is_capture(clone) else tuple(line[:200] for line in log.split("\n"))


def has_commit(clone: Path, controller: Controller, commit: str) -> bool:
    """Whether the controller's clone holds `commit`."""
    # A missing sha, or an object that is not a commit, prints nothing and exits 0.
    return _git(controller, clone, "rev-list", "--ignore-missing", "--no-walk", commit, git_dir=clone) == commit


def in_history(clone: Path, controller: Controller, head: str, commit: str) -> bool:
    """Whether `commit` is `head` or an ancestor of it, asked of the controller's clone."""
    if not has_commit(clone, controller, commit):
        return False
    return _git(controller, clone, "rev-list", "--count", f"{head}..{commit}", git_dir=clone) == "0"


def checked_out(controller: Controller, clone: Path, folder: str, base: str) -> bool:
    """Whether the folder, or a linked work tree of it, has `base` checked out. Asked of the folder's own git directory only."""
    with folder_failures(folder):
        listing = _git(controller, clone, "worktree", "list", "--porcelain", git_dir=Path(folder) / ".git")
    return f"branch refs/heads/{base}" in listing.splitlines()


def _run_dir(root: Path, controller: Controller, request_id: str) -> Run:
    if not REQUEST_ID.fullmatch(request_id):
        raise RunDirError("request id is not valid")
    run = run_at(root, controller.runs, request_id)
    _make(run)
    make_dir(run.path, run.gh)
    return run


def _clone_to(
    root: Path, controller: Controller, origin: str, clone: Path, where: Path, commit: str, *, bare: bool = False, also: Sequence[str] = (),
) -> None:
    """The session's own clone of `clone`, the controller's, holding `commit` and the commits of `also` (a folder's only), origin set to GitHub, nothing
    checked out and no word of where it came from, as members read what a session says. One of a folder takes only what is committed: the controller's, made
    by an earlier build, may also hold what its owner staged and never committed."""
    url, _ = _location(root, origin)
    copied = "--no-local" if is_folder(origin) else "--no-hardlinks"
    git_dir = where if bare else where / ".git"
    with _clones_locked(root / "clones"), folder_failures(origin, where.parent):
        _git(controller, where.parent, "clone", "--quiet", copied, "--bare" if bare else "--no-checkout", str(clone), where.name, config=("core.logAllRefUpdates=false",))
        if is_folder(origin):  # which no branch need hold
            _git(controller, where, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "origin", commit, *also, git_dir=git_dir)
            url = f"./{shown_origin(origin)}"
    _git(controller, where, "remote", "set-url", "origin", url, git_dir=git_dir)


def prepare(root: Path, controller: Controller, origin: str, request_id: str, commit: str) -> Run:
    """A fresh run detached at the commit."""
    if not _COMMIT.fullmatch(commit):
        raise RunDirError("commit is not valid")
    return prepare_members(root, controller, request_id, [(None, origin, clone_path(root, origin), commit)])


def composite_head(heads: Mapping[str | None, str]) -> str:
    """One head for a checkout of several members: the first 40 hex of the SHA-256 of the sorted `key@sha` lines, the shape of a commit."""
    return hashlib.sha256("".join(sorted(f"{key}@{head}\n" for key, head in heads.items())).encode()).hexdigest()[:40]


def prepare_members(
    root: Path, controller: Controller, request_id: str, checkouts: Sequence[tuple[str | None, str, Path, str]],
) -> Run:
    """A fresh run of a project: for each `(key, origin, clone, commit)` a clone of the controller's `clone` detached at run.repo for the key None (a project of
    one member), else at run.repo/<key>. Each is the session's own plain clone: it holds its own objects and reads nothing
    of the controller's directories."""
    if not checkouts or any(not _COMMIT.fullmatch(commit) or (key is not None and not NAME.fullmatch(key)) for key, _, _, commit in checkouts):
        raise RunDirError("commit or member key is not valid")
    for _, origin, _, _ in checkouts:
        _location(root, origin)  # a refused repository makes no path
    run = _run_dir(root, controller, request_id)
    if checkouts[0][0] is not None:
        make_dir(run.path, run.repo)
    for key, origin, clone, commit in checkouts:
        where = run.repo if key is None else run.repo / key
        _clone_to(root, controller, origin, clone, where, commit)
        with folder_failures(origin, where):
            _git(controller, where, "checkout", "--detach", commit, git_dir=where / ".git")
    return run


def prepare_branch(
    root: Path, controller: Controller, origin: str, request_id: str, branch: str, start: str, *, also: Sequence[str] = (),
) -> Run:
    """A fresh run on `branch`, made at the commit `start` of the controller's clone. `also` are commits the clone has, which the run holds too (a folder's)."""
    if not _BRANCH.fullmatch(branch) or not _COMMIT.fullmatch(start) or not all(map(_COMMIT.fullmatch, also)):
        raise RunDirError("branch or commit is not valid")
    clone = clone_path(root, origin)
    run = _run_dir(root, controller, request_id)
    _clone_to(root, controller, origin, clone, run.build_git, start, bare=True, also=also)
    # A paused build moves with its entire run. Both Git links must survive the rename without a controller repair.
    with folder_failures(origin, run.path):
        _git(controller, run.path, "worktree", "add", "--relative-paths", "-B", branch, str(run.repo), start, git_dir=run.build_git)
    return run


def _tip(controller: Controller, clone: Path, ref: str) -> str:
    """The commit `ref` names in the clone, or "" when it has none."""
    # for-each-ref matches a pattern by path prefix and lists the ref named exactly first. The name is compared here: a format cannot hold every name git takes.
    commit, _, name = _git(controller, clone, "for-each-ref", "--count=1", "--format=%(objectname) %(refname)", ref, git_dir=clone).partition(" ")
    return commit if name == ref else ""


def accepted_tip(controller: Controller, clone: Path, accepted: str) -> str:
    """The last commit the clone took as `accepted` (see `take_bundle`), or "" when it has none."""
    return _tip(controller, clone, f"refs/lattice/{accepted}")


def branch_tip(controller: Controller, clone: Path, branch: str) -> str:
    """The commit of a branch Lattice names, as the clone's last fetch saw it, or "" when there was no such branch."""
    if not _BRANCH.fullmatch(branch):
        raise RunDirError("branch is not valid")
    return _tip(controller, clone, f"refs/heads/{branch}")


def refusal_text(outcome: str, stderr: str) -> str:
    """GitHub's whole refusal, uncut: the bracketed reason of the porcelain row, then every `remote:` line, since either may carry the cause."""
    remote = " ".join(line.removeprefix("remote:").strip() for line in stderr.splitlines() if line.startswith("remote:"))
    return f"{outcome} {remote}".strip()


def push_branch(controller: Controller, clone: Path, branch: str, head: str, expected: str, *, receive: tuple[str, dict[str, str]] | None = None) -> PushResult:
    """Push `head`, which the clone has, to the origin's branch, leased on `expected` (its `branch_tip` when the build started).
    Report whether the branch changed, was already current or failed its lease. The origin's own refusal raises PushRefused. `receive` is the
    command that takes the push and the whole environment of both gits, for a folder on this Mac."""
    if not _BRANCH.fullmatch(branch) or not _COMMIT.fullmatch(head) or not (expected == "" or _COMMIT.fullmatch(expected)):
        raise RunDirError("branch or commit is not valid")
    ref = f"refs/heads/{branch}"
    command, env = ("git-receive-pack", None) if receive is None else receive
    argv = (*_GIT, f"--git-dir={clone}", "push", "--porcelain", f"--receive-pack={command}", f"--force-with-lease={ref}:{expected}", "origin", f"{head}:{ref}")
    try:
        result = run_bounded(argv, cwd=clone, env=env or controller_env(controller, login=receive is None), deadline_ms=_GIT_DEADLINE_MS, max_output_bytes=_GIT_OUTPUT_BYTES)
    except (ProcessError, AppTokenError) as error:
        raise RunDirError(f"git push could not run: {error}") from error
    # Porcelain reports `<flag>\t<from>:<to>\t<summary>` for each ref. `=` succeeds even if the lease's old head differs.
    rows = (line.split("\t", 2) for line in result.stdout.splitlines())
    flag, _, outcome = next((row for row in rows if len(row) == 3 and row[1].partition(":")[2] == ref), ("", "", ""))
    if not result.timed_out and result.status == 0:
        if flag in {" ", "+", "*"}:
            return PushResult.UPDATED
        if flag == "=":
            return PushResult.UP_TO_DATE
        raise RunDirError("git push did not report the branch outcome")
    if flag == "!" and outcome == "[rejected] (stale info)":
        return PushResult.STALE
    if flag == "!" and outcome.startswith("[remote rejected]"):
        raise PushRefused(refusal_text(outcome, result.stderr))
    raise RunDirError(f"git push failed: {cut(result.stderr.strip(), 300)}")


def fetch_main(root: Path, controller: Controller, folder: str, github: str, base: str) -> str:
    """GitHub's default branch `base`, whatever git lets it be called, fetched into the folder's controller clone, as `refs/lattice-main/<base>` (no branch of the folder's, so nothing is
    delivered by it), and its commit: what a rework merges where the pull request conflicts with main or must be up to date."""
    clone, ref = clone_path(root, folder), f"refs/lattice-main/{base}"
    with _clones_locked(clone.parent):
        _git(controller, clone, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", github_url(github), f"+refs/heads/{base}:{ref}", git_dir=clone, login=True)
        return _git(controller, clone, "rev-parse", "--verify", f"{ref}^{{commit}}", git_dir=clone)


def files_between(controller: Controller, clone: Path, old: str, new: str) -> list[str]:
    """The paths that differ between two commits of the clone, a rename as a delete and an add."""
    listed = _git(controller, clone, "diff", "--name-only", "--no-renames", "-z", old, new, git_dir=clone, strip=False, max_bytes=_NAMES_BYTES)
    return [path for path in listed.split("\0") if path]


def blob_id(controller: Controller, clone: Path, commit: str, path: str) -> str:
    """The object name of the entry at `path` in the commit, "" when there is none."""
    return _git(controller, clone, "ls-tree", "--format=%(objectname)", commit, "--", path, git_dir=clone)


def push_to_github(controller: Controller, clone: Path, github: str, branch: str, head: str) -> None:
    """Push `head`, which the clone has, to GitHub's `branch`, never forced: a branch that holds other commits refuses it, and git says so."""
    if not _BRANCH.fullmatch(branch) or not _COMMIT.fullmatch(head):
        raise RunDirError("branch or commit is not valid")
    _git(controller, clone, "push", github_url(github), f"{head}:refs/heads/{branch}", git_dir=clone, login=True)


def _bundle_bytes(path: Path) -> bytes | None:
    """The bundle a session left, or None for a link, a missing or oversized file or one that is not a regular file. The
    open never blocks on a FIFO and never follows a link, and the type is read from the descriptor that is then read."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        with os.fdopen(fd, "rb", closefd=False) as file:
            data = file.read(_BUNDLE_BYTES + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    return data if len(data) <= _BUNDLE_BYTES else None


def take_bundle(controller: Controller, clone: Path, path: Path, accepted: str, claimed_head: str, base: str, previous: str | None = None) -> str | None:
    """Publish the bundle a session wrote as `refs/lattice/<accepted>` in the controller's clone, or name why not: `bundle`
    (not a readable bundle that passes fsck), `head` (its tip is not the claimed head), `baseCommit` or `previousHead`
    (missing history). The session's bytes are copied first and fetched without tags into a temporary ref, which is deleted on
    every path, so a refused bundle leaves every other ref as it was."""
    data = _bundle_bytes(path)
    if data is None:
        return "bundle"
    incoming = f"refs/lattice-incoming/{accepted}"
    with tempfile.NamedTemporaryFile(dir=clone.parent, suffix=".bundle") as copy:
        copy.write(data)
        copy.flush()
        with _clones_locked(clone.parent):
            try:
                return _publish(controller, clone, copy.name, incoming, accepted, claimed_head, base, previous)
            finally:
                _git(controller, clone, "update-ref", "-d", incoming, git_dir=clone)


def _publish(controller: Controller, clone: Path, bundle: str, incoming: str, accepted: str, claimed_head: str, base: str, previous: str | None) -> str | None:
    try:
        _git(controller, clone, "fetch", "--no-tags", bundle, f"+HEAD:{incoming}", git_dir=clone, config=("fetch.fsckObjects=true",))
    except RunDirError:
        return "bundle"
    try:
        tip = _git(controller, clone, "rev-parse", "--verify", f"{incoming}^{{commit}}", git_dir=clone)
    except RunDirError:
        return "bundle"
    if tip != claimed_head:
        return "head"
    if not in_history(clone, controller, tip, base):
        return "baseCommit"
    if previous and not in_history(clone, controller, tip, previous):
        return "previousHead"
    _git(controller, clone, "update-ref", f"refs/lattice/{accepted}", tip, git_dir=clone)
    return None


def _staged(controller: Controller, check: Path, cwd: Path, tree: Path, head: str) -> str:
    """The tree git makes of the files in a work tree, staged through `check` with its index starting as `head`'s."""
    _git(controller, cwd, "read-tree", head, git_dir=check)
    # The work tree may belong to another user: git is told this one path is safe, and no other. Without `safecrlf` it warns of every file it converts.
    _git(controller, cwd, "add", "-A", git_dir=check, work_tree=tree, config=(f"safe.directory={tree}", "core.safecrlf=false"))
    return _git(controller, cwd, "write-tree", git_dir=check)


def tree_changes(controller: Controller, clone: Path, run: Run, head: str, key: str | None = None) -> list[str]:
    """The paths whose mode or content in the run's work tree differ from the commit `head` of the controller's clone as git checks it out.

    The session's own `.git` (index, `info/exclude`, `info/attributes`, config, hooks) is never read: the work tree is
    staged through a fresh bare git directory the controller makes now, whose index starts as `head`'s tree (its objects
    come from the controller's clone by `alternates`, which git only reads), so a file `.gitignore` matches or a CRLF
    file that `text=auto` would normalise, both committed, are not changes. That directory reads only the controller's
    private HOME for config, runs no hook and no fsmonitor, and defines no filter. It lives in the controller's own `clones`
    folder, never in the run, where every new entry is open to an agent and a concurrent session could write its config
    (a filter command would run as the controller). Git reaches the work tree by path, so a swapped `run.repo` link can
    make it list path names elsewhere, names only. The two trees are compared by name alone, which opens no diff driver, and a moved
    file is listed as both paths. Git shows some files as changed the moment it checks them out (a CRLF file committed before its `text`
    attribute, a name in decomposed Unicode), so where there is a difference the controller checks the commit out beside the run, by the commit's
    own attributes, and keeps the paths whose bytes, with every conversion off, are not those of that fresh checkout. A member of a project of
    several (`key`) is the clone at run.repo/<key>, checked through its own fresh git directory, and its paths are named `<key>/path`."""
    tree = run.repo if key is None else run.repo / key
    _open_work_tree(run, tree, controller.agent)
    with tempfile.TemporaryDirectory(dir=clone.parent, prefix="check-") as scratch:
        check = Path(scratch) / "check.git"
        _git(controller, clone.parent, "init", "--bare", "--quiet", str(check))
        (check / "objects/info/alternates").write_text(f"{clone / 'objects'}\n")
        changed = files_between(controller, check, head, _staged(controller, check, run.path, tree, head))
        if changed:
            fresh = Path(scratch) / "fresh"
            fresh.mkdir()
            _git(controller, run.path, "checkout", "--quiet", "--force", "--detach", head, git_dir=check, work_tree=fresh)
            (check / "info").mkdir(exist_ok=True)
            (check / "info/attributes").write_text("* -text !eol !ident !filter !working-tree-encoding\n")  # outranks every .gitattributes
            edited = files_between(controller, check, *(_staged(controller, check, run.path, at, head) for at in (fresh, tree)))
            changed = set(changed).intersection(edited)
    return sorted(path if key is None else f"{key}/{path}" for path in changed)


def _past_agent(run: Run, agent: AgentUser, act: Callable[[], None]) -> None:
    """Do `act`, a repeatable one, on the run directory; where the owner is refused, have the agent user open up what it made and do it again."""
    try:
        act()
    except OSError as error:
        if error.errno not in (errno.EACCES, errno.EPERM):
            raise
        open_to_owner(agent, run.path)
        act()


def _open_work_tree(run: Run, tree: Path, agent: AgentUser) -> None:
    """`add -A` skips, without failing, a directory the session made unreadable, so open them first. The session controls
    this directory: one it deleted, replaced by a link or a file (a link above it, `run.repo` of a member, included), or
    nested too deep is a retry, not a worker defect. It is reached from `run.path` through descriptors, so no link is followed."""

    def open_up() -> None:
        with open_dir(run.path, tree) as fd:
            os.fchmod(fd, stat.S_IRWXU)
            _open_children(fd)

    try:
        _past_agent(run, agent, open_up)
    except (OSError, NotImplementedError, RecursionError) as error:
        raise RunDirError(f"the work tree cannot be opened: {type(error).__name__}") from error


_SWAPPED = (errno.ENOENT, errno.ENOTDIR, errno.ELOOP)


def _open_up(name: str, parent: int | None = None) -> None:
    """Give each real directory under this one mode 0700, so rmtree can list and unlink what a session locked. Each is
    reached through a descriptor of its parent and a link is never followed: a process that outlives the session can swap
    a directory for a link after the listing, and that name is then skipped, as a link always was."""
    os.chmod(name, stat.S_IRWXU, dir_fd=parent, follow_symlinks=False)
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        _open_children(fd)
    finally:
        os.close(fd)


def _open_children(fd: int) -> None:
    with os.scandir(fd) as entries:
        children = [entry.name for entry in entries if entry.is_dir(follow_symlinks=False)]
    for child in children:
        try:
            _open_up(child, fd)
        except OSError as error:
            if error.errno not in _SWAPPED:
                raise
        except ValueError:  # chmod of a link by descriptor and name, where the platform cannot do it (Linux)
            pass


def _open_top(runs_fd: int, name: str, expected: str) -> bool:
    """Whether the entry at `name` is the directory the note names; if so, give it mode 0700 so it can be opened. Anything
    else is never opened, so a foreign directory the worker cannot read is left alone. The open that follows is still the
    check that authorises deletion."""
    info = os.stat(name, dir_fd=runs_fd, follow_symlinks=False)
    if not stat.S_ISDIR(info.st_mode) or expected != f"{info.st_dev}:{info.st_ino}":
        return False
    try:
        os.chmod(name, stat.S_IRWXU, dir_fd=runs_fd, follow_symlinks=False)
    except ValueError:  # chmod by descriptor and name without following links, where the platform cannot do it (Linux)
        os.chmod(name, stat.S_IRWXU, dir_fd=runs_fd)
    return True


def _empty(fd: int) -> None:
    """Delete everything in the directory `fd`: a real directory with its contents, anything else (a link included) by
    unlinking it, so nothing a link names is touched."""
    with os.scandir(fd) as entries:
        children = [(entry.name, entry.is_dir(follow_symlinks=False)) for entry in entries]
    for child, is_dir in children:
        if is_dir:
            shutil.rmtree(child, dir_fd=fd)
        else:
            os.unlink(child, dir_fd=fd)


def _delete_noted(runs_fd: int, name: str, expected: str) -> None:
    """Delete `name` in the runs directory only if it is the directory whose identity the note holds. One open descriptor
    is what makes the check and the delete the same directory: a process that swaps the name for another directory
    afterwards changes what the name means, not what the descriptor holds, so the contents deleted are the checked
    directory's and the final rmdir of the name fails on a swapped one that is not empty."""
    if not _open_top(runs_fd, name, expected):
        return
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=runs_fd)
    try:
        info = os.fstat(fd)
        if expected != f"{info.st_dev}:{info.st_ino}":
            return
        os.fchmod(fd, stat.S_IRWXU)
        _open_children(fd)
        _empty(fd)
    finally:
        os.close(fd)
    os.rmdir(name, dir_fd=runs_fd)


def remove(run: Run, agent: AgentUser) -> None:
    """Delete the run directory only if the root's note holds its identity, so only a directory this root made; anything
    else at that name is left, a leak and never a deletion. A run directory already gone is removed."""
    if REQUEST_ID.fullmatch(run.path.name):
        bindings = run.root / "state" / "conversations" / run.path.name
        if bindings.exists():
            shutil.rmtree(bindings)
    note = run.root / "state" / "runs" / run.path.name
    try:
        expected = note.read_text()
        runs_fd = os.open(run.path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            _past_agent(run, agent, lambda: _delete_noted(runs_fd, run.path.name, expected))
        finally:
            os.close(runs_fd)
    except PermissionError as error:  # something a hostile session locked even against its own user: reported and kept with its note, never a crash
        print(f"run {run.path.name} kept: it cannot be removed ({error.strerror}); remove it by hand", file=sys.stderr)
        return
    except OSError as error:
        if error.errno == errno.ENOTEMPTY:  # something still writing into it: the note stays, so the next sweep removes it
            print(f"run {run.path.name} kept: it was not empty at the last step; the next sweep removes it", file=sys.stderr)
            return
        if error.errno not in _SWAPPED:
            raise
    note.unlink(missing_ok=True)


def _made(root: Path, owned: Callable[[str], bool]) -> list[str]:
    """The names of the runs this root made, by its notes, that `owned` accepts."""
    notes = root / "state" / "runs"
    if not notes.is_dir():
        return []
    return [name for name in sorted(path.name for path in notes.iterdir()) if REQUEST_ID.fullmatch(name) and owned(name)]


async def _remove_owned(root: Path, runs: Path, agent: AgentUser, state_dir: Path, owned: Callable[[str], bool]) -> None:
    try:
        info = runs.lstat()
    except OSError as error:
        raise RunDirError(f"{runs} cannot be read: {error.strerror}") from error
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise RunDirError(f"{runs} must be a directory of this user, closed to group and others")
    for name in _made(root, owned):
        entry = runs / name
        try:
            await cleanup_oracle_process(state_dir, name, agent)
        except OracleCleanupError as error:
            raise OracleCleanupError(f"leftover run directory {entry} kept: {error}") from error
        remove(Run(entry, root), agent)


async def sweep(root: Path, runs: Path, agent: AgentUser, state_dir: Path, keep: str | None, slot: int) -> None:
    """Remove every run of `slot` but the one to keep and those a stopped build may carry on in (`kept.py`), each only after its process group is proven gone. Another slot's
    run is not this slot's to remove: its process record is in that slot's state directory. The PM's run is no slot's:
    the PM removes it itself, and `sweep_pm` removes one a crash left."""
    await _remove_owned(root, runs, agent, state_dir, lambda name: (
        name != keep and request_slot(name) == slot and not name.startswith(PM_PREFIX) and not is_kept(root, name)))


def sweep_unfinished(root: Path) -> None:
    """Delete what a killed process of Lattice's was still writing, by the names only its temporary files have (a clone's holds `local-` or `@`),
    once it is too old for one that lives."""
    for pattern in _UNFINISHED:
        for left in root.glob(pattern):
            with suppress(OSError):  # one that cannot be read or deleted stops no start
                if "@" in left.name or left.lstat().st_mtime >= time() - _CAPTURE_KEPT_S:
                    continue
                if left.is_dir(follow_symlinks=False):
                    shutil.rmtree(left, ignore_errors=True)
                else:
                    left.unlink()


async def sweep_pm(root: Path, runs: Path, agent: AgentUser, state_dir: Path) -> None:
    """Remove every PM run directory, for the worker's startup phase, when no PM session can be running: each only after its
    process group is proven gone, by the record in `state_dir`, the slot-0 directory the PM runs with."""
    await _remove_owned(root, runs, agent, state_dir, lambda name: name.startswith(PM_PREFIX))
