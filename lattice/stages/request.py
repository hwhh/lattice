"""How a plan accounts for the request it serves, in the request's own words: what is asked and the criteria that prove it, what is
left out and why, and what asks for nothing. Code finds the entries that are not the owner's words and the sentences passed over; the critic
judges those, and whether a criterion is as strong as the words. It never stops a plan by itself."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from itertools import accumulate
import json
import re
from typing import Any
import unicodedata

from pydantic import BaseModel

from lattice.domain.scrub import cut, one_line
from lattice.state.worker_history import owner_pairs, redirect_of

SHOWN_SENTENCES, SENTENCE_CHARS = 20, 200
_SENTENCE_END = re.compile(r"(?<=[.!?;])\s+|(?<=[。！？；])")
_WORD = re.compile(r"[\u3040-\u9fff]|[^\W\u3040-\u9fff]+")  # each sign of a script that puts no space between words is one
FEW_WORDS = 3  # fewer left over from a sentence that is quoted only join it ("and", "please")
_PLAIN = str.maketrans({"*": None, "`": None, "’": "'", "‘": "'", "“": '"', "”": '"', "–": "-", "—": "-", "…": "..."})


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
    """`text` is everything a quote may be copied from, `owed` the sentences a plan must account for, `read` all the planner is told of the ask."""
    text: str
    owed: tuple[str, ...]
    read: str


def _plain(text: str) -> str:
    """The text whatever its line breaks, its typographic and Markdown marks and how its accents are stored, which a copy often changes; its case may
    matter (`-n`)."""
    return " ".join(unicodedata.normalize("NFC", text).translate(_PLAIN).split())


def _sentences(text: str) -> tuple[str, ...]:
    """The lines' sentences, a one-word order too, without headings, code fences and list numbers."""
    found = (part.strip() for line in text.splitlines() if not re.match(r"\s*(#{1,6}\s|```)", line) for part in _SENTENCE_END.split(line))
    return tuple(part for part in found if not part.endswith(":") and re.search(r"[^\W\d_]", part))


def source(words: Iterable[str], runs: Sequence[Mapping[str, Any]], read: str) -> Source:
    """`words` are the ask's description, or the quotes a part was given. The owner's later answers and directions can be quoted too. A direction
    outranks all before it, so only the newest one is owed, and so is each answer since in words of the owner's own: one picked from what was offered
    settles a question and asks for nothing more."""
    text = [*words]
    owed = [*text]
    for run in runs:
        if (direction := redirect_of(run)) is not None:
            text.append(direction)
            owed = [direction]
        elif run.get("kind") == "owner":
            record = run.get("result") or {}
            pairs = owner_pairs(record)
            text += [answer for _, _, answer in pairs]
            owed += [answer for at, _, answer in pairs if answer not in record["questions"][at].get("options", ())]
    return Source("\n".join(text), tuple(sentence for said in owed for sentence in _sentences(said)), read)


def _span(text: str, quote: str) -> tuple[int, int] | None:
    """Where the plain `text` holds the quote."""
    words = _plain(quote)
    at = text.find(words) if words else -1
    return None if at < 0 else (at, at + len(words))


def _passage(text: str, quote: str) -> tuple[int, int] | None:
    """Where the plain `text` holds a passage, which may be given by its first and last words around an ellipsis."""
    if (span := _span(text, quote)) is not None:
        return span
    words = _plain(quote)
    for gap in re.finditer(r"\.\.\.", words):
        first, last = words[:gap.start()].strip(), words[gap.end():].strip()
        if first and last and (at := text.find(first)) >= 0 and (end := text.find(last, at + len(first))) >= 0:
            return at, end + len(last)
    return None


def _pieces(text: str, quote: str) -> list[str]:
    """The quote, or what stands around its ellipses when the plain `text` does not hold it whole: words left out between them are not quoted."""
    return [quote] if _span(text, quote) else [piece.strip() for piece in re.split(r"…|\.\.\.", quote) if piece.strip()]


def honest(request: Request | None, given: Source, criteria: Iterable[str]) -> Request:
    """The account in the owner's words alone. An `asked` entry that quotes something else the planner was given, such as the scope session's reading, goes:
    what that text demands is checked as itself. One that quotes nothing it was given is a miscopy, which proves nothing: it stands in `background`, where
    the critic sees it. Neither is left as an entry to fill in, which no repair could. Nothing here refuses a plan."""
    if request is None:
        return Request(asked=[], left_out=[], background=[])
    text, read, known = _plain(given.text), _plain(given.read), set(criteria)
    asked, miscopied = [], []
    for one in request.asked:
        for piece in _pieces(text, one.quote):
            if _span(text, piece):
                asked.append(Asked(id=one.id, quote=piece, criteria=[name for name in one.criteria if name in known]))
            elif not _span(read, piece):
                miscopied.append(piece)
    return Request(asked=asked, left_out=request.left_out, background=list(dict.fromkeys((*request.background, *miscopied))))


def _left(text: str, spans: Iterable[tuple[int, int]], start: int, end: int) -> list[str]:
    """What of `text` from `start` to `end` no span covers: all of it, or each run of words between them that is more than a joint."""
    inside = sorted((max(first, start), min(last, end)) for first, last in spans if first < end and start < last)
    if not inside:
        return [text[start:end]]
    gaps = zip([start, *accumulate((last for _, last in inside), max)], [*(first for first, _ in inside), end], strict=True)
    return [gap for first, last in gaps if len(_WORD.findall(gap := text[first:last].strip(" ,"))) >= FEW_WORDS]


def unsaid(request: Request | None, given: Source) -> list[str]:
    """The owed words no entry quotes (one that proves nothing does not count), each cut for a prompt, then how many more there are."""
    if request is None:
        return []
    text = _plain(given.text)
    spans = [span for span in (*(_span(text, one.quote) for one in request.asked if one.criteria), *(_span(text, one.quote) for one in request.left_out),
                               *(_passage(text, quote) for quote in request.background)) if span is not None]
    missed, after = [], 0
    for sentence in given.owed:
        plain = _plain(sentence)
        start = max(text.find(plain, after), 0)
        after = start + len(plain)
        missed += [cut(left, SENTENCE_CHARS) for left in _left(text, spans, start, after)]
    more = len(missed) - SHOWN_SENTENCES
    return missed if more <= 0 else [*missed[:SHOWN_SENTENCES], f"and {more} more"]


def served(plan: Mapping[str, Any], criteria: Iterable[str]) -> list[dict[str, Any]]:
    """The owner's words a part serves: each entry one of its criteria proves, with those criteria."""
    cited = set(criteria)
    return [{**one, "criteria": proven} for one in (plan.get("request") or {}).get("asked", ()) if (proven := [name for name in one["criteria"] if name in cited])]


def kept_words(before: Mapping[str, Any], after: Mapping[str, Any], locked: Iterable[str]) -> dict[str, Any]:
    """The revised plan's account, in which every word the `locked` criteria proved before is still theirs: a repair of other parts may not take it, and a
    copy that slipped does not lose it."""
    present = {criterion["id"] for criterion in after["criteria"]}
    asked = [dict(one) for one in after["request"]["asked"]]
    back = set()
    for one in served(before, present.intersection(locked)):
        words = _plain(one["quote"])
        same = [new for new in asked if words in _plain(new["quote"]) and new["criteria"]]
        if any(set(one["criteria"]) <= set(new["criteria"]) for new in same):
            continue
        if same:
            same[0]["criteria"] = list(dict.fromkeys((*same[0]["criteria"], *one["criteria"])))
        else:
            asked.append({**one, "id": f"{one['id']}-kept"})
        back.add(words)
    # What is delivered only in part is asked and left out at once: only an exclusion the repair brought may go.
    already = {_plain(one["quote"]) for one in (before.get("request") or {}).get("left_out", ())}
    return {**after["request"], "asked": asked,
            "left_out": [one for one in after["request"]["left_out"] if (words := _plain(one["quote"])) not in back or words in already]}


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
