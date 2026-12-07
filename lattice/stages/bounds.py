"""The cut the queue applies to a question before it stores one: settle uses it, and decide consults the park cut the same way."""

from collections.abc import Mapping, Sequence
from typing import Any

from lattice.domain.scrub import one_line

QUESTION_CHARS = 4000


def line(text: str, limit: int) -> str:
    """One line cut to the queue's limit; raises UnicodeEncodeError for text the queue would refuse."""
    cut = one_line(text, limit)
    cut.encode("utf-8")
    return cut


def question(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        **item, "q": line(item["q"], QUESTION_CHARS), "options": [line(option, 300) for option in item["options"][:3]],
        "recommendation": line(item["recommendation"], 300),
    }


def questions(items: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """A park's questions as the queue stores them: the first five, each cut."""
    return [question(item) for item in items[:5]]
