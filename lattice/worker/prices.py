"""What a measured session would cost at the providers' API rates, as of PRICES_DATE: a figure to compare runs by, not a bill.

One table, keyed by the normalised model id. Every rate is USD per million tokens. A session whose price cannot be told is None,
never 0: an unknown or missing model, a missing or negative counter, or a count the model's rate card cannot price."""

from collections.abc import Mapping
import re
from typing import NamedTuple

PRICES_DATE = "2026-11-28"
PRICES_BASIS = "at API rates"
_DATED = re.compile(r"-\d{8}$")


class Rates(NamedTuple):
    input: float
    cache_write: float
    cache_read: float
    output: float


class Card(NamedTuple):
    family: str  # "claude": counts are priced as recorded; "codex": input is the uncached part, and cache writes are unpriced
    rates: Rates
    threshold: int = 0  # a prompt over this many tokens is priced at `long_rates`, applied to the whole request; 0: no such line
    long_rates: Rates | None = None  # None: a session over the line is unpriced


# Claude cache writes at the one-hour rate (2x input): the Claude CLI's every recorded write is one-hour (tests/reference/fixtures/providers).
PRICES: dict[str, Card] = {
    "claude-opus-5-5": Card("claude", Rates(4, 8, 0.20, 20)),
    "claude-sonnet-5-5": Card("claude", Rates(2, 4, 0.10, 10)),
    "claude-haiku-5-5": Card("claude", Rates(0.10, 0.20, 0.01, 0.50), 100_000, Rates(0.50, 1.00, 0.05, 2.50)),
    # A Codex session's usage sums its model requests and records no turns, so which of them crossed the line is never known.
    "gpt-6.2-astra": Card("codex", Rates(8, 0, 0.40, 40), 272_000),
}


def normalised(model: object) -> str | None:
    """A stored model label as the table's key: lowercase, without a trailing `-YYYYMMDD` snapshot date."""
    return _DATED.sub("", model.lower()) if isinstance(model, str) else None


def _counts(tokens: Mapping[str, object] | None) -> list[int] | None:
    values = [tokens.get(name) for name in ("input", "output", "cacheRead", "cacheCreation")] if tokens is not None else []
    return None if len(values) != 4 or any(type(value) is not int or value < 0 for value in values) else values  # ty: ignore[invalid-explicit-return]


def session_cost(model: object, tokens: Mapping[str, object] | None, turns: object = None) -> float | None:
    """The session's cost in USD, or None when it cannot be priced. `tokens` are the session's four counts as the trace reads
    them (a Codex session's already split into uncached input and cache read); `turns` is how many model turns it took."""
    card = PRICES.get(normalised(model) or "")
    counts = _counts(tokens)
    if card is None or counts is None:
        return None
    uncached, output, read, written = counts
    rates = card.rates
    if card.family == "codex" and written:
        return None  # how long a cache write lived is not recorded, and the price depends on it
    if card.threshold and uncached + read + written > card.threshold:
        if card.long_rates is None or turns != 1:
            return None  # no rates over the line, or one of several turns may have been under it
        rates = card.long_rates
    cost = uncached * rates.input + written * rates.cache_write + read * rates.cache_read + output * rates.output
    return round(cost / 1_000_000, 6)
