"""Validate stored parked questions and apply owner answers under the writer lock."""

import json
from datetime import datetime
import re
from typing import NamedTuple, NotRequired, TypedDict

from lattice.domain.scrub import scrub_all

from .errors import DomainError, conflict, invalid_field, invalid_request
from .events import QUEUE_TOPIC, emit, iso_timestamp
from .issues import insert_issue, update_issue_in_transaction
from .queue import DispatchConfig, QueueScope, assert_live, find_scoped_claim
from .result_json import MAX_RESULT_BYTES, iter_result_json
from .rows import get_issue
from .workflow import LIVE_CHECK_FAILED, Context, return_to_todo, write

_TRIM = (
    "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005"
    "\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
)
_DATETIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]+)?)?Z")

_EDIT_DESCRIPTION = "Edit description"
ANSWER = "Answer"
PARK_INPUT_ACTIONS = {_EDIT_DESCRIPTION, ANSWER}

_STUCK_AGAIN = "Sending it back would stop it again."
PARK_RECURRING_HINTS = {
    "already-published": f"Its plan was already published. {_STUCK_AGAIN}",
    "depth-cap": f"Its plan is as deep as plans may go. {_STUCK_AGAIN}",
}
FIX_FORWARD, REVERT = "fix forward", "revert"  # its options
CLOSED = "closed"  # the release that closes an ask as failed: it never waits for an owner
PREVERIFY_CI = "preverify-ci"
PREVERIFY_HEAD = "preverify-head"
PREVERIFY_WAITS = frozenset((PREVERIFY_CI, PREVERIFY_HEAD))
HEAD_CONVERGENCE_SECONDS = 120  # two intervals of the worker's existing 60-second park probe
ANSWER_CHARS = 2000  # an owner answer's length, and a redirect's


class PublishedPush(TypedDict):
    predecessor: str
    login: str
    pushedAt: int
    deadline: int


class PreverifyReceipt(TypedDict):
    issue: str
    assignment: int
    origin: str
    handoff: str
    pr: int
    head: str
    base: str
    push: NotRequired[PublishedPush]
    observedHead: NotRequired[str]


class ParkKind(NamedTuple):
    cls: str  # "owner": a person must act. "cause-clears": the cause may clear on its own, and the worker's probe requeues it when it has.
    label: str
    remedy: str
    priority: str  # "P0" needs the owner, "P1" stopped, "P3" waiting: its cause clears by itself


# The facts a `prerequisites` park names (`lattice.stages.prerequisites` reads and words them), each whether clearing it needs the owner:
# a fact that waits on CI by itself does not. A fact the read could not decide is stored with `UNKNOWN` after its name: a refused read does
# not clear by itself, so it is the owner's whatever the fact is. A fact whose run finished and is not green is stored with `FAILED`: the
# owner re-runs it or lands the fix, so it is told. The probe re-reads every kind, and clears each only on present.
PREREQUISITES = "parked:prerequisites:"
UNKNOWN = "?"
FAILED = "!"
NEEDS_OWNER = {"ruleset": True, "main-green": False, "workflow-push": True}


def prerequisite_facts(reason: str) -> list[tuple[str, str]] | None:
    """The (name, mark) pairs a `prerequisites` park's reason lists (the mark is `UNKNOWN`, `FAILED` or empty), or None when it lists none or any that is not a fact."""
    items = reason.removeprefix(PREREQUISITES).split(",") if reason.startswith(PREREQUISITES) else []
    facts = [(item.removesuffix(UNKNOWN).removesuffix(FAILED), item[-1] if item.endswith((UNKNOWN, FAILED)) else "") for item in items]
    return facts if facts and all(name in NEEDS_OWNER for name, _ in facts) else None


def prerequisite_names(reason: str) -> list[str] | None:
    """The fact names a `prerequisites` park's reason lists, or None when it lists none or any that is not a fact."""
    facts = prerequisite_facts(reason)
    return None if facts is None else [name for name, _ in facts]


PARKS = {
    "needs-input": ParkKind("owner", "agent has a question", ANSWER, "P1"),
    "blocked": ParkKind("owner", "blocked with no evidenced prerequisite", ANSWER, "P1"),
    "over-budget": ParkKind("owner", "ask is over its token budget", ANSWER, "P1"),
    CLOSED: ParkKind("closed", "closed as failed", "Follow up", "P1"),
    "pr-identity": ParkKind("owner", "PR does not match its branch", "Review PR", "P0"),
    "pr-closed": ParkKind("owner", "PR was closed", "Review PR", "P0"),
    "head-moved": ParkKind("owner", "PR head moved during merge", "Review PR", "P0"),
    "merged-unverified": ParkKind("owner", "PR was merged at a head that was not verified", "Review PR", "P0"),
    "not-ready": ParkKind("owner", "pr-ready does not clear the PR", "Review PR", "P0"),
    "approve-merge": ParkKind("owner", "Approve merge", "Review PR", "P0"),
    PREVERIFY_CI: ParkKind("cause-clears", "Waiting for CI before verification", "Check CI", "P3"),
    PREVERIFY_HEAD: ParkKind("cause-clears", "Waiting for GitHub to report the published head", "Review PR", "P3"),
    "full-ci-not-green": ParkKind("cause-clears", "CI is not green", "Check CI", "P3"),
    "prerequisites": ParkKind("cause-clears", "Repo prerequisites missing", "Fix the prerequisites listed", "P0"),  # P0 unless `park_priority` reads every fact as waiting on CI
}
# A code stored before this table (`stale-base`, `planning-blocked:critic`): no label, so the board shows the stored reason.
_STORED = ParkKind("owner", "", ANSWER, "P0")


def park_kind(code: str | None) -> ParkKind:
    return PARKS.get(code, _STORED)


def park_priority(code: str | None, stage: str | None, reason: str | None = None) -> str:
    """P0, P1 or P3: a park with no row is P0, a blocked merge is a merge-gate park, and `prerequisites` is P3 only when every fact its
    `reason` names is missing, not unknown or failed, and clears without the owner."""
    if code == "blocked" and stage == "merge":
        return "P0"
    if code == "prerequisites":
        facts = prerequisite_facts(reason or "")
        return "P3" if facts and not any(mark or NEEDS_OWNER[name] for name, mark in facts) else "P0"
    return park_kind(code).priority


def tabled(code: str) -> str:
    """The code, or a programming error: every code the worker emits has a row in PARKS."""
    if code not in PARKS:
        raise LookupError(f"park code {code!r} has no row in PARKS")
    return code


def park_remedy(code: str | None, record: dict | None) -> tuple[str | None, str, str | None]:
    """Return the cause label, owner action, and first relevant unanswered question."""
    kind = park_kind(code)
    label = kind.label or None
    if record is not None and "answers" not in record:
        questions = record["questions"]
        question = next((item for item in questions if item["blocking"]), questions[0])
        return label, ANSWER, question["q"]
    return label, kind.remedy, None


def _field(path: str, problem: str) -> DomainError:
    return invalid_field("parked answer", path or "request", problem)


def _fields(value: object, required: set[str], optional: tuple[str, ...] = (), path: str = "") -> dict:
    if not isinstance(value, dict):
        raise _field(path, "must be an object")
    missing = sorted(required - value.keys())
    if missing:
        raise _field(f"{path}.{missing[0]}" if path else missing[0], "is required")
    if value.keys() - required - set(optional):  # the unknown key is the sender's text: name its object
        raise _field(path, "has an unknown field")
    return value


def _text(value: object, limit: int, *, trim: bool = True, empty: bool = False, path: str = "") -> str:
    if isinstance(value, str):
        clean = value.strip(_TRIM) if trim else value
        if (clean or empty) and len(clean) <= limit:
            return clean
    raise _field(path, f"must be {'at most' if empty else 'one to'} {limit} characters")


def _items(value: object, minimum: int, maximum: int, path: str = "") -> list:
    if not isinstance(value, list) or not minimum <= len(value) <= maximum:
        raise _field(path, f"must hold {minimum} to {maximum} items")
    return value


def _index(value: object, path: str = "") -> int:
    if type(value) not in (int, float) or not 0 <= value <= 4 or value % 1:  # ty: ignore[unsupported-operator]
        raise _field(path, "must be an integer from 0 to 4")
    return int(value)  # ty: ignore[invalid-argument-type]


def _answers(value: object, path: str = "answers") -> list[dict]:
    answers = []
    for at, item in enumerate(_items(value, 1, 5, path)):
        row = _fields(item, {"index", "answer"}, path=f"{path}.{at}")
        index = _index(row["index"], f"{path}.{at}.index")
        if any(index == answer["index"] for answer in answers):
            raise _field(f"{path}.{at}.index", "must be unique")
        answers.append({"index": index, "answer": _text(row["answer"], ANSWER_CHARS, path=f"{path}.{at}.answer")})
    return answers


def owner_answer_input(value: object) -> tuple[str, list[dict]]:
    fields = _fields(value, {"claimId", "answers"})
    claim_id = _text(fields["claimId"], 64, trim=False, path="claimId")
    if any(0xD800 <= ord(character) <= 0xDFFF for character in claim_id):
        raise _field("claimId", "must not hold a lone surrogate")
    return claim_id, sorted(_answers(fields["answers"]), key=lambda answer: answer["index"])


def _question(value: object) -> dict:
    fields = _fields(value, {"q", "options", "recommendation", "blocking"})
    if type(fields["blocking"]) is not bool:
        raise invalid_request("Invalid parked question blocking flag")
    return {
        "q": _text(fields["q"], 4000),
        "options": [_text(item, 300) for item in _items(fields["options"], 0, 3)],
        "recommendation": _text(fields["recommendation"], 300, empty=True),
        "blocking": fields["blocking"],
    }


def _timestamp(value: object) -> str:
    if not isinstance(value, str) or not _DATETIME.fullmatch(value):
        raise invalid_request("Invalid parked answer timestamp")
    datetime.fromisoformat(value)
    return value


def _evidence(value: object) -> list[dict]:
    evidence = []
    for item in _items(value, 0, 5):
        row = _fields(item, {"index", "cites"})
        evidence.append({"index": _index(row["index"]), "cites": [_text(cite, 500) for cite in _items(row["cites"], 1, 5)]})
    return evidence


def _result_text(record: dict, message: str) -> str:
    stored = "".join(iter_result_json(record))
    if len(stored.encode("utf-8")) > MAX_RESULT_BYTES:
        raise invalid_request(message)
    return stored


def _reject_constant(_: str) -> None:
    raise ValueError("Invalid JSON constant")


def _object(value: object) -> dict:
    """Opaque here: the plan stage reads a kept candidate (`resume`), fix forward the admitted `findings`."""
    if not isinstance(value, dict):
        raise ValueError("not an object")
    return value


def _answerer(value: object) -> str:
    if not isinstance(value, str) or value not in ("owner", "oracle"):
        raise ValueError("not an answerer")
    return value


def _overridden(value: object) -> dict:
    previous = _fields(value, {"answers", "evidence", "answeredAt"})
    return {"answers": _answers(previous["answers"]), "evidence": _evidence(previous["evidence"]), "answeredAt": _timestamp(previous["answeredAt"])}


# Each optional field of a park record, in its stored order, and how it is read. `redirect` is the owner's direction that sent
# the issue back to planning.
_RECORD_FIELDS = {
    "blocked": lambda value: value, "resume": _object, "findings": _object, "redirect": lambda value: _text(value, ANSWER_CHARS),
    "answers": _answers, "answeredAt": _timestamp, "answeredBy": _answerer, "evidence": _evidence, "overridden": _overridden,
}


def parse_park_record(stored: str | None) -> dict | None:
    if not isinstance(stored, str) or len(stored.encode("utf-8")) > MAX_RESULT_BYTES:
        return None
    try:
        row = _fields(json.loads(stored, parse_constant=_reject_constant), {"questions"}, tuple(_RECORD_FIELDS))
        record: dict = {"questions": [_question(item) for item in _items(row["questions"], 1, 5)]}
        record |= {key: read(row[key]) for key, read in _RECORD_FIELDS.items() if key in row}
        _result_text(record, "The parked record is too large to store")
        return record
    except (DomainError, ValueError, RecursionError):
        return None


def current_park(ctx: Context, issue: dict) -> dict:
    if issue["status"] != "backlog":
        return {}
    row = ctx.db.execute(
        """SELECT id, stage, kind, end_reason, state, code FROM claims WHERE issue_id = ?
           ORDER BY claimed_at DESC, rowid DESC LIMIT 1""", (issue["id"],),
    ).fetchone()
    if row is None or (row[2], row[4]) != ("owner", "released") or row[5] == CLOSED:  # a closure is an outcome, never a park
        return {}
    return {"parkStage": row[1], "parkReason": row[3], "parkClaimId": row[0]}


def requeue_cleared(ctx: Context, ref: str, claim_id: str) -> bool:
    """Return a parked issue to Todo only while it is still parked under the claim the caller observed and that park holds no
    answer; False when it was answered (and later put back in backlog) or re-parked meanwhile. No answer is stored: the park
    keeps its question. A park record that cannot be parsed holds no answer."""
    def apply(tx: Context) -> bool:
        issue = get_issue(tx.db, ref)
        if current_park(tx, issue).get("parkClaimId") != claim_id:
            return False
        result = tx.db.execute("SELECT result FROM claims WHERE id = ?", (claim_id,)).fetchone()[0]
        return "answers" not in (parse_park_record(result) or {}) and return_to_todo(tx, issue["id"], previous="backlog")

    return write(ctx, apply)


def convergence_admission(
    ctx: Context, config: DispatchConfig, scope: QueueScope, token: str, wait: str,
    receipt: PreverifyReceipt, gate: str, record: bool,
) -> bool | None:
    """Check or record the latest head wait's admission under the live verify lease. None means the wait is invalid."""
    def apply(tx: Context) -> bool | None:
        claim, _ = find_scoped_claim(tx, config, scope, receipt["issue"], token)
        assert_live(tx, claim)
        push = receipt.get("push")
        if claim["stage"] != "verify" or push is None:
            return None
        row = tx.db.execute(
            """SELECT id, code, result FROM claims WHERE issue_id = ?
               AND (state = 'completed' OR (state = 'released' AND kind = 'owner'))
               ORDER BY claimed_at DESC, rowid DESC LIMIT 1""",
            (receipt["issue"],),
        ).fetchone()
        if row is None or tuple(row[:2]) != (wait, PREVERIFY_HEAD) or not row[2]:
            return None
        try:
            stored = json.loads(row[2])
        except (ValueError, RecursionError):
            return None
        if not isinstance(stored, dict):
            return None
        marked = "admission" in stored
        marker = stored.pop("admission", None)
        expected = {**receipt, "observedHead": push["predecessor"]}
        if json.dumps(stored, sort_keys=True) != json.dumps(expected, sort_keys=True):
            return None
        if marked:
            if (not isinstance(marker, dict) or marker.keys() != {"wait", "gate", "at"} or marker["wait"] != wait
                or not isinstance(marker["gate"], str) or type(marker["at"]) is not int or not push["pushedAt"] <= marker["at"] < push["deadline"]):
                return None
            if marker["gate"] == gate:
                return True
        now = int(tx.now().timestamp())
        if not record or not push["pushedAt"] <= now < push["deadline"]:
            return False
        stored["admission"] = {"wait": wait, "gate": gate, "at": now}
        tx.db.execute("UPDATE claims SET result = ? WHERE id = ?", (json.dumps(stored), wait))
        return True

    return write(ctx, apply)


def _overlay(base: list[dict], given: list[dict]) -> list[dict]:
    answers = {answer["index"]: answer for answer in (*base, *given)}
    return [answers[index] for index in sorted(answers)]


def _fix_forward(tx: Context, issue: dict, record: dict, claim_id: str) -> str:
    """File the one `change` that covers a failed live check's admitted findings, as `lattice change` files one, linked to the
    park so that its merge runs the live check again (`lattice.state.settlement`); its identifier. A park stored before its
    findings were gives its question."""
    identifier = issue["identifier"]
    found = record.get("findings")
    listed = "\n".join(f"{number}) {text}" for number, text in enumerate(found["listed"], 1)) if found else record["questions"][0]["q"]
    omitted = f"\n\n{found['omitted']} more finding(s) did not fit here: read them on {identifier}'s live check." if found and found["omitted"] else ""
    text = f"Fix forward {identifier}: its live check found defects\n\n{listed}{omitted}"
    filed = insert_issue(tx, {"projectId": issue["projectId"], "title": scrub_all(text.splitlines()[0]),
                              "description": scrub_all(text), "stage": "plan", "status": "todo"})
    tx.db.execute(
        """INSERT INTO discovery_reports
           (source_claim_id, ordinal, source_issue_id, source_identifier, target_issue_id, target_identifier,
            kind, created, evidence, file_keys) VALUES (?, 0, ?, ?, ?, ?, 'follow-up', 1, '[]', '[]')""",
        (claim_id, issue["id"], identifier, filed["id"], filed["identifier"]),
    )
    return filed["identifier"]


def _answer(tx: Context, ref: str, claim_id: str, given: list[dict]) -> tuple[dict, bool]:
    """The response, and whether this transaction moved the issue from backlog to Todo. Choosing fix forward on a failed live
    check files its covering change and leaves the issue parked until that change lands."""
    db = tx.db
    issue = get_issue(db, ref)
    issue_id = issue["id"]
    claim = db.execute("SELECT issue_id, result, state, kind, end_reason FROM claims WHERE id = ?", (claim_id,)).fetchone()
    if claim is None or claim[0] != issue_id:
        raise conflict("stale_run", "That run does not belong to this issue")
    record = parse_park_record(claim[1]) if (claim[2], claim[3]) == ("released", "owner") else None
    if record is None:
        raise conflict("not_needs_input", "That run did not park with questions")
    if any(answer["index"] >= len(record["questions"]) for answer in given):
        raise _field("answers", "holds an index beyond the number of questions")
    parked_here = current_park(tx, issue).get("parkClaimId") == claim_id
    now = iso_timestamp(tx.now())
    if "answers" in record:
        stored = _overlay([], record["answers"])
        overridden = record.get("overridden")
        if stored == given or overridden and stored == _overlay(overridden["answers"], given):
            return {"replayed": True, "issue": issue}, False
        if record.get("answeredBy") != "oracle" or overridden or not record.get("answeredAt"):
            raise conflict("already_answered", "Those questions were already answered differently")
        merged = _overlay(stored, given)
        if merged == stored:
            return {"replayed": True, "issue": issue}, False
        record["overridden"] = {
            "answers": record["answers"], "evidence": record.pop("evidence", []), "answeredAt": record["answeredAt"],
        }
        record.update(answers=merged, answeredAt=now, answeredBy="owner")
    else:
        if not parked_here:
            raise conflict("stale_run", "This issue is no longer parked by that run")
        record.update(answers=given, answeredAt=now)
    try:
        payload = _result_text(record, "Invalid parked answer field: answers is too large to store; shorten the answers")
    except DomainError:
        if "resume" not in record:
            raise
        payload = _result_text({key: value for key, value in record.items() if key != "resume"},  # answers win over the kept candidate
                               "Invalid parked answer field: answers is too large to store; shorten the answers")
    db.execute("UPDATE claims SET result = ? WHERE id = ?", (payload, claim_id))
    fixed = parked_here and claim[4] == LIVE_CHECK_FAILED and any(answer["answer"].casefold() == FIX_FORWARD for answer in given)
    filed = {"filed": _fix_forward(tx, issue, record, claim_id)} if fixed else {}
    requeued = parked_here and not fixed and return_to_todo(tx, issue_id, previous="backlog")
    emit(tx, QUEUE_TOPIC, issue_id, "job.answered", {
        "issueId": issue_id, "identifier": issue["identifier"], "claimId": claim_id,
    })
    return {"replayed": False, "issue": get_issue(db, issue_id), **filed}, requeued


def answer_park(ctx: Context, ref: str, claim_id: str, given: list[dict]) -> dict:
    return write(ctx, lambda tx: _answer(tx, ref, claim_id, given)[0])


def answer_with_text(tx: Context, ref: str, park_claim_id: str, text: str) -> dict:
    """Answer the park `park_claim_id` with one text, given to every question (see `_answer`); the issue's identifier, status
    and stage as the answer left them, and the change it filed, if any, when it requeued the issue or filed one; else empty."""
    record = parse_park_record(tx.db.execute("SELECT result FROM claims WHERE id = ?", (park_claim_id,)).fetchone()[0])
    asked = len(record["questions"]) if record else 1
    claim_id, given = owner_answer_input({"claimId": park_claim_id, "answers": [{"index": index, "answer": text} for index in range(asked)]})
    response, requeued = _answer(tx, ref, claim_id, given)
    if not requeued and "filed" not in response:
        return {}
    return {key: response["issue"][key] for key in ("identifier", "status", "stage")} | {key: response[key] for key in ("filed",) if key in response}


def store_redirect(tx: Context, claim_id: str, direction: str) -> None:
    """Store the owner's direction on the park `claim_id`, beside whatever it holds (questions, a receipt or nothing), and drop
    the candidate a plan park kept: a redirect plans afresh, with a full review."""
    record = json.loads(tx.db.execute("SELECT result FROM claims WHERE id = ?", (claim_id,)).fetchone()[0] or "{}")
    record.pop("resume", None)
    record["redirect"] = _text(direction, ANSWER_CHARS, path="direction")
    tx.db.execute("UPDATE claims SET result = ? WHERE id = ?", (_result_text(record, "The redirect is too large to store beside the park"), claim_id))


def answer_current_park(ctx: Context, ref: str, text: str) -> dict | None:
    """Answer the issue's current park with one text in the one transaction that looks the park up (see `answer_with_text`);
    None for a replay, which changes nothing."""
    def apply(tx: Context) -> dict | None:
        issue = get_issue(tx.db, ref)
        park = current_park(tx, issue)
        if not park:
            raise conflict("not_parked", f"Issue {ref} is not parked")
        return answer_with_text(tx, ref, park["parkClaimId"], text) or None

    return write(ctx, apply)


def dismiss_current_park(ctx: Context, ref: str) -> str:
    """Cancel the issue, in the one transaction that looks its park up; its identifier."""
    def apply(tx: Context) -> str:
        issue = get_issue(tx.db, ref)
        if not current_park(tx, issue):
            raise conflict("not_parked", f"Issue {ref} is not parked")
        update_issue_in_transaction(tx, issue["id"], {"status": "canceled"})
        return issue["identifier"]

    return write(ctx, apply)
