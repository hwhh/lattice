"""Decision table for the worker failure ladder: each row is a run history and the decision it must produce."""

from lattice.stages.handoff import last_refusal
from lattice.state.park import PARKS, park_kind
from lattice.state.ownership import LIVE_CHECK_FAILED
from lattice.worker.ladder import (
    BACKSTOP_CAP, OVER_BUDGET, SAME_CAP, UNDECIDED, FailureOutcome, asked_before,
    BUILD_INFRA_BLOCK, VERIFY_INFRA_BLOCK, criteria_signature, failure_outcome, failure_signature, failure_window, infra_question,
    infra_reporters, infra_said, is_replan, signature, spent, stalled_send_back, turn_limit_hit,
)

CLAIM = "claim-now"
GATE = "gate-red:test_login failed"


def history(*runs):
    """Oldest first, then the current claim, all on one issue."""
    rows = [dict(run, id=f"claim-{at}", issueId="issue-1", claimedAt=at) for at, run in enumerate(runs)]
    return [*rows, {"id": CLAIM, "issueId": "issue-1", "claimedAt": len(rows), "stage": "build", "state": "claimed"}]


def retry(reason=GATE, stage="build"):
    return {"stage": stage, "state": "released", "kind": "retry", "endReason": reason}


def rework(claim, *criteria):
    """A verify send-back as the stage stores it: its signature is the criteria texts its blocking findings fail, when it names any."""
    result = {"output": {"findings": [{"claim": claim}]}, **({"signature": criteria_signature(criteria)} if criteria else {})}
    return {"stage": "verify", "state": "completed", "nextStage": "build", "result": result, "endReason": f"rework@abc:{claim}"}


def merge_rework(*reasons, detail=()):
    """A merge send-back as the stage stores it: the signature of pr-ready's reasons, then a check's detail lines after them in `reasons`."""
    return {"stage": "merge", "state": "completed", "nextStage": "build",
            "result": {"reasons": [*reasons, *detail], "signature": criteria_signature(reasons)}, "endReason": f"rework@abc:{reasons[0]}"}


def reworks(rows):
    return sum(run["nextStage"] == "build" for run in failure_window(rows, CLAIM) if run["state"] == "completed")


def repeat_by(rows):
    found = stalled_send_back(rows, CLAIM)
    return None if found is None else [found.previous.signature, found.current.signature]


def alternating(count):
    return [rework(f"c{n}", f"criterion {n % 2}") for n in range(count)]


def stalled_by(rows):
    found = stalled_send_back(rows, CLAIM)
    return None if found is None else found.by


def paused_failure(reason=GATE):
    return {"stage": "build", "state": "released", "kind": "wait", "code": "infra-streak", "endReason": reason}


EXPIRED = {"stage": "build", "state": "expired", "endReason": "Lease expired without a heartbeat"}
REVOKED = {"stage": "build", "state": "revoked", "endReason": "Status changed to backlog"}
QUESTIONS = [{"q": "Which API?"}, {"q": "Which version?"}]
ANSWERED = {"result": {"questions": QUESTIONS, "answers": [{"index": 0, "answer": "use the other API"}]}}
SECOND_ANSWERED = {"result": {"questions": QUESTIONS, "answers": [{"index": 1, "answer": "version two"}]}}
ORACLE_SECOND = {"oracleVerdict": "answered", "result": {"answeredBy": "oracle", **SECOND_ANSWERED["result"]}}
OWNER = {"stage": "build", "state": "released", "kind": "owner", "code": "needs-input", **ANSWERED}
SECOND_OWNER = {**OWNER, **SECOND_ANSWERED}
RUN_CAP_ANSWERED = {**OWNER, "code": "run-cap"}
LEGACY_REWORK_CAP_ANSWERED = {**OWNER, "code": "rework-cap"}
OVER_BUDGET_PARK = {"stage": "verify", "state": "released", "kind": "owner", "code": OVER_BUDGET}
ORACLE_ANSWERED = {
    "stage": "build", "state": "released", "kind": "owner", "code": "needs-input", "oracleVerdict": "answered",
    "result": {"answeredBy": "oracle", "questions": [{"q": "Proceed?"}], "answers": [{"index": 0, "answer": "yes"}]},
}
OWNER_OVERRIDDEN = {
    **ORACLE_ANSWERED,
    "result": {**ORACLE_ANSWERED["result"], "answers": [{"index": 0, "answer": "no"}], "answeredBy": "owner", "overridden": {"answers": [{"index": 0, "answer": "yes"}]}},
}
UNANSWERED = {"stage": "build", "state": "released", "kind": "owner", "code": "needs-input"}
DECIDED = {**ORACLE_ANSWERED, "result": {**ORACLE_ANSWERED["result"], "evidence": [{"index": 0, "cites": ["decide:0123456789ab", "it is settled"]}]}}
UNDECIDED_RETRY = retry(f"{UNDECIDED}: Proceed? (low confidence)")
OWNER_ONLY_PARK = {**OWNER, "endReason": "parked:needs-input:owner-only"}  # answered by the owner since
BUILT = {"stage": "build", "state": "completed", "nextStage": "verify"}
APPROVE_ANSWERED = {**OWNER, "stage": "merge", "code": "approve-merge"}
APPROVE_REDIRECTED = {**APPROVE_ANSWERED, "result": {**ANSWERED["result"], "redirect": "use the other API"}}
PLANNED = {"stage": "plan", "state": "completed", "nextStage": "build"}
REPLANNED = {"stage": "build", "state": "completed", "nextStage": "plan", "result": {"trigger": "replan"}}
OTHER_TOOL = "infra-block@sandbox:test_login failed"
OTHER_KIND = "needs-input:test_login failed"


def question(providers, stage="verify", said="no net"):
    return infra_question(stage, said, providers, lambda *words: " ".join(["lattice", *words]))


def infra(provider, words="", block=VERIFY_INFRA_BLOCK, stage="verify"):
    return retry(block + infra_said(provider, words), stage)


def reported(rows, provider="codex"):
    return infra_reporters(rows, CLAIM, "verify", VERIFY_INFRA_BLOCK, provider)


def spent_by(runs, failure=None):
    end = spent(runs, CLAIM, failure)
    return None if end is None else end.by


def same_failure(reason=GATE):
    return failure_signature("build", reason)


def refused(rules, *diagnostics):
    """A plan retry's reason as the plan stage stores it: plan-check's rule set, then each of its reasons."""
    return "; ".join([f"plan-check: rules [{rules}]", *(f"plan-check: {one}" for one in diagnostics)])


def same_plan_failure(one, other):
    return failure_signature("plan", one) == failure_signature("plan", other)


LONG = "shared-file: one and two both list " + ", ".join(f"src/{n:03}/a-long-module-name.py" for n in range(40)) + " with no dependency path"


ROWS = [
    # Send-backs: the same criteria texts twice in a row stop the loop, whatever the findings' words.
    ("send-backs are counted", lambda: reworks(history(rework("a"), retry(), rework("b"))), 2),
    ("the same criteria twice in a row repeat",
     lambda: len(repeat_by(history(rework("a", "tests pass"), rework("b", "tests pass")))), SAME_CAP),
    ("reworded findings failing the same criteria text repeat",
     lambda: repeat_by(history(rework("a", "x", "y"), rework("b", "y", "x"))) is not None, True),
    ("other criteria texts do not repeat", lambda: repeat_by(history(rework("a", "tests pass"), rework("b", "docs added"))), None),
    ("a plan reusing an id for another text is another signature",
     lambda: repeat_by(history(rework("a", "tests pass"), PLANNED, rework("b", "login works"))), None),
    ("one send-back does not repeat", lambda: repeat_by(history(rework("a", "tests pass"))), None),
    ("a retry between send-backs is no repeat of the send-back",
     lambda: repeat_by(history(rework("a", "tests pass"), rework("b", "tests pass"), retry())), None),
    ("a send-back with no signature (all blockers \"none\", or an older run) keys on its end reason: identical wording repeats",
     lambda: repeat_by(history(rework("a"), rework("a"))) is not None, True),
    ("a send-back with no signature and other findings is no repeat",
     lambda: repeat_by(history(rework("a"), rework("b"))), None),
    ("a recorded signature and an older record are no repeat", lambda: repeat_by(history(rework("a"), rework("a", "tests pass"))), None),
    # A merge send-back records the signature of pr-ready's reasons alone, whole: a diagnostic line the merge stage adds after them is no part of it.
    ("a merge send-back that clears one of two failing checks is no repeat",
     lambda: repeat_by(history(merge_rework("check-run test failure", "check-run lint failure"), merge_rework("check-run test failure"))), None),
    ("checks whose names share a prefix ending in an em dash are not one failure",
     lambda: repeat_by(history(merge_rework("check-run CI — tests failure", "check-run CI — lint failure"), merge_rework("check-run CI — lint failure"))), None),
    ("the same failing set twice repeats, whatever the order or duplicates",
     lambda: repeat_by(history(merge_rework("check-run test failure", "check-run lint failure"),
                               merge_rework("check-run lint failure", "check-run test failure", "check-run lint failure"))) is not None,
     True),
    ("the same reasons repeat whether or not a diagnostic followed them",
     lambda: repeat_by(history(merge_rework("check-run lint failure", detail=["lint: l.py:1 see https://x/1"]), merge_rework("check-run lint failure"))) is not None,
     True),
    # Send-backs reaching the backstop park the build claim after them, alternating or not.
    ("alternating send-backs below the backstop do not park", lambda: stalled_by(history(*alternating(BACKSTOP_CAP - 1))), None),
    ("send-backs that only merge another part's delivery are no failures", lambda: stalled_by(history(*[
        {**rework(f"integrate {n}"), "result": {"head": "a", "integrate": f"{n}"}} for n in range(BACKSTOP_CAP)])), None),
    ("alternating send-backs at the backstop park", lambda: stalled_by(history(*alternating(BACKSTOP_CAP))), "backstop"),
    ("the same send-back twice parks as the same failure", lambda: stalled_by(history(rework("a", "x"), rework("b", "x"))), "same"),
    ("verify and merge send-backs taking turns count toward the backstop",
     lambda: stalled_by(history(*[rework(f"c{n}", f"criterion {n}") if n % 2 else merge_rework(f"check-run c{n} failure")
                                  for n in range(BACKSTOP_CAP)])), "backstop"),
    ("a retry after send-backs is left to the failure path", lambda: stalled_by(history(*alternating(BACKSTOP_CAP), retry())), None),
    # An interrupted run (the host slept past the lease, or the queue took the claim back) says nothing about the work.
    ("interrupted runs between two different send-backs do not park",
     lambda: [stalled_by(history(rework("ci is red"), *[run] * 34, rework("a real defect"))) for run in (EXPIRED, REVOKED)], [None] * 2),
    ("interrupted runs do not hide the same send-back twice",
     lambda: stalled_by(history(rework("a", "x"), *[EXPIRED] * BACKSTOP_CAP, rework("b", "x"))), "same"),
    ("interrupted runs do not spend a later failure's window",
     lambda: spent_by(history(*[EXPIRED] * BACKSTOP_CAP), same_failure()), None),
    # Run cap: the backstop spends the window on any mix of failures.
    ("backstop at the run cap",
     lambda: spent_by(history(*[retry(f"gate-red:{n}") for n in range(BACKSTOP_CAP - 1)])), "backstop"),
    ("one short of the backstop",
     lambda: spent_by(history(*[retry(f"gate-red:{n}") for n in range(BACKSTOP_CAP - 2)])), None),
    # The same failure three times.
    ("same failure twice in a row",
     lambda: spent_by(history(*[retry()] * (SAME_CAP - 1)), same_failure()), "same"),
    ("one failure is not spent", lambda: spent_by(history(*[retry()] * (SAME_CAP - 2)), same_failure()), None),
    ("a different third failure is not spent",
     lambda: spent_by(history(*[retry()] * (SAME_CAP - 1)), same_failure("gate-red:other")), None),
    ("the same kind and finding from another tool is the same failure",
     lambda: spent_by(history(retry(OTHER_TOOL), retry(OTHER_TOOL.replace("sandbox", "browser"))),
                      same_failure(OTHER_TOOL)), "same"),
    ("a paused failure counts as a retry",
     lambda: spent_by(history(retry(), paused_failure()), same_failure()), "same"),
    # Audit case: two failures of different kinds with the same reason text.
    ("different kinds with the same finding differ", lambda: same_failure(GATE) == same_failure(OTHER_KIND), False),
    ("different kinds as recorded runs differ", lambda: signature(retry(GATE)) == signature(retry(OTHER_KIND)), False),
    # A merge's landing mark outlives its retry: it says nothing of how the merge failed.
    ("a marked merge retry is the failure its reason names",
     lambda: signature({**retry(GATE, "merge"), "code": "landing"}) == failure_signature("merge", GATE), True),
    ("marked merge retries with different reasons differ",
     lambda: signature({**retry(GATE, "merge"), "code": "landing"}) == signature({**retry(OTHER_KIND, "merge"), "code": "landing"}), False),
    ("different kinds never spend the same-failure cap",
     lambda: spent_by(history(retry(GATE), retry(GATE)), same_failure(OTHER_KIND)), None),
    # Window reset: only the owner's answer to a park that asks for one starts a new window; a plan never does; a re-plan of the ticket ends it too.
    ("an answered needs-input park resets the window", lambda: failure_window(history(retry(), retry(), OWNER), CLAIM), []),
    ("an owner answer to the second question alone resets the window",
     lambda: failure_window(history(retry(), retry(), SECOND_OWNER), CLAIM), []),
    ("an oracle answer to the second question alone does not reset the window",
     lambda: len(failure_window(history(retry(), retry(), {**SECOND_OWNER, **ORACLE_SECOND}), CLAIM)), 2),
    ("an answered park of the stored code run-cap (no longer emitted) resets the window", lambda: failure_window(history(retry(), retry(), RUN_CAP_ANSWERED), CLAIM), []),
    ("an answered legacy rework-cap park resets the window", lambda: failure_window(history(retry(), LEGACY_REWORK_CAP_ANSWERED), CLAIM), []),
    ("a stored rework-cap code has no row, so it lists as an owner park to answer",
     lambda: ("rework-cap" in PARKS, park_kind("rework-cap").cls, park_kind("rework-cap").remedy), (False, "owner", "Answer")),
    ("an unanswered park does not reset", lambda: len(failure_window(history(retry(), UNANSWERED, retry()), CLAIM)), 2),
    ("a redirect resets the window whatever the park: a redirected approve-merge park does, an answered one does not",
     lambda: [len(failure_window(history(retry(), retry(), park), CLAIM)) for park in (APPROVE_REDIRECTED, APPROVE_ANSWERED)], [0, 2]),
    ("a completed plan does not reset the window", lambda: spent_by(history(retry(), PLANNED, retry()), same_failure()), "same"),
    ("six mixed failures spanning a plan hit the backstop",
     lambda: spent_by(history(*[retry(f"gate-red:{n}") for n in range(3)], PLANNED, *[retry(f"gate-red:{n}") for n in range(3, BACKSTOP_CAP - 1)])), "backstop"),
    # k4: a re-plan ends the window, so the failures before it do not spend the planner's retries.
    ("a re-plan ends the window", lambda: [item["stage"] for item in failure_window(history(retry(), retry(), REPLANNED, retry("plan-check: rules [x]", "plan")), CLAIM)], ["plan"]),
    ("failures before a re-plan spend none of the planner's retries",
     lambda: spent_by(history(*[retry(f"gate-red:{n}") for n in range(BACKSTOP_CAP - 1)], REPLANNED), failure_signature("plan", "plan-check: rules [x]")), None),
    ("the planner's retries after a re-plan still count",
     lambda: spent_by(history(REPLANNED, *[retry("plan-check: rules [x]", "plan")]), failure_signature("plan", "plan-check: rules [x]")), "same"),
    # A build to plan is a re-plan unless it is the intake's own hand-over; an old one may hold no usable result.
    ("an intake hand-over is no re-plan", lambda: is_replan({**REPLANNED, "result": {"trigger": "intake"}}), False),
    ("a build to plan with no usable result is a re-plan", lambda: [is_replan({**REPLANNED, "result": result}) for result in (None, "x", [])], [True] * 3),
    ("only a completed build to plan is a re-plan", lambda: [is_replan(run) for run in (PLANNED, {**REPLANNED, "state": "released"}, {**REPLANNED, "stage": "verify"})], [False] * 3),
    # k5: expired and revoked runs are no failures, so six of them leave the first turn-limit stop a retry.
    ("six expired builds leave no failure", lambda: (spent_by(history(*[EXPIRED] * 6)), turn_limit_hit(history(*[EXPIRED] * 6), CLAIM, "build")), (None, None)),
    ("reset clears reworks", lambda: reworks(history(rework("a"), rework("b"), OWNER, rework("c"))), 1),
    ("an over-budget park preserves reworks and does not count as a failure",
     lambda: [item["stage"] for item in failure_window(history(rework("a"), OVER_BUDGET_PARK, rework("b")), CLAIM)], ["verify", "verify"]),
    ("an over-budget park preserves verify turn-limit history",
     lambda: turn_limit_hit(history(retry("turn-limit:50", "verify"), OVER_BUDGET_PARK), CLAIM, "verify"), 50),
    ("a redirect, recorded at stage plan, ends the turn-limit window of a build",
     lambda: turn_limit_hit(history(retry("turn-limit:50"), {**OWNER, "stage": "plan", "code": "redirected", "result": {"redirect": "again"}}), CLAIM, "build"), None),
    ("a failed live check that filed its repair ends the turn-limit window",
     lambda: turn_limit_hit(history(retry("turn-limit:50", "verify"), {**OWNER, "stage": "verify", "kind": "blocked", "code": None, "endReason": LIVE_CHECK_FAILED}), CLAIM, "verify"), None),
    ("decide() oracle answer never resets reworks",
     lambda: reworks(history(rework("a"), rework("b"), ORACLE_ANSWERED, rework("c"))), 3),
    ("decide() oracle answer never resets same-failure cap",
     lambda: spent_by(history(retry(), ORACLE_ANSWERED, retry()), same_failure()), "same"),
    ("decide() oracle answer preserves turn-limit doubling",
     lambda: turn_limit_hit(history(retry("turn-limit:50"), ORACLE_ANSWERED), CLAIM, "build"), 50),
    ("human override of decide() answer resets reworks",
     lambda: reworks(history(rework("a"), rework("b"), OWNER_OVERRIDDEN, rework("c"))), 1),
    # A second question at the stage is not decided again, whatever became of the first, until the stage completes.
    ("a decided park at the stage is a question asked", lambda: asked_before(history(DECIDED), CLAIM, "build"), True),
    ("an undecided question is a question asked", lambda: asked_before(history(UNDECIDED_RETRY), CLAIM, "build"), True),
    ("an owner-only park is a question asked, answered by the owner or not", lambda: asked_before(history(OWNER_ONLY_PARK, retry()), CLAIM, "build"), True),
    ("a question at another stage is not asked here", lambda: asked_before(history(DECIDED), CLAIM, "verify"), False),
    ("a completed stage ends the questions before it", lambda: asked_before(history(DECIDED, BUILT), CLAIM, "build"), False),
    ("an owner's own answer to an ordinary park asks nothing", lambda: asked_before(history(OWNER, retry()), CLAIM, "build"), False),
    # A retried session is told the last refusal: only a retry at the same stage, immediately before this claim.
    ("a retry before this claim is told", lambda: last_refusal(history(retry()), CLAIM), GATE),
    ("a first attempt is told nothing", lambda: last_refusal(history(), CLAIM), None),
    ("a completed run is told nothing", lambda: last_refusal(history(PLANNED), CLAIM), None),
    ("an owner park is told nothing", lambda: last_refusal(history(OWNER), CLAIM), None),
    ("a usage hold is told nothing", lambda: last_refusal(history(dict(retry(), kind="usage")), CLAIM), None),
    ("a retry at another stage is told nothing", lambda: last_refusal(history(retry(stage="verify")), CLAIM), None),
    ("only the run just before is told", lambda: last_refusal(history(retry(), PLANNED), CLAIM), None),
    ("a retry before a usage hold is still told",
     lambda: last_refusal(history(retry(), dict(retry(), kind="usage")), CLAIM), GATE),
    ("a retry before an expired run is still told", lambda: last_refusal(history(retry(), EXPIRED), CLAIM), GATE),
    # An infra-block report's provider and words are not part of its identity; other reasons that hold the same text are.
    ("infra-block provider and words in other wording are one failure",
     lambda: spent_by(history(infra("codex", "a"), infra("claude", "b")), failure_signature("verify", VERIFY_INFRA_BLOCK)), "same"),
    ("infra-block history without a provider or words is the same failure",
     lambda: spent_by(history(retry(BUILD_INFRA_BLOCK), infra("claude", "x", BUILD_INFRA_BLOCK, "build")),
                      failure_signature("build", BUILD_INFRA_BLOCK)), "same"),
    ("other reasons holding the said text differ",
     lambda: signature(retry("verify changed the tree: a" + infra_said("claude", "x")))
     == signature(retry("verify changed the tree: b" + infra_said("claude", "x"))), False),
    # A plan-check refusal is the rules it names, whatever chunks and files its reasons quote; a reason without them keeps its text.
    ("plan-check refusals for one rule on other files are one failure",
     lambda: same_plan_failure(refused("shared-file", "shared-file: one and two both list a.py with no dependency path"),
                               refused("shared-file", "shared-file: api and page both list b.py, c.py with no dependency path")), True),
    ("plan-check refusals for other rules differ",
     lambda: same_plan_failure(refused("shared-file", "shared-file: x"), refused("version", "version: 2 is not supported, expected 1")), False),
    ("a second rule past the reason's clip still differs",
     lambda: same_plan_failure(refused("shared-file,unused-criterion", LONG, "unused-criterion: k9 is used by no chunk")[:1000],
                               refused("shared-file", LONG)[:1000]), False),
    ("a reason without the rules keys on its text, whatever rule it quotes",
     lambda: same_plan_failure("plan-check: version: 2 is not supported; plan-check: shared-file: x",
                               "plan-check: version: 3 is not supported; plan-check: shared-file: x"), False),
    ("plan-check exiting with another status differs",
     lambda: same_plan_failure("plan-check: plan-check exited 2", "plan-check: plan-check exited 3"), False),
    # The park's reporters are the providers the window's retry reasons and the current failure recorded, "" for one unrecorded.
    ("the window's and the current failure's providers are the reporters",
     lambda: reported(history(infra("codex"), infra("codex", "words"))), {"codex"}),
    ("a window with another provider names both",
     lambda: reported(history(infra("claude"))), {"codex", "claude"}),
    ("an older reason without a provider is unknown",
     lambda: reported(history(retry(VERIFY_INFRA_BLOCK + "; the session said: x", "verify"))), {"", "codex"}),
    ("free text holding another provider's said marker is not a recorded report",
     lambda: reported(history(retry(VERIFY_INFRA_BLOCK + "; the session said: x; the codex session said: y", "verify")), "claude"),
     {"", "claude"}),
    ("a current failure of unknown provider is unknown",
     lambda: reported(history(infra("codex")), "unknown"), {"", "codex"}),
    ("an infra block after another failure is no streak", lambda: reported(history(infra("codex"), retry())), None),
    ("an unrelated failure in the window is no streak", lambda: reported(history(infra("codex"), retry(GATE, "verify"))), None),
    ("a reason that is no infra block has no reporters",
     lambda: infra_reporters(history(infra("codex"), infra("codex")), CLAIM, "verify", GATE, "codex"), None),
    # The backstop trips on six failures; two unrelated ones before an infra streak still earn the infra question.
    ("a backstop over an infra streak is a backstop with reporters",
     lambda: (spent_by(history(retry(), retry(OTHER_KIND, "verify"), retry(GATE, "verify"), retry(OTHER_TOOL), infra("codex"), infra("codex")),
                       failure_signature("verify", VERIFY_INFRA_BLOCK)),
              reported(history(retry(), retry(OTHER_KIND, "verify"), retry(GATE, "verify"), retry(OTHER_TOOL), infra("codex"), infra("codex")))),
     ("backstop", {"codex"})),
    # The park's question offers the provider switch only when every report came from one non-Claude provider.
    ("one Codex reporter may be switched off",
     lambda: "To switch provider, run `lattice provider claude on` then `lattice provider codex off`, then follow up to try again."
     in question({"codex"})["q"], True),
    ("a Claude reporter is not offered a switch", lambda: "switch" in question({"claude"})["q"], False),
    ("two providers are not offered a switch", lambda: "switch" in question({"claude", "codex"})["q"], False),
    ("an unknown reporter is not offered a switch", lambda: "switch" in question({"codex", ""})["q"], False),
    ("the question names the words and the stage",
     lambda: [part in question({"claude"}, stage="build")["q"] for part in ("build attempts could not run", "It said: no net")], [True] * 2),
    ("the question offers no dismiss command", lambda: "dismiss" in question({"claude"})["q"], False),
    # Infrastructure streak: the failure that trips the breaker pauses instead of parking.
    ("streak below the breaker retries", lambda: failure_outcome(False, 0), FailureOutcome(False, False, 1)),
    ("spent window below the breaker parks", lambda: failure_outcome(True, 0), FailureOutcome(True, False, 1)),
    ("the tripping failure pauses, never parks", lambda: failure_outcome(True, 2), FailureOutcome(False, True, 3)),
    ("past the breaker a spent window parks and pauses", lambda: failure_outcome(True, 3), FailureOutcome(True, True, 4)),
    ("past the breaker an unspent window pauses", lambda: failure_outcome(False, 5), FailureOutcome(False, True, 6)),
]


if __name__ == "__main__":
    for label, decide, expected in ROWS:
        actual = decide()
        assert actual == expected, f"{label}: expected {expected!r}, got {actual!r}"
    print(f"ladder decisions: {len(ROWS)} rows")
