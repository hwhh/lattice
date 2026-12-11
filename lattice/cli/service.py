"""The worker as a per-user launchd agent: one per root, restarted after a crash, left down while paused."""

import argparse
import fcntl
import hashlib
import os
from pathlib import Path
import plistlib
import subprocess
import sys

from lattice.cli.host import Refused, check_root, load_host, load_project, load_repos, root_lock

LAUNCHCTL = "/bin/launchctl"  # by path: the CLI's own PATH may not hold it
LABEL_PREFIX = "dev.lattice.worker."


def plist_path(root: Path) -> Path:
    return Path.home() / "Library/LaunchAgents" / f"{label_for(root)}.plist"


def _stored_path(root: Path) -> str:
    """The filesystem's own spelling of the directory, symlinks resolved. macOS volumes are case-insensitive by
    default, so a typed `Root` and `root` are one directory that realpath would spell two ways."""
    if sys.platform != "darwin":
        return os.path.realpath(root)  # one spelling per directory
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        return fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).rstrip(b"\0").decode()
    finally:
        os.close(fd)


def label_for(root: Path) -> str:
    """One label per directory, however the root is spelled (a symlink or another capitalisation). The root must exist."""
    return LABEL_PREFIX + hashlib.sha256(_stored_path(root).encode()).hexdigest()[:12]


def plist_for(root: Path, repo: str | None) -> dict:
    """`--service` makes a paused worker exit 0: with SuccessfulExit false, launchd restarts only a failure, so a pause
    stays down (resume kicks it) instead of restarting a worker that would exit at once, again and again. Without a repo
    the worker serves every profile in the root."""
    logs = root / "state"
    environment = {"HOME": str(Path.home()), "PATH": "/usr/bin:/bin"}
    if "USER" in os.environ:
        environment["USER"] = os.environ["USER"]
    return {
        "Label": label_for(root),
        "ProgramArguments": [sys.executable, "-I", "-m", "lattice", "--root", str(root), "worker", *(["--repo", repo] if repo is not None else []), "--service"],
        "EnvironmentVariables": environment,
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "StandardOutPath": str(logs / "service.out.log"),
        "StandardErrorPath": str(logs / "service.err.log"),
    }


def _domain() -> str:
    return f"gui/{os.getuid()}"


def _launchctl(*argv: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([LAUNCHCTL, *argv], capture_output=True, text=True, check=False)


def _loaded(label: str) -> bool:
    return _launchctl("print", f"{_domain()}/{label}").returncode == 0


def _require_macos() -> None:
    if sys.platform != "darwin":
        raise Refused("service: needs macOS (launchd)")


def write_plist(path: Path, plist: dict) -> None:
    """Create the plist, never replace one: of two installs only one creates it, so only that one may roll it back.
    The modes are explicit because launchd refuses a job plist that is group or world writable, and a directory others
    can write lets them unlink it, whatever the umask."""
    os.makedirs(path.parent, mode=0o755, parent_mode=0o755, exist_ok=True)  # the umask only removes bits
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        raise Refused("service: this root already has one; uninstall it first") from None
    with os.fdopen(fd, "wb") as file:
        file.write(plistlib.dumps(plist))


def install(root: Path, repo: str | None) -> None:
    _require_macos()
    plist, path = plist_for(root, repo), plist_path(root)
    label = plist["Label"]
    if _loaded(label):
        raise Refused("service: this root already has one; uninstall it first")
    (root / "state").mkdir(mode=0o700, exist_ok=True)
    write_plist(path, plist)
    result = _launchctl("bootstrap", _domain(), str(path))
    if result.returncode:
        path.unlink()
        raise Refused(f"service: launchctl bootstrap failed: {result.stderr.strip()}")


def uninstall(root: Path) -> None:
    _require_macos()
    label, path = label_for(root), plist_path(root)
    if not _loaded(label) and not path.exists():
        raise Refused("service: this root has none installed")
    if _loaded(label):
        result = _launchctl("bootout", f"{_domain()}/{label}")
        if result.returncode:
            raise Refused(f"service: launchctl bootout failed: {result.stderr.strip()}")
    path.unlink(missing_ok=True)


def run(args: argparse.Namespace) -> None:
    root = check_root(args.root)
    # install and uninstall of one root must not interleave: each reads, writes and loads in turn
    with root_lock(root, "service: another install or uninstall is running for this root"):
        if args.action == "uninstall":
            return uninstall(root)
        load_host(root)
        if args.repo is not None:  # load what the worker will load: a bad profile writes no plist
            load_project(root, args.repo)
        else:
            load_repos(root)
        install(root, args.repo)


def _kickstart(root: Path, *flags: str) -> str | None:
    """Kickstart the root's loaded service; its error text, or None when it started or none is loaded. A root with no installed
    plist never reaches launchd."""
    if sys.platform != "darwin" or not plist_path(root).exists():
        return None
    label = label_for(root)
    if not _loaded(label):
        return None
    result = _launchctl("kickstart", *flags, f"{_domain()}/{label}")
    return result.stderr.strip() if result.returncode else None


def kick(root: Path) -> None:
    """After a resume, start the worker the service left down."""
    if (error := _kickstart(root)) is not None:
        raise Refused(f"service: the pause is cleared but the service did not start: {error}")


def restart(root: Path) -> None:
    """Restart the running worker so it loads `repos/` again; its leased runs resume as after any crash."""
    if (error := _kickstart(root, "-k")) is not None:
        raise Refused(f"service: the worker did not restart: {error}")


def unserved_notice(root: Path, name: str) -> str | None:
    """The running worker loads `repos/` once at start, so a project added since is not served until it restarts. None when
    no service of this root is loaded (a worker started by hand is the owner's to restart)."""
    if not plist_path(root).exists():
        return None
    label = label_for(root)
    if not _loaded(label):
        return None
    return (f"the running worker serves only the projects it loaded at start; restart it to serve {name}: "
            f"launchctl kickstart -k {_domain()}/{label}")
