"""Publish one approved delivery. A folder with several deliveries keeps the combined local branch.
Each remote part has its own stable branch. After a squash we replay only the next delta, verify
that new commit and any fixes before pushing, then use the usual pinned merge and restart checks."""

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, replace
from functools import cache
from pathlib import Path
import re
import sys
from tempfile import gettempdir
from time import time
from typing import Any, overload

from lattice.domain.scrub import one_line, unpathed
from lattice.runner.askbranch import deliver, holding
from lattice.runner.github import (
    CheckRun, GithubError, PublishedPull, SignedOut, Unanswered, branch_pulls, changed_files, check_detail, check_head, check_job, check_runs, create_pull, default_branch, evidence_comment,
    evidence_description, evidenced, has_workflows, merge, open_threads, post_comment, post_status, published_pull, push_run, resolve_thread, verdict_comment, why_closed, workflow_texts,
)
from lattice.runner.replay import replay
from lattice.runner.rundir import GitLoginError, RunDirError, blob_id, clone_path, fetch_main, files_between, in_history, push_to_github
from lattice.runner.session import GITHUB_REQUIRED, Controller
from lattice.runner.start import folder_github
from lattice.stages.handoff import Run
from lattice.stages.outcome import Advance, Attempt, Done, Outcome, Park, Retry
from lattice.stages.results import owner_park, question
from lattice.state.deliveries import part_branch
from lattice.state.park import OVERDUE, PUBLISH_CHECKS
from lattice.worker.ladder import UNREACHED
from lattice.worker.queue_models import EvidenceRow, Issue
from lattice.worker.profile import RepoProfile

from .rework import CHECKS_SHOWN, merge_note, sent_back, sent_heads, sent_threads, thread_note, unmoved, verified_head, verified_rows
from .triggers import on_push

CHECKS = PUBLISH_CHECKS  # the code of the passive wait: its cause clears by itself, and the worker's probe requeues the part when it has
_WAIT = re.compile(rf"parked:{CHECKS}:(?P<github>[^@]+)@(?P<head>[0-9a-f]{{40}})(?::(?P<until>[0-9]+))?(?::final:(?P<base>[^:]+):(?P<pr>[0-9]+)(?P<failed>:failed)?)?(?P<overdue>{OVERDUE})?")
_GREEN = ("success", "neutral", "skipped")
_PUSH_SIGNED_OUT = re.compile(r"could not read Username|Authentication failed|error: 401")  # git's words when GitHub asks for a login Lattice has not got
_PUSH_REFUSED = re.compile(r"remote rejected|error: 403|Permission to .* denied")  # a push GitHub's rules, hooks or permissions turn away
_PUSH_WORKFLOW = re.compile(r"refusing to allow .* to create or update workflow `(?P<file>[^`]+)`")  # GitHub's words for a push that edits a workflow its login may not
REGISTER_SECONDS = 600  # how long a repo with workflow files may show no check at all before that is taken for a workflow that will not run
TRIES = 3
GATE_SHOWN = 5  # the changed files a stop names; it says how many more there are


@dataclass(frozen=True, slots=True)
class Opened:
    github: str
    number: int
    base: str


def _landed(pr: PublishedPull, opened: Opened, head: str, branch: str) -> Done | Park | None:
    """Done when the pull request is merged at the approved commit, by Lattice or by hand."""
    if pr.state != "MERGED" or pr.headRefOid != head or pr.mergeCommit is None or pr.mergedAt is None:
        return None
    github, number = opened.github, opened.number
    if pr.baseRefName != opened.base:
        return _pulled(_stopped(f"Pull request {number} merged into {pr.baseRefName}. Delivery still requires {opened.base}."), github, number)
    result = {"head": head, "merge": pr.mergeCommit.oid, "base": opened.base, "pr": number, "branch": branch, "github": github, "mergedAt": int(pr.mergedAt.timestamp())}
    return Done(f"merged@{pr.mergeCommit.oid}", result)


def _stopped(why: str) -> Park:
    return _halted(f"{why} Lattice merged nothing.")


def _halted(why: str) -> Park:
    """A stop that may come before the merge or after it, so it says nothing of what was merged."""
    return owner_park("blocked", f"{why} Sort that out, then press Publish again.")


def _overdue(controller: Controller, github: str, runs: list[CheckRun], until: int) -> str | None:
    """Escalate one queued check at the registration deadline. A fresh job on an old PR gets its own ten minutes."""
    run = min((run for run in runs if run.status == "queued"), key=lambda run: run.id, default=None)
    if run is None or time() < until:
        return None
    url, job = check_job(controller, github, run)
    age = "age unknown"
    if job and job.created_at:
        seconds = int(time() - job.created_at.timestamp())
        if seconds < REGISTER_SECONDS:
            return None
        age = f"{seconds // 60}m old"
    runner = "runner assignment unknown"
    if job and job.runner_id is not None:
        runner = f"assigned to runner {job.runner_id}" if job.runner_id else "runner unassigned"
    return f"[GitHub job]({url}) was queued at the last check ({age}, {runner}). Check runner availability. Lattice resumes automatically when checks finish."


def _wait(controller: Controller, github: str, sha: str, until: int, what: str, runs: list[CheckRun], suffix: str = "") -> Park:
    reason = f"parked:{CHECKS}:{github}@{sha}:{until}{suffix}"
    if notice := _overdue(controller, github, runs, until):
        return Park(CHECKS, reason + OVERDUE, question(f"Checks delayed on {what}. {notice}"))
    return Park(CHECKS, reason, question(f"Waiting for the checks on {what}, which clears by itself."))


@overload
def _pulled(park: Park, github: str, number: int) -> Park: ...


@overload
def _pulled(park: None, github: str, number: int) -> None: ...


def _pulled(park: Park | None, github: str, number: int) -> Park | None:
    """A park beside the pull request it is about, so the page can link it."""
    if park is None:
        return None
    return replace(park, record={**(park.record or {}), "pull": {"github": github, "number": number}})


def _unreached(attempt: Attempt, error: GithubError) -> Outcome:
    """The part's own count of GitHub not answering, from its run history (a restart keeps it): a retry that is no pause of the worker, then a stop of this part."""
    print(f"error: {one_line(str(error), 300)}", file=sys.stderr, flush=True)
    before = 0
    for run in reversed([run for run in attempt.runs if run["id"] != attempt.claim_id]):
        if run.get("kind") != "retry" or not str(run.get("endReason") or "").startswith(UNREACHED):
            break
        before += 1
    if before + 1 >= TRIES:
        return _halted(f"GitHub did not answer {TRIES} times in a row.")
    return Retry(f"{UNREACHED} (try {before + 1} of {TRIES})")


def _settled(runs: list[CheckRun], until: int) -> list[CheckRun] | None:
    """The checks once they are done, or None while any runs, or none has registered yet and `until` has not come."""
    return None if any(run.status != "completed" for run in runs) or (not runs and time() < until) else runs


def _unfit(pr: PublishedPull, number: int, base: str, head: str) -> Park | None:
    """What stops a pull request that is not open at the commit to publish against the default branch."""
    if pr.state == "CLOSED":
        return _stopped(f"Pull request {number} was closed: reopen it on GitHub to publish this change.")
    if (pr.state, pr.baseRefName) != ("OPEN", base) or pr.headRefOid != head:
        return _stopped(f"Pull request {number} is {pr.state.lower()} at {pr.headRefOid[:7]} against {pr.baseRefName}, not open at {head[:7]} against {base}.")
    return None


def _unreviewed(pr: PublishedPull, number: int) -> Park | None:
    """What stops a pull request with nothing left to fix that waits for a person: a review nobody has given yet, or changes requested, which GitHub keeps
    until the reviewer looks again, whatever was pushed since."""
    if pr.reviewDecision == "REVIEW_REQUIRED":
        return _stopped(f"Pull request {number} needs a person's review on GitHub.")
    if pr.reviewDecision == "CHANGES_REQUESTED":
        return _stopped(f"A reviewer requested changes on pull request {number} and has not approved it since: no review note is left open for Lattice to fix.")
    return None


@dataclass(frozen=True)
class Publish:
    root: Path
    controller: Controller
    profile: RepoProfile  # the folder, with the ask's branch as its base

    async def run(self, attempt: Attempt) -> Outcome:
        issue = attempt.job.issue
        if issue.publishFor is None or issue.publishHead is None:
            return Retry("the issue is no publish part")
        branch = self.profile.base_branch
        if issue.publishSource:
            branch = part_branch(branch, issue.publishSource)
        try:
            github = await asyncio.to_thread(self._repo, issue.publishSource or issue.publishHead, self.profile.base_branch)
            if not isinstance(github, str):
                return github
            head = await asyncio.to_thread(self._head, issue, attempt.runs, issue.publishHead, branch, github)
            if not isinstance(head, str):
                return head
            rows = verified_rows(attempt.runs, head) if verified_head(attempt.runs) else (issue.publishEvidence or [])
            if issue.publishSource and not rows:
                return _stopped(f"No verification evidence is recorded for this part at {head[:7]}.")
            found = await asyncio.to_thread(self._opened, github, issue.title, issue.publishFor.identifier, head, branch, attempt.runs, rows)
            if isinstance(found, Opened):
                await attempt.land()
                found = await asyncio.to_thread(self._merge, found, head, branch)
            if isinstance(found, Done):
                found = await asyncio.to_thread(self._main, found, not issue.publishLater)
            return found
        except SignedOut:
            return _halted("Lattice is not signed in to GitHub, or GitHub refused its login.")
        except GithubError as error:
            return _unreached(attempt, error)

    def _places(self) -> tuple[str, ...]:
        return str(Path.home()), str(self.root), gettempdir(), self.profile.origin

    def _clean(self, text: str) -> str:
        """Text for GitHub without a path of this Mac: a repository may be public."""
        return unpathed(text, *self._places())

    def _replayed(self, issue: Issue, clone: Path, previous: str, source: str, verified: str | None, branch: str, github: str) -> str | Outcome:
        """The verified commit of a later part, which holds the merge of the one before it. Until there is one, the part is carried onto main and verified, or sent
        back to build to merge main where the two conflict."""
        base = default_branch(self.controller, github)
        main = self._fetched_main(github, base)
        if not issue.publishMerge or not in_history(clone, self.controller, main, issue.publishMerge):
            return _stopped("The default branch does not contain the preceding pull request's merge.")
        if not in_history(clone, self.controller, source, previous):
            return _stopped("The local delivery does not contain its predecessor.")
        if verified and in_history(clone, self.controller, verified, issue.publishMerge):
            return verified
        if not verified and (head := replay(self.controller, clone, previous, source, main, branch, issue.title)):
            return Advance("verify", f"replayed@{head}", {"head": head, "base": main})
        reason, same = merge_note(github, base, main, conflict=True)
        return sent_back(verified or source, [reason], [same], (), main)

    def _head(self, issue: Issue, runs: Sequence[Run], approved: str, branch: str, github: str) -> str | Outcome:
        """A split part lives in the controller clone. Only a single delivery can fast-forward the ask's branch with its fix."""
        verified = verified_head(runs) or issue.publishResume
        clone = clone_path(self.root, self.profile.origin)
        if issue.publishPrevious and issue.publishSource:
            checked = self._replayed(issue, clone, issue.publishPrevious, issue.publishSource, verified, branch, github)
            if not isinstance(checked, str):
                return checked
            verified = checked
        elif not verified or not in_history(clone, self.controller, verified, approved):
            return approved
        if not issue.publishSource:
            delivered = deliver(self.root, self.controller, self.profile.origin, branch, verified)
            if (stopped := unmoved(self.profile, delivered, verified)) is not None:
                return stopped
        if verified != approved and (stop := self._gate_changed(clone, approved, verified, branch)) is not None:
            return stop
        return verified

    def _gate_changed(self, clone: Path, approved: str, head: str, branch: str) -> Park | None:
        """The stop when the rework changed a file that decides whether checks pass, compared with the approved commit: a file that is now what main has, through
        merging main, is no change."""
        paths = [path for path in files_between(self.controller, clone, approved, head) if self.profile.owner_path(path)]
        github = folder_github(self.controller, clone, self.profile.origin) if paths else None
        if github is None:
            return None
        main = self._fetched_main(github, default_branch(self.controller, github))
        changed = [path for path in paths if blob_id(self.controller, clone, head, path) != blob_id(self.controller, clone, main, path)]
        if not changed:
            return None
        if branch != self.profile.base_branch:
            # A split fix lives only in the controller. Let the owner inspect it without moving the combined ask.
            review = deliver(self.root, self.controller, self.profile.origin, branch, head)
            if review.state != "holds" or review.tip != head:
                return _stopped(f"Could not put the verified fix on {branch} for review. Check that local branch before publishing again.")
        shown = [self._clean(one_line(path, 120)) for path in changed[:GATE_SHOWN]]
        more = len(changed) - len(shown)
        return owner_park("blocked", f"Lattice's fix changes {', '.join(shown)}{f' and {more} more' if more else ''}, which decide whether the checks pass, so it pushed and "
                          f"merged nothing. Look at {head[:7]} on {branch}: press Publish again to approve {'them' if len(changed) > 1 else 'it'}.",
                          {"gateFiles": shown, **({"gateMore": more} if more else {})})

    def _fetched_main(self, github: str, base: str) -> str:
        """The commit of main on GitHub, fetched where the build can merge it."""
        try:
            return fetch_main(self.root, self.controller, self.profile.origin, github, base)
        except GitLoginError as error:
            raise SignedOut("git has no login GitHub accepts") from error
        except RunDirError as error:
            raise GithubError(f"git fetch failed: {one_line(str(error), 200)}") from error

    def _opened(self, github: str, title: str, ask: str, head: str, branch: str, runs: Sequence[Run], rows: list[EvidenceRow]) -> Opened | Outcome:
        """Push the commit and find or open its pull request; what stops the part here, or the pull request that waits for its checks."""
        base = default_branch(self.controller, github)
        found = self._found(github, base, head, branch, {head, *sent_heads(runs)})
        if isinstance(found, Done | Park):
            return found
        if (refused := self._pushed(github, branch, head)) is not None:
            return refused
        number, prior = found or (create_pull(self.controller, github, base, branch, self._clean(title), f"Published by Lattice from the finished ask {ask}. It merges only commit {head}."), None)
        for thread in sent_threads(runs, prior) if prior not in (None, head) else []:  # the push answers the notes the part was sent back for
            resolve_thread(self.controller, thread)
        pr = published_pull(self.controller, github, number)
        opened = Opened(github, number, base)
        if (done := _landed(pr, opened, head, branch)) is not None:
            return done
        if (stop := _unfit(pr, number, base, head)) is not None:
            return _pulled(stop, github, number)
        self._evidence(github, number, head, rows)
        return self._waiting(github, number, pr, head, base) or _pulled(_unreviewed(pr, number), github, number) or opened

    def _repo(self, head: str, branch: str) -> str | Outcome:
        """The GitHub repo the folder publishes to, or what stops the part before any call that could change it."""
        folder, name = self.profile.origin, Path(self.profile.origin).name
        kept = holding(self.root, self.controller, folder, branch, [head])
        if kept.state != "holds":
            if not kept.tip:
                return _stopped(f"The branch {branch} in {name} was deleted.")
            return _stopped(f"The branch {branch} in {name} was rewritten and no longer holds {head[:7]}, the commit that was approved.")
        if (github := folder_github(self.controller, clone_path(self.root, folder), folder)) is None:
            return Done(f"kept@{head}", {"head": head, "branch": branch, "kept": f"{name} has no GitHub remote, so the change stays on its branch {branch}"})
        if not self.controller.github_enabled:
            return _halted(GITHUB_REQUIRED)
        if (why := why_closed(self.controller, github)) is not None:
            return _stopped(f"{github} cannot be published to: {why}.")
        return github

    def _found(self, github: str, base: str, head: str, branch: str, own: set[str]) -> tuple[int, str] | Done | Park | None:
        """Where the branch's pull requests stand: done when one merged at the commit to publish (a restart after the merge, or a merge by hand), the stop
        when the owner closed it or the open one is aimed elsewhere, else the number of the open one and the commit it is at, or None for opening one. `own` are the commits this part
        had a pull request at: one closed while its fix was built is at an earlier one, and no second is opened behind the owner's back."""
        pulls = branch_pulls(self.controller, github, branch, "all")
        if (merged := next((pull for pull in pulls if pull.merged_at and pull.head == head), None)) is not None:
            if (done := _landed(published_pull(self.controller, github, merged.number), Opened(github, merged.number, base), head, branch)) is not None:
                return done
        opened = [pull for pull in pulls if pull.state == "open"]
        if opened and all(pull.base != base for pull in opened):
            return _pulled(_stopped(f"The open pull request for {branch} targets {opened[0].base}, not {base}."), github, opened[0].number)
        if (found := next(((pull.number, pull.head) for pull in opened if pull.base == base), None)) is not None:
            return found
        if (shut := next((pull for pull in pulls if pull.state == "closed" and not pull.merged_at and pull.head in own), None)) is not None:
            return _pulled(_stopped(f"Pull request {shut.number} for {branch} was closed: reopen it on GitHub to publish this change."), github, shut.number)
        return None

    def _pushed(self, github: str, branch: str, head: str) -> Park | None:
        """Push the commit, never forced; the stop for what GitHub turns away, where a failure that is none of those is GitHub not answering."""
        clone = clone_path(self.root, self.profile.origin)
        try:
            push_to_github(self.controller, clone, github, branch, head)
        except RunDirError as error:
            text = str(error)
            if isinstance(error, GitLoginError) or _PUSH_SIGNED_OUT.search(text):
                raise SignedOut("git has no login GitHub accepts") from error
            if workflow := _PUSH_WORKFLOW.search(text):
                return _stopped(f"GitHub refused the push of {branch} to {github}: it changes the workflow file {self._clean(one_line(workflow['file'], 200))}, and Lattice's GitHub "
                                "login may not change workflow files. Grant it that permission, or push that branch yourself.")
            if _PUSH_REFUSED.search(text):
                return _stopped(f"GitHub refused the push of {branch} to {github}: Lattice may not push there, or a rule of the repo turns it away.")
            if "rejected" in text:
                return _stopped(f"GitHub already has a branch {branch} that holds other commits.")
            raise GithubError(f"git push failed: {one_line(text, 200)}") from error
        return None

    def _evidence(self, github: str, number: int, head: str, rows: list[EvidenceRow]) -> None:
        """The verifier's rows as a comment and the evidence status, once: only for a commit a verify checked (it sent rows), and a restart that finds
        the comment without its status posts the status alone. No path of this Mac is in them."""
        description = evidence_description(None)
        if not rows or evidenced(self.controller, github, number, head, description):
            return
        shown = [{key: self._clean(value) for key, value in row.model_dump().items()} for row in rows]
        url = verdict_comment(self.controller, github, number, head) or post_comment(self.controller, github, number, evidence_comment(head, shown, "none"))
        post_status(self.controller, github, head, url, description)

    def _notes(self, github: str, number: int, pr: PublishedPull, base: str) -> tuple[list[str], list[str], list[dict[str, Any]], str | None]:
        """What is wrong besides the checks: the reasons to send back (a conflict with main, a branch that must be up to date, the review notes people with write
        access left), the texts that make two send-backs one failure, the threads, and main's commit to merge."""
        reasons: list[str] = []
        same: list[str] = []
        main = None
        if (conflict := pr.mergeable == "CONFLICTING" or pr.mergeStateStatus == "DIRTY") or pr.mergeStateStatus == "BEHIND":
            main = self._fetched_main(github, base)
            reason, repeated = merge_note(github, base, main, conflict=conflict)
            reasons.append(reason)
            same.append(repeated)
        threads = open_threads(self.controller, github, number)
        reasons += [thread_note(thread) for thread in threads]
        same += [str(thread["body"]) for thread in threads]
        return reasons, same, threads, main

    def _waiting(self, github: str, number: int, pr: PublishedPull, head: str, base: str) -> Outcome | None:
        """The park while a repo's checks run (no workflow file, no checks to wait for), the stop when none ever registers, the send-back to build when a check
        failed or something else is wrong (see `_notes`); None when the checks all passed and nothing else is wrong."""
        reasons, same, threads, main = self._notes(github, number, pr, base)
        if has_workflows(self.controller, github, head):
            until = int(pr.updatedAt.timestamp()) + REGISTER_SECONDS
            checks = check_runs(self.controller, github, head)
            runs = _settled(checks, until)
            if runs is None and not reasons:
                return _pulled(_wait(self.controller, github, head, until, f"pull request {number}", checks), github, number)
            if runs is not None and not runs and not reasons:
                return _pulled(_stopped(f"No check registered on pull request {number} in {REGISTER_SECONDS // 60} minutes, though {github} has workflow files: a workflow may not run on pull requests."), github, number)
            failed = [run for run in runs or [] if run.conclusion not in _GREEN]
            reasons += [check_detail(run) for run in failed[:CHECKS_SHOWN]]
            same += [check_head(run) for run in failed]
        return sent_back(head, reasons, same, threads, main) if reasons else None

    def _merge(self, opened: Opened, head: str, branch: str) -> Outcome:
        """Squash-merge at the commit to publish, never as an administrator. A merge GitHub turns away is read again (see `_refused`)."""
        try:
            merge(self.controller, opened.github, opened.number, head)
        except SignedOut:
            raise
        except GithubError as error:
            return self._refused(opened, head, branch, error)
        pr = published_pull(self.controller, opened.github, opened.number)
        return _landed(pr, opened, head, branch) or Retry("the merge call did not merge the pull request")

    def _refused(self, opened: Opened, head: str, branch: str, error: GithubError) -> Outcome:
        """GitHub turned the merge away: it merged after all, or the pull request is no longer what was pushed, or it needs a fix Lattice makes (a conflict, a
        branch to bring up to date, a red check, a note), else a rule only the owner can settle, which the stop names. An answer that was lost is no refusal."""
        pr = published_pull(self.controller, opened.github, opened.number)
        if (done := _landed(pr, opened, head, branch)) is not None:
            return done
        if (stop := _unfit(pr, opened.number, opened.base, head)) is not None:
            return _pulled(stop, opened.github, opened.number)
        if (again := self._waiting(opened.github, opened.number, pr, head, opened.base) or _pulled(_unreviewed(pr, opened.number), opened.github, opened.number)) is not None:
            return again
        if isinstance(error, Unanswered):
            raise error
        return _pulled(_halted(f"GitHub refused to merge pull request {opened.number}: {self._clean(one_line(str(error), 300))}."), opened.github, opened.number)

    def _main(self, done: Done, final: bool) -> Outcome:
        """An intermediate merge waits for settlement and reports red. The final merge must pass."""
        result = done.result
        github, head = result["github"], result["merge"]
        until = result["mergedAt"] + REGISTER_SECONDS
        if final:
            wait = _final_wait(self.controller, github, head, result["base"], result["pr"], until)
            return _pulled(wait, github, result["pr"]) or done
        if not has_workflows(self.controller, github, head):
            return done
        checks = check_runs(self.controller, github, head)
        runs = _settled(checks, until)
        if runs is None:
            wait = _wait(self.controller, github, head, until, f"the merge of pull request {result['pr']} on main", checks)
            return _pulled(wait, github, result["pr"])
        failed = [check_head(run) for run in runs if run.conclusion not in _GREEN]
        return Done(done.reason, {**result, "mainChecks": failed[:5]}) if failed else done


def _final_wait(controller: Controller, github: str, head: str, base: str, pr: int, until: int) -> Park | None:
    """A successful unrelated check cannot stand in for a push workflow that has yet to register."""
    workflows = workflow_texts(controller, github, head)
    checks = check_runs(controller, github, head)

    @cache
    def files() -> list[str]:
        return changed_files(controller, github, pr)

    runs = [push_run(controller, github, base, name, head) for name, text in workflows.items() if on_push(text, base, files)]
    suffix = f":final:{base}:{pr}"
    what = f"{base} at {head[:7]}"
    failed = [run.conclusion or "unknown" for run in checks if run.status == "completed" and run.conclusion not in _GREEN]
    failed += [run.conclusion or "unknown" for run in runs if run and run.status == "completed" and run.conclusion != "success"]
    missing = None in runs or (bool(runs) and not checks)
    if failed or (missing and time() >= until):
        detail = f"reported {failed[0]}" if failed else "has not registered all expected checks"
        if failed:
            suffix += ":failed"
        reason = f"parked:{CHECKS}:{github}@{head}:{until}{suffix}{OVERDUE}"
        return Park(CHECKS, reason, question(f"CI on {what} {detail}. Check GitHub Actions and rerun failed jobs. Lattice resumes automatically when CI passes."))
    if missing or any(run and run.status != "completed" for run in [*checks, *runs]):
        return _wait(controller, github, head, until, what, checks, suffix)
    return None


class ProbeFailed(RuntimeError):
    """GitHub could not be read to tell whether a publish wait is over: the worker's probe says so and looks again."""


async def cleared(controller: Controller, reason: str) -> bool:
    """Reclaim once to report a delayed queue, then only on settlement. The fresh claim still judges every check."""
    try:
        return await _cleared(controller, reason)
    except GithubError as error:
        raise ProbeFailed(str(error)) from error


async def _cleared(controller: Controller, reason: str) -> bool:
    found = _WAIT.fullmatch(reason)
    if found is None:
        return False
    until = int(found["until"] or 0)
    if found["base"]:
        wait = await asyncio.to_thread(_final_wait, controller, found["github"], found["head"], found["base"], int(found["pr"]), until)
        # A delayed job can subsequently fail. Refresh the alert once, then wait for green.
        return wait is None or (not found["overdue"] and wait.reason.endswith(OVERDUE)) or (
            not found["failed"] and wait.reason.endswith(f":failed{OVERDUE}"))
    runs = await asyncio.to_thread(check_runs, controller, found["github"], found["head"])
    if _settled(runs, until) is not None:
        return True
    return not found["overdue"] and await asyncio.to_thread(_overdue, controller, found["github"], runs, until) is not None
