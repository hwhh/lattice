"""The plain-words summary an agent may add to its result: display text, so a bad one is dropped, never refused."""

import unicodedata
from typing import Any

from .scrub import scrub

SUMMARY_CHARS = 600
DISPLAY_FORMAT_RULE = (
    "Formatting: Lattice renders agent-written text (answers, plans, questions, replies, comments, and transcripts) as "
    "Markdown with Mermaid diagram support (```mermaid fenced code blocks). Use clean Markdown, and use Mermaid charts "
    "when a diagram clarifies architecture, flow, state, or dependencies (keep JSON envelopes and single-line summaries within their rules)."
)
SUMMARY_RULE = (
    f"at most {SUMMARY_CHARS} characters, in plain everyday words, written as 'I', with no code, file names, commands, PR numbers "
    "or jargon. Line 1 is one bold sentence with the outcome. Then only the lines that apply, each on its own line and one short "
    "sentence: **What:** what changed or what you found; **How:** the approach; **Why:** the reason, when it is not obvious; "
    "**Proof:** what you checked and what you did not. Example: \"**I added a dark mode switch and it works.**\\n**What:** "
    "The settings page has a new switch.\\n**Proof:** I flipped it and reloaded; I did not check phones.\""
)


def summary_of(value: object) -> str | None:
    """The cleaned summary, or None when the value is not a string or the cleaned text is empty, too long or holds a control character other than a line break. Format characters are removed; line breaks stay."""
    if not isinstance(value, str):
        return None
    # Format characters (a right-to-left override, a zero-width space) can make a displayed line misleading: strip them.
    visible = "".join(char for char in value.encode("utf-8", "replace").decode("utf-8") if unicodedata.category(char) != "Cf")
    visible = scrub(visible).replace("\r\n", "\n")
    # Judged before the spaces are collapsed, or str.split would turn a lone \r or a vertical tab into a space.
    if any(unicodedata.category(char) == "Cc" and char not in "\n\t" for char in visible):
        return None
    text = "\n".join(line for raw in visible.split("\n") if (line := " ".join(raw.split())))
    if not text or len(text) > SUMMARY_CHARS:
        return None
    return text


def tidied(output: dict) -> dict:
    """The output with its summary cleaned or, when it is no good, removed."""
    rest = {key: value for key, value in output.items() if key != "summary"}
    if (said := summary_of(output.get("summary"))) is not None:
        rest["summary"] = said
    return rest


def tidied_result(result: Any) -> Any:
    """A posted result with its summary, at result.summary or result.output.summary, cleaned or removed: the queue stores
    only this, so every reader can show a stored summary as it is."""
    if not isinstance(result, dict):
        return result
    result = tidied(result)
    output = result.get("output")
    return {**result, "output": tidied(output)} if isinstance(output, dict) else result
