"""The verify stage: a different fresh guarded session checks the build head; the controller checks the session."""

import asyncio
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
import json
from pathlib import Path
import re
from time import time
from typing import Any

from pydantic import ValidationError

from lattice.domain.scrub import cut, scrub
from lattice.runner.askbranch import accept, holding
from lattice.runner.github import CheckRun, GithubError, Mode, PullRequest, check_detail, check_runs_paginated, declared_mode, main_run, pull_request, same_login
from lattice.runner.review_handoff import publish_handoff
from lattice.runner.rundir import (
    Run, blob_lines, clone_path, composite_head, diff_text, prepare, prepare_members, refresh_clone, regular_file, tree_changes,
)
from lattice.state.assignments import LeafAssignment
from lattice.state.model_tiers import is_top_model
from lattice.state.park import FIX_FORWARD, HEAD_CONVERGENCE_SECONDS, LIVE_CHECK_FAILED, PREVERIFY_CI, REVERT, PREVERIFY_HEAD, PreverifyReceipt, PublishedPush
from lattice.state.release_inputs import MAX_LISTED_FINDINGS
from lattice.state.result_json import MAX_RESULT_BYTES, result_size
from lattice.worker.difficulty import DIFFICULTIES, Choice, at_least, choice_for
from lattice.worker.ladder import UNKNOWN, VERIFY_INFRA_BLOCK, criteria_signature
from lattice.worker.profile import RepoProfile, branch_for
from lattice.worker.routing import provider_of
from lattice.worker.scope import Scope

from .anchors import MAX_ANCHORS, bounded_drops, plain, refusal, with_drops
from . import facts
from .design import ENGINE, Design, DesignCheckError, check_engine, design_check
from .guarded import GuardedStage
from .handoff import landed, latest, to_verify, to_verify_claim
from .outcome import INFRA_STREAK, Advance, Attempt, Done, Outcome, Park, Retry
from .prompts import MemberCheck, criteria, members_verify_prompt, verify_prompt
from .prerequisites import Fact, park as park_prerequisites
from .publication import parent_scope
from .results import Finding, VerifyResult, admitted, branch_park, github_failed, on_branch, owner_park, park, placed, summarized


def _discoveries_ok(claim: VerifyResult) -> bool:
    """The schema's rule for `discovered` in a verified or rework result: at most 3, each a follow-up (a blocker is never dropped)."""
    return len(claim.discovered) <= 3 and all(item.kind == "follow-up" for item in claim.discovered)


def _unproven(claim: VerifyResult, head: str, pr: PullRequest | None, ids: Sequence[str]) -> str | None:
    """The first thing a `verified` claim does not bear out, else None. Beyond the head and the pull request, it checks only
    the schema's `verified` rules, the controller's own check whichever provider answered: a row per criterion and at least one,
    the gate, cross-review, no findings, tests that failed without the fix, no blocking question, and the discoveries. A parent has no pull request."""
    checks = (("head", claim.head == head), ("pull request", pr is None or pr.state == "OPEN" and pr.headRefOid == head),
              ("evidence criteria", bool(claim.evidence) and {row.criterion for row in claim.evidence} == set(ids)),
              ("gate", claim.gate.exit == 0 and claim.gate.tree_clean_before and claim.gate.tree_clean_after),
              ("cross-review", (claim.tier, claim.xreview) in (("T1", "not-run"), ("T2", "passed"))),
              ("findings", not claim.findings), ("tests", all(item.failed_without_fix for item in claim.tests)),
              ("blocking question", not any(item.blocking for item in claim.questions)), ("discoveries", _discoveries_ok(claim)))
    return next((name for name, ok in checks if not ok), None)


def _promoted(claim: VerifyResult, output: dict) -> tuple[VerifyResult, dict]:
    """A rework whose every returned finding is a P2 note is judged, notes set aside, as the verified claim it amounts to (a verifier
    with only notes has no accepted verdict), and its stored output says verified with the notes kept. Any other claim is as it is,
    so a rework that returned a P0/P1 finding the controller later drops is not promoted."""
    if claim.verdict != "rework" or not claim.findings or _blocking(claim.findings):
        return claim, output
    return claim.model_copy(update={"verdict": "verified", "findings": []}), {**output, "verdict": "verified"}


def _entries(identifier: str, subject: str, criteria: Sequence[Mapping[str, str]], claim: VerifyResult, lines_of: Callable[[str], int | None]) -> list[dict[str, Any]]:
    """What a verified pull request (`subject`, "PR #n", or "the change" for a local folder's) leaves for the blocks that stand on it: a follow-up
    as a finding, a P2 note of a promoted rework (`claim` as the session returned it) as a finding evidenced by the lines it cites, kept only when they check
    in the files at the reviewed head by `lines_of` (none cited, none left), and each criterion whose rows name a command as an interface. The store refuses an entry it finds unevidenced."""
    entries = [{"kind": "finding", "scope": "issue", "evidence": item.evidence,
                "text": cut(f"{identifier}: {item.title}. Done when: {item.done_when}", 2000)}
               for item in claim.discovered if item.kind == "follow-up"]
    entries += [{"kind": "finding", "scope": "issue", "text": cut(f"{identifier} {subject}: {item.claim}", 2000),
                 "evidence": [{"kind": "file", "path": cited.path, "line": cited.line, "observation": cut(item.evidence, 1000)} for cited in item.lines[:MAX_ANCHORS]]}
                for item in claim.findings if refusal([], item.lines[:MAX_ANCHORS], [], lines_of) is None]
    for criterion in criteria:
        rows = [row for row in claim.evidence if row.criterion == criterion["id"] and row.command][:4]
        if not rows:
            continue
        checked = "; ".join(row.check for row in rows)
        entries.append({
            "kind": "interface", "scope": "issue", "text": cut(f"{identifier} {subject}: {criterion['text']}. Checked: {checked}", 2000),
            "evidence": [{"kind": "command", "command": cut(row.command, 1000), "result": cut(row.result, 1000)} for row in rows],  # ty: ignore[invalid-argument-type]
        })
    return entries


# A rework that returned a P0/P1 finding the controller dropped for its anchors has no admitted blocker: one failure to the run cap.
UNBLOCKED = "verify rework findings: no admitted blocking finding"
_CI_RED = frozenset({"failure", "cancelled", "timed_out", "action_required", "startup_failure", "stale"})
_SHA = re.compile(r"[0-9a-f]{40}")


def _blocking(findings: Sequence[Finding]) -> bool:
    return any(item.severity != "P2" for item in findings)


FIX_FORWARD_BYTES = 16_384  # of the admitted findings a failed live check's park keeps for the change fix forward files


def _kept_findings(findings: Sequence[Finding]) -> dict[str, Any]:
    """The admitted findings, each cut, in order while they fit `FIX_FORWARD_BYTES` and `MAX_LISTED_FINDINGS`, and how many did not."""
    listed, size = [], 0
    for item in findings[:MAX_LISTED_FINDINGS]:
        text = cut(scrub(f"[{item.criterion or 'none'}] {item.claim}"), 1000)
        size += len(text.encode("utf-8"))
        if size > FIX_FORWARD_BYTES:
            break
        listed.append(text)
    return {"listed": listed, "omitted": len(findings) - len(listed)}


def _live_failed(findings: Sequence[Finding], dropped: list[dict], head: str, revert: str) -> Park:
    """The owner's park of a failed live check: fix forward is recommended over reverting `revert`, and every admitted finding is
    listed, after the remedy so the queue's cut of a long question drops findings before it drops the choice. The dropped
    ones follow, named by `with_drops`. The park keeps the admitted findings too, for the change fix forward files."""
    found = scrub("; ".join(f"{number}) [{item.criterion or 'none'}] {item.claim}" for number, item in enumerate(findings, 1)))  # before the queue's cut
    ask = (f"The live check at {head} found {len(findings)} defect(s). Recommended, {FIX_FORWARD}: answer it and Lattice files one "
           "`change` that covers every finding, and runs this live check again when that change is done. "
           f"Or {REVERT}: revert {revert}, then dismiss this issue and file a new ask. Found: {found}")
    return Park("needs-input", LIVE_CHECK_FAILED, [{"q": with_drops(ask, dropped), "options": [FIX_FORWARD, REVERT], "recommendation": FIX_FORWARD, "blocking": True}],
                record={"findings": _kept_findings(findings)})


def _branch_failed(findings: Sequence[Finding], dropped: list[dict], head: str, branch: str) -> Park:
    """The owner's park of a failed check of an ask's own branch. A change filed to fix it would start from what the folder has checked out,
    not from this branch, so the fix is the owner's to place."""
    found = scrub("; ".join(f"{number}) [{item.criterion or 'none'}] {item.claim}" for number, item in enumerate(findings, 1)))
    ask = (f"The check of {branch} at {head} found {len(findings)} defect(s). Commit a fix on {branch} yourself, or check it out in the folder, ask for "
           f"the fix there and merge the branch that makes into it. Then answer, and Lattice checks {branch} again. Found: {found}")
    return owner_park("needs-input", with_drops(ask, dropped))


def _with_done_when(result: dict[str, Any], checked: Sequence[Mapping[str, str]]) -> dict[str, Any]:
    """The settled `result` with the Done when this verify `checked`, should it change later, when the whole still fits the queue's
    cap on a stored result; else `result` as it is, so a pass never becomes a retry for want of room to record it."""
    recorded = {**result, "doneWhen": [row["text"] for row in checked]}
    return recorded if result_size(recorded) <= MAX_RESULT_BYTES else result


def _lines_at(controller: Any, clone: Path, head: str) -> Callable[[str], int | None]:
    """The line count of a file of the clone at `head`, for a path that git can read only as itself."""
    return lambda path: blob_lines(clone, controller, head, path) if plain(path) else None


def _member_lines(controller: Any, root: Path, checks: Sequence[MemberCheck]) -> Callable[[str], int | None]:
    """The line count of `<member key>/<path>` at that member's head; the check of the path is of `<path>`, the part git receives."""
    by_key = {check.key: check for check in checks}

    def count(path: str) -> int | None:
        key, _, rest = path.partition("/")
        check = by_key.get(key)
        if check is None or not plain(rest):
            return None
        return blob_lines(clone_path(root, check.origin), controller, check.head, rest)
    return count


def _launched(runs: Sequence[Mapping[str, Any]]) -> tuple[Sequence[str], str | None]:
    """The models the latest completed build sent to verify launched its sessions on, as its run records them, and the
    difficulty it launched at: that build wrote the head a verify checks, also after the merge stage brought the branch up
    to date. A build recorded before builds recorded their difficulty counts as high when it launched a top-tier model;
    a recorded difficulty that is not one is ignored."""
    built = next((run for run in reversed(runs) if run.get("stage") == "build" and run.get("state") == "completed"
                  and run.get("nextStage") == "verify"), None)
    if built is None:
        return (), None
    models = built.get("models") or ()
    result = built.get("result")
    if isinstance(result, dict) and "difficulty" in result:
        recorded = result["difficulty"]
        return models, recorded if isinstance(recorded, str) and recorded in DIFFICULTIES else None
    return models, "high" if any(is_top_model(model) for model in models) else None


def _verify_choice(scope: Scope, difficulty: str | None) -> Choice:
    """The scope's verify choice, never below its build, nor below the difficulty the checked build launched at (an
    optional module can launch a build above its scope). A build that recorded none leaves the scope's rule."""
    choice = choice_for(scope.build, scope.verify, "verify")
    if difficulty is None:
        return choice
    return replace(at_least(choice, Choice(difficulty, 1)), maxTurns=choice.maxTurns)


def _already_verified(runs: Sequence[Mapping[str, Any]], number: int | None, head: str, hosted: bool) -> dict[str, Any] | None:
    """Prior verified result at `(number, head)`, when the head never moved since verify sent it to merge. Reuse stops at a
    completed plan: the owner's redirect and a send-back re-scope both re-plan before the rebuild, GitHub or local."""
    for run in reversed(runs):
        if run.get("stage") == "plan" and run.get("state") == "completed":
            return None
        if run.get("stage") != "verify" or run.get("state") != "completed" or run.get("nextStage") != "merge":
            continue
        result = run.get("result")
        if not isinstance(result, dict) or result.get("head") != head or result.get("pr") != number:
            continue
        if hosted and "hostedReview" not in result:
            return None
        return dict(result)
    return None


def _published_push(value: object, head: str) -> PublishedPush | None:
    if not isinstance(value, dict) or value.keys() != {"predecessor", "login", "pushedAt", "deadline"}:
        return None
    previous, login, pushed, deadline = (value[key] for key in ("predecessor", "login", "pushedAt", "deadline"))
    if (not isinstance(previous, str) or not _SHA.fullmatch(previous) or previous == head
            or not isinstance(login, str) or not login or type(pushed) is not int or type(deadline) is not int
            or not 0 < pushed or deadline != pushed + HEAD_CONVERGENCE_SECONDS):
        return None
    return {"predecessor": previous, "login": login, "pushedAt": pushed, "deadline": deadline}


def published_receipt(issue: str, assignment: LeafAssignment | None, runs: Sequence[Mapping[str, Any]]) -> PreverifyReceipt | None:
    """The exact completed handoff and native member binding for this leaf."""
    handoff = to_verify_claim(runs)
    if assignment is None or handoff is None or not isinstance(handoff.get("id"), str) or not isinstance(result := handoff.get("result"), dict):
        return None
    pr, head, base = result.get("pr"), result.get("head"), result.get("base")
    if type(pr) is not int or pr < 1 or not all(isinstance(sha, str) and _SHA.fullmatch(sha) for sha in (head, base)):
        return None
    receipt: PreverifyReceipt = {"issue": issue, "assignment": assignment.id, "origin": assignment.github,
                                 "handoff": handoff["id"], "pr": pr, "head": head, "base": base}
    if handoff.get("stage") == "build" and (push := _published_push(result.get("push"), head)) is not None:
        receipt["push"] = push
    return receipt


def _expired_convergence() -> Park:
    return owner_park("head-moved", "Could not confirm the published head before the deadline. Review the PR.")


@dataclass(frozen=True)
class VerifyStage(GuardedStage):
    stage = "verify"
    impeccable: str = field(kw_only=True)  # host.json's `impeccableBin`: the pinned design engine

    def check(self) -> None:
        super().check()
        check_engine(self.impeccable)

    def _prepare(
        self, attempt: Attempt, scope: Scope, pr: int | None, base: str, head: str, run_url: str | None, design: Design | None, gated: bool,
        runs: Sequence[CheckRun],
    ) -> tuple[Run, str]:
        source = attempt.assignment if pr is not None else None
        issue = source or attempt.job.issue
        refresh_clone(self.root, self.controller, self.profile.origin)
        run = prepare(self.root, self.controller, self.profile.origin, attempt.request_id, head)
        prompt = verify_prompt(
            protocol=self.protocol, title=issue.title, description=issue.description, scope=scope, pr=pr, head=head,
            base=self.profile.base_branch, base_head=base,
            install_cmd=self.profile.install_cmd,
            gate_check=None if self.profile.local else self.profile.gate_check, main_run=run_url, design=design, gated=gated,
            runs=runs, context=attempt.context, facts=facts.block(self.controller, [self.profile]),
        )
        return run, prompt

    def _prepare_members(
        self, attempt: Attempt, scope: Scope, head: str, checks: Sequence[MemberCheck], profiles: Sequence[RepoProfile],
    ) -> tuple[Run, str]:
        checkouts = [(check.key, check.origin, clone_path(self.root, check.origin), check.head) for check in checks]
        run = prepare_members(self.root, self.controller, attempt.request_id, checkouts)
        issue = attempt.job.issue
        return run, members_verify_prompt(protocol=self.protocol, title=issue.title, description=issue.description, scope=scope,
                                          head=head, members=checks, context=attempt.context, facts=facts.block(self.controller, profiles))

    def _changes(self, run: Run, head: str, checks: Sequence[MemberCheck]) -> list[str]:
        """What the session changed in its work tree, or in each member's clone, named `<key>/path`."""
        if not checks:
            return tree_changes(self.controller, clone_path(self.root, self.profile.origin), run, head)
        return [path for check in checks
                for path in tree_changes(self.controller, clone_path(self.root, check.origin), run, check.head, check.key)]

    async def run(self, attempt: Attempt) -> Outcome:
        if (plan := latest(attempt.runs, "plan", "close")) is not None:
            return await self._parent(attempt, plan)
        if (merge := landed(attempt.runs)) is not None:
            return await self._landed(attempt, merge)
        _, _, scope = attempt.leaf_work()
        build = to_verify(attempt.runs)
        if scope is None or build is None or not {"head", "base"} <= build.keys():
            return Retry("the issue has no scope or build run")
        number = build.get("pr")
        if self.profile.local != (number is None):
            return Retry("build handoff does not match the repository profile")
        receipt = None
        if not self.profile.local:
            receipt = published_receipt(attempt.job.issue.id, attempt.assignment, attempt.runs)
            if receipt is None or receipt["origin"] != self.profile.origin:
                return owner_park("pr-identity", "The PR has no complete published build handoff for this issue and member. Review its build.")
        try:
            return await self._verify(attempt, scope, build["head"], build["base"], receipt)
        except GithubError as error:
            return github_failed(error)

    async def _session(
        self, attempt: Attempt, scope: Scope, pr: int | None, base: str, head: str,
        launched: tuple[Sequence[str], str | None], run_url: str | None = None, checks: Sequence[MemberCheck] = (),
        design: Design | None = None, gated: bool = True, runs: Sequence[CheckRun] = (), profiles: Sequence[RepoProfile] = (),
    ) -> tuple[VerifyResult, Any, object] | Outcome:
        """The verify session at `head` and the checks of it that need no GitHub: its result, its output and the summary it added to that
        output, or the outcome that ends the run.
        `launched` is the checked build's launched models and difficulty: the provider that wrote the change is its latest model's.
        `run_url` is main-gate's green run at `head`, the runtime evidence of a live check on GitHub. With `checks`, the live
        check of a project of several members, `head` is their composite and the session has a clone of each, whose `profiles` they are.
        `design` is the design check of the change a pre-merge verify judges. `gated` is False when the repo declares no CI. `runs` is
        every check run the preflight read at `head`."""
        models, difficulty = launched
        writer = provider_of(models[-1]) if models else None
        if checks:
            run, prompt = await asyncio.to_thread(self._prepare_members, attempt, scope, head, checks, profiles)
        else:
            run, prompt = await asyncio.to_thread(self._prepare, attempt, scope, pr, base, head, run_url, design, gated, runs)
        choice = self._choice(attempt, _verify_choice(scope, difficulty))
        artifact = await self._converse(attempt, run, choice, prompt, writer)
        try:
            claim = VerifyResult.model_validate_json(artifact.output)
        except ValidationError:
            return Retry("malformed verify result")
        if claim.verdict == "infra-block":
            return Retry(VERIFY_INFRA_BLOCK, INFRA_STREAK, claim.reason or "", provider_of(artifact.model) or UNKNOWN)
        if claim.verdict not in ("verified", "rework"):
            return await self._consulted(attempt, park(claim), scope)
        changed = await asyncio.to_thread(self._changes, run, head, checks)
        if changed:
            return Retry(f"verify changed the tree: {', '.join(changed[:3])}")
        output = json.loads(artifact.output)
        return claim, output, output.pop("summary", None)

    async def _main(self, landed: Sequence[str] = ()) -> tuple[str, str | None] | Outcome:
        """The base branch's fresh head and, on GitHub, main-gate's green run there (the runtime evidence of a live check, which
        has no pull request and no CI of its own; None when the base holds no main workflow, or the repo is local), or the outcome
        that ends the run: a park when an ask's own branch no longer holds `landed`, the commits its merges recorded."""
        profile = self.profile
        if profile.by_branch:
            found = await asyncio.to_thread(holding, self.root, self.controller, profile.origin, profile.base_branch, landed)
            return (found.tip, None) if found.state == "holds" else branch_park(profile, found)
        clone, head = await asyncio.to_thread(self._base)
        if profile.local:
            return head, None
        # Read from the fetched commit itself (no API call): the mode and the checked tree cannot differ.
        if not await asyncio.to_thread(regular_file, clone, self.controller, head, profile.main_workflow):
            return head, None  # no CI at the checked head: no main gate exists
        try:
            run_url = await asyncio.to_thread(main_run, self.controller, profile.github, profile.base_branch,
                                              profile.main_workflow, profile.main_job, head)
        except GithubError as error:  # the same rule as the merge's read of the fact: a run that cannot be read is not green
            return park_prerequisites([Fact("main-green", "unknown")], self.controller, f"The live check could not read {profile.base_branch} of {profile.github}'s main-gate run at {head}: {error}")
        if run_url is None:
            return park_prerequisites([Fact("main-green", "missing")], self.controller, f"The live check judges {profile.base_branch} of {profile.github} at {head} from its main-gate run of {profile.main_job} in {profile.main_workflow}; it has none that is finished and green there.")
        return head, run_url

    async def _live(self, attempt: Attempt, scope: Scope, merged: Mapping[str, Any], revert: str) -> Outcome:
        """The live check: what merged is checked from the base branch's fresh head, with no pull request. `merged` is what
        the done result records of the merge, and `revert` what the park of a failed check says to revert."""
        main = await self._main([merged["merge"]] if "merge" in merged else [leaf.merge for leaf in attempt.landed])
        if not isinstance(main, tuple):
            return main
        head, run_url = main
        checked = await self._session(attempt, scope, None, head, head, _launched(attempt.runs), run_url, gated=run_url is not None)
        lines_of = _lines_at(self.controller, clone_path(self.root, self.profile.origin), head)
        if self.profile.by_branch:
            outcome = await self._concluded(checked, scope, head, revert, {**merged, **on_branch(self.profile)}, f"{self.profile.base_branch}@{head}", lines_of)
            if isinstance(outcome, Done):  # before the next part builds: the owner may have committed the fix a failed check asked for
                await asyncio.to_thread(accept, self.root, self.controller, self.profile.origin, self.profile.base_branch, head)
            return outcome
        return await self._concluded(checked, scope, head, revert, merged, f"default-branch@{head}", lines_of)

    async def live_members(self, attempt: Attempt, plan: Mapping[str, Any], members: Mapping[str, "VerifyStage"]) -> Outcome:
        """A parent's live check over several members (key to the stage of each), one session over a clone of each: every
        member's main-gate must be green at its head, else the park names that member's repository before any session starts."""
        checks = []
        for key, stage in members.items():
            main = await stage._main()
            if not isinstance(main, tuple):
                return main
            head, run_url = main
            checks.append(MemberCheck(key, stage.profile.origin, stage.profile.base_branch, head, stage.profile.install_cmd, run_url))
        head = composite_head({check.key: check.head for check in checks})
        scope = parent_scope(plan)
        checked = await self._session(attempt, scope, None, head, head, _launched(attempt.runs), checks=checks,
                                      profiles=[stage.profile for stage in members.values()])
        live = {check.key: {"live": f"default-branch@{check.head}", "mainRun": check.main_run} for check in checks}
        return await self._concluded(checked, scope, head, self._parts(attempt), {}, live, _member_lines(self.controller, self.root, checks))

    async def _concluded(
        self, checked: tuple[VerifyResult, Any, object] | Outcome, scope: Scope, head: str, revert: str, merged: Mapping[str, Any],
        live: str | Mapping[str, Any], lines_of: Callable[[str], int | None],
    ) -> Outcome:
        """The outcome of a live check's session: its failed check parked when a finding cites a line of a file at the head (a
        live check has no diff to quote), a rework with none retried, an unproven result retried (a rework of P2 notes alone is
        judged as verified), or done with `live` recorded."""
        if not isinstance(checked, tuple):
            return checked
        claim, output, said = checked
        claim, output = _promoted(claim, output)
        if claim.verdict == "rework":
            if not claim.findings:
                return Retry("verify rework findings: none")
            kept, dropped = await asyncio.to_thread(admitted, claim.findings, None, lines_of)
            if not _blocking(kept):
                return Retry(UNBLOCKED, record={"dropped": dropped})
            return _branch_failed(kept, dropped, head, self.profile.base_branch) if self.profile.by_branch else _live_failed(kept, dropped, head, revert)
        checked_criteria = criteria(scope)
        if (reason := _unproven(claim, head, None, [row["id"] for row in checked_criteria])) is not None:
            return Retry(f"verify result not proven: {reason}")
        said = placed(self.profile, said) if self.profile.by_branch else said
        return Done(f"verified@{head}", _with_done_when({"output": summarized(output, said), "head": head, **merged, "live": live}, checked_criteria))

    @staticmethod
    def _parts(attempt: Attempt) -> str:
        return f"the pull requests of its parts ({', '.join(child.identifier for child in attempt.job.children)})"

    async def _parent(self, attempt: Attempt, plan: Mapping[str, Any]) -> Outcome:
        """A parent's last child has merged: its done-when is checked live."""
        return await self._live(attempt, parent_scope(plan), {}, self._parts(attempt))

    async def _landed(self, attempt: Attempt, merge: Mapping[str, Any]) -> Outcome:
        """An issue with no parent has merged: its own work is checked live."""
        _, _, scope = attempt.leaf_work()
        if scope is None:
            return Retry("the issue has no scope")
        merged = {key: merge[key] for key in ("pr", "merge") if key in merge}
        return await self._live(attempt, scope, merged, f"PR #{merge['pr']}" if "pr" in merge else f"commit {merge['merge']}")

    async def _pull(self, number: int | None) -> PullRequest | None:
        if number is None:
            return None
        return await asyncio.to_thread(pull_request, self.controller, self.profile.github, number)

    def _matches_pr(self, identifier: str, receipt: PreverifyReceipt, pr: PullRequest) -> bool:
        push = receipt.get("push")
        return (not pr.isCrossRepository and pr.headRefName == branch_for(self.profile, identifier)
                and pr.baseRefName == self.profile.base_branch and receipt["origin"] == self.profile.origin
                and (push is None or same_login(pr.author.login, push["login"])))

    async def _observe(
        self, identifier: str, receipt: PreverifyReceipt, *, check_ci: bool = True, converging: bool = False,
    ) -> tuple[list[CheckRun], Park | None]:
        """Every check run at the head, read before the PR so the check alone cannot start a verifier at a moved head, or the park that stops the verify."""
        number, head = receipt["pr"], receipt["head"]
        push = receipt.get("push")
        if converging and (push is None or time() >= push["deadline"]):
            return [], _expired_convergence()
        runs = await asyncio.to_thread(check_runs_paginated, self.controller, self.profile.github, head) if check_ci else []
        runs = [run for run in runs if run.head_sha == head]
        pr = await asyncio.to_thread(pull_request, self.controller, self.profile.github, number)
        if pr.state != "OPEN":  # a merged PR parks as the merge stage parks one: the owner's redirect refuses that code
            return [], owner_park("merged-unverified" if pr.state == "MERGED" else "pr-closed", f"PR {number} is {pr.state}, so it cannot be verified. How should it proceed?")
        if not self._matches_pr(identifier, receipt, pr):
            return [], owner_park("pr-identity", f"PR {number} no longer matches the published PR for {identifier}. Review the PR.")
        observed = time()
        if push is not None and not push["pushedAt"] <= observed < push["deadline"]:
            push = None
        if converging and push is None:
            return [], _expired_convergence()
        if pr.headRefOid != head:
            if push is not None and pr.headRefOid == push["predecessor"]:
                return [], Park(PREVERIFY_HEAD, f"Waiting for PR {number} to report {head} after {pr.headRefOid}", (),
                                  preverify={**receipt, "observedHead": pr.headRefOid})
            return [], owner_park("head-moved", f"PR {number} is at {pr.headRefOid}, but the build ended at {head}. How should it proceed?")
        return runs, None

    def _gate(self, runs: Sequence[CheckRun]) -> CheckRun | None:
        """The gate check's one completed run, when it finished green or red."""
        gates = [run for run in runs if run.name == self.profile.gate_check]
        gate = gates[0] if len(gates) == 1 and gates[0].status == "completed" else None
        return gate if gate and (gate.conclusion == "success" or gate.conclusion in _CI_RED) else None

    async def _mode(self, receipt: PreverifyReceipt) -> Mode:
        profile = self.profile
        return await asyncio.to_thread(declared_mode, self.controller, profile.github, profile.base_branch, profile.main_workflow, receipt["pr"], receipt["head"])

    async def cleared(self, identifier: str, receipt: PreverifyReceipt, code: str) -> Park | bool:
        """Wake a timed wait for fresh preflight when its cause clears or the PR needs disposition: a head that converged, a gate
        check run, or a base that declares no CI (there is none to wait for)."""
        converging = code == PREVERIFY_HEAD
        try:
            ungated = not converging and await self._mode(receipt) == "none"
            runs, stopped = await self._observe(identifier, receipt, check_ci=not (converging or ungated), converging=converging)
        except GithubError:
            push = receipt.get("push")
            if converging and push is not None and time() >= push["deadline"]:
                return _expired_convergence()
            raise
        if stopped is not None:
            return False if stopped.code == code else stopped
        return code == PREVERIFY_HEAD or ungated or self._gate(runs) is not None

    def _design(self, head: str, built_on: str) -> Design:
        """The design check of `head` against the base branch's fresh tip, or on an ask's own branch, which may not be there yet, what it was built on."""
        clone, base = (refresh_clone(self.root, self.controller, self.profile.origin), built_on) if self.profile.by_branch else self._base()
        return design_check(self.impeccable, self.controller, clone, base, head)

    async def _preflight(self, attempt: Attempt, receipt: PreverifyReceipt | None, mode: Mode) -> Outcome | list[CheckRun]:
        """The wait for the gate check at the head, unless the base declares no CI; past it, every check run at the head. A local
        folder's change has no receipt, no CI and no wait."""
        if receipt is None:
            return []
        number, head = receipt["pr"], receipt["head"]
        # Retries leave the wait in force. A later disposition or completed stage supersedes it.
        previous = next((run for run in reversed(attempt.runs) if run.get("state") == "completed"
                         or (run.get("state"), run.get("kind")) == ("released", "owner")), {})
        admission = attempt.convergence_admission
        wait = previous["id"] if previous.get("code") == PREVERIFY_HEAD else None
        previously_admitted = False
        if wait is not None:
            if admission is None or (previously_admitted := await admission(wait, receipt, self.profile.gate_check, False)) is None:
                return _expired_convergence()
        runs, stopped = await self._observe(attempt.job.issue.identifier, receipt, check_ci=mode != "none", converging=wait is not None and not previously_admitted)
        if stopped is not None:
            return stopped
        gate = self._gate(runs)
        if gate is None and mode != "none":
            return Park(PREVERIFY_CI, f"Waiting for {self.profile.gate_check} on PR {number} at {head}", (), preverify=receipt)
        if gate is None or gate.conclusion == "success":  # green, or no gate declared
            if wait is not None and not previously_admitted and (admission is None or not await admission(wait, receipt, self.profile.gate_check, True)):
                return _expired_convergence()
            return runs
        finding = {"severity": "P1", "claim": check_detail(gate), "evidence": gate.details_url or gate.html_url or gate.name, "criterion": "none"}
        return Advance("build", f"rework@{head}:check-run {gate.name} {gate.conclusion}",
                       {"pr": number, "head": head, "output": {"verdict": "rework", "head": head, "findings": [finding]}})

    async def _rework(self, claim: VerifyResult, ids: Sequence[str], texts: Mapping[str, str], base: str, head: str, result: dict) -> Outcome:
        """A rework goes to build with the findings whose anchors check (quotes in the diff of `base` to `head`, lines of files at
        `head`) and the dropped ones in `dropped`; with no admitted P0/P1 finding it is a retry, whose fixed reason lets the run cap count it.
        A rework of P2 notes alone is never sent here: `_promoted` judges it as verified."""
        if not claim.findings or any(item.criterion not in (*ids, "none") for item in claim.findings):
            return Retry("verify rework findings: criterion")
        if not _discoveries_ok(claim):
            return Retry("verify rework discoveries: at most 3, each a follow-up")
        clone = clone_path(self.root, self.profile.origin)
        diff = await asyncio.to_thread(diff_text, clone, self.controller, base, head)
        kept, dropped = await asyncio.to_thread(admitted, claim.findings, diff or "", _lines_at(self.controller, clone, head))
        if not _blocking(kept):
            return Retry(UNBLOCKED, record={"dropped": dropped})
        result["output"] = {**result["output"], "findings": [item.model_dump() for item in kept]}
        first = next(item for item in kept if item.severity != "P2")
        # The criteria texts the blocking findings fail: a repeat of them is no progress. "none" is no criterion, so when every
        # blocker is filed under it the claims themselves identify the failure (the set of them, so a fixed one is progress).
        blocking = [item for item in kept if item.severity != "P2"]
        named = [texts.get(item.criterion, item.criterion) for item in blocking if item.criterion and item.criterion != "none"]
        result["signature"] = criteria_signature(named or [item.claim for item in blocking])
        return Advance("build", f"rework@{head}:{first.claim}", {**result, "dropped": bounded_drops(dropped)})

    async def _verify(self, attempt: Attempt, scope: Scope, head: str, base: str, published: PreverifyReceipt | None) -> Outcome:
        """A local folder's change has no published PR or preflight, and one with no delivery settings no gate."""
        number = published["pr"] if published is not None else None
        mode = await self._mode(published) if published is not None else "none" if self.profile.by_branch else "ci"
        runs = await self._preflight(attempt, published, mode)
        if not isinstance(runs, list):
            return runs
        cached = _already_verified(attempt.runs, number, head, self.profile.hosted_review_repo_id is not None)
        if cached is not None:
            return Advance("merge", f"verified@{head}", cached)
        try:
            design = await asyncio.to_thread(self._design, head, base)
        except DesignCheckError as error:
            return Retry(f"design check failed: {cut(str(error), 300)}")
        receipt = (await asyncio.to_thread(publish_handoff, self.root, self.controller, self.profile, attempt.assignment, number, head)
                   if number is not None else None)
        checked = await self._session(attempt, scope, number, base, head, _launched(attempt.runs), design=design, gated=mode != "none", runs=runs)
        if not isinstance(checked, tuple):
            return checked
        claim, output, said = checked
        proof, output = _promoted(claim, output)
        output = summarized(output, said)
        result: dict[str, Any] = {"output": output, "head": head} if number is None else {"output": output, "pr": number, "head": head}
        result["assignment"] = attempt.assignment.id if attempt.assignment is not None else None  # merge binds its approval and evidence to it
        result["design"] = {"engine": ENGINE, "scanned": design.scanned, "skipped": len(design.skipped), "new": len(design.new)}
        ids = [*(row["id"] for row in criteria(scope)), *(["design"] if design.new else [])]
        if proof.verdict == "rework":
            if claim.head != head:
                return Retry("verify result not proven: head")
            return await self._rework(claim, ids, {row["id"]: row["text"] for row in criteria(scope)}, base, head, result)
        now = await self._pull(number)
        if published is not None and now is not None and not self._matches_pr(attempt.job.issue.identifier, published, now):
            return owner_park("pr-identity", f"PR {number} no longer matches the published PR for {attempt.job.issue.identifier}. Review the PR.")
        if (reason := _unproven(proof, head, now, ids)) is not None:
            return Retry(f"verify result not proven: {reason}")
        if receipt is not None:
            result["hostedReview"] = {"digest": receipt.digest, "submitted_at": receipt.submitted_at}
        result = _with_done_when(result, criteria(scope))
        subject = "the change" if number is None else f"PR #{number}"
        lines_of = _lines_at(self.controller, clone_path(self.root, self.profile.origin), head)
        entries = await asyncio.to_thread(_entries, attempt.job.issue.identifier, subject, criteria(scope), claim, lines_of)
        return Advance("merge", f"verified@{head}", result, entries=entries)
