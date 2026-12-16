"""The onboard command: with no pull request, print every fact about a GitHub repo with its owner steps (exit 1 if any is missing); read a repo's CI results on a passing PR and a PR with a planted break, and refuse the repo if they do not
fit; with `--break PATCH`, run a local folder's own gate on its base and with the patch applied, and refuse it if it stays green."""

import argparse
import asyncio
from datetime import UTC, datetime
import os
from pathlib import Path
import re

from lattice.cli.host import Refused, check_root, hidden_paths, load_host, load_member, load_project, load_repo
from lattice.cli.worker import SLOT, _controller
from lattice.eval.any_repo import contract
from lattice.eval.evidence import TIME_FORMAT, write_evidence
from lattice.eval.safe import write_identity
from lattice.gate.local import LocalMergeStage, LocalRefused
from lattice.gate.onboard import check_contract, facts_report
from lattice.gate.recon import ReconRefused, read_patch, recon
from lattice.runner.app_token import AppTokenError
from lattice.runner.github import GithubError, login
from lattice.runner.rundir import ControllerGitError, RunDirError
from lattice.runner.session import Controller, controller_env
from lattice.worker.profile import RepoProfile
from lattice.worker.control import LockBusy, LockUnavailable, locked_state


def _stack_label(text: str) -> str:
    """A stack is printed in the owner steps, so it is a plain label."""
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,40}", text):
        raise argparse.ArgumentTypeError("a stack is letters, digits, `.`, `_` and `-`")
    return text


def _onboard(args: argparse.Namespace) -> int:
    if args.break_patch is not None:
        if args.passing_pr is not None or args.break_pr is not None or args.member is not None or args.stack is not None:
            raise Refused("--break: cannot be used with --passing-pr, --break-pr, --member or --stack")
        _plant_break(args)
        return 0
    if args.passing_pr is None and args.break_pr is None:
        return _read_facts(args)
    if args.stack is not None:
        raise Refused("--stack: cannot be used with --passing-pr or --break-pr")
    if missing := [flag for flag, value in (("--passing-pr", args.passing_pr), ("--break-pr", args.break_pr)) if value is None]:
        raise Refused(f"the following arguments are required: {', '.join(missing)}")
    _read_ci(args)
    return 0


def _github_profile(args: argparse.Namespace, root: Path) -> RepoProfile:
    profile = load_repo(root, args.repo) if args.member is None else load_member(root, args.repo, args.member)
    if profile.local:
        raise Refused(f"profile {profile.name}: local: onboard reads a GitHub repo's CI, which a local folder has none of")
    if not profile.gate_check:
        raise Refused(f"profile {profile.name}: gateCheck: not set: onboard reads that check on the two pull requests")
    return profile


def _facts_member(args: argparse.Namespace, root: Path) -> tuple[RepoProfile, str | None]:
    """The member's profile and why it cannot deliver, for the report, which needs no delivery setting: a repo set up with only `github` and `baseBranch` is the case."""
    members = load_project(root, args.repo).members
    if args.member is None and len(members) != 1:
        raise Refused(f"--repo: project {args.repo} has {len(members)} members ({', '.join(members)}); name one with --member")
    key = args.member if args.member is not None else next(iter(members))
    if key not in members:
        raise Refused(f"--member: {args.repo} has no member {key} (members: {', '.join(members)})")
    if (profile := members[key].reading) is None:
        raise Refused(f"--repo: {args.repo}: {key}: local: onboard reads a GitHub repo's CI, which a local folder has none of")
    return profile, members[key].undeliverable


def _read_facts(args: argparse.Namespace) -> int:
    """Every fact about the repo with its owner steps: exit 0 when none is missing, 1 otherwise."""
    root = check_root(args.root)
    profile, undeliverable = _facts_member(args, root)
    controller = _controller(root, load_host(root))
    os.makedirs(controller.home, mode=0o700, parent_mode=0o700, exist_ok=True)
    try:
        lines, missing = facts_report(controller, profile, undeliverable, args.stack)
    except GithubError as error:
        raise Refused(f"{profile.github}: {error}") from None
    print("\n".join(lines))
    return int(missing)


def _plant_break(args: argparse.Namespace) -> None:
    root = check_root(args.root)
    host = load_host(root)
    profile = load_repo(root, args.repo)
    controller = _controller(root, host)
    hidden = hidden_paths(root, host)
    if profile.local:  # the worker's own start check, before anything is made
        try:
            LocalMergeStage(root, controller, profile, host.sandboxExecBin or "", hidden).check()
        except (LocalRefused, ControllerGitError) as error:
            raise Refused(f"{profile.name}: {error}") from None
    try:
        with locked_state(root, SLOT) as state:  # a worker tick would sweep the runs
            controller.home.mkdir(mode=0o700, exist_ok=True)
            patch = read_patch(args.break_patch)
            line = asyncio.run(recon(root, state, controller, hidden, host.sandboxExecBin, profile, patch))
    except (LockBusy, LockUnavailable):
        raise Refused("--root: a worker or another command holds the slot: stop it first") from None
    except ReconRefused as error:
        raise Refused(f"{profile.name}: {error}") from None
    print(f"{profile.name}: {line}")


def _login(controller: Controller) -> str:
    """The GitHub login the controller's `gh` reports (the App)."""
    try:
        env = controller_env(controller)
    except AppTokenError as error:
        raise GithubError(f"gh api could not run: {error}") from error
    return login(controller.gh_bin, env, controller.home)


def _read_ci(args: argparse.Namespace) -> None:
    root = check_root(args.root)
    host = load_host(root)
    profile = _github_profile(args, root)
    controller = _controller(root, host)
    os.makedirs(controller.home, mode=0o700, parent_mode=0o700, exist_ok=True)  # `state` is the worker's, owner-only
    try:
        problems = check_contract(root, controller, profile, args.passing_pr, args.break_pr)
    except (RunDirError, GithubError) as error:
        raise Refused(f"{profile.github}: {error}") from None
    try:
        controller_login = _login(controller)
    except (RunDirError, GithubError) as error:
        if not problems:  # an outage says nothing about the contract; a contract that already fails is recorded all the same
            raise Refused(f"{profile.github}: {error}") from None
        controller_login = ""
        problems = [*problems, f"the controller login could not be read: {error}"]
    at = datetime.now(UTC).strftime(TIME_FORMAT)
    write_evidence(root, "any-repo", f"onboard-{profile.name}-{at}", {"contract": contract(profile), "ok": not problems, "problems": problems, "at": at})
    if controller_login:  # the Safe verdict needs the identity, a refused onboarding or not
        write_identity(root, controller_login, at)
    if problems:
        raise Refused(*(f"{profile.github}: {problem}" for problem in problems))
    print(f"{profile.github}: {profile.gate_check} is green on PR #{args.passing_pr} and red on PR #{args.break_pr}; "
          f"squash merge allowed; statuses readable; controller login {controller_login}")


def add_onboard(commands: "argparse._SubParsersAction[argparse.ArgumentParser]") -> None:
    parser = commands.add_parser("onboard", allow_abbrev=False)
    parser.add_argument("--repo", required=True, help="repo profile name")
    parser.add_argument("--member", help="the member of a multi-member project whose CI to read (a GitHub repo)")
    parser.add_argument("--stack", type=_stack_label, help="with no pull request: the project's stack (for example python-uv), named in the steps for a repo with no CI")
    parser.add_argument("--passing-pr", type=int, help="a pull request into the base branch whose checks passed (a GitHub repo)")
    parser.add_argument("--break-pr", type=int, help="a pull request into the base branch with a planted break, never merged (a GitHub repo)")
    parser.add_argument("--break", dest="break_patch", metavar="PATCH",
                        help="a patch that breaks the gate; a local folder's gateCmd must exit 0 at the base head and non-zero with it applied")
    parser.set_defaults(run=_onboard)
