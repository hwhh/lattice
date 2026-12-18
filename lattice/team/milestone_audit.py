"""Read the verified milestone in a fresh checkout under the same claim. Only the controller can authorize a repair."""

import asyncio
from functools import cache

from lattice.domain.scrub import cut
from lattice.runner.rundir import clone_path
from lattice.stages.outcome import Attempt, Retry
from lattice.stages.readonly import MemberBase, ReadOnlyBase, ReadOnlySession
from lattice.worker.scope import whole_scope

from .audit import AuditRefused, Finding, audit_prompt, findings, refusal


def _listed(found: list[Finding], session: ReadOnlySession, base: ReadOnlyBase) -> list[str]:
    """Check each path and optional line at the pinned commit, keeping duplicate claims as independent obligations."""
    count = cache(session.line_counts(base))
    listed = []
    for item in found:
        if refusal(item, lambda path: len(path) <= 1000 and count(path) is not None):
            return []
        if any(cite.line and cite.line > (count(cite.path) or 0) for cite in item.evidence):
            return []
        where = ", ".join(cite.path + (f":{cite.line}" if cite.line else "") for cite in item.evidence)
        listed.append(cut(f"Audit {item.part}: {item.claim} ({where})".replace("\0", ""), 1000))
    return listed


async def milestone_audit(session: ReadOnlySession, attempt: Attempt, head: str) -> list[str] | Retry:
    """The verify checkout goes away first. The dispatcher owns cleanup of the replacement, even on a crash."""
    await session.cleanup(attempt.state, attempt.request_id)
    scope = whole_scope(attempt.runs)
    if scope is None:
        return Retry("missing milestone scope")
    target, = session.targets
    clone = clone_path(session.root, target.origin)
    base = ReadOnlyBase((MemberBase(target, clone, head, False),))
    issue = attempt.job.issue
    merges = {leaf.leaf: leaf.merge for leaf in attempt.landed}
    children = [{"title": child.title, "merge": merges.get(child.identifier)} for child in attempt.job.children]
    _, _, artifact = await session.run(attempt, lambda head: audit_prompt(
        head=head, title=issue.title, description=issue.description, children=children, scope=scope,
    ), base=base)
    try:
        found = findings(artifact.output)
    except AuditRefused:
        return Retry("malformed milestone audit")
    listed = await asyncio.to_thread(_listed, found, session, base)
    return Retry("invalid milestone audit evidence") if found and not listed else listed
