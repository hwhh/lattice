"""Run the pinned `pr-ready` against a PR and say what its answer means for a merge."""

from dataclasses import dataclass, replace
from pathlib import Path
import shutil
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

from lattice.runner.app_token import AppTokenError
from lattice.runner.github import GithubError, controller_login
from lattice.runner.session import Controller, controller_env
from lattice.worker.processes import ProcessError, run_bounded
from lattice.worker.profile import RepoProfile
from lattice.worker.skills import SKILLS, recheck_pinned_skills

READY = SKILLS / "scripts/pr-ready"
_OUTPUT_BYTES = 1024 * 1024
# pr-ready's class of a reason, as what the merge does: a PR that is closed or not understood stops it (so does a class
# this table has never heard of), a change the author must make goes back to build, anything else is worth waiting for.
_KIND = {"closed": "park", "unknown": "park", "rework": "rework", "wait": "wait"}


class ToolMissing(RuntimeError):
    """A tool `pr-ready` runs is not on the merge PATH."""


class Code(BaseModel):
    code: str
    class_: str = Field(alias="class")


class Report(BaseModel):
    ready: bool = False
    reasons: list[str] = []
    codes: list[Code] = []
    reason: str = ""
    error: str = ""
    head: str = ""


@dataclass(frozen=True, slots=True)
class Answer:
    kind: Literal["ready", "wait", "rework", "park", "error"]
    reasons: list[str]
    head: str = ""  # the head pr-ready judged, when its report names one
    codes: tuple[str, ...] = ()  # pr-ready's code of each reason, in order
    pending: bool = False  # the report also held a reason worth waiting for, which `reasons` and `codes` leave out


def merge_path(controller: Controller) -> str:
    return f"{controller.gh_bin.parent}:/usr/bin:/bin"


def require_tools(controller: Controller) -> None:
    """pr-ready runs `gh` and `jq` by name on the merge PATH: that `gh` must be the controller's own."""
    path = merge_path(controller)
    found = shutil.which("gh", path=path)
    if found is None or Path(found).resolve() != controller.gh_bin.resolve():
        raise ToolMissing(f"the gh on the merge PATH is not ghBin: it is {found or 'missing'} (PATH {path}), ghBin is {controller.gh_bin}")
    if shutil.which("jq", path=path) is None:
        raise ToolMissing(f"jq is not on the merge PATH ({path})")


def classify(status: int | None, stdout: str) -> Answer:
    try:
        report = Report.model_validate_json(stdout)
    except ValidationError:
        return Answer("error", [f"pr-ready exited {status} without an answer"])
    return replace(_answer(status, report), head=report.head)


def _answer(status: int | None, report: Report) -> Answer:
    """Exit 0 is ready, 3 is not eligible, 1 lists why not by class, anything else is an error."""
    if status == 0 and report.ready:
        return Answer("ready", [])
    if status == 3:
        return Answer("park", [report.reason])
    if status != 1 or not report.reasons or len(report.codes) != len(report.reasons):
        return Answer("error", [report.error or f"pr-ready exited {status}"])
    kinds = ["wait" if item.code == "reviewer-missing" else _KIND.get(item.class_, "park") for item in report.codes]
    kind = next(kind for kind in ("park", "rework", "wait") if kind in kinds)
    kept = [(reason, item.code) for reason, item, each in zip(report.reasons, report.codes, kinds, strict=True) if each == kind]
    return Answer(kind, [reason for reason, _ in kept], codes=tuple(code for _, code in kept), pending="wait" in kinds)


def readiness(controller: Controller, profile: RepoProfile, number: int, left: float, reviewer: str, approved_head: str | None = None) -> Answer:
    """One run of pr-ready, given `left` seconds; `reviewer` is the check it requires (`none` for none); `approved_head` is the head the owner approved a gate-file change at."""
    recheck_pinned_skills()
    try:
        # Evidence must come from the controller; `gh api user` is refused to an App's token, so pr-ready is told who that is.
        argv = ("/bin/bash", str(READY), f"{profile.github}#{number}", "--reviewer", reviewer, "--verifier", controller_login(controller))
        if approved_head is not None:
            argv += ("--owner-approved-gate-change", f"{profile.github}#{number}@{approved_head}")
        env = {**controller_env(controller), "PATH": merge_path(controller), "GH_REPO": profile.github}
        result = run_bounded(argv, cwd=controller.home, env=env, deadline_ms=max(1, int(left * 1000)), max_output_bytes=_OUTPUT_BYTES)
    except (ProcessError, AppTokenError, GithubError) as error:
        return Answer("error", [f"pr-ready could not run: {error}"])
    if result.timed_out:
        return Answer("error", ["pr-ready did not answer in time"])
    return classify(result.status, result.stdout)
