"""What the next plan run reads of a park that kept its reviewed candidate (`critic.resume_record`): the candidate, when what
it was reviewed on is still current, else why the plan starts fresh. Pure: the caller says what is current."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from hashlib import sha256
import json
from typing import Any

from lattice.domain.scrub import cut
from lattice.state.worker_history import decided_pairs, owner_pairs
from lattice.worker.skills import SKILL_NAMES

from .critic import PlanRefused, _Finding, kept_findings, named, parts


@dataclass(frozen=True, slots=True)
class Kept:
    source: str  # the park's claim id
    prose: str
    plan: dict
    findings: list[_Finding]
    scope: set[str]  # the parts the next run may change
    skill: str = ""  # the ask's effective skill when it parked; "" in a record from before skills
    assumption: dict | None = None  # the scope session's reading of a vague ask and its done_when; None when it stated none


def _answered_park(runs: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    """The latest plan run that completed or parked, when it is a park the owner has answered or Lattice has decided."""
    for run in reversed(runs):
        parked = run.get("state") == "released" and run.get("kind") == "owner"
        if run.get("stage") == "plan" and (parked or run.get("state") == "completed"):
            return run if parked and (owner_pairs(run.get("result")) or decided_pairs(run.get("result"))) else None
    return None


def _read(record: Mapping[str, Any]) -> tuple[str, dict, list[_Finding], set[str], str, dict | None]:
    heads, plan, prose = record["heads"], record["plan"], record["prose"]
    if record["v"] != 1 or not isinstance(record["ask"], str) or not isinstance(prose, str) or not isinstance(plan, dict):
        raise ValueError("not a version 1 record")
    if not (isinstance(heads, dict) and all(isinstance(key, str) and isinstance(head, str) for key, head in heads.items())):
        raise ValueError("heads")
    if not isinstance(record["policy"], dict) or not (record["parent"] is None or isinstance(record["parent"], dict)):
        raise ValueError("policy or parent")
    skill = record.get("skill", "")  # "" in a record from before skills
    if "skill" in record and skill not in SKILL_NAMES:
        raise ValueError("skill")
    assumption = record.get("assumption")  # absent in a record from before it was kept, or of an ask that stated none
    if assumption is not None and not (
        isinstance(assumption, dict) and assumption.keys() == {"reading", "done_when"} and isinstance(assumption["reading"], str)
        and isinstance(assumption["done_when"], list) and all(isinstance(item, str) for item in assumption["done_when"])
    ):
        raise ValueError("assumption")
    known = parts(prose, plan)
    findings = kept_findings(record["findings"], plan)
    if "scope" not in record:  # a record from before it was stored names the parts its findings do
        return prose, plan, findings, set().union(*(named(plan, one.where) for one in findings)), skill, assumption
    scope = record["scope"]
    if not (isinstance(scope, list) and scope and all(isinstance(name, str) and name in known for name in scope)
            and all(named(plan, one.where) & set(scope) for one in findings)):
        raise ValueError("scope")
    return prose, plan, findings, set(scope), skill, assumption


def kept(
    runs: Sequence[Mapping[str, Any]], *, title: str, description: str, policy: dict, parent: dict | None, heads: dict[str, str],
) -> Kept | str | None:
    """The candidate the owner's latest answered plan park kept, when the ask, settings, parent and bases are as it was reviewed
    on and the owner did not redirect it; else the reason the plan starts fresh; None when there is no such park."""
    park = _answered_park(runs)
    if park is None:
        return None
    if "redirect" in park["result"]:  # a redirect plans afresh
        return "redirected"
    record = park["result"].get("resume")
    if not isinstance(record, dict):
        return "none kept"
    try:
        prose, plan, findings, scope, skill, assumption = _read(record)
    except (KeyError, TypeError, AttributeError, ValueError, PlanRefused) as bad:
        return f"invalid record: {cut(str(bad), 200)}"
    if record["ask"] != sha256(json.dumps([title, description]).encode()).hexdigest():
        return "ask edited"
    if record["policy"] != policy:
        return "settings changed"
    if record["parent"] != parent:
        return "parent changed"
    for key in sorted(record["heads"].keys() | heads.keys()):
        if record["heads"].get(key) != heads.get(key):
            return f"base moved: {key or 'repo'} {record['heads'].get(key)}→{heads.get(key)}"
    return Kept(park["id"], prose, plan, findings, scope, skill, assumption)
