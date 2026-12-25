"""Whose fault a failed session is, by the evidence its CLI gave: the one vocabulary every session error carries."""

import re
from typing import Literal

# usage: the provider's window is spent. provider: it did not answer, or answered with its own error. owner: only a person can put
# it right (a login, a missing or unknown CLI). work: the model answered and the answer cannot be used. unclear: the CLI did not say.
type Whose = Literal["usage", "provider", "owner", "work", "unclear"]

_STATUS = re.compile(r"\b(?:status|API Error):? (\d{3})\b")
_SIGN_IN = re.compile(
    r"/login\b|not logged in|sign in again|invalid api key|authentication (?:required|failed)|not authenticated|unauthenticated"
    r"|credit balance is too low|check your plan and billing", re.I)
_LOST = re.compile(
    r"^API Error\b|connection (?:error|refused|reset|closed)|stream disconnected|error sending request|timed out|overloaded|at capacity", re.I)
_OWNER_STATUS = (401, 402, 403, 404)  # 404: the configured model is not there for this login


class SessionFault(Exception):
    """A failed session: whose fault it is, and the provider and difficulty that met it, which a probe asks again."""

    whose: Whose = "unclear"
    provider: str | None = None
    difficulty: str | None = None
    elsewhere = False  # another provider can take the call now
    said = ""  # the model's own words, when it answered with nothing usable

    def __init__(self, *args: object, whose: Whose | None = None, said: str = "") -> None:
        super().__init__(*args)
        if whose is not None:
            self.whose = whose
        if said:
            self.said = said


def cli_error(text: str, status: object = None) -> Whose:
    """Whose fault an error the CLI itself reported is, by its HTTP status (else the one its text names) and its words. Never given a
    model's words: they could claim any of these."""
    code = status if type(status) is int else int(found[1]) if (found := _STATUS.search(text)) else None
    if code in _OWNER_STATUS or _SIGN_IN.search(text):
        return "owner"
    if code is not None:
        return "provider" if code >= 500 or code == 408 else "unclear"
    return "provider" if _LOST.search(text) else "unclear"
