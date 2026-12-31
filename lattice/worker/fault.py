"""Whose fault a failed session is, by the evidence its CLI gave: the one vocabulary every session error carries."""

import re
from typing import Literal

# usage: the provider's window is spent. provider: it did not answer, or answered with its own error. owner: only a person can put
# it right (a login, a missing or unknown CLI). work: the model answered and the answer cannot be used. unclear: the CLI did not say.
type Whose = Literal["usage", "provider", "owner", "work", "unclear"]

# Claude's own code for an error, the `error` of the message it writes in the model's place. `unknown` says nothing, and `invalid_request`,
# its code for a refusal and a conversation that does not fit, also stands for a blocked network and a login it could not refresh.
_CODES: dict[object, Whose] = {
    **dict.fromkeys(("server_error", "overloaded", "rate_limit"), "provider"),
    **dict.fromkeys(("authentication_failed", "oauth_org_not_allowed", "account_on_hold", "verification_required", "billing_error",
                     "model_not_found", "cloud_credential_error"), "owner"),
    "max_output_tokens": "work",
}
_STATUS = re.compile(r"\b(?:status|API Error):? (\d{3})\b")
_SIGN_IN = re.compile(
    r"/login\b|not logged in|sign in again|invalid api key|authentication (?:required|failed)|not authenticated|unauthenticated"
    r"|credit balance is too low|check your plan and billing|organization has been disabled", re.I)
_LOST = re.compile(
    r"connection (?:to the api was )?(?:error|refused|reset|closed|lost)|unable to connect|socket hang up|stream disconnected|error sending request|timed out"
    r"|response (?:stopped arriving|stalled|never arrived|stream was malformed)|went to sleep before|server error|malformed response|disk quota on it, is full|overloaded|at capacity", re.I)
# The service answered: this conversation does not fit it, or it declines.
_ANSWERED = re.compile(r"context.window|context.length|too long|output token maximum|can't help with this|unable to respond to this request|usage policy", re.I)
_OWNER_STATUS = (401, 402, 403, 404)  # 404: the configured model is not there for this login


class SessionFault(Exception):
    """A failed session: whose fault it is, and the provider and difficulty that met it, which a probe asks again."""

    whose: Whose = "unclear"
    provider: str | None = None
    difficulty: str | None = None
    elsewhere = False  # the call can go on at once: another provider can take it, or this one answers again
    answered = False  # the provider answered a probe after it failed this session
    said = ""  # the model's own words, when it answered with nothing usable

    def __init__(self, *args: object, whose: Whose | None = None, said: str = "") -> None:
        super().__init__(*args)
        if whose is not None:
            self.whose = whose
        if said:
            self.said = said


def permission_denied(error: str) -> bool:
    """Only the CLI's terminal error, never a command's output or a model message."""
    return bool(re.match(r"(?:permission[ _]denied|approval denied|rejected by user)\b", error.strip(), re.I))


def cli_error(text: str, status: object = None, error: str | None = None) -> Whose:
    """Whose fault an error the CLI itself reported is, by its own code where that is plain, else by its HTTP status (or the one its text
    names) and its words. Never given a model's words: they could claim any of these."""
    if error in _CODES:
        return _CODES[error]
    code = status if type(status) is int else int(found[1]) if (found := _STATUS.search(text)) else None
    if code in _OWNER_STATUS or _SIGN_IN.search(text):
        return "owner"
    if code is not None and (code >= 500 or code in (408, 429)):
        return "provider"
    if _ANSWERED.search(text):
        return "work"
    if code is None and _LOST.search(text):
        return "provider"
    return "work" if error == "invalid_request" else "unclear"
