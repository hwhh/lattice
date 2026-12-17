"""Take the one credential a session reads by design out of free text."""

from collections.abc import Mapping
from itertools import count
import os
import re
from string import ascii_letters, digits
from typing import Any

_GITHUB_TOKEN = re.compile(r"gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,}")
_WORD = ascii_letters + digits + "_"
_MARKER = re.compile(r"\[hidden\]")
NAMED_CHARS = 80
_SYSTEM_PATH = re.compile(r"(?<![\w.:/-])/(?:Users|home|private|var|tmp|opt|Volumes|Library)(?:/[^\s'\"`<>|)\]}]*)?")


def scrub(text: str) -> str:
    """The text with each GitHub token shape replaced by `[hidden]`. Any other secret in it stays."""
    return _GITHUB_TOKEN.sub("[hidden]", text)


def cut(text: str, limit: int) -> str:
    """The first `limit` characters of `text`, scrubbed whole first: a cut first could leave part of a token that no longer matches."""
    return scrub(text)[:limit]


def from_cut(text: str) -> str:
    """`text` without its leading run of word characters, then scrubbed: a window that starts inside a token keeps a suffix with no
    `gh*_` prefix, which no scrub can match, so the whole run goes, however long; a token starting after it is matched whole."""
    return scrub(text.lstrip(_WORD))


def tail(text: str, limit: int) -> str:
    """The last `limit` characters of `text`, scrubbed whole first, so no token is left in it to be cut. A cut inside a `[hidden]`
    marker drops the marker's rest rather than keep a fragment of it."""
    whole = scrub(text)
    start = max(len(whole) - limit, 0)
    marker = next((found for found in _MARKER.finditer(whole) if found.start() < start < found.end()), None)
    return whole[marker.end() if marker else start:]


def one_line(text: str, limit: int) -> str:
    """`text` on one line, scrubbed whole, then cut to `limit` characters."""
    return cut(" ".join(text.split()), limit)


def named(title: str) -> str:
    """How text Lattice writes for a person names an ask: its title in quotes, on one printable line and shortened when long, never its
    identifier. A control character goes, since a comment refuses a NUL."""
    whole = scrub(" ".join("".join(char if char.isprintable() else " " for char in title).split()))
    return f'"{whole}"' if len(whole) <= NAMED_CHARS else f'"{whole[:NAMED_CHARS - 1].rstrip()}…"'


def scrub_all(value: Any) -> Any:
    """`value` with every string in it scrubbed, string mapping keys included, through mappings, lists and tuples; anything else as it
    is. A key that scrubs to one already taken gets the next free number after it (`[hidden] 2`), so no entry is lost. It walks an
    explicit stack, so a result nested deeper than Python's recursion limit is scrubbed rather than raising."""
    root: list[Any] = [value]
    pending: list[tuple[Any, Any, Any]] = [(root, 0, value)]
    while pending:
        parent, slot, item = pending.pop()
        if isinstance(item, str):
            parent[slot] = scrub(item)
        elif isinstance(item, Mapping):
            scrubbed: dict[Any, Any] = {}
            for key, child in item.items():
                new = scrub(key) if isinstance(key, str) else key
                if new in scrubbed and isinstance(new, str):
                    new = next(f"{new} {number}" for number in count(2) if f"{new} {number}" not in scrubbed)
                scrubbed[new] = None
                pending.append((scrubbed, new, child))
            parent[slot] = scrubbed
        elif isinstance(item, list | tuple):
            parent[slot] = [None] * len(item)
            pending.extend((parent[slot], index, child) for index, child in enumerate(item))
        else:
            parent[slot] = item
    return root[0]


def unpathed(text: str, *places: str) -> str:
    """`text` with each of `places` (this Mac's home, root and temp folders), as spelled or with its links followed, and any other absolute path under a home or
    system folder, replaced by `(path)`: for what leaves the Mac, where a repository may be public."""
    spelled = sorted({path for place in places if place for path in (place.rstrip("/"), os.path.realpath(place).rstrip("/")) if path}, key=len, reverse=True)
    for path in spelled:
        text = re.sub(re.escape(path), "(path)", text, flags=re.IGNORECASE)
    return _SYSTEM_PATH.sub("(path)", text)
