"""The autopilot: at the guarded launch, two control laws may move a session's choice inside an envelope the owner may set in
host.json (absent, it is DEFAULT_ENVELOPE). Difficulty: a build after a rework launches one difficulty tier higher up to the owner’s cap. Turn
limits: after a session of the stage stopped at its limit, the next launches with twice that limit, capped at 400, and never
below the recorded limit. The laws are
resolved together into one choice; if any field the autopilot raised is outside the envelope nothing of that proposal is
applied, the recorded choice is launched and the refusal is recorded. A field left as the scope agent recorded it is never
outside the envelope, and the autopilot never lowers it. The verify of a build launches at least at the build's launched
difficulty by the core verify step's own rule (lattice/stages/verify.py), so a verify's recorded choice here already holds it.
Every launch with a proposal is one record of `<root>/state/autopilot.jsonl`, written before the session is launched (so a
log that cannot be written stops the launch, not a paid session), and after `autopilot undo LAT-n` the autopilot changes no
later launch of that issue (the core verify rule still applies)."""

from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field

from lattice.worker.difficulty import DIFFICULTIES, MAX_TURNS, Choice
from lattice.worker.ladder import failure_window, is_rework

from .log import append, records

if TYPE_CHECKING:
    from lattice.stages.outcome import Attempt

LOG = "autopilot"


class Envelope(BaseModel):
    """What the owner allows: the highest difficulty tier and the most turns the turn-limit and rework laws may raise a launch to. Strict on itself, as a nested model does not inherit it."""

    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    maxDifficulty: Literal["low", "medium", "high", "xhigh", "max"]
    maxTurns: int = Field(ge=1, le=MAX_TURNS)


DEFAULT_ENVELOPE = Envelope(maxDifficulty="high", maxTurns=MAX_TURNS)  # what host.json's `autopilot` means when absent


class AutopilotError(Exception):
    """An undo the log does not allow."""


def _undone(rows: list[dict], issue: str) -> bool:
    return any(row.get("law") == "undo" and row["issue"] == issue for row in rows)


def _over(envelope: Envelope, recorded: Choice, choice: Choice) -> str | None:
    """Why `choice` raises a field above the envelope, or None. A field left as `recorded` is not the autopilot's change."""
    if (choice.difficulty != recorded.difficulty
            and DIFFICULTIES.index(choice.difficulty) > DIFFICULTIES.index(envelope.maxDifficulty)):
        return f"maxDifficulty: {choice.difficulty} is above the envelope's {envelope.maxDifficulty}"
    if choice.maxTurns != recorded.maxTurns and choice.maxTurns > envelope.maxTurns:
        return f"maxTurns: {choice.maxTurns} is above the envelope's {envelope.maxTurns}"
    return None


@dataclass(frozen=True)
class Autopilot:
    root: Path
    envelope: Envelope

    def adjust(self, attempt: "Attempt", stage: str, recorded: Choice, doubled: Choice) -> Choice:
        """The choice to launch `stage` at, with a record of any proposal. `recorded` is the scope agent's choice (for a verify,
        already at least at its build's launched difficulty), `doubled` is it with the existing turn-limit doubling."""
        rows = records(self.root, LOG)
        issue = attempt.job.issue.identifier
        if _undone(rows, issue):
            return recorded
        result, laws = doubled, ["turns"] if doubled != recorded else []
        rung = DIFFICULTIES.index(recorded.difficulty)
        # Reworks historically stopped at High. Higher retries require the owner to opt in.
        ceiling = max(DIFFICULTIES.index("high"), DIFFICULTIES.index(self.envelope.maxDifficulty))
        if stage == "build" and rung < ceiling and any(map(is_rework, failure_window(attempt.runs, attempt.claim_id))):
            result, laws = replace(result, difficulty=DIFFICULTIES[rung + 1]), [*laws, "difficulty"]
        if not laws:
            return recorded
        record = {"laws": laws, "issue": issue, "stage": stage, "claim": attempt.claim_id,
                  "from": asdict(recorded), "to": asdict(result)}
        if (reason := _over(self.envelope, recorded, result)) is None:
            append(self.root, {**record, "outcome": "applied", "reason": "inside the envelope"}, LOG)
            return result
        append(self.root, {**record, "outcome": "refused", "reason": reason}, LOG)
        return recorded


def undo(root: Path, issue: str) -> None:
    """From now on the autopilot changes no launch of `issue`; the core verify rule is not the autopilot's and still applies."""
    rows = records(root, LOG)
    if not any(row.get("outcome") == "applied" and row["issue"] == issue for row in rows):
        raise AutopilotError("nothing applied")
    if _undone(rows, issue):
        raise AutopilotError("already undone")
    append(root, {"law": "undo", "issue": issue}, LOG)
