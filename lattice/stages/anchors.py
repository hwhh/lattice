"""Whether a reviewer's blocking claim cites anchors the controller can check: exact quotes of the reviewed text and lines
of files at the reviewed commit. Pure: the caller supplies the text and the line count of a path."""

from collections.abc import Callable, Sequence
import json
import unicodedata

from pydantic import BaseModel, ConfigDict

from lattice.domain.scrub import cut

from .bounds import QUESTION_CHARS, line as one_line

MAX_ANCHORS = 4
QUOTE_CHARS = (12, 1000)
DROPS_CHARS = 1500  # of a park question's QUESTION_CHARS the dropped claims may take, ahead of the cut, so it never removes them


class Line(BaseModel):
    model_config = ConfigDict(strict=True)

    path: str
    line: int


def normal(text: str) -> str:
    """NFKC with every run of whitespace one space, so a quote survives re-wrapping."""
    return " ".join(unicodedata.normalize("NFKC", text).split())


def plain(path: str) -> bool:
    """A repository path git can only read as itself: relative, with no empty, `.` or `..` segment, no leading `:` and no NUL."""
    return not path.startswith(":") and "\0" not in path and all(part not in ("", ".", "..") for part in path.split("/"))


def _unescaped(quote: str) -> str:
    """The quote as one level of JSON string escaping reads it, or itself when it is not such a string."""
    try:
        return json.loads(f'"{quote}"')
    except ValueError:
        return quote


def first_anchors(quotes: Sequence[str], lines: Sequence[Line]) -> tuple[list[str], list[Line]]:
    """The anchors of a claim that count: its first four, quotes before lines. A claim that cites more is checked on these."""
    kept = list(quotes[:MAX_ANCHORS])
    return kept, list(lines[:MAX_ANCHORS - len(kept)])


def refusal(quotes: Sequence[str], lines: Sequence[Line], texts: Sequence[str], lines_of: Callable[[str], int | None]) -> str | None:
    """Why the claim's anchors do not check, else None. Every quote, as written or JSON-unescaped, must sit inside one of
    `texts`; every line must be within the file `lines_of` counts for its path, which is asked only of a plain path."""
    if not quotes and not lines:
        return "no quotes or lines"
    haystacks = [normal(text) for text in texts]
    for raw in quotes:
        forms = {normal(raw), normal(_unescaped(raw))}
        kept = [form for form in forms if QUOTE_CHARS[0] <= len(form) <= QUOTE_CHARS[1]]
        if not kept:
            return f"a quote of {len(normal(raw))} characters; a quote holds {QUOTE_CHARS[0]} to {QUOTE_CHARS[1]}"
        if not any(form in haystack for form in kept for haystack in haystacks):
            return f"{cut(normal(raw), 80)!r} is not in the text it cites"
    for cited in lines:
        count = lines_of(cited.path) if plain(cited.path) else None
        if count is None or not 1 <= cited.line <= count:
            number = str(cited.line) if -10**20 < cited.line < 10**20 else "[out of range]"
            return f"{cut(cited.path, 200)}:{number} is not a line of a file at the reviewed commit"
    return None


def rejected(sev: str, claim: str, why: str) -> dict:
    """The record of a claim the controller dropped for its anchors."""
    return {"sev": sev, "claim": cut(claim, 500), "disposition": "rejected", "reason": f"controller: unevidenced: {why}"}


def bounded_drops(dropped: Sequence[dict]) -> list[dict]:
    """The dropped claims as the queue stores them: at most ten, each claim and reason cut, so a result stays small."""
    return [{**entry, "claim": one_line(entry["claim"], 500), "reason": one_line(entry["reason"], 300)} for entry in dropped[:10]]


def with_drops(asked: str, dropped: list[dict]) -> str:
    """A park question's text: the asked part, cut so the dropped claims that follow fit their budget before the queue's cut."""
    if not dropped:
        return asked
    listed = f" The controller dropped {len(dropped)} unevidenced claim(s), which cannot block:"
    for entry in dropped:
        item = f" {entry['sev']} {entry['claim'][:200]} ({entry['reason'][:200]});"
        if len(listed) + len(item) > DROPS_CHARS:
            break
        listed += item
    return cut(asked, QUESTION_CHARS - len(listed)) + listed
