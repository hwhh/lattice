"""An ask's verdict: its held-out acceptance command run in a fresh checkout of the head of the branch the ask's result is on."""

from pathlib import Path
from uuid import uuid4

from lattice.runner.confined import OUTPUT_BYTES, Hidden, confined_argv, confined_env
from lattice.runner.rundir import RunDirError, base_head, prepare, refresh_clone, remove
from lattice.runner.session import Controller
from lattice.worker.processes import ProcessError, run_bounded
from lattice.worker.profile import RepoProfile

ACCEPT_MS = 10 * 60 * 1000


def accept(root: Path, controller: Controller, hidden: Hidden, profile: RepoProfile, sandbox_exec: str, command: str, answer: str | None, branch: str) -> str:
    """`pass` when the command exits 0, `fail (acceptance exit N)` when not, else `no evidence (why)`.

    The checkout is made here, from the controller's own clone, after every session of the ask has ended: what the
    command sees is what the branch holds, never what a session left in a directory of its own. A question's answer
    is the file `../answer.txt` beside the checkout. The command runs under seatbelt (`confined_argv`). The environment is the
    profile's PATH, an empty HOME and a TMPDIR inside the run, nothing else.
    """
    try:
        clone = refresh_clone(root, controller, profile.origin)
        head = base_head(clone, controller, branch)
        run = prepare(root, controller, profile.origin, f"eval-{uuid4().hex[:16]}", head)
    except RunDirError as error:
        return f"no evidence (cannot check out {branch}: {error})"
    try:
        if answer is not None:
            (run.path / "answer.txt").write_text(answer, encoding="utf-8")
        env = confined_env(run, profile.path_prepend)
        argv = confined_argv(run, hidden, sandbox_exec, command)
        result = run_bounded(argv, cwd=run.repo, env=env, deadline_ms=ACCEPT_MS, max_output_bytes=OUTPUT_BYTES)
    except ProcessError as error:
        return f"no evidence (acceptance could not run: {error})"
    finally:
        remove(run, controller.agent)
    if result.timed_out:
        return "no evidence (acceptance timed out)"
    if result.status is None:
        return "no evidence (acceptance was killed by a signal)"
    return "pass" if result.status == 0 else f"fail (acceptance exit {result.status})"
