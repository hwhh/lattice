"""The plan command: a planner session and a critic's review on a repo, its blocks printed; nothing is filed, published or queued."""

import argparse
import asyncio
from pathlib import Path

from lattice.cli.host import HostConfig, Refused, check_root, load_host, load_repo, session_runner
from lattice.cli.printable import printable_line
from lattice.cli.worker import SLOT, _controller
from lattice.gate.ready import ToolMissing, merge_path, require_tools
from lattice.runner.rundir import RunDirError
from lattice.runner.service import NoConfiguredExecutor
from lattice.runner.session import Controller
from lattice.stages.critic import PlanQuestion, critic_rules
from lattice.stages.plan import PlanRefused, PlanStage, plan_schema
from lattice.stages.readonly import ReadOnlySession, placeholder_attempt, solo
from lattice.worker.oracle import OracleProtocolError
from lattice.worker.control import locked_state
from lattice.worker.oracle_process import OracleProcessError
from lattice.worker.profile import RepoProfile
from lattice.worker.scope import SCOPE_TOOLS
from lattice.worker.skills import PinError, require_pinned_skills

ASK_BYTES = 32 * 1024


def _stage(root: Path, host: HostConfig, profile: RepoProfile, controller: Controller) -> PlanStage:
    try:  # plan-check runs on the merge PATH, so the worker's own start check of its tools applies
        require_tools(controller)
    except ToolMissing as error:
        raise Refused(f"ghBin: {error}") from None
    try:
        require_pinned_skills()
        critic_rules()
    except PinError as error:
        raise Refused(f"the pinned skills: {error}") from None
    runner = session_runner(root, host, [profile], controller)
    session = ReadOnlySession(
        root=root, controller=controller, runner=runner, targets=solo(profile, goal=True),
        role="plan", difficulty="high", tools=SCOPE_TOOLS, schema=plan_schema(),
    )
    stage = PlanStage(session, merge_path(controller), [profile])
    try:
        stage.check()
    except NoConfiguredExecutor as error:
        raise Refused(str(error)) from None
    except OracleProtocolError:
        raise Refused("--root and the host.json paths: one is a path the session settings cannot name "
                      "(a `..` part or a pattern character)") from None
    return stage


async def _plan(stage: PlanStage, state: Path, repo: str, ask: str) -> list[str]:
    planned = await stage.run(placeholder_attempt(state, "plan"), repo=repo, ask=ask)
    lines = [f"project goal: {label}"] if (label := planned.base.goal_label()) else []
    blocking = {chunk["id"]: chunk.get("blocking", []) for chunk in planned.plan["chunks"]}
    for block in planned.blocks:
        lines.append(f"block {printable_line(block.id)}: {printable_line(block.title)}")
        lines.extend(f"  blocking: {printable_line(one['sev'])} {printable_line(one['claim'])} Fix: {printable_line(one['fix'])}"
                     for one in blocking[block.id])
        lines.extend(f"  done-when: {printable_line(text)}" for text in block.done_when)
        lines.extend(f"  bad input: {printable_line(text)}" for text in block.bad_inputs)
        lines.append("  needs: " + (", ".join(printable_line(need) for need in block.needs) or "none"))
        lines.append("  files: " + ", ".join(printable_line(path) for path in block.files))
    lines.append(f"review: {printable_line(planned.review)}")
    lines.extend(f"note: {printable_line(note)}" for note in planned.notes)
    return lines


def plan(args: argparse.Namespace) -> int:
    root = check_root(args.root)
    host, profile, ask = load_host(root), load_repo(root, args.repo), args.text
    if not ask.strip():
        raise Refused("text: must not be empty")
    if len(ask.encode("utf-8")) > ASK_BYTES:
        raise Refused("text: is too long")
    controller = _controller(root, host)
    stage = _stage(root, host, profile, controller)
    with locked_state(root, SLOT) as state:  # the worker's slot: a plan never runs beside a worker
        controller.home.mkdir(mode=0o700, exist_ok=True)
        try:
            lines = asyncio.run(_plan(stage, state, profile.name, ask))
        except PlanRefused as error:
            raise Refused(*error.args) from None
        except PlanQuestion as error:  # whole, not cut to the 300 characters a refusal is
            for question in error.args:
                print(f"question: {printable_line(question['q'])}\nrecommendation: {printable_line(question['recommendation'])}")
            return 1
        except (OracleProtocolError, OracleProcessError, RunDirError) as error:
            raise Refused(f"a planner or critic session failed: {error}") from None
    print("\n".join(lines))
    return 0
