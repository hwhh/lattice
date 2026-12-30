"""Browser run history with legacy ordering and a bounded result projection."""

from collections import defaultdict
from dataclasses import replace
import json
from math import isfinite
import re
import sqlite3

from .assignments import human_receipts
from .result_json import MAX_RESULT_BYTES
from .rows import get_issue
from .token_counts import model_name, session_counts
from .workflow import Context, refresh

_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_MAX_MODELS = 8
_COUNTERS = ("input", "output", "cacheRead", "cacheCreation")
_KEY_SEPARATORS = str.maketrans("", "", " ._-")
_HEADER_LABELS = frozenset({"name", "key", "header", "headername"})
_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_PRIVATE_KEYS = frozenset({"authorization", "proxyauthorization", "cookie", "cookies", "setcookie", "bearer",
                           "nativeleafauthority"})
_CREDENTIAL_SUFFIXES = (
    "token", "apikey", "password", "secret", "privatekey", "credential", "credentials",
    "authorizationheader", "cookieheader", "secretkey", "accesskey", "passphrase", "passwd",
)
# Older databases can contain private publication checkpoints even without their writers.
_INTERNAL_INTENT_CODES = frozenset({"merge-intent-v1", "build-publication-v1"})
_RELEASE_RESULT_FIELDS = {"questions", "answers", "answeredAt", "answeredBy", "evidence", "overridden",
                          "blocked", "targets", "resume", "dropped", "redirect"}

_RUNS = """
    SELECT id, issue_id, stage, agent, state, outcome, next_stage, end_reason, kind, code, requeued_at,
           CASE WHEN length(CAST(result AS BLOB)) <= ? THEN CAST(result AS BLOB) END AS result,
           claimed_at, ended_at, rowid AS seq
      FROM claims WHERE issue_id IN (SELECT value FROM json_each(?)) ORDER BY claimed_at, rowid
"""


def _finite_number(raw: str) -> float:
    number = float(raw)
    if not isfinite(number):
        raise ValueError("Non-finite run result")
    return number


def _integer_number(raw: str) -> int:
    return int(_finite_number(raw))


def _key_name(key: str) -> str:
    return key.strip().removesuffix(":").casefold().translate(_KEY_SEPARATORS)


def _private_key(key: str) -> bool:
    name = _key_name(key)
    return name in _PRIVATE_KEYS or name.endswith(_CREDENTIAL_SUFFIXES)


def _private_header(value: object) -> bool:
    if isinstance(value, dict):
        return any(_key_name(key) in _HEADER_LABELS and isinstance(name, str) and _private_key(name)
                   for key, name in value.items())
    if isinstance(value, str):
        return any(sep and _private_key(name) for name, sep, _ in
                   (line.partition(":") for line in value.splitlines()))
    return False


def _header_name(value: object) -> bool:
    return isinstance(value, str) and _HEADER_NAME.fullmatch(value.strip().removesuffix(":")) is not None


def _header_lines(value: str) -> bool:
    lines = value.splitlines()
    return bool(lines) and all(sep and _header_name(name) for name, sep, _ in
                               (line.partition(":") for line in lines))


def _explicit_header(value: object) -> bool:
    if isinstance(value, list):
        return len(value) == 2 and _header_name(value[0])
    if isinstance(value, dict):
        names = [name for key, name in value.items() if _key_name(key) in _HEADER_LABELS]
        return bool(names) and all(map(_header_name, names)) and any(_key_name(key) == "value" for key in value)
    return isinstance(value, str) and _header_lines(value)


def _without_header_list(value: list) -> list | None:
    # A header list is either alternating name/value pairs or independently framed entries.
    pairs = list(zip(value[::2], value[1::2]))
    if len(value) % 2 == 0 and all(_header_name(name) for name, _ in pairs):
        if any(isinstance(item, str) and _private_key(item) for _, item in pairs):
            return None
        clean = []
        for name, item in pairs:
            if not _private_key(name):
                safe = _without_private_fields(item, headers=True)
                if safe is not None or item is None:
                    clean.extend((name, safe))
        return (clean or None) if len(value) == 2 else clean
    if not all(map(_explicit_header, value)):
        return None
    return [safe for item in value if (safe := _without_private_fields(item, headers=True)) is not None]


def _without_header_field(value: object) -> object:
    if isinstance(value, str) and not _header_lines(value):
        return None
    return _without_private_fields(value, headers=True)


def _without_private_fields(value: object, *, headers: bool = False) -> object:
    if headers and isinstance(value, list):
        return _without_header_list(value)
    if headers and _private_header(value):
        return None
    if isinstance(value, dict):
        return {
            key: (_without_header_field(item) if _key_name(key).endswith("headers")
                  else _without_private_fields(item, headers=headers))
            for key, item in value.items() if not _private_key(key)
        }
    if isinstance(value, list):
        return [_without_private_fields(item) for item in value]
    return value


def _result(row: sqlite3.Row) -> object:
    internal = row["code"] in _INTERNAL_INTENT_CODES and row["kind"] is None and row["state"] != "completed"
    if not row["result"] or internal:
        return None
    try:
        result = json.loads(
            row["result"].decode("utf-8"), parse_int=_integer_number,
            parse_float=_finite_number, parse_constant=_finite_number,
        )
        if row["state"] == "released" and isinstance(result, dict) and isinstance(result.get("redirect"), str):
            result = {key: result[key] for key in result.keys() & _RELEASE_RESULT_FIELDS}  # a redirected wait's receipt is not shown
        if row["state"] == "released" and result == {"kept": True}:
            return result  # an interrupted run, which the failure ladder counts apart
        if (row["state"] == "released" and row["kind"] == "retry" and row["stage"] == "verify"
                and isinstance(result, dict) and result.keys() == {"unproven", "doneWhen", "evidence", "tree"}
                and isinstance(result["unproven"], str)):
            return _without_private_fields(result)
        # Release may replace an old checkpoint code without replacing its result.
        if row["state"] == "released" and (
            not isinstance(result, dict) or result.keys() - _RELEASE_RESULT_FIELDS
            or not ("blocked" in result or "redirect" in result or isinstance(result.get("questions"), list)
                    or isinstance(result.get("dropped"), list))
        ):
            return None
        return _without_private_fields(result)
    except (ValueError, RecursionError):
        return None


def _run_usage(db: sqlite3.Connection, issue_id: str) -> dict[str, tuple[list[str], dict[str, int] | None]]:
    usage = {}
    for claim_id, model, *counts in db.execute(
        """WITH public_run_usage AS (
               SELECT s.claim_id,
                      CASE WHEN length(CAST(s.attrs AS BLOB)) <= ? AND json_valid(s.attrs) THEN
                           CASE WHEN json_type(s.attrs, '$.model') = 'text' AND
                                     (c.token = '' OR instr(CAST(json_extract(s.attrs, '$.model') AS BLOB),
                                                            CAST(c.token AS BLOB)) = 0)
                                THEN CAST(json_extract(s.attrs, '$.model') AS BLOB) END END AS model,
                      s.input_tokens, s.output_tokens, s.cache_read_tokens, s.cache_creation_tokens,
                      s.start_ms, s.span_id
                 FROM run_spans s JOIN claims c ON c.id = s.claim_id
                WHERE c.issue_id = ? AND s.kind = 'session'
           )
           SELECT claim_id, model, input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens
             FROM public_run_usage ORDER BY claim_id, start_ms, span_id""", (MAX_RESULT_BYTES, issue_id),
    ):
        models, totals = usage.get(claim_id, ([], dict.fromkeys(_COUNTERS, 0)))
        name = model_name(model)
        if _MODEL.fullmatch(name):
            if name not in models and len(models) < _MAX_MODELS:
                models.append(name)
            counts = session_counts(model, counts)
        if totals is not None:
            if any(type(count) is not int or count < 0 for count in counts):
                totals = None
            else:
                for name, count in zip(_COUNTERS, counts, strict=True):
                    totals[name] += count
        usage[claim_id] = models, totals
    return usage


def read_runs(db: sqlite3.Connection, issue_ids: list[str]) -> dict[str, list[dict]]:
    cursor = db.cursor()
    cursor.row_factory = sqlite3.Row
    histories = defaultdict(list)
    for row in cursor.execute(_RUNS, (MAX_RESULT_BYTES, json.dumps(issue_ids))):
        histories[row["issue_id"]].append({
            "id": row["id"], "issueId": row["issue_id"], "stage": row["stage"], "agent": row["agent"],
            "state": row["state"], "outcome": row["outcome"], "nextStage": row["next_stage"],
            "endReason": row["end_reason"], "kind": row["kind"], "code": row["code"],
            "requeuedAt": row["requeued_at"], "result": _result(row), "claimedAt": row["claimed_at"],
            "endedAt": row["ended_at"], "seq": row["seq"],
        })
    return histories


def list_runs(ctx: Context, ref: str, *, refresh_leases: bool = True, human: bool = False) -> list[dict]:
    """Read one issue and its spans in a single snapshot."""
    if refresh_leases:
        now = ctx.now()
        refresh(replace(ctx, now=lambda: now))
    db = ctx.db
    db.execute("BEGIN")
    try:
        issue_id = get_issue(db, ref)["id"]
        usage = _run_usage(db, issue_id)
        assignments = human_receipts(db, issue_id) if human else {}
        result = []
        for row in read_runs(db, [issue_id]).get(issue_id, ()):
            models, tokens = usage.get(row["id"], ([], None))
            if row["id"] in assignments:
                row["assignment"] = assignments[row["id"]]
            result.append({**{key: value for key, value in row.items() if key != "seq"}, "models": models, "tokens": tokens})
        return result
    finally:
        db.execute("ROLLBACK")
