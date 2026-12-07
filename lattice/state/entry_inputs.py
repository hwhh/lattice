"""Validate a context entry and a reader's role before state access."""

from .discovery_inputs import _discovery_text, _evidence
from .queue_inputs import refuse, request_fields, request_text

KINDS = ("finding", "decision", "interface", "gotcha")
FACTS = ("finding", "interface", "gotcha")
# A decision is its writer's reasoning: a checker that read it would inherit the writer's blind spots.
READS = {"planner": KINDS, "builder": KINDS, "critic": FACTS, "verifier": FACTS, "auditor": FACTS}


def entry_input(value: object) -> dict:
    """One kind, the scope (the claimed issue or its project), the text and one to four evidence items."""
    fields = request_fields(value, ("kind", "scope", "text", "evidence"), ("supersedes",))
    evidence = fields["evidence"]
    if fields["kind"] not in KINDS:
        raise refuse("kind")
    if fields["scope"] not in ("issue", "project"):
        raise refuse("scope")
    if not isinstance(evidence, list) or not 1 <= len(evidence) <= 4:
        raise refuse("evidence", "must hold one to four items")
    if "supersedes" in fields:
        request_text(fields["supersedes"], 64, field="supersedes")
    fields["text"] = _discovery_text(fields["text"], 2000, "text")
    fields["evidence"] = [_evidence(item, f"evidence.{index}") for index, item in enumerate(evidence)]
    return fields


def role_kinds(role: object) -> tuple[str, ...]:
    """The kinds a role reads. An unknown role is refused, so a misspelt checker never reads a decision."""
    if not isinstance(role, str) or role not in READS:
        raise refuse("role")
    return READS[role]
