"""Validate ordinary machine releases before acquiring the database writer lock."""

import re
from typing import cast

from ..domain.summary import tidied_result
from .result_json import MAX_RESULT_BYTES
from .park import CLOSED, REDIRECTED
from .settlement import BlockedDiscovery, OracleAnswer, ReleaseQuestion, StageReleaseRequest, _answered_record
from .completion_inputs import _result_size
from .discovery_inputs import discovery_items
from .queue_inputs import request_fields, refuse, request_text

_PARK_CODE = re.compile(r"[a-z][A-Za-z0-9:-]{0,63}")
_KIND_FIELDS = {"owner": ("code",), "wait": ("code",), "blocked": ("blocked",), "retry": (), "usage": ()}
_OPTIONAL = {"owner": ("questions", "oracle", "record"), "retry": ("record",)}
MAX_LISTED_FINDINGS = 100  # the findings an owner park's record lists, at most
_LATEST_ANSWERED_AT = "9999-12-31T23:59:59.999Z"


def _items(value: object, minimum: int, maximum: int, path: str) -> list:
    if not isinstance(value, list) or not minimum <= len(value) <= maximum:
        raise refuse(path, f"must hold {minimum} to {maximum} items")
    return value


def _question(value: object, path: str) -> ReleaseQuestion:
    fields = request_fields(value, ("q", "options", "recommendation", "blocking"), (), path)
    recommendation = request_text(fields["recommendation"], 300, trim=True, empty=True, field=f"{path}.recommendation")
    if type(fields["blocking"]) is not bool:
        raise refuse(f"{path}.blocking")
    options = _items(fields["options"], 0, 3, f"{path}.options")
    return {
        "q": request_text(fields["q"], 4000, trim=True, field=f"{path}.q"),
        "options": [request_text(item, 300, trim=True, field=f"{path}.options.{index}") for index, item in enumerate(options)],
        "recommendation": recommendation,
        "blocking": fields["blocking"],
    }


def _answer(value: object, path: str) -> OracleAnswer:
    fields = request_fields(value, ("index", "answer", "evidence"), (), path)
    index = fields["index"]
    if type(index) not in (int, float) or not 0 <= index <= 4 or index % 1 != 0:
        raise refuse(f"{path}.index")
    answer = request_text(fields["answer"], 2000, trim=True, field=f"{path}.answer")
    evidence = _items(fields["evidence"], 1, 5, f"{path}.evidence")
    return {
        "index": int(index),
        "answer": answer,
        "evidence": [request_text(item, 500, trim=True, field=f"{path}.evidence.{at}") for at, item in enumerate(evidence)],
    }


def _oracle(value: object, questions: list[ReleaseQuestion] | None) -> dict:
    if isinstance(value, dict) and value.get("verdict") == "answered":
        fields = request_fields(value, ("verdict", "answers"), (), "oracle")
        items = _items(fields["answers"], 1, 5, "oracle.answers")
        answers = [_answer(item, f"oracle.answers.{index}") for index, item in enumerate(items)]
        if questions is None or sorted(answer["index"] for answer in answers) != list(range(len(questions))):
            raise refuse("oracle.answers", "must cover every question")
        if _result_size(_answered_record(questions, answers, _LATEST_ANSWERED_AT)) > MAX_RESULT_BYTES:
            raise refuse("oracle.answers", "make the answered record too large to store")
        return {"verdict": "answered", "answers": answers}
    fields = request_fields(value, ("verdict",), ("reason",), "oracle")
    if fields["verdict"] not in ("owner-only", "unknown", "failed"):
        raise refuse("oracle.verdict")
    result = {"verdict": fields["verdict"]}
    if "reason" in fields:
        result["reason"] = request_text(fields["reason"], 1000, trim=True, field="oracle.reason")
    return result


def _blocked(value: object) -> BlockedDiscovery:
    fields = request_fields(value, ("discovered", "result"), (), "blocked")
    fields["result"] = tidied_result(fields["result"])
    if _result_size({"blocked": fields["result"]}) > MAX_RESULT_BYTES:
        raise refuse("blocked.result", "exceeds the result byte limit")
    return {"discovered": discovery_items(fields["discovered"], path="blocked.discovered"), "result": fields["result"]}


def _kept(value: object, questions: list[ReleaseQuestion] | None) -> dict:
    """An owner park's record, beside its questions: a plan's kept candidate (`resume`, an object) or a failed live check's
    admitted findings (`findings`: the `listed` texts and how many were `omitted`). One too large beside the questions is
    dropped when the park is stored."""
    kept = request_fields(value, (), ("resume", "findings"), "record")
    if questions is None or len(kept) != 1 or not isinstance(kept.get("resume", {}), dict):
        raise refuse("record", "holds a resume object or findings, beside questions")
    if "findings" in kept:
        found = request_fields(kept["findings"], ("listed", "omitted"), (), "record.findings")
        listed, omitted = found["listed"], found["omitted"]
        if (not isinstance(listed, list) or len(listed) > MAX_LISTED_FINDINGS or not all(isinstance(text, str) and 0 < len(text) <= 1000 for text in listed)
                or type(omitted) is not int or omitted < 0):
            raise refuse("record.findings", "holds up to 100 texts of 1 to 1000 characters and a count")
    return kept


def _code(value: object) -> str:
    code = request_text(value, field="code")
    if not _PARK_CODE.fullmatch(code):
        raise refuse("code")
    if code == REDIRECTED:
        raise refuse("code", "redirected is written only by the owner's redirect")
    return code


def _closing(result: dict) -> None:
    """The release that closes an ask as failed is an owner release of one question, the reply, and a reason beginning `closed:`."""
    if (result["kind"] != "owner" or len(result.get("questions", ())) != 1 or "oracle" in result or "record" in result
            or not result["reason"].startswith(f"{CLOSED}:")):
        raise refuse("code", "closed is an owner release of one question, the reply, with a reason beginning closed:")


def release_input(value: object) -> StageReleaseRequest:
    kind = value.get("kind") if isinstance(value, dict) else None
    if not isinstance(kind, str) or kind not in _KIND_FIELDS:
        raise refuse("kind", "is unsupported")
    required = ("token", "reason", "kind") + _KIND_FIELDS[kind]
    fields = request_fields(value, required, _OPTIONAL.get(kind, ()))
    result = {"token": request_text(fields["token"], field="token"),
              "reason": request_text(fields["reason"], 1000, trim=True, field="reason"), "kind": kind}
    if "code" in fields:
        result["code"] = _code(fields["code"])
    if kind == "blocked":
        result["blocked"] = _blocked(fields["blocked"])
    questions = None
    if "questions" in fields:
        questions = [_question(item, f"questions.{index}") for index, item in enumerate(_items(fields["questions"], 1, 5, "questions"))]
        if _result_size({"questions": questions}) > MAX_RESULT_BYTES:
            raise refuse("questions", "are too large to store")
        result["questions"] = questions
    if "oracle" in fields:
        result["oracle"] = _oracle(fields["oracle"], questions)
    if "record" in fields:
        result["record"] = _kept(fields["record"], questions) if kind == "owner" else tidied_result(fields["record"])
        if _result_size(result["record"]) > MAX_RESULT_BYTES:
            raise refuse("record", "is too large to store")
    if result.get("code") == CLOSED:
        _closing(result)
    return cast(StageReleaseRequest, result)
