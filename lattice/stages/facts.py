"""The facts about a repo that Lattice reads live and an owner must fix: each present, missing or unknown (a read that fails is never
a pass). `lattice.stages.prerequisites` parks on them once, naming every one that is not present. Runners, squash merge and served
join `OWNERS` there and `_READERS` here when onboarding reads them."""

import asyncio
from collections.abc import Callable, Iterable

from lattice.runner.app_token import AppTokenError, installation_permissions
from lattice.runner.github import GithubError, RunFailed, has_file, main_green, push_scopes, requires_status_checks, rerun_once
from lattice.runner.session import Controller, app_tokens
from lattice.worker.profile import RepoProfile

from .prerequisites import Fact


def _ruleset(controller: Controller, profile: RepoProfile) -> bool | None:
    return requires_status_checks(controller, profile.github, profile.base_branch)


def _main_green(controller: Controller, profile: RepoProfile, rerun: bool = False) -> bool | RunFailed:
    """The base's declared main gate is green (`RunFailed` when its run finished and is not): a base that holds no main workflow (a confirmed 404; any other failure raises, so unknown), or a profile that names none, declares none.
    With `rerun`, a red first attempt is re-run once (`rerun_once`) and reads as not yet green."""
    if not profile.main_workflow or not has_file(controller, profile.github, f"heads/{profile.base_branch}", profile.main_workflow):
        return True
    found = main_green(controller, profile.github, profile.base_branch, profile.main_workflow, profile.main_job)
    if isinstance(found, RunFailed):
        return False if rerun and rerun_once(controller, profile.github, found) else found
    return found is not None


def _workflow_push(controller: Controller, profile: RepoProfile) -> bool | None:
    """An App's installation token carries no scope header: its right is the installation's `workflows: write`. A classic login's is its `workflow` scope."""
    if controller.app is not None:
        granted = installation_permissions(controller.gh_config, app_tokens(controller.home, controller.app), controller.app, ("workflows", "write"))
        return None if granted is None else granted.get("workflows") == "write"
    scopes = push_scopes(controller)
    return None if scopes is None else "workflow" in scopes


_READERS: dict[str, Callable[[Controller, RepoProfile], bool | RunFailed | None]] = {"ruleset": _ruleset, "main-green": _main_green, "workflow-push": _workflow_push}
# What a session is told at its start leaves out workflow-push: an App's read of it mints a fresh token on purpose, and a session start
# must reuse the cached one.
_TOLD = ("ruleset", "main-green")


def read(controller: Controller, profile: RepoProfile, names: Iterable[str], rerun: bool = False) -> list[Fact]:
    """Each fact as read now; with `rerun` (a merge or its park probe, never a report or a session's brief) main's red first attempt is
    re-run and reads as missing."""
    facts = []
    for name in names:
        try:
            found = _main_green(controller, profile, True) if rerun and name == "main-green" else _READERS[name](controller, profile)
        except (GithubError, AppTokenError):
            found = None
        if isinstance(found, RunFailed):
            facts.append(Fact(name, "failed", found.url))
        else:
            facts.append(Fact(name, "unknown" if found is None else "present" if found else "missing"))
    return facts


async def read_async(controller: Controller, profile: RepoProfile, names: Iterable[str], rerun: bool = False) -> list[Fact]:
    return await asyncio.to_thread(read, controller, profile, names, rerun)


def block(controller: Controller, profiles: Iterable[RepoProfile]) -> dict[str, dict[str, str]]:
    """What a session is told each repo declares, read at its start: `ci` (the base branch holds the main workflow the profile names) or `none`, and
    each fact of `_TOLD`. A read that fails is `unknown`, never a pass, and never stops the session. A local folder has no GitHub to read."""
    return {profile.github: _declared(controller, profile) for profile in profiles if not profile.local}


def _declared(controller: Controller, profile: RepoProfile) -> dict[str, str]:
    try:
        ci = "ci" if profile.main_workflow and has_file(controller, profile.github, f"heads/{profile.base_branch}", profile.main_workflow) else "none"
    except GithubError:
        ci = "unknown"
    return {"ci": ci, **{fact.name: fact.state for fact in read(controller, profile, _TOLD)}}
