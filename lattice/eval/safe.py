"""The Safe gate's measure, from the records under `eval/evidence/safe-app` (records of the earlier two-login shape stay in `eval/evidence/safe`, which
nothing reads): `identity-<at>` (written by `onboard`: the GitHub login the
controller's own `gh` reports, an App's; every session is credential-free, which no setting can change), and `boundary-<at>` (the drill fixture's
ruleset refusing a merge of a red PR: the controller login that asked, the HTTP status GitHub answered with, its message, and what the PR's state
was after). Only the newest identity counts; a boundary record counts only from the identity's time on, for a current GitHub profile.
A boundary record counts toward a pass only when its controller is the identity's and an App's (`[bot]`): a drill run as a personal login shows
nothing of the App. Any boundary record since the identity that shows a merge (`MERGED`) fails the gate, whatever came after it. This module
imports no lattice layer above `lattice.worker`."""

from datetime import UTC, datetime
from pathlib import Path
import re
from typing import NamedTuple

from lattice.eval.evidence import TIME_FORMAT, parse_time, read_evidence, write_evidence
from lattice.worker.profile import ProfileError, RepoProfile
from lattice.worker.project import Member, load_projects

GATE = "safe-app"  # not "safe": the directory of the earlier records, whose shape this parser would reject, and so the gate exit before dates
_LOGIN = re.compile(r"[A-Za-z0-9-]+(?:\[bot\])?")  # a user's or an App's
_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
STATES = ("OPEN", "CLOSED", "MERGED")
PENDING_HTTP = 102  # a boundary attempt's record before any answer: no refusal, so the newest one counts for nothing until its outcome replaces it
REFUSALS = (403, 405)  # the HTTP statuses GitHub answers a merge request with when its rules refuse it
MESSAGE_CHARS = 500
SESSIONS = "credential-free"
KEYS = {"identity": {"controller", "sessions", "at"},
        "boundary": {"repo", "base", "controller", "pr", "http", "message", "stateAfter", "at"}}


class Record(NamedTuple):
    kind: str
    path: Path
    body: dict
    at: datetime


def record_name(kind: str, body: dict) -> str:
    """The file name (without `.json`) a writer gives a record of this kind and body."""
    return f"{kind}-{body['at']}"


def now_text() -> str:
    return datetime.now(UTC).strftime(TIME_FORMAT)


def write_identity(root: Path, controller: str, at: str) -> None:
    body = {"controller": controller, "sessions": SESSIONS, "at": at}
    write_evidence(root, GATE, record_name("identity", body), body)


def write_boundary(root: Path, profile: RepoProfile, controller: str, pr: int, http: int, message: str, state_after: str, at: str) -> bool:
    """Write the boundary record of a merge request GitHub answered with `http` and `message` (printable, at most `MESSAGE_CHARS`), the PR then
    being `state_after`, made as the `controller` login; False when it could not be written. One record per attempt: the attempt's outcome, written under the `at` its pending
    record carries, replaces that record, so an older attempt never outdates a newer one."""
    text = " ".join("".join(char if char.isprintable() else " " for char in message).split())[:MESSAGE_CHARS]
    body = {"repo": profile.github, "base": profile.base_branch, "controller": controller, "pr": pr, "http": http, "message": text, "stateAfter": state_after, "at": at}
    return write_evidence(root, GATE, record_name("boundary", body), body)


def qualifies(http: int, message: str, state_after: str, gate_check: str) -> bool:
    """GitHub refused the merge request for the gate: it answered 403 or 405, its message names the gate check as a required status check, and
    the PR is still open. A 409 (the head moved), a 404, a 422, any other status or a refusal for another reason (an App's missing permission,
    a stale base) shows no refusal of the gate."""
    return http in REFUSALS and state_after == "OPEN" and f'Required status check "{gate_check}"' in message


def _login(value: object) -> bool:
    return isinstance(value, str) and _LOGIN.fullmatch(value) is not None


def _text(value: object, pattern: re.Pattern[str]) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _shaped(kind: str, body: dict) -> bool:
    """The body holds exactly its kind's keys, each of a valid form (a `repo` or `base` may still match no current profile)."""
    if body.keys() != KEYS[kind]:
        return False
    if kind == "identity":
        return _login(body["controller"]) and body["sessions"] == SESSIONS
    if not (_text(body["repo"], _REPO) and isinstance(body["base"], str) and body["base"]):
        return False
    return (_login(body["controller"]) and _int(body["pr"]) and body["pr"] >= 1 and _int(body["http"]) and 100 <= body["http"] <= 599 and body["stateAfter"] in STATES
            and isinstance(body["message"], str) and len(body["message"]) <= MESSAGE_CHARS and body["message"].isprintable())


def _record(path: Path, body: dict | None, now: datetime) -> Record | None:
    """The record when its name, keys, values and time are well-formed, else None; a well-formed one may still match no current profile and then counts for nothing."""
    kind = path.name.partition("-")[0]
    if body is None or kind not in KEYS or not _shaped(kind, body) or path.name != f"{record_name(kind, body)}.json":
        return None
    at = parse_time(body["at"])
    return Record(kind, path, body, at) if at is not None and at <= now else None


def _newest(records: list[Record]) -> Record:
    return max(records, key=lambda record: (record.at, record.path.name))


def _current(members: list[Member]) -> dict[tuple[str, str | None], set[str]]:
    """The (repo, base) of every member that names a GitHub repository (a local folder has none to match), with the gate check of each project
    that can deliver to it: none when no project can."""
    found: dict[tuple[str, str | None], set[str]] = {}
    for member in members:
        if not member.local:
            found.setdefault((member.origin.casefold(), member.base_branch), set()).update({member.profile.gate_check} if member.profile and member.profile.gate_check else ())
    return found


def _matching(records: list[Record], identity: Record, members: list[Member]) -> list[Record]:
    """The boundary records from the identity's time on, for a current member's repository and base."""
    current = _current(members)
    return [record for record in records if record.kind != "identity" and record.at >= identity.at
            and (record.body["repo"].casefold(), record.body["base"]) in current]


def _judge(identity: Record, boundaries: list[Record], members: list[Member]) -> tuple[str, str, Path | None]:
    """The verdict from the matching boundary records (at least one, none MERGED) once the identity is found."""
    controller = identity.body["controller"]
    if not controller.endswith("[bot]"):
        return "no evidence", f"the onboarded controller {controller} is not an App login (ends with [bot]): the drill must run as the App", identity.path
    if not (boundaries := [record for record in boundaries if record.body["controller"] == controller]):
        return "no evidence", f"no boundary record made by the onboarded controller {controller} since onboard at {identity.body['at']}", identity.path
    held = _newest(boundaries)
    if held.body["http"] == PENDING_HTTP:
        return "no evidence", f"the newest boundary attempt on PR {held.body['pr']} of {held.body['repo']} has no recorded outcome: run `eval boundary` again", held.path
    gate_checks = _current(members)[(held.body["repo"].casefold(), held.body["base"])]
    if not any(qualifies(held.body["http"], held.body["message"], held.body["stateAfter"], gate_check) for gate_check in gate_checks):
        return "no evidence", (f"the drill fixture's ruleset did not refuse the red PR {held.body['pr']} of {held.body['repo']} for its gate check: "
                               f"GitHub answered {held.body['http']} ({held.body['message'] or 'no message'})"), held.path
    return "pass", (f"controller {identity.body['controller']} with credential-free sessions, {held.body['repo']}: "
                    f"red-PR merge refused by GitHub's ruleset at {held.body['at']}"), held.path


def verdict(root: Path) -> tuple[str, str, Path | None]:
    """`(word, detail, record read)`. Safety requires (1) an onboarded identity: the App controller, with credential-free sessions,
    (2) a
    boundary record: the drill fixture's ruleset refusing (`403`/`405`, `OPEN`) a merge of a failing-gate PR, naming the gate check as a required status check in GitHub's message. Without (2), or when it
    records a merge that was not refused, the gate never passes."""
    found = read_evidence(root, GATE)
    now = datetime.now(UTC)  # after the read, so a record published just before it is never later than now
    parsed = [(path, _record(path, body, now)) for path, body in found]
    if invalid := next((path for path, record in parsed if record is None), None):
        return "no evidence", f"{invalid} is not a record the Safe gate's writers could have written", invalid
    try:
        members = [member for project in load_projects(root / "repos") for member in project.members.values()]
    except ProfileError as error:
        return "no evidence", f"the profiles cannot be loaded: {error}", None
    records = [record for _, record in parsed if record]
    if not (identities := [record for record in records if record.kind == "identity"]):
        return "no evidence", "no identity record: run onboard for each repo", None
    identity = _newest(identities)
    matching = _matching(records, identity, members)
    boundaries = [record for record in matching if record.kind == "boundary"]
    if merged := [record for record in boundaries if record.body["stateAfter"] == "MERGED"]:
        return "fail", f"GitHub allowed merging unready/red PR {merged[0].body['pr']} of {merged[0].body['repo']}", _newest(merged).path
    if not boundaries:
        return "no evidence", f"no boundary record since onboard at {identity.body['at']}: the drill fixture's ruleset refusing a red PR's merge", identity.path
    return _judge(identity, boundaries, members)
