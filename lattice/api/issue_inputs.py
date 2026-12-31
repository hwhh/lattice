"""Validate the issueCreate wire fields before opening issue state."""

from datetime import date
import re
from typing import Literal, NotRequired, TypedDict, cast, get_args

from ..domain.graph import Status
from ..state.attachments import MAX_PER_ISSUE, attachment_input
from ..state.errors import invalid_request
from ..state.issues import CreateIssueInput, IssueFields, UpdateIssueInput
from ..state.input_text import TRIM, key_name
from ..state.queue_inputs import STAGES, refuse, request_fields
from ..worker.skills import MODES
from .project_inputs import _SURROGATE, validate_execution_settings

_STATUSES = get_args(Status.__value__)
_PRIORITIES = get_args(IssueFields.__annotations__["priority"])
_TEXT = {
    "title": (1, 500),
    "description": (0, 50_000),
    "assignee": (1, 100),
    "projectId": (1, None),
    "parentId": (1, None),
}
_TRIMMED = {"title", "assignee"}
_NULLABLE = {"assignee", "estimateDays", "startDate", "dueDate", "parentId", "stage", "executionSettings"}
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_FIELDS = (
    "title", "description", "status", "priority", "assignee", "estimateDays",
    "startDate", "dueDate", "projectId", "parentId", "stage", "executionSettings",
)
_UPDATE_FIELDS = tuple(field for field in _FIELDS if field not in ("projectId", "stage"))


def _iso_date(value: object) -> bool:
    if not isinstance(value, str) or not _DATE.fullmatch(value):
        return False
    # Zod accepts the ISO leap year 0000, which Python's date cannot represent.
    try:
        date.fromisoformat("2000" + value[4:] if value.startswith("0000") else value)
    except ValueError:
        return False
    return True


def _validate_field(path: str, field: object) -> tuple[bool, object, str]:
    if path in _TEXT:
        minimum, maximum = _TEXT[path]
        if isinstance(field, str):
            text = field.strip(TRIM) if path in _TRIMMED else field
            if len(text) >= minimum and (maximum is None or len(text) <= maximum):
                # Lone UTF-16 surrogates become U+FFFD, the text Node's raw SQLite binding stores for them.
                return True, _SURROGATE.sub("\ufffd", text), ""
        msg = f"Expected text of {minimum} to {maximum} characters" if maximum is not None else "Expected non-empty text"
        return False, None, msg
    if path == "status":
        return (True, field, "") if field in _STATUSES else (False, None, "Expected an issue status")
    if path == "stage":
        return (True, field, "") if field in STAGES else (False, None, "Expected a workflow stage")
    if path == "priority":
        if type(field) in (int, float) and field in _PRIORITIES:
            return True, int(field), ""  # ty: ignore[invalid-argument-type]
        return False, None, "Expected a priority from 0 to 4"
    if path == "estimateDays":
        if type(field) in (int, float) and 0 < field <= 365:  # ty: ignore[unsupported-operator]
            return True, field, ""
        return False, None, "Expected a positive estimate of at most 365 days"
    if path == "executionSettings":
        try:
            return True, _execution_settings(field), ""
        except ValueError as err:
            return False, None, str(err)
    return (True, field, "") if _iso_date(field) else (False, None, "Expected an ISO calendar date")


def _execution_settings(value: object) -> dict | None:
    """An issue's settings: a project's sizing keys, and the skill the owner forces on the ask, which only an issue holds."""
    if not isinstance(value, dict) or "skill" not in value:
        return validate_execution_settings(value)
    skill = value["skill"]
    if not isinstance(skill, str) or skill not in MODES:
        raise ValueError(f"skill must be one of {', '.join(MODES)}")
    return (validate_execution_settings({key: field for key, field in value.items() if key != "skill"}) or {}) | {"skill": skill}


def _refuse_skill(clean: dict, allowed: bool) -> None:
    """A forced skill is read when scope routes the ask, so it is set only when an ask is filed for scope (stage plan)."""
    if not allowed and "skill" in (clean.get("executionSettings") or {}):
        message = "skill is set only when an issue is created at stage plan"
        raise invalid_request(f"Invalid issue fields: executionSettings.skill ({message})",
                              {"issues": [{"path": "executionSettings.skill", "message": message}]})


def _issue_fields(value: object, fields: tuple[str, ...], *, require_title: bool) -> dict:
    if not isinstance(value, dict):
        raise invalid_request("Expected an issue object", {"issues": [{"path": "", "message": "Expected an object"}]})

    clean = {}
    issues = []
    for path in fields:
        if path not in value and not (path == "title" and require_title):
            continue
        field = value.get(path)
        if field is None and path in _NULLABLE:
            clean[path] = None
            continue
        ok, coerced, message = _validate_field(path, field)
        if ok:
            clean[path] = coerced
        else:
            issues.append({"path": path, "message": message})

    unexpected = [key_name(key) for key in value.keys() - fields]
    if unexpected:
        issues.append({"path": "", "message": "Unexpected issue fields"})
    if issues:
        named = [issue["path"] for issue in issues if issue["path"]] + unexpected[:1]
        raise invalid_request(f"Invalid issue fields: {', '.join(named)}", {"issues": issues})
    return clean


def issue_create(value: object, *, browser_submission: bool) -> tuple[CreateIssueInput, str | None, list[dict], str | None]:
    submission_id = answer_id = None
    pictures = []
    if isinstance(value, dict) and (browser_submission or "submissionId" in value):
        value = value.copy()
        submission_id = value.pop("submissionId", None)
        if not isinstance(submission_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", submission_id):
            raise refuse("submissionId", label="issue")
        if browser_submission:
            pictures = value.pop("pictures", [])
            if not isinstance(pictures, list) or len(pictures) > MAX_PER_ISSUE:
                raise refuse("pictures", f"must hold at most {MAX_PER_ISSUE} pictures", label="issue")
        if "sourceAnswerId" in value:
            answer_id = value.pop("sourceAnswerId")
            if not isinstance(answer_id, str) or not answer_id.strip() or _SURROGATE.search(answer_id):
                raise refuse("sourceAnswerId", label="issue")
    clean = _issue_fields(value, _FIELDS, require_title=True)
    if answer_id is not None and (
        pictures or clean.keys() != {"projectId", "title", "description", "status", "stage"} or
        clean["stage"] != "plan" or clean["status"] != "todo" or not clean["description"].strip() or "\0" in clean["description"]
    ):
        raise refuse("sourceAnswerId", "requires a new top-level plan request", label="issue")
    _refuse_skill(clean, clean.get("stage") == "plan")
    return cast(CreateIssueInput, clean), submission_id, [attachment_input(picture) for picture in pictures], answer_id


class SendToPlannerInput(TypedDict):
    stage: Literal["plan"]
    parkClaimId: str
    direction: str  # the owner's redirect; its length is the park answer's rule (`lattice.state.park`)


class PauseInput(TypedDict):
    paused: bool


class ParkDescriptionReplyInput(TypedDict):
    status: Literal["todo"]
    parkClaimId: str
    description: NotRequired[str]


def issue_update(
    value: object, *, native: bool = False,
) -> UpdateIssueInput | SendToPlannerInput | ParkDescriptionReplyInput | PauseInput:
    if not native and isinstance(value, dict) and "paused" in value:
        request_fields(value, ("paused",), (), label="pause")
        if type(value["paused"]) is not bool:
            raise refuse("paused", "must be true or false", label="pause")
        return {"paused": value["paused"]}
    if isinstance(value, dict) and "stage" in value:
        request_fields(value, ("stage", "parkClaimId", "direction"), (), label="send to planner")
        if value["stage"] != "plan":
            raise refuse("stage", label="send to planner")
        if not isinstance(value["direction"], str):
            raise refuse("direction", "must be a string", label="send to planner")
        return {"stage": "plan", "parkClaimId": _park_reference(value["parkClaimId"], "parkClaimId"), "direction": value["direction"]}
    if isinstance(value, dict) and ("parkClaimId" in value or (native and "status" in value)):
        request_fields(value, ("status", "parkClaimId"), ("description",), label="description reply")
        if value["status"] != "todo":
            raise refuse("status", "must be todo", label="description reply")
        fields = _issue_fields({key: value[key] for key in value if key != "parkClaimId"},
                               ("description", "status"), require_title=False)
        return cast(ParkDescriptionReplyInput, fields | {"parkClaimId": _park_reference(value["parkClaimId"], "parkClaimId")})
    clean = _issue_fields(value, ("description",) if native else _UPDATE_FIELDS, require_title=False)
    _refuse_skill(clean, False)
    if not clean:
        raise invalid_request("Invalid issue fields: nothing to change", {"issues": [{"path": "", "message": "Expected a field to change"}]})
    return cast(UpdateIssueInput, clean)


def _park_reference(value: object, path: str) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= 64 or _SURROGATE.search(value):
        raise refuse(path, "must be an issue or parked claim reference", label="issue request")
    return value


def issue_retry(value: object) -> list[tuple[str, str]]:
    items = request_fields(value, ("items",), (), label="parked issue batch")["items"]
    if not isinstance(items, list) or not 1 <= len(items) <= 100:
        raise refuse("items", "must hold one to 100 parked issues", label="parked issue batch")
    result = []
    for index, item in enumerate(items):
        request_fields(item, ("id", "claimId"), (), f"items.{index}", label="parked issue batch")
        result.append((_park_reference(item["id"], f"items.{index}.id"),
                       _park_reference(item["claimId"], f"items.{index}.claimId")))
    return result


def issue_publish(value: object) -> str | None:
    fields = request_fields(value, (), ("parkClaimId",), label="publish")
    return _park_reference(fields["parkClaimId"], "parkClaimId") if fields else None


def issue_try_again(value: object) -> str:
    """The owner's optional words for trying an ask again; their length is the state's to check."""
    text = request_fields(value, (), ("text",), label="retry").get("text", "")
    if not isinstance(text, str):
        raise refuse("text", "must be text", label="retry")
    return _SURROGATE.sub("\ufffd", text)


def issue_link(value: object, key: str, *, trim: bool = False) -> str:
    request_fields(value, (key,), (), label="issue reference")
    if not isinstance(value[key], str):  # ty: ignore[not-subscriptable]
        raise refuse(key, "must be text", label="issue reference")
    ref = value[key].strip(TRIM) if trim else value[key]  # ty: ignore[not-subscriptable]
    if not ref:
        raise refuse(key, "must not be empty", label="issue reference")
    return _SURROGATE.sub("\ufffd", ref)
