"""The verify stage: a different fresh guarded session checks the build head; the controller checks the session."""

import asyncio
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
import json
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from lattice.domain.scrub import cut, named, scrub
from lattice.runner.askbranch import accept, holding
from lattice.runner.replay import join
from lattice.runner.rundir import (
    Run, blob_lines, clone_path, composite_head, diff_text, has_commit, in_history, prepare, prepare_members, refresh_clone, tree_changes,
)
from lattice.state.deliveries import audit_obligations
from lattice.state.model_tiers import is_top_model
from lattice.state.release_inputs import MAX_LISTED_FINDINGS
from lattice.state.result_json import MAX_RESULT_BYTES, result_size
from lattice.worker.difficulty import DIFFICULTIES, Choice, at_least, choice_for
from lattice.worker.ladder import BEFORE, UNKNOWN, UNNAMED, VERIFY_INFRA_BLOCK, criteria_signature, repairs_filed
from lattice.worker.profile import RepoProfile, accepted_name
from lattice.worker.routing import provider_of
from lattice.worker.scope import Scope, parent_scope

from .anchors import MAX_ANCHORS, bounded_drops, plain, refusal
from .design import ENGINE, Design, DesignCheckError, check_engine, design_check
from .guarded import GuardedStage
from .handoff import landed, latest, to_verify
from .outcome import INFRA_STREAK, Advance, Attempt, Closed, Done, Outcome, Park, Repair, Retry
from .prompts import MemberCheck, criteria, members_verify_prompt, verify_prompt
from .request import whole
from .results import Finding, Place, VerifyResult, admitted, branch_park, on_branch, park, placed, places_of, rebuilt, stuck, summarized


def _discoveries_ok(claim: VerifyResult) -> bool:
    """The schema's rule for `discovered` in a verified or rework result: at most 3, each a follow-up (a blocker is never dropped)."""
    return len(claim.discovered) <= 3 and all(item.kind == "follow-up" for item in claim.discovered)


def _unproven(claim: VerifyResult, head: str, ids: Sequence[str]) -> str | None:
    """The first thing a `verified` claim does not bear out, else None. Beyond the head, it checks only
    the schema's `verified` rules, the controller's own check whichever provider answered: a row per criterion and at least one,
    the gate, cross-review, no findings, tests that failed without the fix, no blocking question, and the discoveries."""
    checks = (("head", claim.head == head),
              ("evidence criteria", bool(claim.evidence) and {row.criterion for row in claim.evidence} == set(ids)),
              ("gate", claim.gate.exit == 0 and claim.gate.tree_clean_before and claim.gate.tree_clean_after),
              ("cross-review", (claim.tier, claim.xreview) in (("T1", "not-run"), ("T2", "passed"))),
              ("findings", not claim.findings), ("tests", all(item.failed_without_fix for item in claim.tests)),
              ("blocking question", not any(item.blocking for item in claim.questions)), ("discoveries", _discoveries_ok(claim)))
    return next((name for name, ok in checks if not ok), None)


def _promoted(claim: VerifyResult, output: dict) -> tuple[VerifyResult, dict]:
    """A rework whose every returned finding is a P2 note is judged, notes set aside, as the verified claim it amounts to (a verifier
    with only notes has no accepted verdict), and its stored output says verified with the notes kept. When its own command failed, its
    notes are what failed: P1, so the change goes back with them, where a retry would only fail the same way. Any other claim is as it
    is, so a rework that returned a P0/P1 finding the controller later drops is not promoted."""
    if claim.verdict != "rework" or not claim.findings or _blocking(claim.findings):
        return claim, output
    if claim.gate.exit:
        return claim.model_copy(update={"findings": [item.model_copy(update={"severity": "P1"}) for item in claim.findings]}), output
    return claim.model_copy(update={"verdict": "verified", "findings": []}), {**output, "verdict": "verified"}


def _entries(identifier: str, criteria: Sequence[Mapping[str, str]], claim: VerifyResult, lines_of: Callable[[str], int | None]) -> list[dict[str, Any]]:
    """What a verified change leaves for the blocks that stand on it: a follow-up
    as a finding, a P2 note of a promoted rework (`claim` as the session returned it) as a finding evidenced by the lines it cites, kept only when they check
    in the files at the reviewed head by `lines_of` (none cited, none left), and each criterion whose rows name a command as an interface. The store refuses an entry it finds unevidenced."""
    entries = [{"kind": "finding", "scope": "issue", "evidence": item.evidence,
                "text": cut(f"{identifier}: {item.title}. Done when: {item.done_when}", 2000)}
               for item in claim.discovered if item.kind == "follow-up"]
    entries += [{"kind": "finding", "scope": "issue", "text": cut(f"{identifier} the change: {item.claim}", 2000),
                 "evidence": [{"kind": "file", "path": cited.path, "line": cited.line, "observation": cut(item.evidence, 1000)} for cited in item.lines[:MAX_ANCHORS]]}
                for item in claim.findings if refusal([], item.lines[:MAX_ANCHORS], [], lines_of) is None]
    for criterion in criteria:
        rows = [row for row in claim.evidence if row.criterion == criterion["id"] and row.command][:4]
        if not rows:
            continue
        checked = "; ".join(row.check for row in rows)
        entries.append({
            "kind": "interface", "scope": "issue", "text": cut(f"{identifier} the change: {criterion['text']}. Checked: {checked}", 2000),
            "evidence": [{"kind": "command", "command": cut(row.command, 1000), "result": cut(row.result, 1000)} for row in rows],  # ty: ignore[invalid-argument-type]
        })
    return entries


def _notes(identifier: str, runs: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """What the verified build learned about the project, for every later ask; none when an earlier verify of that build already left
    them. They are stored only now, so the build's own checker never reads them, and the store refuses one it finds malformed."""
    built = next((at for at in range(len(runs) - 1, -1, -1) if runs[at].get("stage") == "build" and runs[at].get("state") == "completed"), None)
    if built is None or any(run.get("stage") == "verify" and run.get("nextStage") == "merge" for run in runs[built:]):
        return []
    notes = ((runs[built].get("result") or {}).get("output") or {}).get("notes")
    return [{"kind": "gotcha", "scope": "project", "text": f"{identifier}: {note.get('text')}",
             "evidence": [{"kind": "command", "command": note.get("command"), "result": note.get("result")}],
             **({"supersedes": note["replaces"]} if "replaces" in note else {})}
            for note in (notes if isinstance(notes, list) else [])[:5] if isinstance(note, dict)]


# A rework that returned a P0/P1 finding the controller dropped for its anchors has no admitted blocker: one failure to the run cap.
UNBLOCKED = "verify rework findings: no admitted blocking finding"


def _blocking(findings: Sequence[Finding]) -> bool:
    return any(item.severity != "P2" for item in findings)


REPAIR_BYTES = 16_384  # of the admitted findings a failed live check's repair keeps for the change it files
LIVE_REPAIRS = 3  # how many repairs an issue's live check files before the owner is asked
SHOWN_FINDINGS = 3  # of them, what the owner reads quotes this many


def _kept_findings(findings: Sequence[Finding], repo: str = "") -> dict[str, Any]:
    """The admitted findings with the lines they cite and their evidence, each cut, the blocking ones first, while they fit
    `REPAIR_BYTES` and `MAX_LISTED_FINDINGS`, and how many did not. `repo` is where the lines are, "" when each path names its member."""
    listed, size = [], 0
    for item in sorted(findings, key=lambda item: item.severity == "P2")[:MAX_LISTED_FINDINGS]:
        where = ", ".join(f"{line.path}:{line.line}" for line in item.lines[:MAX_ANCHORS]) + (f" in {repo}" if repo else "")
        criterion, claim, evidence = (text.replace("\0", "") for text in (item.criterion or "none", item.claim, item.evidence))  # a comment refuses a NUL
        text = cut(scrub(f"[{criterion}] {cut(scrub(claim), 600)}{f' ({where})' if item.lines else ''}; evidence: {evidence}"), 1000)
        size += result_size(text)  # as the queue stores it
        if size > REPAIR_BYTES:
            break
        listed.append(text)
    return {"listed": listed, "omitted": len(findings) - len(listed)}


def _failed_live(
    attempt: Attempt, kept: dict, head: str, revert: str, repo: str, places: Sequence[Place], *, audit: bool = False,
) -> Repair | Closed | Park:
    """A failed live check: a repair, which the issue then waits on, `LIVE_REPAIRS` times since the owner's last word. A repair that fails its own is
    given up, so the check that filed it runs again and files the next; what the audit of a repair found is repaired beneath it, because that check does
    not look for it. Stuck, the owner is told the change is broken, merged or on its branch (`places`)."""
    listed, omitted = kept["listed"], kept["omitted"]
    total = len(listed) + omitted
    shown = "; ".join(f"{number}) {cut(text, 200)}" for number, text in enumerate(listed[:SHOWN_FINDINGS], 1))
    more = f", and {total - SHOWN_FINDINGS} more" if total > SHOWN_FINDINGS else ""
    if places:
        said = f"The change is {places_of(places)} and fails its live check{f' at {head}' if len(places) == 1 else ''}; it is not published. "
    else:
        said = f"The change is merged and fails its live check at {head}{f' of {repo}' if repo else ''}; to undo it, revert {revert}. "
    reply = f"{said}The check found {total} defect(s): {shown}{more}."
    if attempt.repair_of is not None and not audit and not audit_obligations(attempt.runs):
        return Closed("the repair failed its own live check", f"{reply} This was the repair of {named(attempt.repair_of)}.")
    if (tried := repairs_filed(attempt.runs, attempt.claim_id)) >= LIVE_REPAIRS:
        return stuck(f"the live check failed after {tried} repairs", f"{reply} Lattice already tried {tried} repairs of it.")
    return Repair(listed, omitted, reply, audit=audit)


def _parent_scope(attempt: Attempt, plan: Mapping[str, Any]) -> Scope:
    scope = parent_scope(plan)
    return replace(scope, done_when=(*scope.done_when, *whole(plan), *audit_obligations(attempt.runs)))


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


LEAST_TURNS = 60  # a planner gives a small change as few as 9; running the version before beside it stopped a real check at 24


def _verify_choice(scope: Scope, difficulty: str | None) -> Choice:
    """The scope's verify choice, never below its build, nor below the difficulty the checked build launched at (an
    optional module can launch a build above its scope), nor below LEAST_TURNS. A build that recorded none leaves the scope's rule."""
    choice = choice_for(scope.build, scope.verify, "verify")
    choice = replace(choice, maxTurns=max(choice.maxTurns, LEAST_TURNS))
    if difficulty is None:
        return choice
    return replace(at_least(choice, Choice(difficulty, 1)), maxTurns=choice.maxTurns)


def _landed_proof(attempt: Attempt, scope: Scope, profile: RepoProfile, head: str) -> tuple[VerifyResult, dict, object] | None:
    """The check of a change that then landed as the very commit it read: that commit is not checked twice. Only an uninterrupted local landing counts."""
    if attempt.job.issue.publishFor is not None:
        return None
    match attempt.runs[-3:]:
        case ({"stage": "verify", "state": "completed", "nextStage": "merge", "models": [_, *_], "result": dict(proof)},
              {"stage": "merge", "state": "completed", "nextStage": "verify", "result": dict(merge)},
              {"stage": "verify", "state": "active", "id": current}) if current == attempt.claim_id:
            pass
        case _:
            return None
    checked = criteria(scope)
    assignment = attempt.assignment.id if attempt.assignment else None
    if (merge.get("branch") != profile.base_branch or merge.get("head") != head or merge.get("merge") != head
            or proof.get("head") != head or "pr" in proof or "assignment" not in proof or proof["assignment"] != assignment
            or proof.get("doneWhen") != [row["text"] for row in checked]
            or not isinstance(proof.get("design"), dict) or proof["design"].get("new") != 0):
        return None
    try:
        claim = VerifyResult.model_validate(proof.get("output"))
    except ValidationError:
        return None
    # A live check owes its criteria alone, and a verified change's P2 notes are already kept.
    live = claim.model_copy(update={"evidence": [row for row in claim.evidence if row.criterion != BEFORE],
                                    "findings": [item for item in claim.findings if item.severity != "P2"]})
    if claim.verdict != "verified" or len(live.evidence) == len(claim.evidence) or _unproven(live, head, [row["id"] for row in checked]):
        return None
    output = dict(proof["output"])
    return live, output, output.pop("summary", None)


def _already_verified(runs: Sequence[Mapping[str, Any]], head: str) -> dict[str, Any] | None:
    """Prior verified result at `head`. A new plan or an integration build requires fresh proof."""
    for run in reversed(runs):
        if run.get("stage") == "plan" and run.get("state") == "completed":
            return None
        if run.get("stage") == "verify" and run.get("nextStage") == "build" and (run.get("result") or {}).get("integrate"):
            return None
        if run.get("stage") != "verify" or run.get("state") != "completed" or run.get("nextStage") != "merge":
            continue
        result = run.get("result")
        if isinstance(result, dict) and result.get("head") == head and result.get("pr") is None:
            return dict(result)
    return None


@dataclass(frozen=True)
class VerifyStage(GuardedStage):
    stage = "verify"
    impeccable: str = field(kw_only=True)  # host.json's `impeccableBin`: the pinned design engine

    def check(self) -> None:
        super().check()
        check_engine(self.impeccable)

    def _prepare(self, attempt: Attempt, scope: Scope, base: str, head: str, design: Design | None) -> tuple[Run, str]:
        refresh_clone(self.root, self.controller, self.profile.origin)
        run = prepare(self.root, self.controller, self.profile.origin, attempt.request_id, head)
        prompt = verify_prompt(
            protocol=self.protocol, title=attempt.job.issue.title, description=attempt.job.issue.description, scope=scope, head=head,
            base=self.profile.base_branch, base_head=base, install_cmd=self.profile.install_cmd, design=design, context=attempt.context,
        )
        return run, prompt

    def _prepare_members(self, attempt: Attempt, scope: Scope, head: str, checks: Sequence[MemberCheck]) -> tuple[Run, str]:
        checkouts = [(check.key, check.origin, clone_path(self.root, check.origin), check.head) for check in checks]
        run = prepare_members(self.root, self.controller, attempt.request_id, checkouts)
        issue = attempt.job.issue
        return run, members_verify_prompt(protocol=self.protocol, title=issue.title, description=issue.description, scope=scope,
                                          head=head, members=checks, context=attempt.context)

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
        if build.get("pr") is not None:
            return Retry("build handoff does not match the repository profile")
        if refresh := await self._refresh(attempt, build["head"]):
            return refresh
        return await self._verify(attempt, scope, build["head"], build["base"])

    async def _refresh(self, attempt: Attempt, head: str) -> Advance | None:
        """Another part of the ask was delivered since this one was built: what is checked is the two together. The controller merges them itself and
        the merged commit is checked next; only a conflict costs a build session, or a `head` that was lost with the clone. Delivery still owns a branch the owner moved."""
        if attempt.job.issue.publishFor:
            return None
        profile, clone = self.profile, clone_path(self.root, self.profile.origin)
        found = await asyncio.to_thread(holding, self.root, self.controller, profile.origin, profile.base_branch, ())
        if not await asyncio.to_thread(has_commit, clone, self.controller, head):
            return rebuilt(head)
        if not found.tip or found.tip != found.ours or await asyncio.to_thread(in_history, clone, self.controller, head, found.tip):
            return None
        joined = await asyncio.to_thread(join, self.controller, clone, head, found.tip, accepted_name(profile, attempt.job.issue.identifier, attempt.job.issue.id))
        if joined is None:
            return Advance("build", f"rework@{head}:integrate {found.tip}", {"head": head, "integrate": found.tip})
        return Advance("verify", f"merged@{joined}", {"head": joined, "base": found.tip})

    async def _session(
        self, attempt: Attempt, scope: Scope, base: str, head: str, launched: tuple[Sequence[str], str | None],
        checks: Sequence[MemberCheck] = (), design: Design | None = None,
    ) -> tuple[VerifyResult, Any, object] | Outcome:
        """The verify session at `head`: its result, its output and the summary it added to that output, or the outcome that ends the run.
        `launched` is the checked build's launched models and difficulty: the provider that wrote the change is its latest model's.
        With `checks`, the live check of a project of several members, `head` is their composite and the session has a clone of each.
        `design` is the design check of the change a pre-merge verify judges."""
        models, difficulty = launched
        writer = provider_of(models[-1]) if models else None
        if checks:
            run, prompt = await asyncio.to_thread(self._prepare_members, attempt, scope, head, checks)
        else:
            run, prompt = await asyncio.to_thread(self._prepare, attempt, scope, base, head, design)
        choice = self._choice(attempt, _verify_choice(scope, difficulty))
        artifact = await self._converse(attempt, run, choice, prompt, writer)
        try:
            claim = VerifyResult.model_validate_json(artifact.output)
        except ValidationError:
            return Retry("malformed verify result")
        if claim.verdict == "infra-block":
            return Retry(VERIFY_INFRA_BLOCK, INFRA_STREAK, claim.reason or "", provider_of(artifact.model) or UNKNOWN)
        if claim.verdict not in ("verified", "rework"):
            if design is not None and (refresh := await self._refresh(attempt, head)):
                return refresh
            return await self._consulted(attempt, park(claim), scope)
        changed = await asyncio.to_thread(self._changes, run, head, checks)
        if changed:
            return Retry(f"verify changed the tree: {', '.join(changed[:3])}")
        output = json.loads(artifact.output)
        return claim, output, output.pop("summary", None)

    async def _main(self, landed: Sequence[str] = ()) -> str | Outcome:
        """The ask's branch's fresh head, or the park when it no longer holds `landed`, the commits its merges recorded."""
        profile = self.profile
        found = await asyncio.to_thread(holding, self.root, self.controller, profile.origin, profile.base_branch, landed)
        return found.tip if found.state == "holds" else branch_park(profile, found)

    async def _live(self, attempt: Attempt, scope: Scope, merged: Mapping[str, Any], revert: str) -> Outcome:
        """The live check: what was delivered to the ask's branch is checked from its fresh head. `merged` is what the done result
        records of the merge, and `revert` what the park of a failed check says to revert."""
        commits = [leaf.merge for leaf in attempt.landed]
        if "merge" in merged:
            commits.insert(0, merged["merge"])
        head = await self._main(commits)
        if not isinstance(head, str):
            return head
        proof = _landed_proof(attempt, scope, self.profile, head) if "merge" in merged else None
        checked = proof or await self._session(attempt, scope, head, head, _launched(attempt.runs))
        lines_of = _lines_at(self.controller, clone_path(self.root, self.profile.origin), head)
        places = [(Path(self.profile.origin).name, self.profile.base_branch, head)]
        outcome = await self._concluded(attempt, checked, scope, head, revert, {**merged, **on_branch(self.profile)}, f"{self.profile.base_branch}@{head}", lines_of, places)
        if isinstance(outcome, Done):
            if not isinstance(still := await self._main([*commits, head]), str):  # the check takes minutes, in which the owner may have deleted the branch
                return still
            # Before the next part builds: the owner may have committed the fix a failed check asked for.
            await asyncio.to_thread(accept, self.root, self.controller, self.profile.origin, self.profile.base_branch, head)
        return outcome

    async def live_members(self, attempt: Attempt, plan: Mapping[str, Any], members: Mapping[str, "VerifyStage"]) -> Outcome:
        """A parent's live check over several members (key to the stage of each), one session over a clone of each: every
        member's branch must still hold what landed there, else the park names that member's folder before any session starts."""
        checks = []
        for key, stage in members.items():
            head = await stage._main([leaf.merge for leaf in attempt.landed if leaf.origin == stage.profile.origin])
            if not isinstance(head, str):
                return head
            checks.append(MemberCheck(key, stage.profile.origin, stage.profile.base_branch, head, stage.profile.install_cmd))
        head = composite_head({check.key: check.head for check in checks})
        scope = _parent_scope(attempt, plan)
        checked = await self._session(attempt, scope, head, head, _launched(attempt.runs), checks=checks)
        live = {check.key: {"live": f"default-branch@{check.head}", "mainRun": None} for check in checks}
        folders = list(zip(checks, (stage.profile for stage in members.values()), strict=True))
        places = [(Path(profile.origin).name, profile.base_branch, check.head) for check, profile in folders]
        outcome = await self._concluded(attempt, checked, scope, head, self._parts(attempt), on_branch(folders[0][1]), live, _member_lines(self.controller, self.root, checks), places)
        if isinstance(outcome, Done):  # as a one-folder check does: the branches still hold what was checked, and what is delivered next stands on it
            for check in checks:
                if not isinstance(still := await members[check.key]._main([check.head]), str):
                    return still
            for check, profile in folders:
                await asyncio.to_thread(accept, self.root, self.controller, profile.origin, profile.base_branch, check.head)
        return outcome

    async def _concluded(
        self, attempt: Attempt, checked: tuple[VerifyResult, Any, object] | Outcome, scope: Scope, head: str, revert: str, merged: Mapping[str, Any],
        live: str | Mapping[str, Any], lines_of: Callable[[str], int | None],
        places: Sequence[Place] = (),
    ) -> Outcome:
        """The outcome of a live check's session: its failed check repaired when a finding cites a line of a file at the head (a
        live check has no diff to quote), a rework with none retried, an unproven result retried (a rework of P2 notes alone is
        judged as verified), or done with `live` recorded."""
        if not isinstance(checked, tuple):
            return checked
        claim, output, said = checked
        claim, output = _promoted(claim, output)
        repo = "" if isinstance(live, Mapping) else Path(self.profile.origin).name  # a folder's path is the owner's alone
        if claim.verdict == "rework":
            if not claim.findings:
                return Retry("verify rework findings: none")
            kept, dropped = await asyncio.to_thread(admitted, claim.findings, None, lines_of)
            if not _blocking(kept):
                return Retry(UNBLOCKED, record={"dropped": dropped})
            return _failed_live(attempt, _kept_findings(kept, repo), head, revert, repo, places)
        checked_criteria = criteria(scope)
        if (reason := _unproven(claim, head, [row["id"] for row in checked_criteria])) is not None:
            return Retry(f"verify result not proven: {reason}")
        if attempt.audit and attempt.job.children and not attempt.job.ancestors and not audit_obligations(attempt.runs):
            audit = await attempt.audit(attempt, head, scope)
            if not isinstance(audit, list):
                return audit
            if audit:
                return _failed_live(attempt, {"listed": audit, "omitted": 0}, head, revert, repo, places, audit=True)
        said = placed(places, said) if places else said
        return Done(f"verified@{head}", _with_done_when({"output": summarized(output, said), "head": head, **merged, "live": live}, checked_criteria))

    @staticmethod
    def _parts(attempt: Attempt) -> str:
        return f"the pull requests of its parts ({', '.join(named(child.title) for child in attempt.job.children)})"

    async def _parent(self, attempt: Attempt, plan: Mapping[str, Any]) -> Outcome:
        """A parent's last child has merged: its done-when is checked live."""
        return await self._live(attempt, _parent_scope(attempt, plan), {}, self._parts(attempt))

    async def _landed(self, attempt: Attempt, merge: Mapping[str, Any]) -> Outcome:
        """An issue with no parent has merged: its own work is checked live."""
        _, _, scope = attempt.leaf_work()
        if scope is None:
            return Retry("the issue has no scope")
        merged = {key: merge[key] for key in ("pr", "merge") if key in merge}
        return await self._live(attempt, scope, merged, f"PR #{merge['pr']}" if "pr" in merge else f"commit {merge['merge']}")

    def _design(self, head: str, built_on: str) -> Design:
        """The design check of `head` against what it was built on: the ask's own branch may not be there yet."""
        return design_check(self.impeccable, self.controller, refresh_clone(self.root, self.controller, self.profile.origin), built_on, head)

    async def _rework(self, claim: VerifyResult, ids: Sequence[str], texts: Mapping[str, str], base: str, head: str, result: dict) -> Outcome:
        """A rework goes to build with the findings whose anchors check (quotes in the diff of `base` to `head`, lines of files at
        `head`) and the dropped ones in `dropped`; with no admitted P0/P1 finding it is a retry, whose fixed reason lets the run cap count it.
        A rework of P2 notes alone is never sent here as such: `_promoted` judges it."""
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
        # The ladder compares admitted paths when these criteria repeat. When every blocker is filed under an UNNAMED one,
        # the claims themselves identify the failure (the set of them, so a fixed one is progress).
        blocking = [item for item in kept if item.severity != "P2"]
        named = [texts.get(item.criterion, item.criterion) for item in blocking if item.criterion not in UNNAMED]
        result["signature"] = criteria_signature(named or [item.claim for item in blocking])
        return Advance("build", f"rework@{head}:{first.claim}", {**result, "dropped": bounded_drops(dropped)})

    async def _verify(self, attempt: Attempt, scope: Scope, head: str, base: str) -> Outcome:
        """A folder's change has no pull request and no preflight or gate: the session checks it as built."""
        if (cached := _already_verified(attempt.runs, head)) is not None:
            return Advance("merge", f"verified@{head}", cached)
        try:
            design = await asyncio.to_thread(self._design, head, base)
        except DesignCheckError as error:
            return Retry(f"design check failed: {cut(str(error), 300)}")
        checked = await self._session(attempt, scope, base, head, _launched(attempt.runs), design=design)
        if not isinstance(checked, tuple):
            return checked
        claim, output, said = checked
        proof, output = _promoted(claim, output)
        output = summarized(output, said)
        result: dict[str, Any] = {"output": output, "head": head}
        result["assignment"] = attempt.assignment.id if attempt.assignment is not None else None  # merge binds its approval and evidence to it
        result["design"] = {"engine": ENGINE, "scanned": design.scanned, "skipped": len(design.skipped), "new": len(design.new)}
        ids = [*(row["id"] for row in criteria(scope)), *([BEFORE] if head != base else []), *(["design"] if design.new else [])]
        if proof.verdict == "rework":
            if claim.head != head:
                return Retry("verify result not proven: head")
            return await self._rework(proof, ids, {row["id"]: row["text"] for row in criteria(scope)}, base, head, result)
        if (reason := _unproven(proof, head, ids)) is not None:
            return Retry(f"verify result not proven: {reason}")
        result = _with_done_when(result, criteria(scope))
        lines_of = _lines_at(self.controller, clone_path(self.root, self.profile.origin), head)
        entries = await asyncio.to_thread(_entries, attempt.job.issue.identifier, criteria(scope), claim, lines_of)
        entries += _notes(attempt.job.issue.identifier, attempt.runs)
        return Advance("merge", f"verified@{head}", result, entries=entries)
