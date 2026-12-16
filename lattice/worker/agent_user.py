"""Every agent CLI Lattice starts runs as one other macOS user, through plain `sudo -n -u`; the worker stays the owner."""

from collections.abc import Mapping, Sequence
from contextlib import ExitStack, suppress
from dataclasses import dataclass
import os
from pathlib import Path
import pwd
import stat
import subprocess
import sys
from uuid import uuid4

from .processes import ProcessError, run_bounded

_KILL_SECONDS = 5
_CHECK_ENV = {"PATH": "/usr/bin:/bin", "LC_ALL": "C"}
# Claude keeps its login in the agent user's keychain, which no one logs in to unlock: unlocked here, as every restart locks it.
# Its password is empty because the agent's file permissions are its guard. It is not `login`: macOS ties that keychain to the account
# password. Without the keychain the unlock fails and Claude reads as signed out.
# The shell adds PWD, SHLVL and `_` to the env it was given: dropped, so the session sees exactly the env named.
_LAUNCH = ('/usr/bin/security unlock-keychain -p "" "$HOME/Library/Keychains/lattice.keychain-db" 2>/dev/null </dev/null; '
           'exec /usr/bin/env -u PWD -u SHLVL -u _ "$@"')
# What the worker-owned guardian of an agent session runs with: it only starts `sudo`.
GUARDIAN_ENV = {"PATH": "/usr/bin:/bin"}
_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_RUNS_PROBE = """\
set -eC
umask 077
cd -P "$1"
printf '%s\\n' lattice | /usr/bin/cmp -s owner-marker -
printf '%s\\n' lattice > agent-marker
printf '%s\\n' lattice | /usr/bin/cmp -s agent-marker -
/bin/rm agent-marker
"""


@dataclass(frozen=True, slots=True)
class AgentUser:
    """The user the agent CLIs run as: its name, its home folder (a directory the owner never reads) and the `sudo` binary."""

    name: str
    home: Path
    sudo: Path


# Every repository is safe: the owner made each run's clone, and git refuses a repository of another user. The identity is Lattice's
# own: the agent user has none, and git would make one from the Mac's host name, which then goes out with every commit.
_AGENT_GIT = (("safe.directory", "*"), ("user.name", "Lattice"), ("user.email", "lattice@localhost"))


def with_git_config(env: Mapping[str, str], entries: Sequence[tuple[str, str]]) -> dict[str, str]:
    """`env` with `entries` after the git settings it already has; key and value travel apart, so a key may hold any character git allows."""
    first = int(env.get("GIT_CONFIG_COUNT", "0"))
    added = {"GIT_CONFIG_COUNT": str(first + len(entries))}
    for index, (key, value) in enumerate(entries, first):
        added |= {f"GIT_CONFIG_KEY_{index}": key, f"GIT_CONFIG_VALUE_{index}": value}
    return {**env, **added}


def agent_argv(agent: AgentUser, argv: Sequence[str], env: Mapping[str, str]) -> tuple[str, ...]:
    """`argv` as the agent user with `env` and the agent's git settings: sudo clears nothing we rely on, `env -i` sets what the session sees."""
    return (
        str(agent.sudo), "-n", "-u", agent.name, "--", "/usr/bin/env", "-i", *(f"{key}={value}" for key, value in with_git_config(env, _AGENT_GIT).items()),
        "/bin/sh", "-c", _LAUNCH, "sh", *argv,
    )


def kill_agent_group(agent: AgentUser, pgid: int) -> None:
    """SIGKILL the process group `pgid` as the agent user, which the owner cannot signal. Its exit status is ignored: `kill` says
    "no such process" for a group already gone, and the caller's own proof of gone is what counts. A group ID stays allocated while any
    member lives, so this reaches only that group."""
    try:
        subprocess.run((str(agent.sudo), "-n", "-u", agent.name, "/bin/kill", "-KILL", "--", f"-{pgid}"), env=_CHECK_ENV,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=_KILL_SECONDS, check=False)
    except (OSError, subprocess.SubprocessError):
        pass  # the caller proves the group gone, or keeps its record


def open_to_owner(agent: AgentUser, path: Path) -> None:
    """Have the agent user give the owner access to every folder it owns at and below `path`. runsDir's inherited ACL entry does that
    for a new folder, but not for one nested in a folder cloned whole (`clonefile`, as uv installs a package): those arrive with no
    entry, and the owner can neither open them up nor delete from them. Files are left alone: one may be a hard link to a store outside
    the run. Neither command follows a link, and both have the agent's rights only: a process of the agent that swaps a folder
    meanwhile gains nothing it could not do to its own files. The exit status is ignored: the caller's own retry is what counts."""
    entry = (f"user:{pwd.getpwuid(os.geteuid()).pw_name} allow list,add_file,search,add_subdirectory,delete_child,"
             "readattr,writeattr,readextattr,writeextattr,readsecurity,writesecurity")
    with suppress(ProcessError):
        run_bounded((str(agent.sudo), "-n", "-u", agent.name, "/usr/bin/find", str(path), "-type", "d", "-user", agent.name,
                     "-exec", "/bin/chmod", "-fh", "+a", entry, "{}", "+"), cwd="/", env=_CHECK_ENV,
                    deadline_ms=10_000, max_output_bytes=4096, also_kill=lambda pgid: kill_agent_group(agent, pgid))


def _remove_probe_dir(parent: int, name: str, probe: int) -> None:
    if not os.path.samestat(os.fstat(probe), os.stat(name, dir_fd=parent, follow_symlinks=False)):
        raise OSError("runs probe directory was replaced")
    os.rmdir(name, dir_fd=parent)


def _unlink_probe_file(probe: int, name: str) -> None:
    with suppress(FileNotFoundError):
        os.unlink(name, dir_fd=probe)


def agent_can_use_runs(agent: AgentUser, runs: Path) -> bool:
    """Prove the actual agent can reach an owner-created run, read its file, and create, read and remove its own."""
    try:
        with ExitStack() as cleanup:
            parent = os.open(runs, _DIRECTORY)
            cleanup.callback(os.close, parent)
            name = f"agent-preflight-{uuid4().hex}"
            os.mkdir(name, 0o700, dir_fd=parent)
            probe = os.open(name, _DIRECTORY, dir_fd=parent)
            cleanup.callback(os.close, probe)
            if os.fstat(probe).st_uid != os.geteuid():
                return False
            cleanup.callback(_remove_probe_dir, parent, name, probe)
            marker = os.open("owner-marker", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=probe)
            cleanup.callback(_unlink_probe_file, probe, "owner-marker")
            with os.fdopen(marker, "wb") as owner:
                owner.write(b"lattice\n")
            cleanup.callback(_unlink_probe_file, probe, "agent-marker")
            result = run_bounded(
                (str(agent.sudo), "-n", "-u", agent.name, "--", "/usr/bin/env", "-i", "/bin/sh", "-c", _RUNS_PROBE,
                 "runs-dir-preflight", str(runs / name)),
                cwd="/", env=_CHECK_ENV, deadline_ms=5_000, max_output_bytes=4096,
                also_kill=lambda pgid: kill_agent_group(agent, pgid),
            )
            return not result.timed_out and result.status == 0 and os.path.samestat(os.fstat(parent), runs.lstat())
    except (OSError, ProcessError):
        return False


def _acl_problem(home: Path) -> str | None:
    """Why `home` has or may have an ACL entry, or None. Only macOS `ls` lists ACLs (`-e`, each entry on a line after the first);
    the agent user is a macOS host step, and no other platform is checked."""
    if sys.platform != "darwin":
        return None
    try:
        listing = subprocess.run(("/bin/ls", "-lde", str(home)), env=_CHECK_ENV, capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return f"{home}: your home folder cannot be inspected"
    if listing.returncode != 0 or not listing.stdout.strip():  # no listing shows no ACL, which proves nothing
        return f"{home}: your home folder's ACL could not be read"
    if len(listing.stdout.splitlines()) > 1:
        return f"{home}: your home folder has an ACL entry; run chmod -N"
    return None


def agent_problem(agent: AgentUser) -> str | None:
    """Why sessions may not start as `agent`, or None. The owner's home must be closed to everyone else (mode 0700, no ACL entry),
    and the user must exist and be neither this user nor root."""
    home = Path.home()
    try:
        info = home.lstat()
    except OSError:
        return f"{home}: your home folder cannot be inspected"
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        return f"{home}: your home folder must be a directory you own"
    if info.st_mode & 0o077:
        return f"{home}: your home folder is open to group or others (mode {stat.S_IMODE(info.st_mode):04o}); run chmod 700"
    if problem := _acl_problem(home):
        return problem
    try:
        user = pwd.getpwnam(agent.name)
    except KeyError:
        return f"host.json: agentUser: no user named {agent.name}"
    if user.pw_uid == os.geteuid():
        return "host.json: agentUser: is you; the agent must be another user"
    if user.pw_uid == 0:
        return "host.json: agentUser: is root"
    return None
