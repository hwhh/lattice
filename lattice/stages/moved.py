"""One rule for a pull request that is not at the head Lattice judged, used by verify and by merge alike: where the PR stands now
decides whether the head is verified again, the call is tried again, or the ask closes. Nothing is ever merged at a head verify
did not judge."""

from collections.abc import Mapping, Sequence
from typing import Any

from lattice.runner.github import PullRequest, compare
from lattice.runner.session import Controller
from lattice.stages.handoff import to_verify_claim
from lattice.stages.outcome import Advance, Closed, Outcome, Retry

MOVED = "moved@"
ELSEWHERE = "elsewhere"  # what a wait's probe answers when its cause did not clear but the PR is no longer the one waited on: a fresh claim judges it, and no cause is recorded as cleared
OLDER_HEAD = "the PR reports an older head than the one being judged"  # fixed, so the ladder counts a repeat


def closed(number: int, why: str, state: str, way_out: str = "Follow up to try again with a new PR, or finish this one yourself.") -> Closed:
    """The ask closes: the PR number and its state, why Lattice stopped, and the way out."""
    return Closed(f"PR {number} {why}", f"Closed as failed: PR {number} {state}, so Lattice stopped. {way_out}")


def mismatched(pr: PullRequest, number: int, base: str) -> Closed:
    """The ask closes on a PR that is no longer the one Lattice built, naming the new target when that is what changed."""
    if pr.baseRefName != base:
        return closed(number, "was retargeted", f"targets {pr.baseRefName}, not {base}, the branch it was built for")
    return closed(number, "no longer matches", "no longer has the branch, repository or author Lattice published it with")


def merged_unverified(number: int, where: str) -> Closed:
    return closed(number, "was merged unverified", f"was merged {where}", "Review the change there, and follow up only if it needs more work.")


def standing(
    controller: Controller, github: str, pr: PullRequest, *, number: int, head: str, base: str, identity: bool,
) -> Outcome | None:
    """None while the open PR is at `head`. Otherwise what its state decides: a PR that cannot be merged closes the ask, one whose
    head moved forward verifies that head (`once` stops a second move), one that reports an older head is retried. `identity` is the caller's check that it is still the PR it built: its base branch, head branch and repository."""
    if not identity:
        return mismatched(pr, number, base)
    if pr.state == "MERGED":
        return merged_unverified(number, f"at {pr.headRefOid}, which Lattice had not verified: the change is on {base} without Lattice's check")
    if pr.state != "OPEN":
        return closed(number, "is not open", f"is {pr.state}, not open")
    if pr.headRefOid == head:
        return None
    compared = compare(controller, github, head, pr.headRefOid)
    if compared.status == "behind":
        return Retry(OLDER_HEAD)
    if compared.status == "diverged":
        return closed(number, "was rewritten", f"was rewritten: its head {pr.headRefOid} does not contain {head}, the head Lattice judged")
    return Advance("verify", f"{MOVED}{pr.headRefOid}", {"pr": number, "head": pr.headRefOid, "base": compare(controller, github, base, pr.headRefOid).merge_base})


def once(outcome: Outcome, runs: Sequence[Mapping[str, Any]]) -> Outcome:
    """A moved head goes back to verify once: when the handoff now being worked is itself a moved one, a second move closes the ask."""
    claim = to_verify_claim(runs)
    if not (isinstance(outcome, Advance) and outcome.reason.startswith(MOVED) and claim is not None
            and str(claim.get("endReason") or "").startswith(MOVED)):
        return outcome
    return closed(outcome.result["pr"], "moved twice", f"moved a second time, to {outcome.result['head']}, after Lattice had already gone back to check a moved head")
