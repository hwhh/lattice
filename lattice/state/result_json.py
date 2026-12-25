"""Iteratively emit the JSON.stringify representation used for completion results."""

from collections.abc import Iterator
from decimal import Decimal
from json.encoder import encode_basestring
from math import isfinite

from .errors import invalid_request
from .events import escape_json_surrogates

MAX_RESULT_BYTES = 262_144  # a plan quotes the ask, which may be 50,000 characters


def _number_text(value: int | float) -> str:
    try:
        number = float(value)
    except OverflowError:
        return "null"
    if not isfinite(number):
        return "null"
    if number == 0:
        return "0"

    # Both runtimes use shortest round-trip digits; ECMAScript uses different notation boundaries.
    shortest = repr(number)
    if 1e-6 <= abs(number) < 1e21:
        return format(Decimal(shortest), "f").removesuffix(".0")
    mantissa, exponent = shortest.split("e")
    return f"{mantissa}e{int(exponent):+d}"


def _quote(value: str) -> str:
    return escape_json_surrogates(encode_basestring(value))


def _array_index(key: str) -> int | None:
    if (0 < len(key) <= 10 and key.isascii() and key.isdecimal()
            and (len(key) == 1 or key[0] != "0")):
        index = int(key)
        if index < 2**32 - 1:
            return index
    return None


def _object_parts(obj: dict[str, object]) -> Iterator[tuple[str, object]]:
    indexes, others = [], []
    for key in obj:
        index = _array_index(key)
        if index is None:
            others.append(key)
        else:
            indexes.append((index, key))
    # ECMAScript enumerates canonical array indexes first, then other keys in insertion order.
    keys = [key for _, key in sorted(indexes)] + others
    for position, key in enumerate(keys):
        yield ("," if position else "") + _quote(key) + ":", obj[key]


def iter_result_json(value: object) -> Iterator[str]:
    pending = [(iter((("", value),)), "")]
    while pending:
        children, close = pending[-1]
        part = next(children, None)
        if part is None:
            pending.pop()
            if close:
                yield close
            continue
        prefix, item = part
        if prefix:
            yield prefix
        if isinstance(item, dict):
            yield "{"
            pending.append((_object_parts(item), "}"))
        elif isinstance(item, list):
            yield "["
            pending.append(((("," if index else "", child) for index, child in enumerate(item)), "]"))
        elif isinstance(item, str):
            yield _quote(item)
        elif item is None:
            yield "null"
        elif item is True:
            yield "true"
        elif item is False:
            yield "false"
        elif isinstance(item, (float, int)):
            yield _number_text(item)
        else:
            raise invalid_request("Completion result must be JSON-serializable")


def result_size(value: object) -> int:
    size = 0
    for part in iter_result_json(value):
        size += len(part.encode("utf-8"))
        if size > MAX_RESULT_BYTES:
            break
    return size
