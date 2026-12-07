"""Bind the native verifier's expected assignment to an attempt of the protected GitHub review."""

import re
from typing import Literal

from pydantic import AliasPath, AwareDatetime, BaseModel, Field, PrivateAttr

from lattice.worker.profile import RepoProfile

from .github import _gh, _parse
from .review_handoff import review_target
from .session import Controller


class ReviewMismatch(Exception):
    """GitHub cannot attest this assignment for this PR and head."""


class _Check(BaseModel):
    workflowName: str | None = None
    name: str | None = None
    detailsUrl: str | None = None


class _Rollup(BaseModel):
    state: str
    headRefOid: str
    baseRefName: str
    isCrossRepository: bool
    statusCheckRollup: list[_Check]


class _Pull(BaseModel):
    number: int
    head: str = Field(validation_alias=AliasPath("head", "sha"))
    base: str = Field(validation_alias=AliasPath("base", "ref"))
    head_repo: int = Field(validation_alias=AliasPath("head", "repo", "id"))
    base_repo: int = Field(validation_alias=AliasPath("base", "repo", "id"))


class _Run(BaseModel):
    id: int
    run_attempt: int
    status: str
    conclusion: str | None
    run_started_at: AwareDatetime
    path: str
    event: str
    head_sha: str
    repository_id: int = Field(validation_alias=AliasPath("repository", "id"))
    repository_name: str = Field(validation_alias=AliasPath("repository", "full_name"))
    private: bool = Field(validation_alias=AliasPath("repository", "private"))
    pull_requests: list[_Pull]

    def matches(self, profile: RepoProfile, number: int, head: str, run_id: int, merged: bool) -> bool:
        bound = [(p.number, p.head, p.base, p.head_repo, p.base_repo) for p in self.pull_requests]
        repo_id = profile.hosted_review_repo_id
        # GitHub can clear a run's PR list after merge. The exact merged PR's rollup still names this job.
        associated = bound == [(number, head, profile.base_branch, repo_id, repo_id)] or (merged and not bound)
        return (self.id == run_id and self.private and self.repository_name.casefold() == profile.github.casefold()
                and self.repository_id == repo_id and self.path == ".github/workflows/review.yml"
                and self.event == "pull_request_target" and self.head_sha == head
                and associated)


class _Step(BaseModel):
    name: str
    status: str
    conclusion: str | None


class _Job(_Step):
    id: int
    head_sha: str
    run_id: int
    run_attempt: int
    steps: list[_Step] = []


class _Jobs(BaseModel):
    total_count: int
    jobs: list[_Job]

    def for_check(self, job_id: int, name: str, head: str, run: _Run) -> _Job | None:
        job = next((job for job in self.jobs if job.id == job_id), None)
        if job is not None and (job.name, job.head_sha, job.run_id, job.run_attempt) != (name, head, run.id, run.run_attempt):
            raise ReviewMismatch("the check is not the configured job on the protected run attempt")
        return job


def _rollup(controller: Controller, profile: RepoProfile, number: int, head: str, merged: bool) -> tuple[int, int] | None:
    fields = "state,headRefOid,baseRefName,isCrossRepository,statusCheckRollup"
    pull = _parse(_Rollup, _gh(controller, "pr", "view", str(number), "--repo", f"github.com/{profile.github}", "--json", fields), "pr review checks")
    if (pull.state, pull.headRefOid, pull.baseRefName, pull.isCrossRepository) != ("MERGED" if merged else "OPEN", head, profile.base_branch, False):
        raise ReviewMismatch("the current PR, head or target changed")
    checks = [check for check in pull.statusCheckRollup if (check.workflowName, check.name) == ("review", profile.reviewer_check)]
    if not checks:
        return None  # the review check has not been registered yet
    job_url = rf"https://github\.com/{re.escape(profile.github)}/actions/runs/([1-9][0-9]*)/job/([1-9][0-9]*)"
    if len(checks) != 1 or not (link := re.fullmatch(job_url, checks[0].detailsUrl or "", re.IGNORECASE | re.ASCII)):
        raise ReviewMismatch("the configured review check has no unique GitHub Actions job")
    return int(link[1]), int(link[2])


def _current_run(controller: Controller, profile: RepoProfile, number: int, head: str, run_id: int, merged: bool) -> _Run:
    endpoint = f"repos/{profile.github}/actions/runs/{run_id}"
    run = _parse(_Run, _gh(controller, "api", endpoint, "--hostname", "github.com"), "api review run")
    if not run.matches(profile, number, head, run_id, merged):
        raise ReviewMismatch("the review run belongs to a different workflow, repository, PR or head")
    return run


class HostedCheck(BaseModel):
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    submitted_at: AwareDatetime
    _woken: int | None = PrivateAttr(None)

    def _action(self, run: _Run, job: _Job, job_count: int, wake: bool) -> Literal["passed", "failed", "wait", "wake"]:
        marked = [s for s in job.steps if s.name == f"Lattice assignment {self.digest}"]
        if len(marked) == 1 and (marked[0].status, marked[0].conclusion) == ("completed", "success"):
            return "passed" if (run.conclusion, job.status, job.conclusion) == ("success", "completed", "success") else "failed"
        if job.status != "completed" or self._woken == job.id:
            return "wait"
        if not wake or self._woken is not None or run.run_started_at > self.submitted_at:
            raise ReviewMismatch(f"protected review run {run.id} attempt {run.run_attempt} did not attest assignment {self.digest}")
        if job_count != 1:
            raise ReviewMismatch("rerunning this job could also rerun dependent jobs in the review workflow")
        return "wake"

    def inspect(self, controller: Controller, profile: RepoProfile, number: int, head: str, *, merged: bool = False,
                wake: bool = True) -> Literal["wait", "passed", "failed"]:
        if profile.reviewer_check is None:
            raise ReviewMismatch("the profile names no reviewerCheck, which a hosted review requires")
        target = _rollup(controller, profile, number, head, merged)
        if target is None:
            return "wait"
        run_id, job_id = target
        actions = f"repos/{profile.github}/actions"
        run = _current_run(controller, profile, number, head, run_id, merged)
        if run.status != "completed":
            return "wait"
        endpoint = f"{actions}/runs/{run_id}/attempts/{run.run_attempt}/jobs?per_page=100"
        jobs = _parse(_Jobs, _gh(controller, "api", endpoint, "--hostname", "github.com"), "api review attempt jobs")
        job = jobs.for_check(job_id, profile.reviewer_check, head, run)
        if job is None:
            return "wait"  # the rollup may still point at an older attempt
        action = self._action(run, job, jobs.total_count, wake)
        if action == "wait":
            return "wait"
        if action == "wake":
            review_target(controller, profile, number, head)
            if _rollup(controller, profile, number, head, merged=False) != target:
                return "wait"
        # The job list is immutable, but another attempt may have started while we were reading it.
        current = _current_run(controller, profile, number, head, run_id, merged)
        if (current.run_attempt, current.status, current.conclusion, current.run_started_at) != (
                run.run_attempt, run.status, run.conclusion, run.run_started_at):
            return "wait"
        if action != "wake":
            return action
        _gh(controller, "api", f"{actions}/jobs/{job_id}/rerun", "--hostname", "github.com", "-X", "POST")
        self._woken = job_id
        return "wait"
