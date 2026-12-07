"""What `onboard` reads of a repo's CI: every fact Lattice needs of it, each with its owner step (`facts_report`), and the gate's
result on two pull requests the owner names, and what the merge stage needs of GitHub. Nothing is run and nothing is written to GitHub."""

from pathlib import Path

import yaml

from lattice.runner.github import (GithubError, PullRequest, check_runs, commit_sha, evidence_status, file_at, pull_request, runner_count,
                                   squash_allowed, workflow_texts)
from lattice.runner.rundir import base_head, refresh_clone
from lattice.runner.session import Controller
from lattice.stages.facts import read
from lattice.stages.prerequisites import Fact, step
from lattice.worker.profile import RepoProfile

EXPRESSION = "expression (not resolved)"


def pr_problems(controller: Controller, profile: RepoProfile, label: str, number: int, pull: PullRequest, wanted: dict[str, str],
                statuses: bool = False) -> list[str]:
    """The problems with PR `number`, as read in `pull`: it must target the base branch, and each check named in `wanted` must be
    one completed run with that conclusion at its head; `statuses` also reads its head's commit statuses, which a token is granted
    apart from check runs."""
    if pull.baseRefName != profile.base_branch:
        return [f"{label} PR #{number} targets {pull.baseRefName}, not {profile.base_branch}"]
    head, problems = pull.headRefOid, []
    runs = check_runs(controller, profile.github, head)
    for name, conclusion in wanted.items():
        named = [run for run in runs if run.name == name]  # the count `_gate_green` in merge.py makes; that file is left alone
        if len(named) != 1 or named[0].status != "completed":
            problems.append(f"{label} PR #{number}: {name} is not exactly one completed check run at {head} ({len(named)} found)")
        elif named[0].conclusion != conclusion:
            problems.append(f"{label} PR #{number}: {name} ended {named[0].conclusion}, not {conclusion}, at {head}")
    if statuses:
        evidence_status(controller, profile.github, head)
    return problems


def check_contract(root: Path, controller: Controller, profile: RepoProfile, passing: int, broken: int) -> list[str]:
    """Every way the repo falls short, empty when it does not. A clone or `gh` failure, the status read included, raises."""
    base_head(refresh_clone(root, controller, profile.origin), controller, profile.base_branch)
    problems = [] if squash_allowed(controller, profile.github) else ["squash merge is not allowed, or the controller's login cannot push"]
    problems += pr_problems(controller, profile, "passing", passing, pull_request(controller, profile.github, passing),
                            {profile.gate_check: "success", **({profile.reviewer_check: "success"} if profile.reviewer_check else {})}, statuses=True)
    problems += pr_problems(controller, profile, "break", broken, pull_request(controller, profile.github, broken), {profile.gate_check: "failure"})
    return problems


def runs_on_sets(text: str) -> list[list[str]] | None:
    """The labels of each job's `runs-on` in a workflow: a string, a list, or a mapping's `labels`; a `${{ }}` expression is
    `EXPRESSION`. None when the text cannot be read as YAML. Every scalar is read as text, so no date or `on` is converted."""
    try:
        workflow = yaml.load(text, Loader=yaml.BaseLoader)
    except (yaml.YAMLError, ValueError, RecursionError):
        return None
    jobs = workflow.get("jobs") if isinstance(workflow, dict) else None
    found = []
    for job in jobs.values() if isinstance(jobs, dict) else ():
        value = job.get("runs-on") if isinstance(job, dict) else None
        if isinstance(value, dict):
            value = value.get("labels")
        if isinstance(value, str):
            value = [value]
        if isinstance(value, list):
            found.append([EXPRESSION if "${{" in str(label) else str(label) for label in value])
    return found


def _set(value: str | None, field: str) -> str:
    """A setting the project file gives, or the field to set when it does not."""
    return value or f"<{field}: not set in the project file>"


def _ci_steps(profile: RepoProfile, stack: str | None) -> list[str]:
    """The owner-only steps for a repo with no CI: a gate workflow, a ruleset that requires it, and a green run on the base branch."""
    gate = _set(profile.gate_check, "gateCheck")
    workflow = f"add a gate workflow on a GitHub-hosted runner whose job is `{gate}`" + (f", for a project on {stack}" if stack else "")
    reviewer = [f"make a check run named `{profile.reviewer_check}` report on pull request heads"] if profile.reviewer_check else []
    return [workflow + ", and merge it by hand", *reviewer,
            f"create a ruleset on `{profile.base_branch}` requiring the check `{gate}` and `evidence/verified`, after the merge so the check contexts exist",
            f"get a green run of `{_set(profile.main_job, 'mainJob')}` in `{_set(profile.main_workflow, 'mainWorkflow')}` on `{profile.base_branch}`"]


def _ci_fact(controller: Controller, profile: RepoProfile, base: str, workflows: list[str] | None) -> Fact:
    """Whether the base branch holds the main workflow, or, with none named in the project file, any workflow at all (`workflows` is
    None when they could not be read). A failed read is `unknown`, so the other facts still print."""
    if not profile.main_workflow:
        return Fact("ci", "unknown" if workflows is None else "missing")
    try:
        return Fact("ci", "present" if file_at(controller, profile.github, base, profile.main_workflow) else "missing")
    except GithubError:
        return Fact("ci", "unknown")


def _printable(label: str) -> str:
    """A label as plain ASCII on one line: a line break or terminal control character in it is written out."""
    return label.encode("unicode_escape").decode("ascii")


def facts_report(controller: Controller, profile: RepoProfile, undeliverable: str | None, stack: str | None = None) -> tuple[list[str], bool]:
    """Every fact about the repo, one line each with the owner's steps when it is not present, then the runner facts, which are
    information only. `undeliverable` is why the project file leaves the worker unable to deliver to it, if it does. The second value
    is whether any fact is missing or could not be read. A repo that cannot be read raises GithubError, before anything is printed.
    `main-green` has nothing to judge when the repo has no CI."""
    base = commit_sha(controller, profile.github, f"heads/{profile.base_branch}")
    try:
        workflows = workflow_texts(controller, profile.github, profile.base_branch)
    except GithubError:
        workflows = None
    ci = _ci_fact(controller, profile, base, workflows)
    has_ci = bool(profile.main_workflow) and ci.state != "missing"
    read_facts = {fact.name: fact for fact in read(controller, profile, ("ruleset", "main-green", "workflow-push") if has_ci else ("ruleset", "workflow-push"))}
    delivery = Fact("delivery-settings", "present" if undeliverable is None else "missing")
    lines = [f"{profile.github} ({profile.base_branch})"]
    facts = [ci, read_facts["ruleset"], read_facts.get("main-green"), read_facts["workflow-push"], delivery]  # no main-green without CI
    for fact in facts:
        if fact is None:
            lines.append("main-green: not applicable (no CI)")
            continue
        lines.append(f"{fact.name}: {'could not read' if fact.state == 'unknown' else fact.state}")
        if fact.state == "present":
            continue
        if fact.name == "ci":
            steps = _ci_missing_steps(profile, stack, workflows) if fact.state == "missing" else [f"read `{profile.main_workflow or 'the workflows'}` on `{profile.base_branch}` again once GitHub answers"]
        elif fact.name == "delivery-settings":
            steps = [f"{undeliverable}; set them in the project file"]
        else:
            steps = [step(fact, controller)]
        lines += [f"  {number}. {text}" for number, text in enumerate(steps, 1)]
    sets = [None] if workflows is None else [runs_on_sets(text) for text in workflows]
    labels = None if None in sets else sorted({label for found in sets for job in found or () if "self-hosted" in job or EXPRESSION in job for label in job})
    count = runner_count(controller, profile.github)
    lines.append(f"self-hosted runs-on labels (information only): {'unknown' if labels is None else ', '.join(map(_printable, labels)) or 'none'}")
    lines.append(f"registered runners (information only): {'unknown' if count is None else count}"
                 + (" (a just-in-time pool registers none until a job runs)" if count == 0 and labels else ""))
    missing = [fact.name for fact in facts if fact and fact.state != "present"]
    lines.append(f"missing: {', '.join(missing)}" if missing else "all facts present")
    return lines, bool(missing)


def _ci_missing_steps(profile: RepoProfile, stack: str | None, workflows: list[str] | None) -> list[str]:
    """The steps to add CI when the repo is confirmed to have no CI; when it has workflows the project file does not name, the owner names the gate."""
    if profile.main_workflow or not workflows:
        return _ci_steps(profile, stack)
    return ["set `mainWorkflow`/`mainJob` to your gate workflow in the project file"]
