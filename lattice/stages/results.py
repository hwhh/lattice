"""What the controller reads of an agent's result: only the fields it acts on."""

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
import sys
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from lattice.domain.scrub import one_line, scrub, scrub_all
from lattice.domain.summary import summary_of
from lattice.runner.askbranch import AskBranch
from lattice.runner.rundir import without_paths
from lattice.state.park import PUT_BACK, STUCK, TRY_AGAIN
from lattice.state.result_json import MAX_RESULT_BYTES, result_size
from lattice.worker.ladder import TURN_LIMIT, turn_limit_hit
from lattice.worker.profile import RepoProfile

from .anchors import Line, first_anchors, refusal, rejected
from .outcome import Advance, Outcome, Park, Retry


class Question(BaseModel):
    model_config = ConfigDict(strict=True)

    q: str
    options: list[str]
    recommendation: str
    blocking: bool


class Discovery(BaseModel):
    kind: str
    title: str
    done_when: str = ""
    evidence: list[Any] = []


class BuildResult(BaseModel):
    model_config = ConfigDict(strict=True)

    status: Literal["pr-opened", "needs-input", "infra-block", "blocked"]
    head: str | None = Field(None, pattern=r"^[0-9a-f]{40}$")
    questions: list[Question]
    discovered: list[Discovery] = []

    @model_validator(mode="after")
    def _opened(self) -> "BuildResult":
        if self.status == "pr-opened" and self.head is None:
            raise ValueError("a pr-opened result names its head")
        return self


class Evidence(BaseModel):
    model_config = ConfigDict(strict=True)

    criterion: str
    scenario: Literal["ordinary", "adverse", "supplemental"]
    outcome: Literal["pass", "fail", "untested"]
    case: str | None = None
    check: str
    result: str
    command: str | None = None


class Finding(BaseModel):
    model_config = ConfigDict(strict=True)

    severity: Literal["P0", "P1", "P2"]
    claim: str
    evidence: str
    criterion: str | None = None
    quotes: list[str] = []
    lines: list[Line] = []


class Gate(BaseModel):
    model_config = ConfigDict(strict=True)

    exit: int | None
    tree_clean_before: bool
    tree_clean_after: bool


class Test(BaseModel):
    model_config = ConfigDict(strict=True)

    failed_without_fix: bool


class VerifyResult(BaseModel):
    model_config = ConfigDict(strict=True)

    verdict: Literal["verified", "rework", "needs-input", "infra-block", "blocked"]
    head: str | None = Field(None, pattern=r"^[0-9a-f]{40}$")
    gate: Gate
    tier: Literal["T1", "T2"]
    xreview: Literal["not-run", "passed", "failed"]
    tests: list[Test] = []
    evidence: list[Evidence] = []
    findings: list[Finding] = []
    questions: list[Question] = []
    discovered: list[Discovery] = []
    reason: str | None = None

    @property
    def status(self) -> str:
        return self.verdict


def admitted(
    findings: Sequence[Finding], diff: str | None, lines_of: Callable[[str], int | None],
) -> tuple[list[Finding], list[dict]]:
    """The findings that may block, and a rejected record for each dropped one. A P0/P1 finding blocks only when its first four
    anchors (quotes, then lines) check, and is admitted holding only those: each quote inside `diff`, as git prints it or with
    each line's `+`, `-` or space marker taken off (what the verifier reads in the files), and each line within a file at the
    head. `diff` None means there is no diff to quote (a live check): quotes are not asked and lines must hold. P2 findings
    never block and are kept unchecked."""
    texts = [] if diff is None else [diff, "\n".join(row[1:] for row in diff.splitlines())]
    kept, dropped = [], []
    for item in findings:
        if item.severity == "P2":
            kept.append(item)
            continue
        quotes, lines = first_anchors([] if diff is None else item.quotes, item.lines)
        why = refusal(quotes, lines, texts, lines_of)
        if why is None:
            kept.append(item.model_copy(update={"quotes": quotes, "lines": lines}))
        else:
            dropped.append(rejected(item.severity, item.claim, why))
    return kept, dropped


def summarized(result: dict, said: object) -> dict:
    """The result with the agent's summary added when it is clean and leaves the result room under the stored-result cap; else
    the result as it is. A summary is display text and never a reason to refuse, retry or park."""
    summary = summary_of(said)
    if summary is None or result_size({**result, "summary": summary}) > MAX_RESULT_BYTES - 1024:
        return result
    return {**result, "summary": summary}


def routed(record: dict, skill: str, forced: bool) -> dict:
    """The record with the route's skill ({skill, skillForced}) for the trace, unless that alone puts it over the stored-result
    cap: it is display, never a reason to refuse a record that stores without it. It goes on before the optional text (summary,
    prose, rounds), so that text is trimmed first."""
    with_route = {**record, "skill": skill, "skillForced": forced}
    return with_route if result_size(with_route) <= MAX_RESULT_BYTES else record


def _fitted(result: dict, prose: str, rounds: Sequence[dict]) -> dict | None:
    """The result with the prose and rounds if the whole fits under the cap, else with the longest non-empty prose prefix that
    fits (`proseCut`), else None. Cutting a str never splits a UTF-8 sequence."""
    def fits(extra: dict) -> bool:
        return result_size({**result, **extra}) <= MAX_RESULT_BYTES

    whole = {"prose": prose, "rounds": list(rounds)}
    if fits(whole):
        return {**result, **whole}

    def cut(length: int) -> dict:
        return {**whole, "prose": prose[:length], "proseCut": True}

    if not prose or not fits(cut(1)):
        return None
    low, high = 1, len(prose) - 1  # cut(low) fits; no cut longer than high is known not to
    while low < high:
        middle = (low + high + 1) // 2
        low, high = (middle, high) if fits(cut(middle)) else (low, middle - 1)
    return {**result, **cut(low)}


def displayed(result: dict, prose: str, rounds: Sequence[dict]) -> dict:
    """The plan's result with its display record (the planner's prose and the critic's rounds) added, all of it budgeted against
    the whole stored result: the prose is cut first, then the rounds' findings dropped, and if still nothing fits the result as
    it is. The record is display text, never a reason to fail a plan that
    publishes without it. Routing is added only if it fits beside that record. Any `prose`, `rounds` or `proseCut` the planner
    put in the result is dropped, so only this record shows."""
    base = {key: value for key, value in result.items() if key not in ("prose", "rounds", "proseCut")}
    prose, rounds = scrub(prose), scrub_all(rounds)  # before the sizes and cuts below, which a token could straddle
    routing = [one.pop("routing", None) for one in rounds]
    bare = [{**one, "findings": []} for one in rounds]
    fitted = _fitted(base, prose, rounds) or _fitted(base, prose, bare) or base
    if "rounds" not in fitted or not any(routing):
        return fitted
    routed = [{**record, "routing": details} if details else record
              for record, details in zip(fitted["rounds"], routing, strict=True)]
    enriched = {**fitted, "rounds": routed}
    return enriched if result_size(enriched) <= MAX_RESULT_BYTES else fitted


def question(ask: str, *options: str) -> list[dict[str, Any]]:
    """The one question the controller itself asks an owner."""
    return [{"q": ask, "options": list(options), "recommendation": "", "blocking": True}]


def owner_park(code: str, ask: str, record: Mapping[str, Any] | None = None) -> Park:
    """Park with the controller's own one question, and the record kept beside it, if any."""
    return Park(code, f"parked:{code}", question(ask), record=record)


def stuck(why: str, said: str) -> Park:
    """Recovery is spent: this part waits with its work kept, and the rest of its ask runs on. `said` tells the owner what stopped it."""
    return Park(STUCK, f"{STUCK}:{why}", question(said, TRY_AGAIN))


def folder_park(reason: str, folder: str) -> Park:
    """The park of an ask whose local folder cannot be used. Where the folder is goes to the worker's log alone."""
    print(f"error: {one_line(reason, 1000)}", file=sys.stderr, flush=True)
    return owner_park("blocked", f"{one_line(without_paths(reason, [folder]), 300)}. Put that folder right, then answer.")


def on_branch(profile: RepoProfile) -> dict[str, str]:
    """What a delivery to the ask's own branch records beside its head."""
    return {"branch": profile.base_branch, "gate": "none ran"}


def rebuilt(head: str) -> Advance:
    """Back to build: only Lattice's own clone held `head`, and it was lost or damaged."""
    reason = "the commit built before was lost with Lattice's own copy of the repository, not for anything wrong in it: make the change again"
    return Advance("build", f"rework@{head}:{reason}", {"reasons": [reason], "threads": [], "head": head})


Place = tuple[str, str, str]  # a folder's name, the ask's branch there and the commit it holds


def places_of(places: Sequence[Place]) -> str:
    """Where the change is, as a sentence part: one folder says its branch alone, several say each folder's branch and commit."""
    if len(places) == 1:
        return f"on the branch {places[0][1]} in {places[0][0]}"
    return "; ".join(f"on the branch {branch} in {name} at {head}" for name, branch, head in places)


def placed(places: Sequence[Place], said: object) -> str:
    """The agent's summary with where the change is, which the owner must see: a long summary loses its last lines to it, never the outcome first."""
    where = f"**Where:** {places_of(places)}. No gate ran: a separate session checked it."
    lines = said.split("\n") if isinstance(said, str) else []
    while lines and summary_of("\n".join((*lines, where))) is None:
        lines.pop()
    return "\n".join((*lines, where))


BRANCH_GONE = "parked:blocked:branch-gone"  # the reason of the park whose answer can put the ask's branch back


def branch_park(profile: RepoProfile, found: AskBranch) -> Park:
    """The park when the ask's branch in the folder is not where Lattice left it: Lattice moves it only from there."""
    folder, branch = Path(profile.origin).name, profile.base_branch
    if not (found.tip or found.ours):  # every part was marked done by hand, so Lattice delivered none
        return owner_park("blocked", f"{folder} has no branch {branch}, as nothing of this ask was delivered there. "
                          f"Make it at the commit to check (`git branch {branch} <commit>`), then answer.")
    if not found.ours:
        return owner_park("blocked", f"{folder} already has a branch {branch}, which Lattice did not make, so it is left as it is. "
                          f"Rename it (`git branch -m {branch} <another name>`), then answer.")
    if not found.tip:
        return Park("blocked", BRANCH_GONE, question(f"{branch} in {folder} is gone; Lattice left it at {found.ours}. Should Lattice put it back there? To leave it deleted, stop "
                    f"this ask instead. If this is asked again after \"{PUT_BACK}\", Lattice could not: run `git branch -f {branch} {found.ours}` there, then answer.", PUT_BACK))
    return owner_park("blocked", f"{branch} in {folder} is at {found.tip}; Lattice left it at {found.ours} and will not "
                      f"move it from elsewhere. If another check of this ask asked for a fix there, answer that check first, then this one. Otherwise keep what you need of it on another branch, check out another branch where this one is checked out, run `git branch -f {branch} {found.ours}`, then answer.")


def park(result: "BuildResult | VerifyResult") -> Park:
    """Park with the controller's own question first when the result names a blocker or the session asked nothing (its
    ask first so a cut keeps it), then the session's questions."""
    blocker = next((item.title for item in result.discovered if item.kind == "blocker"), None)
    questions = [asked.model_dump() for asked in result.questions]
    if blocker or not questions:
        ask = "How should this change proceed?" + (f" It is blocked: {blocker}" if blocker else "")
        questions = [*question(ask), *questions]
    return Park(result.status, f"parked:{result.status}", questions)


def turn_limit(runs: Sequence[Mapping[str, Any]], claim_id: str, stage: str, limit: int) -> Outcome:
    """A first turn-limit hit at a stage is retried (the next session gets twice the turns); a second one stops the part."""
    before = turn_limit_hit(runs, claim_id, stage)
    if before is None:
        return Retry(f"{TURN_LIMIT}:{limit}")
    hits = f"hit its turn limit twice, at {before} and {limit} turns"
    return stuck(f"{stage} {hits}", f"The {stage} session {hits}, so the work may be too large for one session.")
