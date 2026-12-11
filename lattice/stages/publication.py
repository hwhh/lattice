"""A validated plan published as its issue's children: each chunk becomes a child, each dependency an edge."""

from collections.abc import Mapping, Sequence
import json
from typing import Any

from lattice.domain.graph import Dependency, GraphIssue, WorkGraph
from lattice.worker.difficulty import DEFAULT_BUILD
from lattice.worker.scope import Scope

from .outcome import Advance, Retry
from .plan import reaches

type Chunk = Mapping[str, Any]


def _loop(chunks: Sequence[Chunk]) -> list[str] | None:
    """The chunk ids around the first loop of dependencies, its first repeated last; None when there is no loop."""
    graph = WorkGraph(
        (GraphIssue(id=chunk["id"], parent_id=None, status="todo", identifier=chunk["id"], claimed_by=None)
         for chunk in chunks),
        (Dependency(issue_id=chunk["id"], depends_on_id=other) for chunk in chunks for other in chunk["depends"]),
    )
    return graph.find_cycle()


def _criteria(plan: Mapping[str, Any], chunk: Chunk) -> list[Mapping[str, Any]]:
    return [criterion for criterion in plan["criteria"] if criterion["id"] in chunk["criteria"]]


def _done_when(plan: Mapping[str, Any], chunk: Chunk) -> list[str]:
    """What the chunk's demo and the checks of the criteria it cites say is done; blank entries are dropped."""
    return [text for text in (chunk["demo"], *(criterion["check"] for criterion in _criteria(plan, chunk))) if text.strip()]


def _apart(plan: Mapping[str, Any], chunk: Chunk, inherited: Mapping[str, Sequence[str]]) -> dict[str, list[str]]:
    """The files a plan of `chunk` may not list: those its parent plan's split chunk could not (`inherited`), and each other
    chunk's that no dependency path orders against `chunk`."""
    depends = {one["id"]: one["depends"] for one in plan["chunks"]}
    apart = {name: list(files) for name, files in inherited.items()}
    for one in plan["chunks"]:
        if one["id"] != chunk["id"] and not (reaches(depends, chunk["id"], one["id"]) or reaches(depends, one["id"], chunk["id"])):
            apart[one["id"]] = list(dict.fromkeys([*apart.get(one["id"], []), *one["files"]]))
    return apart


def _child(plan: Mapping[str, Any], chunk: Chunk, inherited: Mapping[str, Sequence[str]], skill: str) -> dict[str, Any]:
    """A chunk marked split is planned by itself, any other is built. Its description is the chunk (with any `blocking`
    findings a cut-out left it) with the criteria it cites, the plan's goal, the plan's slug and depth, which a plan of a split
    chunk names as its parent, a split chunk's unordered siblings' files, and the scope a build reads when no scope session ran
    on the child, with the ask's effective `skill`."""
    scope = Scope(chunk["title"], tuple(_done_when(plan, chunk)), ", ".join(chunk["files"]), tuple(plan["out_of_scope"]),
                  False, DEFAULT_BUILD, DEFAULT_BUILD, skill=skill)
    above = {"slug": plan["slug"], "depth": plan["depth"]}
    apart = {"siblingFiles": _apart(plan, chunk, inherited)} if chunk.get("split") else {}
    description = json.dumps(
        {"goal": plan["goal"], "plan": above, **chunk, "criteria": _criteria(plan, chunk), **apart, "scope": scope.as_wire()},
        indent=2)
    return {"key": chunk["id"], "title": chunk["title"], "description": description,
            "stage": "plan" if chunk.get("split") else "build"}


def parent_scope(plan: Mapping[str, Any]) -> Scope:
    """What the parent's verify checks on the base branch once every block is merged: the plan's own done-when."""
    files = ", ".join(file for chunk in plan["chunks"] for file in chunk["files"])
    return Scope(plan["goal"], tuple(plan["done_when"]), files, tuple(plan["out_of_scope"]), False, DEFAULT_BUILD, DEFAULT_BUILD)


def published(plan: Mapping[str, Any], reason: str, inherited: Mapping[str, Sequence[str]] | None = None, skill: str = "") -> Advance | Retry:
    """The plan claim's outcome: complete it at close, holding the plan, with the chunks published as children; or, when
    their dependencies loop or one has no done-when, a failed run that names the field, so nothing is published."""
    chunks = plan["chunks"]
    loop = _loop(chunks)
    if loop is not None:
        at = next(index for index, chunk in enumerate(chunks) if chunk["id"] == loop[0])
        return Retry(f"plan.chunks.{at}.depends: forms a loop: {' -> '.join(loop)}")
    for at, chunk in enumerate(chunks):
        if not _done_when(plan, chunk):
            return Retry(f"plan.chunks.{at}: has no done-when")
    edges = [{"issue": chunk["id"], "dependsOn": other} for chunk in chunks for other in chunk["depends"]]
    return Advance("close", reason, plan, {"children": [_child(plan, chunk, inherited or {}, skill) for chunk in chunks], "edges": edges})
