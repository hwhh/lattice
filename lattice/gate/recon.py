"""Onboarding a local folder: run the profile's own gate with the confined runner twice in throwaway runs, on the base head and
on that head with the owner's patch applied. The first must exit 0 and the second non-zero: a gate that stays green on the
planted break is refused. The owner's folder is only read, by the controller's own clone; nothing is committed or pushed."""

import asyncio
import os
from pathlib import Path
import stat
from typing import NamedTuple
from uuid import uuid4

from lattice.eval.accept import ACCEPT_MS
from lattice.gate.local import _tail
from lattice.runner.confined import Hidden, Unconfined, check_confinement, confined_argv, confined_env
from lattice.runner.phase import cleanup_phase
from lattice.runner.rundir import Run, RunDirError, _git, base_head, prepare, refresh_clone, run_at
from lattice.runner.session import Controller
from lattice.worker.oracle_process import OracleProcessError, supervised_process
from lattice.worker.profile import RepoProfile

PATCH_BYTES = 1024 * 1024


class ReconRefused(Exception):
    """The break cannot be shown to turn the gate red; the argument is why."""


def read_patch(path: str) -> bytes:
    """The owner's patch: a regular file of 1 to 1 MiB, never a link, and never blocking on a FIFO. The type is read from the
    descriptor that is then read."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as error:
        raise ReconRefused(f"--break: the patch cannot be opened: {error.strerror}") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ReconRefused("--break: the patch is not a regular file")
        with os.fdopen(fd, "rb", closefd=False) as file:
            patch = file.read(PATCH_BYTES + 1)
    except OSError as error:
        raise ReconRefused(f"--break: the patch cannot be read: {error.strerror}") from None
    finally:
        os.close(fd)
    if not patch:
        raise ReconRefused("--break: the patch is empty")
    if len(patch) > PATCH_BYTES:
        raise ReconRefused("--break: the patch is over 1 MiB")
    return patch


class _Gate(NamedTuple):
    root: Path
    state: Path
    controller: Controller
    hidden: Hidden
    sandbox_exec: str
    profile: RepoProfile
    gate_cmd: str


async def _checkout(gate: _Gate, request_id: str, head: str) -> Run:
    try:
        return await asyncio.to_thread(prepare, gate.root, gate.controller, gate.profile.origin, request_id, head)
    except RunDirError as error:
        raise ReconRefused(f"checkout failed: {error}") from None


async def _run(gate: _Gate, request_id: str, run: Run, where: str) -> tuple[int, str]:
    """The gate's exit status and last output on this checkout, confined as local delivery's is. A signal (a negative status, or
    above 128: how a shell reports a signal), the deadline or a launch failure is never a status."""
    argv = confined_argv(run, gate.hidden, gate.sandbox_exec, gate.gate_cmd)
    try:
        async with supervised_process(gate.state, request_id, argv=argv, cwd=run.repo,
                                      env=confined_env(run, gate.profile.path_prepend), deadline_ms=ACCEPT_MS) as session:
            session.close_stdin()
            tail = await _tail(session)
            status = await session.exit_code()
    except OracleProcessError as error:
        raise ReconRefused(f"gateCmd did not finish {where}: {error}") from None
    if status < 0:
        raise ReconRefused(f"gateCmd did not finish {where}: it was killed by a signal")
    if status > 128:
        raise ReconRefused(f"gateCmd exited {status} {where}: a shell reports a signal that way, so the gate showed no verdict "
                           "(if it really exits above 128, pick a break that fails with a lower status)")
    return status, tail


def _apply(gate: _Gate, run: Run, patch: bytes) -> None:
    """Stage the patch in the checkout. git refuses a path outside the work tree or beyond a link in it."""
    path = run.path / "break.patch"
    path.write_bytes(patch)
    try:
        _git(gate.controller, run.repo, "apply", "--index", str(path), git_dir=run.repo / ".git")
    except RunDirError as error:
        raise ReconRefused(f"the planted break does not apply: {str(error).splitlines()[0]}") from None


async def _compare(gate: _Gate, patch: bytes, ids: tuple[str, str]) -> str:
    branch = gate.profile.base_branch
    try:
        clone = await asyncio.to_thread(refresh_clone, gate.root, gate.controller, gate.profile.origin)
        head = await asyncio.to_thread(base_head, clone, gate.controller, branch)
    except RunDirError as error:
        raise ReconRefused(f"checkout failed: {error}") from None
    status, tail = await _run(gate, ids[0], await _checkout(gate, ids[0], head), f"on {branch}")
    if status:
        raise ReconRefused(f"gateCmd is red on {branch} at {head}: exit {status}: {tail.strip()}")
    broken = await _checkout(gate, ids[1], head)
    await asyncio.to_thread(_apply, gate, broken, patch)
    status, _ = await _run(gate, ids[1], broken, "with the planted break")
    if status == 0:
        raise ReconRefused("gateCmd stayed green with the planted break")
    return f"gateCmd exits 0 on {branch} at {head} and {status} with the planted break; nothing pushed"


async def recon(root: Path, state: Path, controller: Controller, hidden: Hidden, sandbox_exec: str | None, profile: RepoProfile,
                patch: bytes) -> str:
    """The line to print when the gate is green on the base and red with the patch. The caller holds the slot lock. Both run ids
    are fixed before anything is made, so a checkout that failed after its directory existed is still removed."""
    if not profile.gate_cmd:
        raise ReconRefused("gateCmd: a profile with `local` and `gateCmd` is needed to run a gate")
    if sandbox_exec is None:
        raise ReconRefused("host.json: sandboxExecBin: required to run the gate confined")
    try:
        check_confinement(root, controller.runs, hidden, sandbox_exec)
    except Unconfined as error:
        raise ReconRefused(f"the gate cannot be confined here: {error}") from None
    ids = (f"onboard-{uuid4().hex[:16]}", f"onboard-{uuid4().hex[:16]}")
    try:
        return await _compare(_Gate(root, state, controller, hidden, sandbox_exec, profile, profile.gate_cmd), patch, ids)
    finally:
        for request_id in ids:
            await cleanup_phase(run_at(root, controller.runs, request_id), state, controller.agent)
