"""The build stage: a guarded session builds on the profile's branch and hands over a bundle, which the controller checks and
publishes: to a local folder's clone, or to GitHub, where the controller pushes the branch and opens or updates its PR itself."""

import asyncio
from dataclasses import dataclass
import json
from pathlib import Path
from time import time

from pydantic import ValidationError

from lattice.domain.scrub import named
from lattice.runner.github import (
    GithubError, branch_pulls, check_runs, controller_login, create_pull, link_evidence, open_threads, pull_request, reply_thread, resolve_thread,
    retext_pull, same_login,
)
from lattice.runner import kept
from lattice.runner.guarded import BUILD_TOOLS
from lattice.runner.rundir import (
    PushRefused, PushResult, Run, branch_tip, clone_path, in_history, prepare_branch, push_branch, run_at, take_bundle,
)
from lattice.state.park import HEAD_CONVERGENCE_SECONDS, PublishedPush
from lattice.worker.ladder import BACKSTOP_CAP, BUILD_INFRA_BLOCK, UNKNOWN, Stall, failure_evidence, stalled_send_back
from lattice.worker.profile import branch_for
from lattice.worker.routing import provider_of
from lattice.team import builder_resume
from lattice.worker.scope import Scope

from . import facts
from .guarded import GuardedStage
from .prerequisites import Fact, park as park_prerequisites, workflow_refusal
from .handoff import SentBack, pull_text, sent_back, to_verify
from .moved import closed
from .outcome import INFRA_STREAK, Advance, Attempt, Blocked, Closed, Outcome, Retry
from .prompts import build_prompt
from .replan import NO_PROGRESS, replan
from .results import BuildResult, github_failed, owner_park, park, summarized


BRANCH_MOVED, BRANCH_DIVERGED = "build check failed: branch moved", "build check failed: branch diverged"
RERUN_READS = 3  # GitHub starts the checks a PR's edit makes about 3 s later; as `UPDATE_READS` in lattice/gate/merge.py


def _no_progress(runs: tuple, stall: Stall) -> Closed:
    back = sent_back(runs)
    blocker = next((item for item in back.findings if item.get("severity") != "P2"), None) if back else None
    why = ("was sent back to the builder twice for the same reason" if stall.by == "same"
           else f"reached the failure limit ({BACKSTOP_CAP} failures)")
    # The stage and the cause come first: settle cuts a long reply, and the cut must only shorten the finding.
    reply = (f"Closed as failed: the build {why} ({stall.previous.signature}, {stall.current.signature}) and made no progress."
             + (f" Latest finding: {blocker['claim']}" if blocker else "") + " Follow up to try again.")
    return Closed(f"build {failure_evidence(stall.previous, stall.current)}", reply)


@dataclass(frozen=True)
class BuildStage(GuardedStage):
    pause_seconds: float = 10
    stage = "build"
    tools = BUILD_TOOLS
    deadline_ms = 6 * 60 * 60 * 1000  # the one limit on a build that runs away; its own work decides how many turns it takes

    def _add_dirs(self, run: Run) -> list[Path]:
        dirs = [run.path / "brief"]
        if run.build_git.is_dir(follow_symlinks=False):
            dirs.append(run.build_git)
        return dirs

    def _prepare(
        self, attempt: Attempt, title: str, description: str, scope: Scope, branch: str, back: SentBack | None,
        threads: list[dict[str, object]],
    ) -> tuple[Run, str, str, str, kept.Kept | None]:
        """The run, the base head, the GitHub branch's commit at this fetch ("" when absent: the lease the push is made on), the prompt,
        and the stopped build whose files and base this one carries on with, when there is one."""
        clone, base = self._base()
        split = attempt.job.issue.publishSource
        if split:
            built = to_verify(attempt.runs)
            base = built["head"] if built else attempt.job.issue.publishResume or split
        elif (self.profile.by_branch and (built := to_verify(attempt.runs)) is not None
                and not branch_tip(self.controller, clone, self.profile.base_branch)):
            base = built["base"]  # the owner may have switched branch since: the change stays on the commit it started from
        captured = "" if self.profile.local else branch_tip(self.controller, clone, branch)
        prior_build = back is not None or any(
            item.get("stage") in ("build", "merge") and item.get("id") != attempt.claim_id for item in attempt.runs
        )
        carried = builder_resume.carry_on(self.root, self.controller, attempt, branch, captured)
        if carried is not None:
            run, base = run_at(self.root, self.controller.runs, attempt.request_id), carried.base
        else:
            run = prepare_branch(
                self.root, self.controller, self.profile.origin, attempt.request_id, branch, base, resume_pushed=prior_build and not split,
                also=[back.main] if back is not None and back.main else [],
            )
            (run.path / "brief").mkdir(mode=0o700)
        prompt = build_prompt(
            title=title, description=description, scope=scope, branch=branch, base=self.profile.base_branch, base_head=base,
            install_cmd=self.profile.install_cmd, gate_check=None if self.profile.local else self.profile.gate_check, back=back,
            threads=threads, gated=not self.profile.by_branch, context=attempt.context, facts=facts.block(self.controller, [self.profile]),
        )
        return run, base, captured, prompt, carried

    async def _pinned(self, back: SentBack | None) -> Outcome | list[dict[str, object]]:
        """The review threads still waiting on the PR a rebuild is pinned to (see `open_threads`), whoever sent it back: a
        verify finding a reviewer also left on the PR is fixed in the same commit, and the builder resolves its thread; none
        for a first build or a local folder. A park when that PR is no longer open (no session is worth starting for it), or
        a retry when it cannot be read."""
        if back is None or self.profile.local:
            return []
        try:
            state = (await asyncio.to_thread(pull_request, self.controller, self.profile.github, back.pr)).state  # ty: ignore[invalid-argument-type]
            if state == "OPEN":
                return await asyncio.to_thread(open_threads, self.controller, self.profile.github, back.pr)  # ty: ignore[invalid-argument-type]
        except GithubError as error:
            return github_failed(error)
        return closed(back.pr, "is not open", f"is {state}, not open")  # ty: ignore[invalid-argument-type]

    def _claim(self, output: str | bytes) -> BuildResult | None:
        try:
            return BuildResult.model_validate_json(output)
        except ValidationError:
            return None

    async def _bundled(
        self, run: Run, claim: BuildResult, branch: str, base: str, captured: str, threads: list[dict[str, object]],
        pinned: int | None, text: tuple[str, str, bool], output: dict, difficulty: str,
    ) -> Outcome:
        """The bundle the session wrote is checked against its claim and published, or refused; the thread ids it names must be
        among the open ones it was shown. The handoff records the `difficulty` the session launched at: its verify never runs below it."""
        clone, head = clone_path(self.root, self.profile.origin), str(claim.head)
        if not {action.id for action in claim.threads} <= {thread["id"] for thread in threads}:
            return Retry("build check failed: threads")
        if any(action.resolve and thread["shipyard"] for action in claim.threads for thread in threads if thread["id"] == action.id):
            return Retry("build check failed: threads")  # Shipyard adjudicates its own threads
        field = await asyncio.to_thread(take_bundle, self.controller, clone, run.path / "brief/change.bundle", branch, head, base)
        if field is not None:
            return Retry(f"build check failed: {field}")
        handoff = {"output": output, "head": head, "base": base, "difficulty": difficulty}
        if self.profile.local:
            return Advance("verify", f"built@{head}", handoff)
        try:
            published = await self._published(clone, claim, branch, head, captured, pinned, text, threads)
        except GithubError as error:
            return github_failed(error)
        if not isinstance(published, tuple):
            return published
        pr, push = published
        return Advance("verify", f"built@{head}", {**handoff, "pr": pr, **({"push": push} if push else {})})

    def _review_ids(self, head: str) -> set[int]:
        """The ids of the runs of the reviewer check (the gate check when the profile names no reviewer, any check when it names neither) that count at `head`."""
        name = self.profile.reviewer_check or self.profile.gate_check
        return {run.id for run in check_runs(self.controller, self.profile.github, head) if not name or run.name == name}

    async def _replied(self, claim: BuildResult, threads: list[dict[str, object]], number: int | None, link: bool, head: str) -> None:
        """Post the session's replies on their threads; when `link`, the ones on Shipyard's findings go into the PR's description.
        Only with no push to follow: that edit is what makes Shipyard reassess the head, and a push does it anyway. When an edit may
        follow, the reviewer check's runs are read before the first reply (a failed read then leaves the threads open for the retry),
        and after the edit, up to RERUN_READS times, until some are listed and none of the old ones is left: verify may reuse its last
        verdict, so until the new run is listed the old red one is what the merge judges. None that shows up, as in a repository
        whose workflows do not run on an edit, is no failure."""
        shipyard = {thread["id"] for thread in threads if thread["shipyard"]}
        replies = [(action.id, action.reply) for action in claim.threads if action.reply is not None]
        editing = link and number is not None and any(thread_id in shipyard for thread_id, _ in replies)
        before = await asyncio.to_thread(self._review_ids, head) if editing else set()
        links = []
        for thread_id, reply in replies:
            url = await asyncio.to_thread(reply_thread, self.controller, thread_id, reply)
            links += [url] if thread_id in shipyard else []
        if not (editing and number is not None and await asyncio.to_thread(link_evidence, self.controller, self.profile.github, number, links)):
            return
        for read in range(RERUN_READS):
            if read:
                await asyncio.sleep(self.pause_seconds)
            if (now := await asyncio.to_thread(self._review_ids, head)) and not now & before:
                return

    async def _retexted(self, number: int | None, text: tuple[str, str, bool], pushing: bool) -> None:
        """Write a redirected ask's `text` onto its open PR, only when a push follows (see `_published`)."""
        title, body, redirected = text
        if number is not None and redirected and pushing:
            await asyncio.to_thread(retext_pull, self.controller, self.profile.github, number, title, body)

    async def _published(
        self, clone: Path, claim: BuildResult, branch: str, head: str, captured: str, pinned: int | None, text: tuple[str, str, bool],
        threads: list[dict[str, object]],
    ) -> Outcome | tuple[int, PublishedPush | None]:
        """Post the session's thread replies as the controller (a Shipyard reply's link goes into the PR description), then push the
        head, leased on the branch's commit when the build started and only on top of it, then open the branch's PR or keep the
        open one (the one a rebuild is `pinned` to) and resolve the threads the session fixed. Return the PR and any witnessed head transition. An open PR another login made, or
        one into another base, is never pushed to. Each GitHub call is
        its own await, so a run the worker fences between two of them makes none of the later ones. A redirected ask's `text` is
        also written onto the open PR first, and only when a push follows: any edit runs CI again, and the newest run of each check
        counts (see `newest_checks`), so a second run on one head replaces the first."""
        title, body, _ = text
        github, base = self.profile.github, self.profile.base_branch
        if captured and not await asyncio.to_thread(in_history, clone, self.controller, head, captured):
            return Retry(BRANCH_DIVERGED)
        me = await asyncio.to_thread(controller_login, self.controller)
        pulls = await asyncio.to_thread(branch_pulls, self.controller, github, branch)
        # The push moves the branch under every open PR from it, so each one must be Lattice's own into the base.
        foreign = next((pull for pull in pulls if not (same_login(pull.login, me) and pull.base == base)), None)
        if foreign is not None:
            return closed(foreign.number, "is not Lattice's", f"from {branch} is by {foreign.login} into {foreign.base}, not by Lattice's own login {me} into {base}")
        pull = next((pull for pull in pulls if pinned in (None, pull.number)), None)
        if pinned is not None and pull is None:
            return closed(pinned, "is not open", f"is no longer open from {branch}")
        await self._replied(claim, threads, pull.number if pull is not None else None, head == captured, head)  # before the push, which Shipyard reassesses
        await self._retexted(pull.number if pull is not None else None, text, head != captured)
        try:
            result = await asyncio.to_thread(push_branch, self.controller, clone, branch, head, captured)
        except PushRefused as error:
            if workflow_refusal(error.text):
                return park_prerequisites([Fact("workflow-push", "missing")], self.controller, f"{github} {base}: GitHub refused the push of {branch}: {error}")
            return Retry(f"GitHub refused the push of {branch}: {error}")
        if result is PushResult.STALE:
            return Retry(BRANCH_MOVED)
        push: PublishedPush | None = None
        if result is PushResult.UPDATED and captured and captured != head:
            now = int(time())
            push = {"predecessor": captured, "login": me, "pushedAt": now, "deadline": now + HEAD_CONVERGENCE_SECONDS}
        number = pull.number if pull is not None else await asyncio.to_thread(create_pull, self.controller, github, base, branch, title, body)
        for action in claim.threads:
            if action.resolve:
                await asyncio.to_thread(resolve_thread, self.controller, action.id)
        return number, push

    async def run(self, attempt: Attempt) -> Outcome:
        outcome = await self._build(attempt)
        # Any other outcome may be carried on in these files: they hold neither a blocker's work nor a commit someone else pushed.
        if isinstance(outcome, Advance | Blocked | Closed) or (isinstance(outcome, Retry) and outcome.reason in (BRANCH_MOVED, BRANCH_DIVERGED)):
            kept.drop(self.root, attempt.request_id)
        return outcome

    async def _build(self, attempt: Attempt) -> Outcome:
        if (stall := stalled_send_back(attempt.runs, attempt.claim_id)) is not None:
            return replan(attempt, _no_progress(attempt.runs, stall), NO_PROGRESS)
        title, description, scope = attempt.leaf_work()
        if scope is None:
            return Retry("the issue has no scope")
        back = sent_back(attempt.runs)
        if not isinstance(threads := await self._pinned(back), list):
            return threads
        branch = branch_for(self.profile, attempt.job.issue.identifier)
        run, base, captured, prompt, carried = await asyncio.to_thread(self._prepare, attempt, title, description, scope, branch, back, threads)
        continuation, prompt = await asyncio.to_thread(
            builder_resume.launch, self.root, self.controller, attempt, run, branch, base, captured, prompt, carried, local=self.profile.local,
        )
        choice = self._choice(attempt, scope.build)
        artifact = await self._converse(attempt, run, choice, prompt, continuation=continuation)
        if (claim := self._claim(artifact.output)) is None:
            return Retry("malformed build result")
        if claim.status == "infra-block":
            said = claim.questions[0].q if claim.questions else ""
            return Retry(BUILD_INFRA_BLOCK, INFRA_STREAK, said, provider_of(artifact.model) or UNKNOWN)
        if claim.status == "blocked" and (blocker := next((item for item in claim.discovered if item.kind == "blocker" and item.evidence), None)):
            if attempt.job.issue.publishFor:
                # Publication can only repair the approved part. A new prerequisite would be outside the finished ask.
                return owner_park("blocked", f"Publishing needs {named(blocker.title)}. Resolve it, then press Publish again.")
            output = json.loads(artifact.output)
            said = output.pop("summary", None)
            return Blocked("blocked", output["discovered"], {"output": summarized(output, said)})
        if claim.status != "pr-opened":
            return await self._consulted(attempt, park(claim), scope)
        output = json.loads(artifact.output)
        said = output.pop("summary", None)
        output = summarized(output, said)
        pinned = back.pr if back is not None else None
        text = pull_text(attempt.runs, scope.goal, title, output.get("summary") or title)
        return await self._bundled(run, claim, branch, base, captured, threads, pinned, text, output, choice.difficulty)
