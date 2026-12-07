"""Read a stored session's four token counts as the same measure whichever provider ran it."""

from ..worker.prices import normalised
from .executors import model_family


def _codex(raw_model: bytes | None) -> bool:
    return model_family(normalised(model_name(raw_model)) or "") == "codex"


def model_name(raw: bytes | None) -> str:
    """A stored model label read as bytes (so invalid UTF-8 cannot fail the query): its ASCII text, or "" when absent or not ASCII."""
    return raw.decode("ascii") if raw and raw.isascii() else ""


def priced_counts(raw_model: bytes | None, counts):
    """The (input, output, cache read, cache write) to price a session run by the stored model label `raw_model` by: Codex's input
    includes its cached input, so it is read as uncached like every other provider's; a count the session did not record stays None."""
    input_tokens, output, cached, written = counts
    if _codex(raw_model) and type(input_tokens) is int and type(cached) is int:
        input_tokens = input_tokens - cached if cached <= input_tokens else None
    return [input_tokens, output, cached, written]


def session_counts(raw_model: bytes | None, counts):
    """`priced_counts` as shown and spent: a Codex session's cache write it did not record reads as 0, as its older spans recorded none."""
    values = priced_counts(raw_model, counts)
    if _codex(raw_model) and values[3] is None:
        values[3] = 0
    return values
