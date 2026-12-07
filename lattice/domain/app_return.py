"""The native app's return URL: the one place its shape is decided, for host.json and the API's startup."""

import re

_LABEL = r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
_SEGMENT = r"(?!\.{1,2}(?:/|$))[A-Za-z0-9._~-]+"
_APP_RETURN = re.compile(rf"{_LABEL}(?:\.{_LABEL})+:/{_SEGMENT}(?:/{_SEGMENT})*", re.ASCII)
_MAX_LENGTH = 200


def app_return_url(value: str) -> str:
    """A reverse-DNS scheme of DNS labels, `:/`, then a path: no host, query, fragment or dot segment, so it never reaches a web origin."""
    if len(value) > _MAX_LENGTH or not _APP_RETURN.fullmatch(value) or not value[0].isalpha():
        raise ValueError("must be a reverse-DNS scheme, then :/, then a path, like com.example.app:/oauth/callback")
    return value
