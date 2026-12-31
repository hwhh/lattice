"""Answers recorded on a parked run."""
from collections.abc import Mapping
import hashlib
import json
import re
from typing import Any

from .park import chose

INTENT_CHOICES = ("Answer only", "Plan only", "Plan and implement")
INTENT_PARK = "parked:needs-input:intent"
STANDING = "decide:standing"  # Lattice's standing answer to a question, which no session decided
# The one writer, lattice/stages/consult.py, cites that or `decide:` and the 12-hex log id (lattice/team/log.py); a reason that starts the same way is not a marker.
_DECIDE_MARKER = re.compile(rf"decide:[0-9a-f]{{12}}|{STANDING}")


def ask_digest(title: str, description: str) -> str:
    return hashlib.sha256(json.dumps([title, description]).encode()).hexdigest()


def intent_choice(answer: str) -> str | None:
    return next((option for option in INTENT_CHOICES if chose(answer, option)), None)


def _wire_text(value: str) -> str:
    return value.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")


def redirect_of(run: Mapping[str, Any]) -> str | None:
    """The direction the owner redirected this released owner run with, if it was one: the boundary of every window of this issue's history."""
    if run.get("state") != "released" or run.get("kind") != "owner":
        return None
    result = run.get("result")
    direction = result.get("redirect") if isinstance(result, dict) else None
    return direction if isinstance(direction, str) else None


def owner_pairs(record: object) -> list[tuple[int, str, str]]:
    """The (index, question, answer) the owner gave on a parked run's record; an oracle's answer, kept or not, is left out."""
    if (not isinstance(record, dict) or not record.get("answers")
            or record.get("answeredBy", "owner") != "owner"):
        return []
    overridden = record.get("overridden")
    if overridden is not None and record.get("answeredBy") != "owner":
        return []
    # A partial override retains oracle answers that the owner did not change.
    prior_answers = {item["index"]: _wire_text(item["answer"]) for item in (overridden or {}).get("answers", ())}
    questions = record["questions"]
    pairs = []
    for item in record["answers"]:
        index, answer = item["index"], _wire_text(item["answer"])
        if index < len(questions) and answer != prior_answers.get(index):
            pairs.append((index, _wire_text(questions[index]["q"]), answer))
    return pairs


def decided_whys(record: dict) -> dict[int, str]:
    """The recorded reason (every cite that is not a decide marker) of each answer decided_pairs returns, by question index."""
    pairs = decided_pairs(record)
    if not pairs:
        return {}
    made = record if record["answeredBy"] == "oracle" else record["overridden"]
    cites = {item["index"]: item["cites"] for item in made["evidence"]}
    return {index: "; ".join(cite for cite in cites[index] if not _DECIDE_MARKER.fullmatch(str(cite))) for index, _, _ in pairs}


def _decide_made(record: dict) -> dict | None:
    """What Lattice's oracle recorded on a parked run: the record itself, or what an owner's override kept under `overridden`."""
    if not record.get("answers"):
        return None
    return record if record.get("answeredBy") == "oracle" else record.get("overridden") or None


def _decide_cited(made: dict) -> set[int]:
    """The question indexes whose answer cites a decide log line: only those are Lattice's own decisions; the answer stage's oracle is not quoted."""
    return {item["index"] for item in made.get("evidence", []) if any(_DECIDE_MARKER.fullmatch(str(cite)) for cite in item["cites"])}


def was_decided(record: object) -> bool:
    """Whether Lattice's own decision answered a question of the parked run, even one the owner has since overridden."""
    made = _decide_made(record) if isinstance(record, dict) else None
    return made is not None and bool(_decide_cited(made))


def decided_pairs(record: object) -> list[tuple[int, str, str]]:
    """The (index, question, answer) Lattice's own decision gave on a parked run's record and the owner has not replaced."""
    made = _decide_made(record) if isinstance(record, dict) else None
    if not isinstance(record, dict) or not made:
        return []
    questions = record["questions"]
    decided = _decide_cited(made)
    standing = {item["index"]: item["answer"] for item in made["answers"]}
    return [(item["index"], _wire_text(questions[item["index"]]["q"]), _wire_text(item["answer"]))
            for item in record["answers"]
            if item["index"] < len(questions) and item["index"] in decided and item["answer"] == standing.get(item["index"])]

