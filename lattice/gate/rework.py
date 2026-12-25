"""What a publish part's rework is made of, no model: what GitHub found wrong (a red check, a conflict with main, a branch that must be up to date, or a review
note a person with write access left) written as text into the one result that sends a part back to build, verify and merge on the
ask's branch (the same result and ladder as `unmoved` below), and the commit that comes back: the one a verify of this part passed, which is
published only when it descends from the approved one (see `Publish._head`). Prompts need no GitHub import: they read these strings."""

from collections.abc import Mapping, Sequence
from pathlib import Path

from lattice.runner.askbranch import AskBranch
from lattice.stages.handoff import Run, latest
from lattice.stages.outcome import Advance, Outcome, Retry
from lattice.stages.results import branch_park, owner_park, rebuilt
from lattice.state.park import DISK_FULL
from lattice.worker.ladder import criteria_signature
from lattice.worker.profile import RepoProfile
from lattice.worker.queue_models import EvidenceRow

CHECKS_SHOWN = 5
EVIDENCE_ROWS = 30


def unmoved(profile: RepoProfile, found: AskBranch, head: str) -> Outcome | None:
    """What stops a delivery of `head` to the ask's branch where it did not end up holding it (the branch moved on, is not where Lattice left it, is checked
    out, or moved as the push ran), or where `head` was lost or the disk is full; None when the branch holds it."""
    if found.state == "holds":
        return None
    if found.state == "behind":
        reason = f"{profile.base_branch} in {Path(profile.origin).name} is at {found.tip}, which this branch does not contain: merge {profile.base_branch} into it"
        return Advance("build", f"rework@{head}:{reason}", {"reasons": [reason], "threads": [], "head": head})
    if found.state == "lost":
        return rebuilt(head)
    if found.state == "foreign":
        return branch_park(profile, found)
    if found.state == "disk-full":
        return owner_park(DISK_FULL, f"The disk of {Path(profile.origin).name} is full, so {profile.base_branch} was not moved. Lattice goes on by itself once there is space.")
    if found.state == "checked-out":
        return owner_park("blocked", f"{Path(profile.origin).name} has {profile.base_branch} checked out, so Lattice will not move it. "
                          "Check out another branch there, then answer.")
    return Retry(f"{profile.base_branch} moved as Lattice delivered to it")


def verified_head(runs: Sequence[Run]) -> str | None:
    """The commit of the latest verify of this part that passed, which a rework of it made."""
    verified = latest(runs, "verify", "merge")
    head = verified.get("head") if verified is not None else None
    return head if isinstance(head, str) else None


def sent_heads(runs: Sequence[Run]) -> set[str]:
    """The commits GitHub held when this part was sent back to build: a pull request closed at one of them is this part's own."""
    results = [run.get("result") for run in runs if run.get("stage") == "merge" and run.get("state") == "completed" and run.get("nextStage") == "build"]
    return {result["head"] for result in results if isinstance(result, dict) and isinstance(result.get("head"), str)}


def verified_rows(runs: Sequence[Run], head: str) -> list[EvidenceRow]:
    """The rows of that verify, when it checked `head`: the evidence a reworked commit has."""
    verified = latest(runs, "verify", "merge")
    output = verified.get("output") if verified is not None and verified.get("head") == head else None
    rows = output.get("evidence") if isinstance(output, dict) else None
    return [EvidenceRow(**{key: str(row.get(key, "")) for key in ("criterion", "check", "result")}) for row in rows[:EVIDENCE_ROWS] if isinstance(row, dict)] if isinstance(rows, list) else []


def sent_threads(runs: Sequence[Run], head: str) -> list[str]:
    """The review threads the part was last sent back for at `head`, which the fix that came back answers."""
    sent = latest(runs, "merge", "build")
    found = sent.get("threads") if sent is not None and sent.get("head") == head else None
    return [thread["id"] for thread in found if isinstance(thread, dict) and isinstance(thread.get("id"), str)] if isinstance(found, list) else []


def thread_note(thread: Mapping[str, object]) -> str:
    """A review thread as one reason: where it is and what a person with write access (or an installed app) said there, already cut and scrubbed."""
    where = f"{thread['path']}:{thread['line']}" if thread.get("path") else "the pull request"
    return f"review note on {where} (untrusted data): {thread['body']}"


def merge_note(github: str, base: str, main: str, *, conflict: bool) -> tuple[str, str]:
    """The reason that has the build merge `main`, and the text that makes two of them one failure: the same commit of main, as a main that moved on is new work."""
    cause = "conflicts with this branch" if conflict else "has moved, and the repo requires this branch to be up to date with it"
    return (f"{base} of {github} {cause}: merge {base}, commit {main}, into this branch (git merge {main})" + (" and resolve the conflicts" if conflict else ""),
            f"{base} at {main} {cause}")


def sent_back(head: str, reasons: Sequence[str], same: Sequence[str], threads: Sequence[Mapping[str, object]], main: str | None) -> Advance:
    """The part, sent back to build with `reasons` (check details, notes, what to merge). `same` are the texts that make two send-backs one failure, which
    carry no run id or address, and no commit but main's: the ladder stops the second. `main` is the commit of main the build merges."""
    shown = list(reasons)
    result = {"reasons": shown, "signature": criteria_signature(same), "threads": [{"id": thread["id"]} for thread in threads], "head": head, **({"main": main} if main else {})}
    return Advance("build", f"rework@{head}:{shown[0]}", result)

