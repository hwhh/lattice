"""The publish part of a finished ask, no model: push the ask's branch to GitHub, open its pull request, wait for the checks without holding the
merge slot, and squash-merge the commit the owner's press approved, and no other. It never writes to the owner's folder, never forces a push and
never pushes to a default branch (the branch is the ask's own, `lattice/...`). Every claim reads GitHub again and does what is still to do, so a
part killed at any step ends with one pull request merged once. What only the owner can put right (a branch that is gone or rewritten, a repo that
is archived or refuses the push, no login, a review a person must give, a closed pull request, checks that never register, a merge rule GitHub names,
GitHub not answering three times in a row) stops that part alone with a reason that names the cause; the next press or an answer lets it go on.

What Lattice can put right it does itself: a red check, a conflict with main, a branch that must be up to date or a review note send
the part to build, verify and merge on the ask's branch (`gate/rework.py`), whose verified commit is delivered to the folder's branch, pushed without force
to the same pull request, awaited and merged once, pinned. The commit that merges is the approved one, or a verified descendant of it that this part's own
rework made: it comes from this part's own verify run, descends the approved commit, was built from Lattice's own accepted commits (never the folder's
branch, where the owner may have added more) and reaches the folder's branch only by `deliver`, which refuses a branch that is not where Lattice left it.
Whatever else sits on the folder's branch or the pull request is never merged: the push is never forced, the pull request must still be at a commit Lattice
pushed, and the merge is pinned to the commit. A rework that changes a file that decides whether checks pass (`GATE_FILES`) and that main does not
have the same stops before anything is pushed: the next press approves that commit."""

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
import re
import sys
from tempfile import gettempdir
from time import time
from typing import Any, overload

from lattice.domain.scrub import one_line, unpathed
from lattice.runner.askbranch import deliver, holding
from lattice.runner.github import (
    CheckRun, GithubError, PublishedPull, SignedOut, branch_pulls, check_detail, check_head, check_runs, create_pull, default_branch, evidence_comment,
    evidence_description, evidenced, has_workflows, merge, open_threads, post_comment, post_status, published_pull, resolve_thread, verdict_comment, why_closed,
)
from lattice.runner.rundir import GitLoginError, RunDirError, blob_id, clone_path, fetch_main, files_between, in_history, push_to_github, refresh_clone
from lattice.runner.session import Controller
from lattice.runner.start import folder_github
from lattice.stages.handoff import Run
from lattice.stages.outcome import Attempt, Done, Outcome, Park, Retry
from lattice.stages.results import owner_park, question
from lattice.state.park import PUBLISH_CHECKS
from lattice.worker.queue_models import EvidenceRow
from lattice.worker.profile import RepoProfile

from .local import unmoved
from .rework import CHECKS_SHOWN, gate_paths, sent_back, sent_heads, sent_threads, thread_note, verified_head, verified_rows

CHECKS = PUBLISH_CHECKS  # the code of the passive wait: its cause clears by itself, and the worker's probe requeues the part when it has
_WAIT = re.compile(rf"parked:{CHECKS}:(?P<github>[^@]+)@(?P<head>[0-9a-f]{{40}})(?::(?P<until>[0-9]+))?")  # until: when "none registered" stops being a wait
_GREEN = ("success", "neutral", "skipped")
_PUSH_SIGNED_OUT = re.compile(r"could not read Username|Authentication failed|error: 401")  # git's words when GitHub asks for a login Lattice has not got
_PUSH_REFUSED = re.compile(r"remote rejected|error: 403|Permission to .* denied")  # a push GitHub's rules, hooks or permissions turn away
REGISTER_SECONDS = 600  # how long a repo with workflow files may show no check at all before that is taken for a workflow that will not run
TRIES = 3
GATE_SHOWN = 5  # the changed files a stop names; it says how many more there are
UNREACHED = "GitHub did not answer"  # a failed run's reason, with its try number: runs that differ are never "the same failure" to the ladder


@dataclass(frozen=True, slots=True)
class Opened:
    github: str
    number: int
    base: str


def _landed(pr: PublishedPull, number: int, head: str, branch: str, github: str) -> Done | None:
    """Done when the pull request is merged at the approved commit, by Lattice or by hand."""
    if pr.state != "MERGED" or pr.headRefOid != head or pr.mergeCommit is None or pr.mergedAt is None:
        return None
    result = {"head": head, "merge": pr.mergeCommit.oid, "pr": number, "branch": branch, "github": github, "mergedAt": int(pr.mergedAt.timestamp())}
    return Done(f"merged@{pr.mergeCommit.oid}", result)


def _stopped(why: str) -> Park:
    return _halted(f"{why} Lattice merged nothing.")


def _halted(why: str) -> Park:
    """A stop that may come before the merge or after it, so it says nothing of what was merged."""
    return owner_park("blocked", f"{why} Sort that out, then press Publish again.")


def _wait(github: str, sha: str, until: int, what: str) -> Park:
    return Park(CHECKS, f"parked:{CHECKS}:{github}@{sha}:{until}", question(f"Waiting for the checks on {what}, which clears by itself."))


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
        approved, branch = issue.publishHead, self.profile.base_branch
        try:
            head = await asyncio.to_thread(self._head, attempt.runs, approved, branch)
            if not isinstance(head, str):
                return head
            rows = (issue.publishEvidence or []) if head == approved else verified_rows(attempt.runs, head)
            found = await asyncio.to_thread(self._opened, issue.title, issue.publishFor.identifier, head, branch, attempt.runs, rows)
            if isinstance(found, Opened):
                await attempt.land()
                found = await asyncio.to_thread(self._merge, found, head, branch)
            if isinstance(found, Done) and issue.publishLater:
                found = await asyncio.to_thread(self._main, found)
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

    def _head(self, runs: Sequence[Run], approved: str, branch: str) -> str | Outcome:
        """The commit to publish: the approved one, or the one a verify of this part's own rework passed when it descends from the approved one. That commit is
        delivered to the folder's branch first, and a rework that changes a file that decides the checks stops before anything is pushed."""
        verified = verified_head(runs)
        if verified is None:
            return approved
        clone = refresh_clone(self.root, self.controller, self.profile.origin)
        if verified != approved and not in_history(clone, self.controller, verified, approved):
            return approved  # a press approved a commit the rework did not start from
        if (stopped := unmoved(self.profile, deliver(self.root, self.controller, self.profile.origin, branch, verified), verified)) is not None:
            return stopped
        if verified != approved and (stop := self._gate_changed(clone, approved, verified, branch)) is not None:
            return stop
        return verified

    def _gate_changed(self, clone: Path, approved: str, head: str, branch: str) -> Park | None:
        """The stop when the rework changed a file that decides whether checks pass, compared with the approved commit: a file that is now what main has, through
        merging main, is no change."""
        paths = gate_paths(files_between(self.controller, clone, approved, head))
        github = folder_github(self.controller, clone, self.profile.origin) if paths else None
        if github is None:
            return None
        main = self._fetched_main(github, default_branch(self.controller, github))
        changed = [path for path in paths if blob_id(self.controller, clone, head, path) != blob_id(self.controller, clone, main, path)]
        if not changed:
            return None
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

    def _opened(self, title: str, ask: str, head: str, branch: str, runs: Sequence[Run], rows: list[EvidenceRow]) -> Opened | Outcome:
        """Push the commit and find or open its pull request; what stops the part here, or the pull request that waits for its checks."""
        github = self._repo(head, branch)
        if not isinstance(github, str):
            return github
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
        if (done := _landed(pr, number, head, branch, github)) is not None:
            return done
        if (stop := _unfit(pr, number, base, head)) is not None:
            return _pulled(stop, github, number)
        self._evidence(github, number, head, rows)
        return self._waiting(github, number, pr, head, base) or _pulled(_unreviewed(pr, number), github, number) or Opened(github, number, base)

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
        if (why := why_closed(self.controller, github)) is not None:
            return _stopped(f"{github} cannot be published to: {why}.")
        return github

    def _found(self, github: str, base: str, head: str, branch: str, own: set[str]) -> tuple[int, str] | Done | Park | None:
        """Where the branch's pull requests stand: done when one merged at the commit to publish (a restart after the merge, or a merge by hand), the stop
        when the owner closed it or the open one is aimed elsewhere, else the number of the open one and the commit it is at, or None for opening one. `own` are the commits this part
        had a pull request at: one closed while its fix was built is at an earlier one, and no second is opened behind the owner's back."""
        pulls = branch_pulls(self.controller, github, branch, "all")
        if (merged := next((pull for pull in pulls if pull.merged_at and pull.head == head), None)) is not None:
            if (done := _landed(published_pull(self.controller, github, merged.number), merged.number, head, branch, github)) is not None:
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
            cause = "conflicts with this branch" if conflict else "has moved, and the repo requires this branch to be up to date with it"
            reasons.append(f"{base} of {github} {cause}: merge {base}, commit {main}, into this branch (git merge {main})" + (" and resolve the conflicts" if conflict else ""))
            same.append(f"{base} {cause}")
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
            runs = _settled(check_runs(self.controller, github, head), until)
            if runs is None and not reasons:
                return _pulled(_wait(github, head, until, f"pull request {number}"), github, number)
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
        return _landed(pr, opened.number, head, branch, opened.github) or Retry("the merge call did not merge the pull request")

    def _refused(self, opened: Opened, head: str, branch: str, error: GithubError) -> Outcome:
        """GitHub turned the merge away: it merged after all, or the pull request is no longer what was pushed, or it needs a fix Lattice makes (a conflict, a
        branch to bring up to date, a red check, a note), else a rule only the owner can settle, which the stop names."""
        pr = published_pull(self.controller, opened.github, opened.number)
        if (done := _landed(pr, opened.number, head, branch, opened.github)) is not None:
            return done
        if (stop := _unfit(pr, opened.number, opened.base, head)) is not None:
            return _pulled(stop, opened.github, opened.number)
        if (again := self._waiting(opened.github, opened.number, pr, head, opened.base) or _pulled(_unreviewed(pr, opened.number), opened.github, opened.number)) is not None:
            return again
        return _pulled(_halted(f"GitHub refused to merge pull request {opened.number}: {self._clean(one_line(str(error), 300))}."), opened.github, opened.number)

    def _main(self, done: Done) -> Outcome:
        """A later repo may build on this one, so wait, parked and not holding the merge slot, for the checks on the merge commit on main to settle (where
        the repo has workflow files; a workflow that runs only on pull requests registers none, which settles after the same ten minutes). A red check there
        is told in the result and stops no one."""
        result = done.result
        if "merge" not in result or not has_workflows(self.controller, result["github"], result["merge"]):
            return done
        until = result["mergedAt"] + REGISTER_SECONDS
        runs = _settled(check_runs(self.controller, result["github"], result["merge"]), until)
        if runs is None:
            return _pulled(_wait(result["github"], result["merge"], until, f"the merge of pull request {result['pr']} on main"), result["github"], result["pr"])
        failed = [check_head(run) for run in runs if run.conclusion not in _GREEN]
        return Done(done.reason, {**result, "mainChecks": failed[:5]}) if failed else done


async def cleared(controller: Controller, reason: str) -> bool:
    """Whether the checks a publish part waits on have all finished, whatever they found, or none registered by the time the wait runs out: the next claim judges them."""
    found = _WAIT.fullmatch(reason)
    if found is None:
        return False
    runs = await asyncio.to_thread(check_runs, controller, found["github"], found["head"])
    return all(run.status == "completed" for run in runs) and (bool(runs) or time() >= int(found["until"] or 0))
