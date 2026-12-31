"""Running a command under seatbelt: the policy, the preflight that proves it loads, and the argv and environment."""

from collections.abc import Sequence
from pathlib import Path
from typing import NamedTuple

from lattice.worker.processes import ProcessError, run_bounded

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


def confined_env(run: Run, path_prepend: Sequence[str]) -> dict[str, str]:
    """The profile's PATH, an empty HOME and a TMPDIR inside the run, nothing else."""
    home = run.path / "home"
    make_dir(run.path, home)
    make_dir(run.path, run.path / "tmp")
    return {"PATH": ":".join((*path_prepend, "/usr/bin", "/bin")), "HOME": str(home), "TMPDIR": str(run.path / "tmp")}
