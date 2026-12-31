"""One acceptance decision for fresh checks and an exact binding for reuse."""

from collections.abc import Mapping
from hashlib import sha256
import json
from typing import Any

from lattice.domain.scrub import scrub_all
from lattice.state.result_json import MAX_RESULT_BYTES, result_size
from lattice.worker.ladder import BEFORE
from lattice.worker.oracle import command_key
from lattice.worker.scope import Scope

from .design import ENGINE
from .outcome import Attempt, Retry
from .results import Evidence, VerifyResult


def discoveries_ok(claim: VerifyResult) -> bool:
    return len(claim.discovered) <= 3 and all(item.kind == "follow-up" for item in claim.discovered)


def criteria(scope: Scope) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = [{"id": f"d{number}", "text": text} for number, text in enumerate(scope.done_when, 1)]
    for criterion, case, bad in scope.cases:
        rows[int(criterion[1:]) - 1].setdefault("adverse", []).append({"case": case, "bad_input": bad})
    return rows


def required_evidence(scope: Scope, *, before: bool = False, design: bool = False) -> set[tuple[str, str, str | None]]:
    named = {criterion for criterion, _, _ in scope.cases}
    needed: set[tuple[str, str, str | None]] = {(key, "adverse", case) for key, case, _ in scope.cases}
    for index in range(1, len(scope.done_when) + 1):
        key = f"d{index}"
        needed.add((key, "ordinary", None))
        if key not in named:
            needed.add((key, "adverse", None))
    if before:
        needed.add((BEFORE, "supplemental", None))
    if design:
        needed.add(("design", "supplemental", None))
    return needed


def unproven(claim: VerifyResult, scope: Scope, head: str, base: str, design: bool, commands: Mapping[str, bool]) -> str | None:
    """An adverse test must assert the expected refusal and itself succeed. Supplemental rows may be narrative."""
    required = required_evidence(scope, before=head != base, design=design)
    checks = (("head", claim.head == head),
              ("evidence criteria", bool(scope.done_when) and {(r.criterion, r.scenario, r.case) for r in claim.evidence} == required),
              ("gate", claim.gate.exit == 0 and claim.gate.tree_clean_before and claim.gate.tree_clean_after),
              ("cross-review", (claim.tier, claim.xreview) in (("T1", "not-run"), ("T2", "passed"))),
              ("findings", not claim.findings), ("tests", all(item.failed_without_fix for item in claim.tests)),
              ("blocking question", not any(item.blocking for item in claim.questions)), ("discoveries", discoveries_ok(claim)))
    if why := next((name for name, ok in checks if not ok), None):
        return why
    for row in claim.evidence:
        if row.outcome != "pass" or not row.check.strip() or not row.result.strip():
            return "failed or untested evidence"
        if row.scenario == "supplemental" and row.command is None:
            continue
        if not row.command or not commands.get(command_key(row.command)):
            return "no successful command for " + row.criterion + " " + row.scenario
    return None


def recorded(result: dict, scope: Scope) -> dict:
    """Keep the checked items for display only when they fit. Reuse always checks the binding."""
    shown = {**result, "doneWhen": list(scope.done_when)}
    return shown if result_size(shown) <= MAX_RESULT_BYTES else result


def reconciled(row: Evidence, commands: Mapping[str, bool]) -> Evidence:
    """Never show a claimed pass for a failed or unobserved check, even when a separate finding requires rework."""
    if row.outcome != "pass" or (row.scenario == "supplemental" and row.command is None):
        return row
    success = commands.get(command_key(row.command or ""))
    return row if success else row.model_copy(update={"outcome": "untested" if success is None else "fail"})


def refused(reason: str, claim: VerifyResult, scope: Scope, commands: Mapping[str, bool]) -> Retry:
    """Report incomplete evidence without publishing a refused verified summary or command text."""
    rows = [reconciled(row, commands).model_dump(exclude={"command"}, exclude_none=True)
            for row in claim.evidence if row.scenario != "supplemental"]
    seen = {(r["criterion"], r["scenario"], r.get("case")) for r in rows}
    for key, scenario, case in sorted(required_evidence(scope) - seen):
        rows.append({"criterion": key, "scenario": scenario, "case": case, "outcome": "untested"})
    record = {"unproven": reason, "evidence": rows, "doneWhen": list(scope.done_when)}
    return Retry(f"verify result not proven: {reason}", record=record if result_size(record) <= MAX_RESULT_BYTES else None)


def binding(result: Mapping[str, Any], scope: Scope) -> str:
    """Only the controller stamps a pass, after comparing the cited commands against this session's receipts.
    Cover the stored (scrubbed) evidence and its inputs, without retaining the stream or duplicating large commands."""
    fields = {key: result[key] for key in ("head", "base", "assignment", "design") if key in result}
    payload = [fields, criteria(scope), {k: v for k, v in result["output"].items() if k != "summary"}]
    return sha256(json.dumps(scrub_all(payload), sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def current(result: Mapping[str, Any], attempt: Attempt, scope: Scope, head: str, base: str, *, design_required: bool) -> bool:
    design = result.get("design")
    if not isinstance(design, dict) or (design_required and design.get("engine") != ENGINE):
        return False
    output = result.get("output")
    return (result.get("head") == head and result.get("base") == base and result.get("pr") is None
            and "assignment" in result and result["assignment"] == (attempt.assignment.id if attempt.assignment else None)
            and result.get("doneWhen", list(scope.done_when)) == list(scope.done_when)
            and isinstance(output, dict) and output.get("head") == head and output.get("verdict") == "verified"
            and isinstance(output.get("evidence"), list) and result.get("observed") == binding(result, scope))
