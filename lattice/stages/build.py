"""The build stage: a guarded session builds on the ask's own branch in the owner's folder and hands over a bundle, which the controller checks.
Verify and the merge stage then deliver it to that branch."""

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, replace
import json
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from lattice.domain.scrub import named
from lattice.runner.askbranch import holding
from lattice.runner.guarded import BUILD_TOOLS
from lattice.runner.kept import Kept, drop, keep, move, records
from lattice.runner.rundir import Run, branch_tip, clone_path, files_between, owns_run, prepare_branch, remove, run_at, take_bundle
from lattice.runner.session import Controller
from lattice.state.file_rule import MAX_ENTRIES, WHOLE_REPO
from lattice.state.result_json import MAX_RESULT_BYTES, result_size
from lattice.worker.ladder import BACKSTOP_CAP, BUILD_INFRA_BLOCK, SAME_CAP, UNKNOWN, Stall, failure_evidence, refusals, stalled_send_back, tried_again
from lattice.worker.profile import branch_for
from lattice.worker.routing import provider_of
from lattice.worker.scope import Scope

from .guarded import GuardedStage
from .handoff import SentBack, sent_back, to_verify
from .outcome import INFRA_STREAK, Advance, Attempt, Blocked, Outcome, Park, Retry
from .prompts import build_prompt
from .replan import FAILURES, NO_PROGRESS, replan
from .results import BuildResult, branch_park, owner_park, park, stuck, summarized


def _no_progress(runs: tuple, stall: Stall) -> Park:
    back = sent_back(runs)
    blocker = next((item for item in back.findings if item.get("severity") != "P2"), None) if back else None
    why = ("was sent back to the builder twice for the same reason" if stall.by == "same"
           else f"reached the failure limit ({BACKSTOP_CAP} failures)")
    # The stage and the cause come first: settle cuts a long question, and the cut must only shorten the finding.
    said = (f"The build {why} ({stall.previous.signature}, {stall.current.signature}) and made no progress."
            + (f" Latest finding: {blocker['claim']}" if blocker else ""))
    return stuck(f"build {failure_evidence(stall.previous, stall.current)}", said)


def _earlier(attempt: Attempt) -> list[Mapping[str, Any]]:
    return sorted((item for item in attempt.runs if item["id"] != attempt.claim_id), key=lambda item: item["claimedAt"])


def _stopped(earlier: list[Mapping[str, Any]], claim: str) -> bool:
    """Whether the run of build claim `claim` is among the builds the ask has only been at since: a scope, a verify or a redirect ends its work, and so
    does a try again after other work landed, which its files lack."""
    for item in reversed(earlier):
        if item["stage"] != "build" or tried_again(item):
            return False
        if item["id"] == claim:
            return True
    return False


def carry_on(root: Path, controller: Controller, attempt: Attempt, branch: str) -> Kept | None:
    """Hand this claim the files its ask's last build left (`lattice/runner/kept.py` keeps them), when it stopped before its result was
    accepted (the worker died, a usage limit, a refused result, a question now answered); any other files kept for the ask are deleted."""
    issue, earlier, carried = attempt.job.issue.id, _earlier(attempt), None
    for name, held in records(root).items():
        if held.issue != issue:
            continue
        run = run_at(root, controller.runs, name)
        if carried or not _stopped(earlier, held.claim) or held.branch != branch or not owns_run(run):
            drop(root, name)
            remove(run, controller.agent)
            continue
        carried = replace(held, claim=attempt.claim_id)
        move(root, controller.runs, name, attempt.request_id, carried)
    return carried


@dataclass(frozen=True)
class BuildStage(GuardedStage):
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
    ) -> tuple[Run, str, str] | Park:
        """The run, the commit it builds on and the prompt. A build the ask's last one left stopped carries on in that one's files, told to resume."""
        integration = back.integration if back else None
        split = attempt.job.issue.publishSource
        if integration:
            found = holding(self.root, self.controller, self.profile.origin, self.profile.base_branch, [integration[1]])
            if found.state != "holds" or found.tip != found.ours:
                return branch_park(self.profile, found)
            base = found.tip
        else:
            clone, base = self._base()
            built = to_verify(attempt.runs)
            if split:
                base = built["head"] if built else attempt.job.issue.publishResume or split
            elif built is not None and not branch_tip(self.controller, clone, self.profile.base_branch):
                base = built["base"]  # the owner may have switched branch since: the change stays on the commit it started from
        prior_build = back is not None or any(
            item.get("stage") in ("build", "merge") and item.get("id") != attempt.claim_id for item in attempt.runs
        )
        carried = carry_on(self.root, self.controller, attempt, branch)
        if carried is not None:
            run, base = run_at(self.root, self.controller.runs, attempt.request_id), carried.base
        else:
            # Pin the accepted work even if the clone's saved branch disappeared or moved.
            start = integration[0] if integration else base
            also = [base] if integration else [back.main] if back is not None and back.main else []
            run = prepare_branch(self.root, self.controller, self.profile.origin, attempt.request_id, branch, start,
                                 resume_pushed=prior_build and not split and not integration, also=also)
            (run.path / "brief").mkdir(mode=0o700)
            keep(self.root, attempt.request_id, Kept(attempt.job.issue.id, attempt.claim_id, attempt.claim_id, False, branch, base, ""))
        prompt = build_prompt(
            title=title, description=description, scope=scope, branch=branch, base_head=base, install_cmd=self.profile.install_cmd,
            back=back, context=attempt.context,
        )
        if carried is not None:
            prompt = f"Resume the interrupted work in {run.repo}. Check git status and git log for prior work.\n\n{prompt}"
        if attempt.budget_warning:
            prompt = f"{attempt.budget_warning}\n\n{prompt}"
        return run, base, prompt

    def _claim(self, output: str | bytes) -> BuildResult | None:
        try:
            return BuildResult.model_validate_json(output)
        except ValidationError:
            return None

    async def _bundled(self, run: Run, claim: BuildResult, branch: str, base: str, output: dict, difficulty: str, previous: str | None) -> Outcome:
        """The bundle the session wrote is checked against its claim, or refused. The handoff records the `difficulty` the session launched
        at: its verify never runs below it."""
        head = str(claim.head)
        clone = clone_path(self.root, self.profile.origin)
        field = await asyncio.to_thread(take_bundle, self.controller, clone, run.path / "brief/change.bundle", branch, head, base, previous)
        if field is not None:
            return Retry(f"build check failed: {field}")
        result = {"output": output, "head": head, "base": base, "difficulty": difficulty}
        changed = await asyncio.to_thread(files_between, self.controller, clone, base, head)
        if len(changed) <= MAX_ENTRIES and result_size({**result, "changedFiles": changed}) <= MAX_RESULT_BYTES:
            result["changedFiles"] = changed
        else:
            result["changedFiles"] = [WHOLE_REPO]
        return Advance("verify", f"built@{head}", result)

    async def run(self, attempt: Attempt) -> Outcome:
        outcome = await self._build(attempt)
        # Any other outcome may be carried on in these files: they hold neither a blocker's work nor the work of a run whose result was accepted.
        if isinstance(outcome, Advance | Blocked):
            drop(self.root, attempt.request_id)
        return outcome

    async def _build(self, attempt: Attempt) -> Outcome:
        if (stall := stalled_send_back(attempt.runs, attempt.claim_id)) is not None:
            return replan(attempt, _no_progress(attempt.runs, stall), NO_PROGRESS)
        title, description, scope = attempt.leaf_work()
        if scope is None:
            return Retry("the issue has no scope")
        back = sent_back(attempt.runs)
        branch = branch_for(self.profile, attempt.job.issue.identifier)
        prepared = await asyncio.to_thread(self._prepare, attempt, title, description, scope, branch, back)
        if isinstance(prepared, Park):
            return prepared
        run, base, prompt = prepared
        choice = self._choice(attempt, scope.build)
        artifact = await self._converse(attempt, run, choice, prompt)
        if (claim := self._claim(artifact.output)) is None:
            return Retry("malformed build result")
        if claim.status == "infra-block":
            said = claim.questions[0].q if claim.questions else ""
            return Retry(BUILD_INFRA_BLOCK, INFRA_STREAK, said, provider_of(artifact.model) or UNKNOWN)
        if claim.status == "blocked" and (blocker := next((item for item in claim.discovered if item.kind == "blocker" and item.evidence), None)):
            if attempt.job.issue.publishFor:
                # Publication can only repair the approved part. A new prerequisite would be outside the finished ask.
                return owner_park("blocked", f"Publishing needs {named(blocker.title)}. Resolve it, then press Publish again.")
            if (refused := refusals(attempt.runs, attempt.claim_id)) >= SAME_CAP:
                return replan(attempt, stuck("the prerequisites it filed were refused", f"The build needs {named(blocker.title)}. Lattice refused {refused} "
                                             "prerequisites it asked for before."), FAILURES)
            output = json.loads(artifact.output)
            said = output.pop("summary", None)
            return Blocked("blocked", output["discovered"], {"output": summarized(output, said)})
        if claim.status != "pr-opened":
            return await self._consulted(attempt, park(claim), scope)
        output = json.loads(artifact.output)
        said = output.pop("summary", None)
        previous = back.integration[0] if back and back.integration else None
        return await self._bundled(run, claim, branch, base, summarized(output, said), choice.difficulty, previous)
