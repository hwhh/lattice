"""Failure signatures, retry windows and operator park decisions."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from hashlib import sha256
from itertools import takewhile
import re
from typing import Any, Literal

from lattice.domain.merged import LANDING
from lattice.domain.scrub import cut, scrub
from lattice.state.budget import OVER_BUDGET
from lattice.state.park import ANSWER, STUCK, park_kind
from lattice.state.worker_history import decided_pairs, owner_pairs, redirect_of, was_decided
from lattice.state.ownership import LIVE_CHECK_FAILED

from .profile import _JS_SPACE

SAME_CAP = 2
BACKSTOP_CAP = 6
INFRA_PAUSE_STREAK = 3

INTERRUPTED = "interrupted"  # the worker died or was stopped while the run was under way
UNREACHED = "GitHub did not answer"  # a publish part's retry, which says nothing of the work: the part itself counts them (`lattice/gate/publish.py`)
KEPT = "kept"  # in an interrupted run's record: the worker or the Mac stopped under it, so nothing failed and the next run carries on
KEPT_CAP = 20  # an ask whose run keeps killing the worker with nothing to show for it (it is killed, not raised in) still ends
TURN_LIMIT = "turn-limit"
# The reason of a retry whose question decide() could not settle; `asked_before` finds it again by this prefix.
UNDECIDED = "undecided question"
# decide() picked the owner-only option: the oracle verdict, and the end of the park's reason, which is how a run history shows it.
OWNER_ONLY_VERDICT = "owner-only"
_NON_RESETTING_PARKS = {OVER_BUDGET}

# The two reasons of a session that claims its environment broke; `infra_said` follows them with the reporting provider and the
# session's own words, and neither is part of the failure's identity.
VERIFY_INFRA_BLOCK = "the verify session reported an infra block"
BUILD_INFRA_BLOCK = "the build session reported an infra block"
INFRA_BLOCKS = (VERIFY_INFRA_BLOCK, BUILD_INFRA_BLOCK)
# Why a build that waited for a prerequisite is run again without it; what Lattice said of the prerequisite follows, and is not part of the failure's identity.
PREREQUISITE_REFUSED = "the prerequisite this build filed was refused, so do without it"
# A plan-check refusal leads with the rules it broke: its identity, so a repeat naming other chunks or files is the same failure.
PLAN_CHECK_RULES = "plan-check: rules "
_PLAN_RULES = re.compile(r"plan-check: rules \[([a-z0-9,-]+)\]")
UNKNOWN = "unknown"
_REPORTED = re.compile(r"(?:" + "|".join(map(re.escape, INFRA_BLOCKS)) + r"); the (\w+) session said:")

_WHITESPACE = re.compile(r"[\x00-\x1f\x7f-\x9f" + re.escape(_JS_SPACE) + r"]+")
_CUT_MARK = re.compile(r"…\[cut; full(?: record unwritten|: [^\]]*)\]\Z")
_TURN_LIMIT_RETRY = re.compile(rf"{TURN_LIMIT}:(\d+)")
_REASON = re.compile(r"([^@:]*)(?:@[^:]*)?(?::(.*))?")

type Run = Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class Signature:
    stage: str
    kind: str
    hash: str


@dataclass(frozen=True, slots=True)
class Evidence:
    signature: str
    reason: str


@dataclass(frozen=True, slots=True)
class Spent:
    by: Literal["same", "backstop"]
    previous: Evidence | None


@dataclass(frozen=True, slots=True)
class Stall:
    by: Literal["same", "backstop"]
    previous: Evidence
    current: Evidence


@dataclass(frozen=True, slots=True)
class FailureOutcome:
    park: bool
    pause: bool
    streak: int


def _object(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def _normalize(text: object) -> str:
    return _WHITESPACE.sub(" ", text).strip(" ") if isinstance(text, str) else ""


def _hash(text: str) -> str:
    # Unpaired UTF-16 units hash as U+FFFD, as Node's UTF-8 encoder writes them.
    scalar = text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
    return sha256(scalar.encode("utf-8")).hexdigest()[:12]


def _finding(text: object) -> str:
    return cut(_normalize(text), 500).rstrip(" ")


def _reason_key(reason: object) -> str:
    line = _normalize(_CUT_MARK.sub("", _normalize(reason)))
    if line.startswith((*INFRA_BLOCKS, PREREQUISITE_REFUSED)):
        line = line.partition(";")[0]
    if rules := _PLAN_RULES.match(line):
        return f"plan-check:{rules[1]}"
    match = _REASON.fullmatch(line)
    assert match is not None
    # The failure kind stays in the key: the same finding under another kind is another failure.
    finding = _finding(match[2])
    return f"{_normalize(match[1])}:{finding}" if finding else _normalize(match[1]) or line


def is_rework(run: Run) -> bool:
    return run.get("state") == "completed" and run.get("stage") in ("verify", "merge") and run.get("nextStage") == "build"


def _conflicts(run: Run) -> bool:
    """A build sent back only to merge another part's delivery: the work did not fail, and each one needs a new delivery."""
    return "integrate" in _object(run.get("result"))


def is_replan(run: Run) -> bool:
    """A build that went back to plan to be planned again, as the trace and the owner's redirect read it: any completed build to plan
    but the intake's own hand-over (`trigger: "intake"`), whose result may be missing or not an object in an old history."""
    result = run.get("result")
    return (run.get("stage") == "build" and run.get("state") == "completed" and run.get("nextStage") == "plan"
            and not (isinstance(result, dict) and result.get("trigger") == "intake"))


def _paused_failure(run: Run) -> bool:
    return run.get("state") == "released" and run.get("kind") == "wait" and run.get("code") == "infra-streak"


def signature(run: Run) -> Signature:
    stage = run["stage"]
    if is_rework(run):
        # The stage records what failed: verify the criteria its blocking findings fail, merge pr-ready's reasons. A rework that
        # recorded none (an older run, or verify findings naming no criterion) has its end reason's key.
        recorded = _object(run.get("result")).get("signature")
        return Signature(stage, "rework", recorded if isinstance(recorded, str) else _hash(_reason_key(run.get("endReason")) or "rework"))
    code = None if run.get("code") == LANDING else run.get("code")  # a merge's landing mark says nothing of how it failed
    kind = "retry" if _paused_failure(run) else next(
        (value for value in (code, run.get("kind"), run["state"]) if value is not None),
    )
    return Signature(stage, kind, _hash(_reason_key(run.get("endReason")) or kind))


def criteria_signature(texts: Sequence[str]) -> str:
    """The signature of a send-back that fails these texts (a verify criterion's, or a pr-ready reason's), the set of them: a
    criterion's text rather than its id, which a replan may reuse. Texts are normalised as the reason key's findings are, so wording
    that differs only in whitespace or past the cut is the same failure."""
    return _hash("\n".join(sorted({_finding(text) for text in texts})))


def failure_signature(stage: str, reason: str) -> Signature:
    return signature({"stage": stage, "state": "released", "kind": "retry", "endReason": reason})


def signature_text(value: Signature) -> str:
    return f"{value.stage}/{value.kind}/{value.hash}"


def _oracle_answered(run: Run) -> bool:
    """An automated `decide()` answer is not human intervention, unless the owner later overrode it."""
    result = _object(run.get("result"))
    if "overridden" in result or result.get("answeredBy") == "owner":
        return False
    return result.get("answeredBy") == "oracle" or run.get("oracleVerdict") == "answered"


def _owner_answered(run: Run) -> bool:
    """The owner gave a non-blank answer to any question of the park."""
    return any(answer.strip(_JS_SPACE) for _, _, answer in owner_pairs(run.get("result")))


def _repair_filed(run: Run) -> bool:
    return run.get("kind") == "blocked" and run.get("endReason") == LIVE_CHECK_FAILED


def _owner_spoke(run: Run) -> bool:
    """The owner's answer to a park that asks for one, or the owner's redirect of any park. Budget parks, preverification waits, state parks
    (whose answer is not the remedy) and automated answers are none."""
    if run.get("kind") == "owner" and isinstance(_object(run.get("result")).get("redirect"), str):
        return True
    return (run.get("kind") == "owner" and run.get("code") not in _NON_RESETTING_PARKS and not _oracle_answered(run)
            and park_kind(run.get("code")).remedy == ANSWER and _owner_answered(run))


def owner_spoke(runs: Sequence[Run]) -> bool:
    """Whether the owner ever answered or redirected the issue."""
    return any(map(_owner_spoke, runs))


def tried_again(run: Run) -> bool:
    """A stuck part the queue put back because other work of its ask landed since."""
    return run.get("kind") == "wait" and run.get("code") == STUCK


def _owner_boundary(run: Run) -> bool:
    """The owner's word, a failed live check's repair or other work that landed: new information, so the failures before it no longer count."""
    return _repair_filed(run) or _owner_spoke(run) or tried_again(run)


def _newest(runs: Sequence[Run], claim_id: str) -> list[Run]:
    own = next((run for run in runs if run["id"] == claim_id), None)
    relevant = (run for run in reversed(runs)
                if run["id"] != claim_id and (own is None or run["issueId"] == own["issueId"]))
    # Server order resolves identical claimedAt values, with the later row newer.
    return sorted(relevant, key=lambda run: run["claimedAt"], reverse=True)


def _kept(run: Run) -> bool:
    return run.get("kind") == "retry" and _object(run.get("result")).get(KEPT) is True


def _unreached(run: Run) -> bool:
    return run.get("kind") == "retry" and str(run.get("endReason") or "").startswith(UNREACHED)


def carries_on(runs: Sequence[Run]) -> bool:
    """Whether an interrupted run is free to start again without counting as a failure."""
    return sum(map(_kept, runs)) < KEPT_CAP


def failure_window(runs: Sequence[Run], claim_id: str) -> list[Run]:
    """The failures since the owner's last word or the ticket's re-plan, newest first. An expired or revoked run is none: its lease ran out without a
    renewal (time the host slept does not count) or the queue took the claim back, which says nothing about the work. A worker that was stopped mid-run and restarts inside the
    lease releases that run as a retry that is none either (`carries_on`); one whose own run raised in it counts.
    GitHub not answering a publish part is none either."""
    events = []
    for run in _newest(runs, claim_id):
        if _owner_boundary(run) or is_replan(run):
            break
        if (run.get("kind") == "retry" and not _kept(run) and not _unreached(run)) or _paused_failure(run) or (is_rework(run) and not _conflicts(run)):
            events.append(run)
    return events


def repairs_filed(runs: Sequence[Run], claim_id: str) -> int:
    """How many repairs the issue's failed live checks have filed since the owner's last word."""
    return sum(map(_repair_filed, takewhile(lambda run: not _owner_spoke(run), _newest(runs, claim_id))))


def refusals(runs: Sequence[Run], claim_id: str) -> int:
    """How many prerequisites this ticket's builds filed were refused, in the failure window."""
    return sum(str(run.get("endReason") or "").startswith(PREREQUISITE_REFUSED) for run in failure_window(runs, claim_id))


def turn_limit_hit(runs: Sequence[Run], claim_id: str, stage: str) -> int | None:
    """The limit of the latest turn-limit retry at `stage`, unless the stage completed, a human park intervened or the owner redirected
    the issue (at whatever stage the redirect is recorded) or a failed live check filed its repair since."""
    for run in _newest(runs, claim_id):
        if redirect_of(run) is not None or _repair_filed(run) or tried_again(run):
            return None
        if run.get("stage") != stage or run.get("code") in _NON_RESETTING_PARKS:
            continue
        if run.get("state") == "completed" or (run.get("kind") == "owner" and not _oracle_answered(run)):
            return None
        if hit := _TURN_LIMIT_RETRY.fullmatch(run.get("endReason") or ""):
            return int(hit[1])
    return None


def _question_stop(run: Run) -> bool:
    """Whether the run stopped on a question that decide() settled, parked as owner-only, or could not settle."""
    if run.get("state") != "released":
        return False
    reason = str(run.get("endReason") or "")
    if run.get("kind") == "retry":
        return reason.startswith(UNDECIDED)
    return run.get("kind") == "owner" and (reason.endswith(f":{OWNER_ONLY_VERDICT}") or was_decided(run.get("result")))


def asked_before(runs: Sequence[Run], claim_id: str, stage: str, questions: Sequence[str] = ()) -> bool:
    """Stop repeats and loops. Only a settled PM decision allows a different question in the same stage."""
    pending = {_normalize(q).casefold() for q in questions}
    rounds = 0
    for run in _newest(runs, claim_id):
        if redirect_of(run) is not None:
            break
        if run.get("stage") != stage:
            continue
        if run.get("state") == "completed":
            break
        if not _question_stop(run):
            continue
        rounds += 1
        result = _object(run.get("result"))
        if not pending or rounds >= 3 or not was_decided(result):
            return True
        if any(_normalize(item["q"]).casefold() in pending for item in result["questions"]):
            return True
    return False


def answered_before(runs: Sequence[Run], claim_id: str, stage: str, answer: str) -> bool:
    """Whether Lattice gave this standing answer already, since the stage completed or the owner redirected the issue."""
    for run in _newest(runs, claim_id):
        if redirect_of(run) is not None or (run.get("stage"), run.get("state")) == (stage, "completed"):
            return False
        if run.get("stage") == stage and any(given == answer for _, _, given in decided_pairs(run.get("result"))):
            return True
    return False


def _evidence(run: Run) -> Evidence:
    reason = run.get("endReason")
    return Evidence(signature_text(signature(run)), "" if reason is None else reason)


def _repeats(events: Sequence[Run], failure: Signature, needed: int = SAME_CAP - 1) -> bool:
    """The events are the `needed` failures before this one, all this failure."""
    return len(events) == needed and all(signature(run) == failure for run in events)


def spent(runs: Sequence[Run], claim_id: str, failure: Signature | None = None, pause: bool = False) -> Spent | None:
    """`pause` marks a failure that strikes the worker: its first repeat may be the transient outage itself, so it parks the
    issue only once it has recurred twice, after a heal and before the worker's auto-resume budget is spent."""
    events = failure_window(runs, claim_id)
    if len(events) + 1 >= BACKSTOP_CAP:
        return Spent("backstop", _evidence(events[0]))
    needed = SAME_CAP if pause else SAME_CAP - 1
    if failure is not None and _repeats(events[:needed], failure, needed):
        return Spent("same", _evidence(events[0]))
    return None


BEFORE = "before"  # the criterion of every check of a change: whatever worked in the version it was built on
UNNAMED = (None, "", "none", BEFORE)  # ids too broad to say what failed: findings under them are told apart by their claims


def _blocking_paths(run: Run) -> set[str]:
    """Only verify stores admitted anchors. Missing history or a quote-only blocker cannot establish a change of files."""
    findings = _object(_object(run.get("result")).get("output")).get("findings")
    if run["stage"] != "verify" or not isinstance(findings, list):
        return set()
    paths: set[str] = set()
    for finding in findings:
        item = _object(finding)
        if item.get("severity") not in ("P0", "P1") or item.get("criterion") in UNNAMED:
            continue
        lines = item.get("lines")
        if not isinstance(lines, list) or not lines:
            return set()
        for line in lines:
            path = _object(line).get("path")
            if not isinstance(path, str) or not path:
                return set()
            paths.add(path)
    return paths


def stalled_send_back(runs: Sequence[Run], claim_id: str) -> Stall | None:
    """Why this build claim, which follows a send-back, must not start: the same send-back twice in a row, or a window of
    BACKSTOP_CAP failures. A send-back is a completed run, so it never reaches `spent`; the build claim after it decides here."""
    events = failure_window(runs, claim_id)
    if not events or not is_rework(events[0]):
        return None
    by = "backstop" if len(events) >= BACKSTOP_CAP else "same" if _repeats(events[1:SAME_CAP], signature(events[0])) else None
    if by is None:
        return None
    if by == "same":
        before, now = _blocking_paths(events[1]), _blocking_paths(events[0])
        if before and now and (now < before or now.isdisjoint(before)):
            return None
    return Stall(by, _evidence(events[1]), _evidence(events[0]))


def failure_outcome(window_spent: bool, streak: int) -> FailureOutcome:
    """The failure that first trips the infra breaker waits instead of parking."""
    next_streak = streak + 1
    return FailureOutcome(window_spent and next_streak != INFRA_PAUSE_STREAK,
                          next_streak >= INFRA_PAUSE_STREAK, next_streak)


def failure_evidence(previous: Evidence, current: Evidence) -> str:
    before = scrub(_normalize(previous.reason))
    if len(before) > 300:
        before = before[:299].rstrip(" ") + "…"
    return (f"{previous.signature} {current.signature} previous: {before}"
            f" current: {scrub(_normalize(current.reason))}")


def infra_said(provider: str, words: str) -> str:
    return f"; the {provider} session said:" + (f" {words}" if words else "")


def _reporter(reason: object) -> str:
    """The provider an infra-block reason recorded; "" for a reason from before it was recorded."""
    found = _REPORTED.match(reason) if isinstance(reason, str) else None
    return "" if found is None or found[1] == UNKNOWN else found[1]


def infra_reporters(runs: Sequence[Run], claim_id: str, stage: str, reason: str, provider: str) -> set[str] | None:
    """The providers that reported the infra block now failing, when the latest SAME_CAP failures (this one included) are that
    same block, whichever cap trips; else None. "" marks a report with no recorded provider."""
    if reason not in INFRA_BLOCKS:
        return None
    window = failure_window(runs, claim_id)[:SAME_CAP - 1]
    if not _repeats(window, failure_signature(stage, reason)):
        return None
    return {_reporter(run.get("endReason")) for run in window} | {"" if provider == UNKNOWN else provider}


def infra_stop(stage: str, said: str, providers: set[str], owner_command: Callable[..., str]) -> str:
    """What the owner is told of a part stopped by an infra block: its words, who reported, the way out, each as a
    command from `owner_command`. Only reports all from one non-Claude provider can be cured by switching it off (Claude is
    the only build provider); turning Claude on first makes the step work whatever its state."""
    named = sorted(providers - {""})
    ends = "produced no verdict" if stage == "verify" else "could not run"
    text = f"The latest {stage} attempts {ends}: the session reported an infra block."
    if said:
        text += f" It said: {said}."
    if named:
        text += f" Reported by: {', '.join(named)} (the reporter, not necessarily the cause)."
    if len(named) == 1 and len(providers) == 1 and named != ["claude"]:
        text += (f" To switch provider, run `{owner_command('provider', 'claude', 'on')}` then"
                 f" `{owner_command('provider', named[0], 'off')}`, then try again.")
    return text
