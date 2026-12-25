"""How a plan accounts for the request it serves, in the request's own words: what is asked and the criteria that prove it, what is
left out and why, and what asks for nothing. Code checks what code can be sure of; the critic judges whether a criterion is as strong as the words."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
import json
import re
from typing import Any

from pydantic import BaseModel

from lattice.domain.scrub import cut, one_line
from lattice.state.worker_history import owner_pairs, redirect_of

SHOWN_SENTENCES, SENTENCE_CHARS = 20, 200
_ELLIPSIS = re.compile(r"\s*(?:…|\.\.\.)\s*")
_SENTENCE_END = re.compile(r"(?<=[.!?;])\s+")
_PLAIN = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"', "–": "-", "—": "-", "\u00a0": " "})


class Asked(BaseModel):
    id: str
    quote: str
    criteria: list[str]


class LeftOut(BaseModel):
    quote: str
    reason: str


class Request(BaseModel):
    asked: list[Asked]
    left_out: list[LeftOut]
    background: list[str]


@dataclass(frozen=True, slots=True)
class Source:
    """`text` is everything a quote may be copied from, `owed` the sentences a plan must account for."""
    text: str
    owed: tuple[str, ...]


def _plain(text: str) -> str:
    """The text whatever its line breaks and its typographic quotes and dashes, which a copy often changes; its case may matter (`-n`)."""
    return " ".join(text.translate(_PLAIN).split())


def _sentences(text: str) -> tuple[str, ...]:
    """The lines' sentences, a one-word order too, without headings and list numbers."""
    found = (part.strip() for line in text.splitlines() for part in _SENTENCE_END.split(line))
    return tuple(part for part in found if not part.endswith(":") and re.search(r"[^\W\d_]", part))


def source(words: Iterable[str], runs: Sequence[Mapping[str, Any]] = ()) -> Source:
    """`words` are the ask's description, or the quotes a part was given. The owner's later answers and directions can be quoted too, and a direction
    outranks the ask: only the newest one is then owed."""
    given = tuple(words)
    directions = [direction for run in runs if (direction := redirect_of(run)) is not None]
    answers = [answer for run in runs if run.get("kind") == "owner" for _, _, answer in owner_pairs(run.get("result"))]
    return Source("\n".join((*given, *directions, *answers)),
                  tuple(sentence for text in (directions[-1:] or given) for sentence in _sentences(text)))


def _span(text: str, quote: str, *, passage: bool = False) -> tuple[int, int] | None:
    """Where the plain `text` holds the quote; a `passage` may be given by its first and last words around an ellipsis."""
    whole = _plain(quote)
    if whole and (at := text.find(whole)) >= 0:
        return at, at + len(whole)
    ends = [_plain(part) for part in _ELLIPSIS.split(quote.strip())] if passage else []
    if len(ends) != 2 or not all(ends) or (at := text.find(ends[0])) < 0 or (last := text.find(ends[1], at + len(ends[0]))) < 0:
        return None
    return at, last + len(ends[1])


def refusals(request: Request, given: Source, criteria: Iterable[str]) -> list[str]:
    """What makes the account false: words nobody wrote, or an entry nothing proves."""
    text, known = _plain(given.text), set(criteria)
    reasons = [f"request: {what} quotes words the ask does not hold: {cut(quote, SENTENCE_CHARS)}" for what, quote in (
        *((f"asked {one.id}", one.quote) for one in request.asked), *(("left_out", one.quote) for one in request.left_out),
    ) if _span(text, quote) is None]
    reasons += [f"request: background quotes words the ask does not hold: {cut(quote, SENTENCE_CHARS)}"
                for quote in request.background if _span(text, quote, passage=True) is None]
    reasons += [f"request: asked {one.id} names no criterion that proves it; add one or move it to left_out" for one in request.asked if not one.criteria]
    reasons += [f"request: asked {one.id} cites unknown criterion {name}" for one in request.asked for name in one.criteria if name not in known]
    ids = [one.id for one in request.asked]
    return reasons + [f"request: asked {name} is listed twice" for name in sorted({name for name in ids if ids.count(name) > 1})]


def unsaid(request: Request | None, given: Source) -> list[str]:
    """The owed sentences no entry touches, each cut for a prompt, then how many more there are."""
    if request is None:
        return []
    text = _plain(given.text)
    spans = [span for quote, passage in (
        *((one.quote, False) for one in (*request.asked, *request.left_out)), *((quote, True) for quote in request.background),
    ) if (span := _span(text, quote, passage=passage)) is not None]
    missed, after = [], 0
    for sentence in given.owed:
        plain = _plain(sentence)
        start = max(text.find(plain, after), 0)
        after = start + len(plain)
        if not any(first < after and start < last for first, last in spans):
            missed.append(cut(sentence, SENTENCE_CHARS))
    more = len(missed) - SHOWN_SENTENCES
    return missed if more <= 0 else [*missed[:SHOWN_SENTENCES], f"and {more} more"]


def owed_reason(missed: Sequence[str]) -> str:
    return (f"request: no entry covers these sentences of the ask: {json.dumps(list(missed), ensure_ascii=False)}. Give each what it asks for: an "
            "`asked` entry with a criterion, `left_out` with the reason, or `background`")


def served(plan: Mapping[str, Any], criteria: Iterable[str]) -> list[dict[str, Any]]:
    """The owner's words a part serves: each entry one of its criteria proves, with those criteria."""
    cited = set(criteria)
    return [{**one, "criteria": proven} for one in (plan.get("request") or {}).get("asked", ()) if (proven := [name for name in one["criteria"] if name in cited])]


def whole(plan: Mapping[str, Any]) -> tuple[str, ...]:
    """What the last check of an ask reads beside the plan's done-when, which says only what the planner made of the ask. A split part's plan
    has none: the ask is not its own."""
    request = plan.get("request")
    if plan["depth"] != 1 or not request:
        return ()
    return ("Everything the ask's own words ask for is there, except what was left out for the reason given. Look for what is missing, not only at "
            f"what was built, and cite the file a missing thing belongs in. Left out: {json.dumps(request['left_out'], ensure_ascii=False)}",)


def left_out_text(plan: Mapping[str, Any], limit: int) -> str:
    """What the plan leaves out, told to the owner in at most `limit` characters."""
    entries = (plan.get("request") or {}).get("left_out") or ()
    told = ""
    for at, one in enumerate(entries):
        line = f"I leave out “{one_line(one['quote'], SENTENCE_CHARS)}”: {one_line(one['reason'], SENTENCE_CHARS)}"
        rest = f"The plan lists {len(entries) - at} more it leaves out."
        if len(told) + len(line) + len(rest) + 2 > limit:
            return f"{told} {rest}".strip() if len(rest) <= limit else told
        told = f"{told} {line}".strip()
    return told
