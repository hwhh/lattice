"""The issue hierarchy and dependency graph for an ordered work snapshot."""

from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from typing import Literal

type Status = Literal["backlog", "todo", "in_progress", "in_review", "done", "canceled"]
type ReadinessState = Literal[
    "ready", "blocked", "waiting_on_children", "claimed", "active", "unplanned", "paused", "resolved"
]

RESOLVED_STATUSES = ("done", "canceled")


@dataclass(frozen=True, slots=True)
class GraphIssue:
    id: str
    parent_id: str | None
    status: Status
    identifier: str
    claimed_by: str | None
    paused_at: str | None = None
    # The issue whose failed live check filed this one as its repair, or the finished ask this one publishes: it has no parent, yet belongs to that issue's ask.
    repair_for: str | None = None


@dataclass(frozen=True, slots=True)
class Dependency:
    issue_id: str
    depends_on_id: str


@dataclass(frozen=True, slots=True)
class EffectiveBlocker:
    blocker_id: str
    via_id: str | None = None


@dataclass(frozen=True, slots=True)
class Readiness:
    state: ReadinessState
    reasons: list[str]
    blocker_ids: list[str]


@dataclass(frozen=True, slots=True)
class CloseChild:
    status: Status
    resolved: bool


class WorkGraph:
    """An issue waits for its children and its direct and inherited blockers."""

    def __init__(self, issues: Iterable[GraphIssue], dependencies: Iterable[Dependency]):
        self._issues = {issue.id: issue for issue in issues}
        self._children: dict[str, list[str]] = {}
        self._blockers: dict[str, list[str]] = {}
        self._dependents: dict[str, list[str]] = {}
        self._resolved: dict[str, bool] = {}
        self._reverse: dict[str, list[str]] | None = None

        for issue in self._issues.values():
            if issue.parent_id and issue.parent_id in self._issues:
                self._children.setdefault(issue.parent_id, []).append(issue.id)
        for dependency in dependencies:
            issue_id, blocker_id = dependency.issue_id, dependency.depends_on_id
            if issue_id in self._issues and blocker_id in self._issues:
                self._blockers.setdefault(issue_id, []).append(blocker_id)
                self._dependents.setdefault(blocker_id, []).append(issue_id)

    def get(self, issue_id: str) -> GraphIssue | None:
        return self._issues.get(issue_id)

    def ids(self) -> Iterator[str]:
        return iter(self._issues)

    def children(self, issue_id: str) -> list[str]:
        return self._children.get(issue_id, [])

    def blockers(self, issue_id: str) -> list[str]:
        return self._blockers.get(issue_id, [])

    def dependents(self, issue_id: str) -> list[str]:
        return self._dependents.get(issue_id, [])

    def ancestors(self, issue_id: str) -> list[str]:
        result: list[str] = []
        seen: set[str] = set()
        issue = self.get(issue_id)
        while issue and issue.parent_id and issue.parent_id not in seen:
            parent = self.get(issue.parent_id)
            if parent is None:
                break
            result.append(parent.id)
            seen.add(parent.id)
            issue = parent
        return result

    def owners(self, issue_id: str) -> list[str]:
        """The issues whose ask this issue is part of, nearest first: its parent, or for a failed live check's repair the issue
        that check judged, or for a publish part the ask it publishes. Only pausing follows it; waits and blockers follow `parent_id` alone."""
        result: list[str] = []
        seen = {issue_id}
        issue = self.get(issue_id)
        while issue and (owner_id := issue.parent_id or issue.repair_for) and owner_id not in seen:
            issue = self.get(owner_id)
            if issue is None:
                break
            result.append(owner_id)
            seen.add(owner_id)
        return result

    def descendants(self, issue_id: str) -> list[str]:
        result: list[str] = []
        stack = self.children(issue_id).copy()
        while stack:
            child = stack.pop()
            result.append(child)
            stack.extend(self.children(child))
        return result

    def is_resolved(self, issue_id: str) -> bool:
        """A done or canceled issue is resolved when its whole subtree is resolved."""
        if issue_id in self._resolved:
            return self._resolved[issue_id]

        stack = [(issue_id, iter(self.children(issue_id)))]
        visiting = {issue_id}
        while stack:
            current, children = stack[-1]
            issue = self.get(current)
            if issue is None or issue.status not in RESOLVED_STATUSES:
                break

            child = next(children, None)
            if child is None:
                self._resolved[current] = True
                stack.pop()
                visiting.remove(current)
            elif child not in self._resolved:
                if child in visiting:
                    raise ValueError(f"Parent cycle while resolving issue {issue_id}")
                visiting.add(child)
                stack.append((child, iter(self.children(child))))
            elif not self._resolved[child]:
                break

        # An unresolved child leaves every still-pending ancestor unresolved.
        for current, _ in stack:
            self._resolved[current] = False
        return self._resolved[issue_id]

    def effective_blockers(self, issue_id: str) -> list[EffectiveBlocker]:
        result = [EffectiveBlocker(blocker_id) for blocker_id in self.blockers(issue_id)]
        for ancestor_id in self.ancestors(issue_id):
            for blocker_id in self.blockers(ancestor_id):
                result.append(EffectiveBlocker(blocker_id, ancestor_id))
        return result

    def waits_on(self, issue_id: str) -> list[str]:
        return self.children(issue_id) + [
            blocker.blocker_id for blocker in self.effective_blockers(issue_id)
        ]

    def is_unblocked(self, issue_id: str) -> bool:
        return all(self.is_resolved(other) for other in self.waits_on(issue_id))

    def paused_by(self, issue_id: str) -> str | None:
        """The id of the issue itself or of its nearest owner (see `owners`) that is paused, else None, whatever the issue's own status."""
        return next((id_ for id_ in (issue_id, *self.owners(issue_id)) if self._issues[id_].paused_at), None)

    def readiness(self, issue_id: str) -> Readiness:
        issue = self.get(issue_id)
        if issue is None:
            raise ValueError(f"Unknown issue {issue_id}")
        if issue.status in RESOLVED_STATUSES:
            return Readiness("resolved", [], [])

        open_blockers = [
            blocker
            for blocker in self.effective_blockers(issue_id)
            if not self.is_resolved(blocker.blocker_id)
        ]
        open_children = [child for child in self.children(issue_id) if not self.is_resolved(child)]
        blocker_ids = list(dict.fromkeys(blocker.blocker_id for blocker in open_blockers))
        reasons: list[str] = []
        for blocker in open_blockers:
            label = self.label(blocker.blocker_id)
            if blocker.via_id:
                reasons.append(f"Inherited from {self.label(blocker.via_id)}: blocked by {label}")
            else:
                reasons.append(f"Blocked by {label}")
        if open_children:
            reasons.append(f"Waiting on {len(open_children)} unresolved sub-issue(s)")

        if paused_by := self.paused_by(issue_id):
            reason = "Paused" if paused_by == issue_id else f"Paused with {self.label(paused_by)}"
            return Readiness("paused", [reason, *reasons], blocker_ids)
        if issue.claimed_by:
            return Readiness("claimed", [f"Claimed by {issue.claimed_by}", *reasons], blocker_ids)
        if issue.status in ("in_progress", "in_review"):
            return Readiness("active", reasons, blocker_ids)
        if issue.status == "backlog":
            return Readiness("unplanned", ["In backlog", *reasons], blocker_ids)
        if open_blockers:
            return Readiness("blocked", reasons, blocker_ids)
        if open_children:
            return Readiness("waiting_on_children", reasons, blocker_ids)
        return Readiness("ready", [], [])

    def find_cycle(self) -> list[str] | None:
        """Return the first cycle in wait order, with its start repeated at the end."""
        done: set[str] = set()
        for start in self.ids():
            if start in done:
                continue
            path = [start]
            visiting = {start: 0}
            stack = [self.waits_on(start)]
            while stack:
                if not stack[-1]:
                    stack.pop()
                    finished = path.pop()
                    del visiting[finished]
                    done.add(finished)
                    continue
                next_id = stack[-1].pop()
                if next_id in visiting:
                    return [*path[visiting[next_id]:], next_id]
                if next_id not in done:
                    visiting[next_id] = len(path)
                    path.append(next_id)
                    stack.append(self.waits_on(next_id))
        return None

    def unblock_count(self, issue_id: str) -> int:
        """Count unresolved issues that transitively wait on this issue."""
        reverse = self._reverse_wait_for()
        seen: set[str] = set()
        stack = reverse.get(issue_id, []).copy()
        while stack:
            other = stack.pop()
            if other in seen or other == issue_id:
                continue
            seen.add(other)
            stack.extend(reverse.get(other, []))
        return sum(not self.is_resolved(other) for other in seen)

    def label(self, issue_id: str) -> str:
        issue = self.get(issue_id)
        return issue.identifier if issue is not None else issue_id

    def _reverse_wait_for(self) -> dict[str, list[str]]:
        if self._reverse is None:
            reverse: dict[str, list[str]] = {}
            for issue_id in self.ids():
                for target in self.waits_on(issue_id):
                    reverse.setdefault(target, []).append(issue_id)
            self._reverse = reverse
        return self._reverse


def close_verdict(children: Sequence[CloseChild]) -> Literal["done", "canceled"] | None:
    """Close a parent once all its children resolve and at least one exists."""
    if not children or not all(child.resolved for child in children):
        return None
    return "done" if any(child.status == "done" for child in children) else "canceled"
