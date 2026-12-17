"""A local folder's delivery: no model. The controller runs the profile's own gate on the verified head and, only after a
green gate and a fresh read of the folder, moves the folder's base branch to that head by a fast-forward push. Nothing else
in the folder is written, and a base branch checked out there is not moved: the folder is asked before the push."""

import asyncio
from codecs import getincrementaldecoder
from collections.abc import Mapping
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from lattice.domain.scrub import from_cut, tail
from lattice.eval.accept import ACCEPT_MS
from lattice.runner.confined import Hidden, confined_argv, confined_env
from lattice.runner.phase import cleanup_phase
from lattice.runner.rundir import ControllerGitError, RunDirError, base_head, checked_out, in_history, prepare, push_fast_forward, refreshed_base, rename_paths, run_at, without_paths
from lattice.runner.session import Controller
from lattice.stages.handoff import latest
from lattice.stages.outcome import INFRA_STREAK, Advance, Attempt, Done, Outcome, Retry
from lattice.runner.askbranch import AskBranch
from lattice.stages.results import branch_park, folder_park, owner_park
from lattice.worker.oracle_process import OracleProcessError, OracleProcessSession, supervised_process
from lattice.worker.profile import RepoProfile

_TAIL = 2000
_WINDOW = 2 * _TAIL


class LocalRefused(Exception):
    """The folder cannot be delivered into; the argument is why."""


def _printable(text: str) -> str:
    return "".join(char if char.isprintable() else " " for char in text)


async def _tail(session: OracleProcessSession, names: Mapping[str, str] = {}) -> str:
    """The last 2,000 printable characters the gate wrote, scrubbed. The raw text is kept twice as long, so scrubbing it shrinks it
    to 2,000 only when it holds a great many tokens. When the window was cut, its leading run of word characters goes with the edge, so a
    token the edge cut leaves nothing of itself. Each path of `names` is replaced by its name before any cut could leave part of it."""
    text, cut, decoder = "", False, getincrementaldecoder("utf-8")("replace")
    while chunk := await session.read_chunk():
        text = rename_paths(text + _printable(decoder.decode(chunk)), names)
        cut, text = cut or len(text) > _WINDOW, text[-_WINDOW:]
    return tail(from_cut(text) if cut else text, _TAIL)


def _is_or_holds(outer: Path, inner: Path) -> bool:
    """Whether `outer` is `inner` or one of its parents, by file identity: on a case-insensitive volume a path spelled in another
    letter case reaches the same folder, and a string comparison misses it. Not when either is gone, or goes meanwhile."""
    try:
        return any(os.path.samefile(outer, path) for path in (inner, *inner.parents))
    except OSError:
        return False


def rework(profile: RepoProfile, head: str, target: str) -> Advance:
    reason = f"{profile.base_branch} in {Path(profile.origin).name} is at {target}, which this branch does not contain: merge {profile.base_branch} into it"
    return Advance("build", f"rework@{head}:{reason}", {"reasons": [reason], "threads": [], "head": head})


def unmoved(profile: RepoProfile, found: AskBranch, head: str) -> Outcome | None:
    """What stops a delivery of `head` to the ask's branch where it did not end up holding it (the branch moved on, is not where Lattice left it, is checked
    out, or moved as the push ran); None when the branch holds it."""
    if found.state == "holds":
        return None
    if found.state == "behind":
        return rework(profile, head, found.tip)
    if found.state == "foreign":
        return branch_park(profile, found)
    if found.state == "checked-out":
        return owner_park("blocked", f"{Path(profile.origin).name} has {profile.base_branch} checked out, so Lattice will not move it. "
                          "Check out another branch there, then answer.")
    return Retry(f"{profile.base_branch} moved as Lattice delivered to it")


@dataclass(frozen=True)
class LocalMergeStage:
    root: Path
    controller: Controller
    profile: RepoProfile
    sandbox_exec: str
    hidden: Hidden
    stage = "merge"

    def check(self) -> None:
        """Refuse a folder that is not a git work tree with the base branch, or one that is inside the root or holds it. Only
        the folder's own git directory is read: git is told it, and never searches upward for one."""
        folder, root = Path(self.profile.origin).resolve(), self.root.resolve()
        if _is_or_holds(root, folder) or _is_or_holds(folder, root):
            raise LocalRefused(f"local: {folder} must not be inside --root or hold it")
        if not (folder / ".git").is_dir():
            raise LocalRefused(f"local: {folder} is not a git work tree")
        try:
            base_head(folder / ".git", self.controller, self.profile.base_branch, cwd=root)
        except ControllerGitError:
            raise
        except RunDirError:
            raise LocalRefused(f"local: {folder} has no branch {self.profile.base_branch}") from None

    async def cleanup(self, state: Path, request_id: str) -> None:
        await cleanup_phase(run_at(self.root, self.controller.runs, request_id), state, self.controller.agent)

    def _where(self, head: str) -> tuple[Path, str, Literal["merged", "diverged", "ahead"]]:
        """The controller's fresh clone of the folder, its base head, and how the verified head stands to it: already in it,
        beside it (neither holds the other), or ahead of it, so a fast-forward."""
        clone, target = refreshed_base(self.root, self.controller, self.profile.origin, self.profile.base_branch)
        if in_history(clone, self.controller, target, head):
            return clone, target, "merged"
        return clone, target, "ahead" if in_history(clone, self.controller, head, target) else "diverged"

    async def _gate(self, attempt: Attempt, head: str) -> Outcome | None:
        """None when the gate exits 0 on a fresh checkout of the head."""
        profile = self.profile
        run = await asyncio.to_thread(prepare, self.root, self.controller, profile.origin, attempt.request_id, head)
        # What is kept is shown to members: the folder by its name, and nothing of where the run was.
        names = {_printable(profile.origin): Path(profile.origin).name, str(run.path): ""}
        argv = confined_argv(run, self.hidden, self.sandbox_exec, profile.gate_cmd or "")
        try:
            async with supervised_process(attempt.state, attempt.request_id, argv=argv, cwd=run.repo,
                                          env=confined_env(run, profile.path_prepend), deadline_ms=ACCEPT_MS) as session:
                session.close_stdin()
                tail = await _tail(session, names)
                status = await session.exit_code()
        except OracleProcessError as error:
            return Retry(f"the gate could not run: {error}", INFRA_STREAK)
        if status < 0:
            return Retry("the gate was killed by a signal", INFRA_STREAK)
        if status == 0:
            return None
        reason = f"the owner's gate exited {status}: {tail.strip()}"
        return Advance("build", f"rework@{head}:{reason}", {"reasons": [reason], "threads": [], "head": head})

    def _blocked(self, clone: Path) -> Outcome | None:
        """The owner's park when the folder, or a linked work tree of it, has the base checked out."""
        profile = self.profile
        if not checked_out(self.controller, clone, profile.origin, profile.base_branch):
            return None
        return owner_park("blocked", f"{Path(profile.origin).name} has {profile.base_branch} checked out, so Lattice will not move it. "
                          "Check out another branch there, then answer.")

    def _deliver(self, head: str) -> Outcome:
        """A fresh read, then the push; a refused push is classified on another read. The folder is asked whether the base is
        checked out before the push, for a park that names it; the push itself also refuses one checked out since."""
        profile = self.profile
        clone, target, where = self._where(head)
        if where == "ahead":
            if (stop := self._blocked(clone)) is not None:
                return stop
            try:
                push_fast_forward(self.controller, clone, profile.origin, head, profile.base_branch)
                return Done(f"merged@{head}", {"head": head, "merge": head})
            except RunDirError as error:
                refusal = without_paths(str(error).splitlines()[0], [profile.origin])[:200]
            clone, target, where = self._where(head)
        if where == "merged":
            return Done(f"merged@{head}", {"head": head, "merge": head})
        if where == "diverged":
            return rework(self.profile, head, target)
        return self._blocked(clone) or Retry(f"the folder refused the update: {refusal}")

    async def run(self, attempt: Attempt) -> Outcome:
        verified = latest(attempt.runs, "verify", "merge")
        if verified is None:
            return Retry("the issue has no verified run")
        try:
            await asyncio.to_thread(self.check)
        except LocalRefused as error:
            return folder_park(str(error), self.profile.origin)
        head = verified["head"]
        _, target, where = await asyncio.to_thread(self._where, head)
        if where == "diverged":
            return rework(self.profile, head, target)
        if (stop := await self._gate(attempt, head)) is not None:
            return stop
        await attempt.land()
        return attempt.after_merge(await asyncio.to_thread(self._deliver, head))
