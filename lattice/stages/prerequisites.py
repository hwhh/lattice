"""The one park for a repo that lacks something an owner must fix. `lattice.stages.facts` reads each fact live; a stage that already
knows one is missing (a refused workflow push, main's red run) parks with the same code, naming it, so the worker's probe re-reads it."""

import re
import shlex
from collections.abc import Sequence
from typing import Literal, NamedTuple

from lattice.runner.session import Controller
from lattice.state.park import FAILED, PREREQUISITES as PREFIX, UNKNOWN

from .outcome import Park
from .results import question

State = Literal["present", "missing", "unknown", "failed"]
MARKS = {"unknown": UNKNOWN, "failed": FAILED}
WORDS = {"missing": "missing", "unknown": "could not read", "failed": "failed"}
OWNERS = {
    "ruleset": "create a ruleset on the base branch requiring the gate check and `evidence/verified`: an active ruleset with Require status checks and at least one required check",
    "main-green": "get the base branch's main workflow green: a finished green run of the profile's mainJob in its mainWorkflow at the base head",
    "workflow-push": "let the push login push a workflow file",
}
# GitHub's own refusal of a push that changes a workflow file: "refusing to allow a Personal Access Token to create or update workflow
# `.github/workflows/ci.yml` without `workflow` scope" (an App: "... without `workflows` permission"). Nothing else maps to workflow-push.
_WORKFLOW_REFUSAL = re.compile(r"refusing to allow .{1,80} to create or update workflow `[^`\n]+` without `workflows?` (?:scope|permission)", re.IGNORECASE)


class Fact(NamedTuple):
    name: str
    state: State
    run: str = ""  # the address of a failed fact's run


def step(fact: Fact, controller: Controller) -> str:
    """Who fixes the fact and how; the push login's own step, for the login this controller has."""
    if fact.state == "failed":
        return f"the run {fact.run} finished and is not green: re-run it, or land the fix outside Lattice (the merge gate holds every merge while main is red)"
    if fact.name != "workflow-push":
        return OWNERS[fact.name]
    if controller.app is not None:
        return "grant the GitHub App Workflows: write (its Repository permissions), then accept the new permission on the installation"
    return f"`GH_CONFIG_DIR={shlex.quote(str(controller.gh_config))} {shlex.quote(str(controller.gh_bin))} auth refresh -h github.com -s workflow --insecure-storage`"


def workflow_refusal(text: str) -> bool:
    return _WORKFLOW_REFUSAL.search(text) is not None


def park(facts: Sequence[Fact], controller: Controller, detail: str = "") -> Park:
    """The park for every fact that is not present: it names each, what is wrong and who fixes it."""
    lines = [f"- {fact.name} ({WORDS[fact.state]}): {step(fact, controller)}" for fact in facts]
    ask = "How should it proceed? The repo is missing prerequisites. The issue resumes once each reads present:\n" + "\n".join(lines)
    return Park("prerequisites", PREFIX + ",".join(fact.name + MARKS.get(fact.state, "") for fact in facts), question(f"{ask}\n{detail}" if detail else ask))
