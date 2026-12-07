"""Text rules shared by the request validators."""

import re

# ECMAScript String.trim includes BOM but excludes several of Python's whitespace characters.
TRIM = (
    "\u0009\u000a\u000b\u000c\u000d\u0020\u00a0\u1680\u2000\u2001\u2002\u2003\u2004"
    "\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
)
_SURROGATE = re.compile(r"[\ud800-\udfff]")
_KEY_NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")


def key_name(name: object) -> str:
    # Only a plain identifier is echoed; any other key (lone surrogate, huge, control) is refused unnamed.
    return name if isinstance(name, str) and _KEY_NAME.fullmatch(name) else "(unnamed key)"
