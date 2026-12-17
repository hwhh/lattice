"""The merge stage: no model. The controller merges the verified head, and only that head, once `pr-ready` is ready and the
gate check passed on it; whatever else it meets sends the change back, waits or closes the ask."""

import asyncio
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Literal
from pathlib import Path
from time import monotonic

from pydantic import ValidationError

from lattice.runner.github import (
    BranchConflict, GithubError, PullRequest, Mode, changed_files, check_detail, check_runs, close_threads, contains,
    declared_mode, evidenced, merge, open_threads, post_comment, post_status, pull_request, update_branch,
)
from lattice.runner.hosted_check import HostedCheck, ReviewMismatch
from lattice.runner.review_handoff import review_target
from lattice.runner.session import Controller
from lattice.stages import facts, prerequisites
from lattice.stages.handoff import fix_round_done, latest, to_verify
from lattice.stages.moved import ELSEWHERE, closed, merged_unverified, once, standing
from lattice.stages.outcome import INFRA_STREAK, Advance, Attempt, Closed, Done, Outcome, Park, Retry
from lattice.stages.results import github_failed, owner_park, question
from lattice.state.park import prerequisite_names
from lattice.state.worker_history import owner_pairs
from lattice.worker.ladder import criteria_signature
from lattice.worker.profile import RepoProfile

from .ready import Answer, readiness, require_tools

ASK = "How should it proceed?"
UPDATE_READS = 3  # GitHub answers an update at once but moves the branch a moment later
NOTE = "The reviewer's check passed and this change has had its fix round, so this note is left for a follow-up."


def _cell(value: object) -> str:
    """One printable line (a control character in a `gh` argument stops the process), cut, and a code span: GitHub shows it literally, so no `@name` or `#123` in it notifies or links anyone."""
    text = " ".join("".join(char if char.isprintable() else " " for char in str(value)).split())[:200].replace("`", "'").replace("|", "\\|")
    return f"`{text}`"


def _comment(head: str, rows: Sequence[Mapping], mode: str) -> str:
    """The verifier's rows are quoted as data, each on its own table line: none can be, or end, the verdict line, which is the
    controller's own and last. A repo that names no gate, or has no CI, is told no gate check was read."""
    table = [f"| {_cell(row.get('criterion'))} | {_cell(row.get('check'))} | {_cell(row.get('result'))} |" for row in rows[:30]]
    lead = "Independent verify. The rows are the verifier's own words, quoted as data."
    if mode == "none":
        lead += " No gate check was read: this merge rests on the verifier's evidence and on the checks GitHub ran on the pull request, if any."
    return "\n".join([lead, "", "| criterion | check | result |", "|---|---|---|", *table, "", f"verdict: verified @ {head}"])


def _settled(controller: Controller, github: str, pr: PullRequest, number: int, head: str, base: str) -> Outcome | None:
    """Where the PR already stands, by the one rule for a PR not at the verified head (`standing`): a PR that does not target the
    base branch it was built for closes the ask first (its target can be changed after build checked it, with the head unmoved), so it is neither
    merged nor adopted as done; merged at the verified head is done (a crash after the merge call lands here); open at the head is None."""
    identity = pr.baseRefName == base
    if identity and pr.state == "MERGED" and pr.headRefOid == head and pr.mergeCommit is not None:
        return Done(f"merged@{pr.mergeCommit.oid}", {"pr": number, "head": head, "merge": pr.mergeCommit.oid})
    return standing(controller, github, pr, number=number, head=head, base=base, identity=identity)


def notes_verdict(codes: Sequence[str], threads: Sequence[Mapping], fixed: bool, pending: bool, has_reviewer: bool) -> Literal["close", "wait", "back"]:
    """Wait for review to settle before closing retired Shipyard roots, or generic bot notes after their fix round when a reviewer check is configured."""
    if set(codes) != {"unresolved-thread"}:
        return "back"
    if not threads:
        return "wait"
    if not all(thread["retired"] or (fixed and has_reviewer and thread["bot"]) for thread in threads):
        return "back"
    return "wait" if pending else "close"


def _approval(number: int, head: str, assignment: int | None) -> str:
    """The end reason of the `approve-merge` park for this PR at this head under the verification's assignment: the one builder,
    to park with and to match."""
    bound = f"/{assignment}" if assignment is not None else ""
    return f"parked:approve-merge:{number}@{head}{bound}"


def _evidence(assignment: int | None) -> str:
    """The evidence status's description, which binds it to the verification's assignment: a redirect binds a fresh one, so the
    evidence of a verification before it is published again, never reused."""
    return "verified by an independent session" + (f" for assignment {assignment}" if assignment is not None else "")


def _approved(runs: Sequence[Mapping], number: int, head: str, assignment: int | None) -> bool:
    """Whether the owner approved merging PR `number` at `head` under the verification's assignment: the latest `approve-merge`
    park is this PR's at this head and assignment and its one owner answer is exactly `approve <head>` (hex in any case). Any
    other answer, an oracle's, or a park at another head or from before a redirect approves nothing."""
    parked = next((run for run in reversed(runs) if run.get("code") == "approve-merge"), None)
    if parked is None or parked.get("endReason") != _approval(number, head, assignment):
        return False
    answers = [answer for _, _, answer in owner_pairs(parked.get("result"))]
    if len(answers) != 1:
        return False
    verb, _, given = answers[0].strip().partition(" ")
    return verb == "approve" and given.casefold() == head.casefold()


_GATE = re.compile(r"^(\.github/(workflows|actions)/|(\.github/|docs/)?codeowners$)", re.IGNORECASE | re.ASCII)  # pr-ready's own gate-file test (ai_skills/scripts/pr-ready)


def _owned(path: str, owner_paths: Sequence[str]) -> bool:
    """Whether a changed file is an owner path or inside one as a directory, in any letter case (as `pr-ready` compares its own
    gate paths, and the controller's file system does): no glob, and `docs2/x` is not under `docs`."""
    path = path.casefold()
    return any(path == entry or path.startswith(f"{entry}/") for entry in (entry.casefold() for entry in owner_paths))


@dataclass(frozen=True)
class MergeStage:
    controller: Controller
    profile: RepoProfile
    pause_seconds: float = 10
    deadline_seconds: float = 3600
    stage = "merge"

    def check(self) -> None:
        require_tools(self.controller)

    async def cleanup(self, state: Path, request_id: str) -> None:
        """Nothing to remove: the stage makes no directory and starts no session."""

    def _publish(self, number: int, head: str, rows: Sequence[Mapping], mode: str, assignment: int | None) -> None:
        description = _evidence(assignment)
        if not evidenced(self.controller, self.profile.github, number, head, description):
            url = post_comment(self.controller, self.profile.github, number, _comment(head, rows, mode))
            post_status(self.controller, self.profile.github, head, url, description)

    async def _standing(self, number: int, head: str) -> Outcome | None:
        """Read the PR and say where it stands (see `_settled`)."""
        def read() -> Outcome | None:
            pr = pull_request(self.controller, self.profile.github, number)
            return _settled(self.controller, self.profile.github, pr, number, head, self.profile.base_branch)
        return await asyncio.to_thread(read)

    async def _changes(self, number: int) -> tuple[list[str], list[str]]:
        """The owner paths the PR changes now, and the gate files among its changes that no owner path covers; a read that fails
        or may be short stops the claim. The read is not pinned to a head: one that has moved is caught by the PR read before the
        merge call and by the pinned merge call, but a force-push away and back between those reads is not (the accepted risk of
        the shared login)."""
        goal = self.profile.goal_file.casefold() if self.profile.goal_file else None
        if not self.profile.owner_paths and goal is None:
            return [], []
        files = set(await asyncio.to_thread(changed_files, self.controller, self.profile.github, number))
        owned = {path for path in files if path.casefold() == goal or _owned(path, self.profile.owner_paths)}
        return sorted(owned), sorted(path for path in files - owned if _GATE.search(path))

    def _failed_check_details(self, head: str) -> list[str]:
        """Summaries and URLs of failed check runs on `head`, handed back to `build` when a check fails without threads."""
        details = []
        for run in check_runs(self.controller, self.profile.github, head):
            if run.head_sha != head or run.status != "completed" or run.conclusion in ("success", "neutral", "skipped"):
                continue
            details.append(check_detail(run))
        return details

    async def _answered(self, answer: Answer, number: int, head: str, fixed: bool) -> Outcome | None:
        """What a pr-ready answer other than ready and wait decides; a rework carries the review threads still waiting (see
        `notes_verdict`: None is a wait, after closing the notes when that is the verdict) plus failed check-run summaries."""
        match answer.kind:
            case "rework":
                threads = await asyncio.to_thread(open_threads, self.controller, self.profile.github, number)
                verdict = notes_verdict(answer.codes, threads, fixed, answer.pending, self.profile.reviewer_check is not None)
                if verdict == "close":
                    retired = [thread["id"] for thread in threads if thread["retired"]]
                    notes = [thread["id"] for thread in threads if not thread["retired"]]
                    await asyncio.to_thread(close_threads, self.controller, self.profile.github, retired, None)  # ty: ignore[invalid-argument-type]
                    await asyncio.to_thread(close_threads, self.controller, self.profile.github, notes, NOTE)  # ty: ignore[invalid-argument-type]
                if verdict != "back":
                    return None
                extra = await asyncio.to_thread(self._failed_check_details, head)
                reasons = [*answer.reasons, *(line for line in extra if line not in answer.reasons)]
                result = {"reasons": reasons, "signature": criteria_signature(answer.reasons), "threads": threads, "pr": number, "head": head}
                return Advance("build", f"rework@{head}:{answer.reasons[0]}", result)
            case "park":
                return closed(number, "is not eligible", f"at {head} is not eligible to merge: {'; '.join(answer.reasons)}")
            case _:
                return Retry(f"pr-ready failed: {'; '.join(answer.reasons)}", INFRA_STREAK)

    async def _until_ready(self, number: int, head: str, fixed: bool, reviewer: str, approved_head: str | None, hosted: HostedCheck | None) -> Outcome | None:
        """None once pr-ready says ready; a wait is part of this claim and counts nothing. Before anything else, a PR that
        pr-ready judged at another head, or sends back, or calls closed or not eligible, is read again and judged as at the first step. A
        report made at another head is never acted on, whatever it says: if the PR still stands at the verified head, wait."""
        deadline = monotonic() + self.deadline_seconds
        while (left := deadline - monotonic()) > 0:
            answer = await asyncio.to_thread(readiness, self.controller, self.profile, number, left, reviewer, approved_head)
            elsewhere = answer.head not in ("", head)
            if (answer.kind in ("park", "rework") or elsewhere) and (settled := await self._standing(number, head)) is not None:
                return settled
            kind = "wait" if elsewhere else answer.kind
            if (kind == "rework" and "merge-state-behind" in answer.codes
                    and (updated := await self._update_behind(number, head)) is not None):
                return updated
            if (hosted is not None and not elsewhere and kind in ("ready", "rework", "wait")
                    and "merge-state-dirty" not in answer.codes):
                receipt = await asyncio.to_thread(hosted.inspect, self.controller, self.profile, number, head)
                if receipt == "wait":
                    kind = "wait"
                elif receipt == "failed" and kind == "ready":
                    raise ReviewMismatch("the protected review job did not succeed")
            if kind == "ready":
                return None
            outcome = None if kind == "wait" else await self._answered(answer, number, head, fixed)
            if outcome is not None:
                return outcome
            await asyncio.sleep(self.pause_seconds)
        return Retry("readiness and the protected hosted review did not settle before the deadline" if hosted else "pr-ready did not settle before the deadline")

    def _gate_green(self, head: str) -> bool:
        gate = [run for run in check_runs(self.controller, self.profile.github, head) if run.name == self.profile.gate_check]
        return len(gate) == 1 and (gate[0].head_sha, gate[0].status, gate[0].conclusion) == (head, "completed", "success")

    async def _mode(self, number: int, head: str) -> Mode:
        profile = self.profile
        return await asyncio.to_thread(declared_mode, self.controller, profile.github, profile.base_branch, profile.main_workflow, number, head)

    async def _updated(self, number: int, head: str) -> Outcome | None:
        """Where the PR stands once it is no longer open at `head`, read up to UPDATE_READS times; None when it never moved."""
        for read in range(UPDATE_READS):
            if read:
                await asyncio.sleep(self.pause_seconds)
            if (settled := await self._standing(number, head)) is not None:
                return settled
        return None

    async def _update_behind(self, number: int, head: str) -> Outcome | None:
        """Confirm an explicitly behind PR, just read open at the verified head and base, still needs an update. Update it, then send it back to verify at the new head. The update is no move to count against the
        PR (`once`); a branch rewritten or a PR closed while it ran is decided as anywhere else."""
        controller, github, base = self.controller, self.profile.github, self.profile.base_branch
        if await asyncio.to_thread(contains, controller, github, base, head):
            return None
        try:
            await asyncio.to_thread(update_branch, controller, github, number)
        except BranchConflict:
            if (settled := await self._standing(number, head)) is not None:  # the conflict may be a rewritten head's
                return settled
            reasons = [f"{base} has moved and cannot be merged into this branch without a conflict: merge {base} into it and resolve the conflict"]
            return Advance("build", f"rework@{head}:{reasons[0]}", {"reasons": reasons, "signature": criteria_signature(reasons), "threads": [], "pr": number, "head": head})
        if (settled := await self._updated(number, head)) is None:
            return Retry(f"PR {number} was asked to update from {base}, but its head did not move")
        return replace(settled, reason=f"updated@{settled.result['head']}") if isinstance(settled, Advance) else settled

    async def cleared(self, code: str, runs: Sequence[Mapping], reason: str, stage: str, asked: str = "") -> bool | Literal["elsewhere"]:
        """Whether the cause of a self-clearing park is gone, or the PR it waits on is no longer open at the verified head and base (a stage `merge` park only). `prerequisites` re-reads only the facts its reason names (a merge park does not need the ruleset once the base declares no CI; main-green is present then by its own reading) and clears when every one is present (a reason naming none, or one unknown, never clears); otherwise both the verified head and the base are
        green. A failed read leaves the park in place. A failed run that the park's stored question (`asked`) does not name, among this repository's runs, returns `ELSEWHERE`:
        the probe requeues it with no probe record, and the next claim's park names that run, so it is once per run's repository."""
        verified = latest(runs, "verify", "merge")
        if stage == "merge" and verified is not None:  # a PR that is no longer open at the verified head and base is for a fresh claim to judge, not to wait on
            pr = await asyncio.to_thread(pull_request, self.controller, self.profile.github, verified["pr"])
            if (pr.state, pr.headRefOid, pr.baseRefName) != ("OPEN", verified["head"], self.profile.base_branch):
                return ELSEWHERE
        if code == "prerequisites":
            names = prerequisite_names(reason)
            if names is None:
                return False
            if stage == "merge" and verified is not None and await self._mode(verified["pr"], verified["head"]) in ("none", "first"):
                names = [name for name in names if name != "ruleset"]  # CI's own: with none declared the next claim judges again
            found = await facts.read_async(self.controller, self.profile, names)
            if all(fact.state == "present" for fact in found):
                return True
            if any(fact.state == "failed" and f"{fact.run.rpartition('/')[0]}/" not in asked for fact in found):  # GitHub's own spelling on both sides, not the profile's
                return ELSEWHERE
            return False
        if verified is None:
            return False
        mode = await self._mode(verified["pr"], verified["head"])
        if mode not in ("ci", "first"):
            return True  # no gate is read now: the next claim parks or merges by its own mode
        return await asyncio.to_thread(self._gate_green, verified["head"])  # main is the next claim's to judge, which parks it if red

    async def _prerequisites(self, *names: str) -> Outcome | None:
        """Read the facts once and park naming every one that is not present."""
        absent = [fact for fact in await facts.read_async(self.controller, self.profile, names) if fact.state != "present"]
        return prerequisites.park(absent, self.controller, f"{self.profile.github} {self.profile.base_branch}") if absent else None

    async def _merge(
        self, attempt: Attempt, number: int, head: str, rows: Sequence[Mapping], fixed: bool, assignment: int | None, approved: bool,
        hosted: HostedCheck | None,
    ) -> Outcome:
        """Land once every read says so; while the owner waits for a reply (`Attempt.begin_landing`), read it all again after a pause."""
        while (stop := await self._judged(number, head, rows, fixed, assignment, approved, hosted)) is None:
            if (landed := await self._land(attempt, number, head, hosted)) is not None:
                return landed
            await asyncio.sleep(self.pause_seconds)
        return stop

    async def _judged(
        self, number: int, head: str, rows: Sequence[Mapping], fixed: bool, assignment: int | None, approved: bool, hosted: HostedCheck | None,
    ) -> Outcome | None:
        """What stops the merge, or None when the PR may land now."""
        if (settled := await self._standing(number, head)) is not None:
            return settled
        mode = await self._mode(number, head)
        if mode == "removed":
            return closed(number, "deletes the main workflow", f"at {head} deletes {self.profile.main_workflow}, the CI the base branch holds, and no approval merges that")
        owned, uncovered = await self._changes(number)
        if not approved and owned:
            line = f"approve {head}"
            loose = f", and approval alone will not merge it: it also changes gate files outside ownerPaths ({', '.join(uncovered[:5])})" if uncovered else ""
            ask = (f"{ASK} PR {number} at {head} changes owner paths ({', '.join(owned[:5])}{f', and {len(owned) - 5} more' if len(owned) > 5 else ''}), which this controller merges only "
                   f"on your approval{loose}. "
                   f"To approve, answer with exactly this line: {line}")
            return Park("approve-merge", _approval(number, head, assignment), [{**question(ask)[0], "options": [line]}])
        if mode == "ci" and (park := await self._prerequisites("ruleset", "main-green")) is not None:
            return park
        await asyncio.to_thread(self._publish, number, head, rows, mode, assignment)
        # The first CI is judged by the check the PR itself adds; no CI at all, by the verifier's evidence alone.
        reviewer = {"ci": self.profile.reviewer_check or "none", "first": self.profile.gate_check, "none": "none"}[mode]
        if (stop := await self._until_ready(number, head, fixed, reviewer, head if approved and owned and not uncovered else None, hosted)) is not None:
            return stop
        if mode != "none" and not await asyncio.to_thread(self._gate_green, head):
            return owner_park("full-ci-not-green", f"PR {number} is ready, but {self.profile.gate_check} is not one green, completed run at {head}. {ASK}")
        if mode == "ci" and (park := await self._prerequisites("main-green")) is not None:  # main can go red while the PR waits
            return park
        # The merge call pins the head (a push in the instant after this read fails it) but cannot pin the target branch, so
        # the decision to merge is made on a PR read in the same breath: open, at the head, targeting the base branch.
        if await self._mode(number, head) != mode:  # the base gained or lost CI while the PR waited: judge it again by the gates it now declares
            return await self._judged(number, head, rows, fixed, assignment, approved, hosted)
        return await self._standing(number, head)  # the last read before the merge call

    async def _land(self, attempt: Attempt, number: int, head: str, hosted: HostedCheck | None) -> Outcome | None:
        """Merge, or None, marking nothing, while the owner waits for a reply (`Attempt.begin_landing`)."""
        controller, github = self.controller, self.profile.github
        if hosted is not None:
            github = f"github.com/{github}"
            await asyncio.to_thread(review_target, controller, self.profile, number, head)
            if await asyncio.to_thread(hosted.inspect, controller, self.profile, number, head, wake=False) != "passed":
                raise ReviewMismatch("the protected review changed before merge")
        if not await attempt.begin_landing():
            return None
        await asyncio.to_thread(merge, controller, github, number, head, bypass=controller.app is not None)
        return await self._standing(number, head) or Retry("the merge call did not merge the PR")

    def _expected(self, attempt: Attempt, verified: Mapping) -> HostedCheck | Closed | Advance | None:
        number, head = verified["pr"], verified["head"]
        if self.profile.hosted_review_repo_id is not None:
            if attempt.assignment is None:
                return closed(number, "has no assignment", "has no controller-bound assignment for hosted review")
            if "hostedReview" not in verified:
                build = to_verify(attempt.runs)
                if build is None or (build.get("pr"), build.get("head")) != (number, head) or not build.get("base"):
                    return closed(number, "has no matching build", "has no matching build from which to verify a hosted assignment")
                return Advance("verify", f"hosted-review@{head}", {"pr": number, "head": head, "base": build["base"]})
            try:
                return HostedCheck.model_validate(verified["hostedReview"])
            except ValidationError:
                return closed(number, "has an invalid hosted review receipt", "has an invalid hosted review receipt")
        elif "hostedReview" in verified:
            return closed(number, "was verified for a changed hosted review enrollment", "was verified for a hosted review enrollment that has changed")
        return None

    async def run(self, attempt: Attempt) -> Outcome:
        return once(await self._run(attempt), attempt.runs)

    async def _run(self, attempt: Attempt) -> Outcome:
        verified = latest(attempt.runs, "verify", "merge")
        if verified is None:
            return Retry("the issue has no verified run")
        number, head = verified["pr"], verified["head"]
        hosted = self._expected(attempt, verified)
        if isinstance(hosted, (Closed, Advance)):
            return hosted
        try:
            assignment = verified.get("assignment")
            outcome = await self._merge(attempt, number, head, verified["output"]["evidence"], fix_round_done(attempt.runs, number), assignment,
                                        _approved(attempt.runs, number, head, assignment), hosted)
            if isinstance(outcome, Done):
                if hosted is not None:
                    # A worker that found an already-merged PR on restart must prove the receipt too.
                    if await asyncio.to_thread(hosted.inspect, self.controller, self.profile, number, head, merged=True, wake=False) != "passed":
                        raise ReviewMismatch("the merged PR has no completed review for its assignment")
                files = await asyncio.to_thread(changed_files, self.controller, self.profile.github, number)
                outcome = Done(outcome.reason, {**outcome.result, "files": list(files)[:200]}, outcome.publication)
            return attempt.after_merge(outcome)
        except ReviewMismatch as error:
            return await self._review_refused(number, head, error)
        except GithubError as error:
            return github_failed(error)

    async def _review_refused(self, number: int, head: str, refusal: ReviewMismatch) -> Outcome:
        """The hosted review reads the PR itself and refuses one that moved meanwhile: where the PR stands decides first."""
        try:
            stands = await self._standing(number, head)
        except GithubError as error:
            return github_failed(error)
        if isinstance(stands, Done):
            return merged_unverified(number, f"at {head} without the hosted review it needs ({refusal}): the change is on {self.profile.base_branch}")
        if stands is None:
            return closed(number, "cannot clear the hosted review", f"at {head} cannot clear the merge: the hosted review failed ({refusal})")
        return stands
