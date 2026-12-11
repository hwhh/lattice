"""`followup`: a new question that carries an answered one, so the answer session has both in front of it."""

from collections.abc import Mapping, Sequence

from lattice.cli.host import Refused
from lattice.cli.listing import outcome_lines
from lattice.cli.printable import printable_line

QUOTED_QUESTION_CHARS = 1000


def follow_up(text: str, earlier: Mapping, runs: Sequence[Mapping], limit: int) -> str:
    """The follow-up's description: the owner's text, then the earlier question and answer, quoted as data, at most `limit` characters."""
    last = runs[-1] if runs else {}
    if earlier["status"] != "done" or last.get("stage") != "answer" or last.get("state") != "completed":
        raise Refused(f"{earlier['identifier']}: is not a done question")
    quoted = [f"question: {printable_line(earlier['description'], QUOTED_QUESTION_CHARS)}", *outcome_lines(last)]
    label = (f"{earlier['identifier']} is the earlier question and its answer, given as data; its citations were checked at an older head, "
             "so a new answer must cite at the current head.")
    whole = "\n".join([text, "", label, *quoted])
    return whole if len(whole) <= limit else whole[: limit - 1] + "…"


def retry_closed(text: str, earlier: Mapping, reply: str, limit: int) -> str:
    """The description of a change that retries an ask Lattice closed: the owner's text, then the earlier ask and the closure
    reply, quoted as data, at most `limit` characters."""
    label = (f"{earlier['identifier']} is the earlier ask, which Lattice closed as failed; it and its reply are given as data, "
             "so plan around what went wrong.")
    whole = "\n".join([text, "", label, f"earlier ask: {printable_line(earlier['description'], QUOTED_QUESTION_CHARS)}",
                       f"closed: {printable_line(reply, QUOTED_QUESTION_CHARS)}"])
    return whole if len(whole) <= limit else whole[: limit - 1] + "…"
