"""Running a command under seatbelt: the policy, the preflight that proves it loads, and the argv and environment."""

from collections.abc import Sequence
from pathlib import Path
from typing import NamedTuple

from lattice.worker.processes import ProcessError, run_bounded
from lattice.worker.provider_usage import ANTIGRAVITY_LOGIN

from .inrun import make_dir
from .rundir import Run

PREFLIGHT_MS = 10 * 1000
OUTPUT_BYTES = 1024 * 1024
_DEVICES = ("/dev/null", "/dev/tty", "/dev/dtracehelper")


class Unconfined(Exception):
    """Commands cannot be confined here; the argument is why."""


def _quote(path: Path) -> str:
    return '"' + str(path.resolve()).replace("\\", "\\\\").replace('"', '\\"') + '"'


class Hidden(NamedTuple):
    """What the confined command cannot read: directories and single files."""

    dirs: Sequence[Path]
    files: Sequence[Path]


def _profile(run_path: Path, hidden: Hidden) -> str:
    """Seatbelt matches real paths. Deny by default, read everything but `hidden` (deny after allow, then re-allow the
    run: the last match wins), write only in the run, and no network. Each parent of the run may be lstat-ed, nothing more: tools
    that resolve the real working path (Node, realpath) lstat every component."""
    denied = " ".join([*(f"(subpath {_quote(path)})" for path in hidden.dirs), *(f"(literal {_quote(path)})" for path in hidden.files)])
    devices = " ".join(f'(literal "{device}")' for device in _DEVICES)
    return (f"(version 1)(deny default)(allow process-fork)(allow process-exec)(allow signal (target same-sandbox))"
            f"(allow sysctl-read)(allow file-read*)(deny file-read* {denied})(allow file-read* (subpath {_quote(run_path)}))"
            f"(allow file-read-metadata {' '.join(f'(literal {_quote(parent)})' for parent in run_path.resolve().parents)})"
            f"(allow file-write* (subpath {_quote(run_path)}) {devices})"
            f"(deny file-write-flags)(deny file-write-acl)"  # a flag or ACL on a scratch file could make it undeletable
            f"(deny file-write-unlink (literal {_quote(run_path)}))")  # a run directory swapped for a link stops the worker


def check_confinement(root: Path, runs: Path, hidden: Hidden, sandbox_exec: str) -> None:
    """Refuse when a command cannot be confined here, before anything is reset or filed. The profile is a real one, so a
    syntax error shows here too."""
    argv = (sandbox_exec, "-p", _profile(runs / "preflight", hidden), "/usr/bin/true")
    try:
        result = run_bounded(argv, cwd=root, env={"PATH": "/usr/bin:/bin"}, deadline_ms=PREFLIGHT_MS, max_output_bytes=OUTPUT_BYTES)
    except ProcessError as error:
        raise Unconfined(str(error)) from None
    if result.status != 0:
        raise Unconfined(result.stderr)


def confined_argv(run: Run, hidden: Hidden, sandbox_exec: str, command: str) -> tuple[str, ...]:
    return (sandbox_exec, "-p", _profile(run.path, hidden), "/bin/bash", "-c", command)


def _readonly_profile(run: Run, hidden: Hidden, profile: Path, executable: Path) -> str:
    """Seatbelt profile for a read-only LLM session (Antigravity): outbound API network allowed, all `hidden` paths and
    the clone, staged pictures and GitHub config unreadable, and writes restricted to scratch and character devices."""
    # Grant only these two files inside the dedicated profile. All other credential denies still take precedence.
    denied = " ".join([*(f"(subpath {_quote(path)})" for path in hidden.dirs if path != profile),
                       *(f"(literal {_quote(path)})" for path in hidden.files)])
    private = profile.resolve()
    login = private / ANTIGRAVITY_LOGIN
    readable = [login] if login.resolve() == login else []
    binary = executable.resolve()
    if binary.is_relative_to(private / "bin"):
        readable.append(binary)
    grants = "".join(f"(allow file-read* (literal {_quote(path)}))" for path in readable)
    devices = " ".join(f'(literal "{device}")' for device in _DEVICES)
    tmp = run.path / "tmp"
    metadata = {*run.path.resolve().parents, *(p for file in readable for p in file.parents if p.is_relative_to(private))}
    parents = " ".join(f"(literal {_quote(parent)})" for parent in sorted(metadata))
    return (
        f"(version 1)(deny default)(allow process-fork)(allow process-exec)(allow signal (target same-sandbox))"
        f"(allow sysctl-read)(allow mach-lookup)(allow ipc-posix-shm-read-data)(allow network-outbound)(allow system-socket)"
        '(allow network-bind network-inbound (local tcp4 "localhost:*"))'  # native CLI/harness IPC
        f"(allow file-read*)(deny file-read* (subpath {_quote(private)})){grants}"
        f"(deny file-read* {denied})(allow file-read* (subpath {_quote(run.path)}))"
        f"(deny file-read* (subpath {_quote(run.gh)}) (subpath {_quote(run.repo)}) (subpath {_quote(run.pictures)}))"
        f"(allow file-read-metadata {parents})"
        f"(allow file-write* (subpath {_quote(tmp)}) {devices})"
        f"(deny file-write-flags)(deny file-write-acl)(deny file-write-unlink (literal {_quote(run.path)}))"
    )


def confined_readonly_argv(
    run: Run, hidden: Hidden, sandbox_exec: Path, inner_argv: Sequence[str], profile: Path,
) -> tuple[str, ...]:
    return (str(sandbox_exec), "-p", _readonly_profile(run, hidden, profile, Path(inner_argv[0])), *inner_argv)


def confined_env(run: Run, path_prepend: Sequence[str]) -> dict[str, str]:
    """The profile's PATH, an empty HOME and a TMPDIR inside the run, nothing else."""
    home = run.path / "home"
    make_dir(run.path, home)
    make_dir(run.path, run.path / "tmp")
    return {"PATH": ":".join((*path_prepend, "/usr/bin", "/bin")), "HOME": str(home), "TMPDIR": str(run.path / "tmp")}
