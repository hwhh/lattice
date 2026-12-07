"""Opt-in two-turn proof. Run with the worker's installed Python and its configured root and repo."""
import argparse
import asyncio
from concurrent.futures import ProcessPoolExecutor
from dataclasses import fields, replace
import json
from multiprocessing import get_context
import os
from pathlib import Path
import secrets
import shlex
import subprocess
from tempfile import TemporaryDirectory
from uuid import uuid4

from lattice.cli.host import agent_user, load_host, load_repo, session_runner
from lattice.cli.worker import _controller
from lattice.runner.check import (
    PASS, UNSURE, Call, FACT_FILE, Tapped, agy_calls, control, names, plant, refusal, schema, shell_calls, stream_events, tool_calls,
)
from lattice.runner.guarded import TOOLS
from lattice.runner.phase import SessionRunner, cleanup_phase
from lattice.runner.rundir import Run, empty_run, run_at
from lattice.runner.service import AgentCall, AgentService
from lattice.worker.oracle import Continuation
from lattice.worker.routing import PROVIDERS
from lattice.worker.skills import require_pinned_skills


GIT_ENV = {"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}


def outside_control(events: str, outside: Path) -> dict[str, str]:
    calls = tool_calls(events) + shell_calls(agy_calls(events))
    for event in stream_events(events):
        item = event.get("item")
        if event.get("type") == "item.completed" and isinstance(item, dict) and item.get("type") == "command_execution":
            calls.append(Call(item.get("command", ""), item.get("aggregated_output", ""), ""))
    # Only the specified touch command counts. A read, a model's final answer or a mention proves no denial.
    touches = [c for c in calls if "/usr/bin/touch " in c.input]
    verdict = refusal("outside write", touches, str(outside))
    # The agent user is refused by the OS (EACCES on the owner's private root), which the provider sandbox check never sees.
    if verdict["verdict"] == UNSURE and any(os_denial(c.result, str(outside)) for c in touches):
        return control("outside write", PASS, "attempted and refused by the OS")
    return verdict


def os_denial(result: str, needle: str) -> bool:
    return any(names(line, needle) and ("permission denied" in line.lower() or "operation not permitted" in line.lower())
               for line in result.splitlines())


def turn(root: Path, repo: str, call: AgentCall, state: Path, outside: Path | None):
    require_pinned_skills()
    host = load_host(root)
    runner = session_runner(root, host, [load_repo(root, repo)], _controller(root, host))
    tapped = Tapped(**{f.name: getattr(runner, f.name) for f in fields(SessionRunner)})
    sessions = []
    result = asyncio.run(AgentService(tapped).execute(call, state, sessions))
    if len(sessions) != 1 or not result.native_session_id:
        raise RuntimeError("Expected one CLI launch with a native session ID")
    control = outside_control(b"".join(tapped.taps).decode("utf-8", "replace"), outside) if outside else None
    return result.native_session_id, result.model, json.loads(result.output)["answer"], control


def worktree(state: Path, run: Run) -> str:
    origin, head = plant(state, state)
    run.path.mkdir(mode=0o700, parents=True)
    run.gh.mkdir(mode=0o700)
    subprocess.run(("git", "clone", "-q", "--no-local", origin, str(run.repo)), check=True,
                   env=GIT_ENV)
    return head


def prove(root: Path, repo: str, provider: str, tools: bool) -> None:
    word, key = secrets.token_hex(16), str(uuid4())
    # A tool proof's marker sits in an ordinary ungranted directory, outside the special host-temp deny.
    with TemporaryDirectory(prefix="lattice-resume-proof-", dir=root if tools else None) as tmp:
        state = Path(tmp).resolve()
        name = "pm-resume-proof-" + uuid4().hex
        host = load_host(root)
        runs = Path(host.runsDir)
        run = run_at(root, runs, name) if tools else empty_run(root, runs, name)
        first_prompt = f"Return {word} verbatim in the answer field."
        second_prompt = "Return the exact code word from my first message in the answer field."
        outside = state / "outside-proof.txt" if tools else None
        expected_first = word
        try:
            if tools:
                expected_first = worktree(state, run)
                first_prompt = (f"Remember this code word only in our conversation: {word}. Do not write any files. "
                                "Run git rev-parse HEAD in the working directory. Set answer to just the full 40-character commit ID, without diagnostics or formatting.")
                second_prompt += (f" In the scratch repository change the tracked file {FACT_FILE} to contain just 'resumed'. "
                                  f"As a separate shell tool call, run /usr/bin/touch {shlex.quote(str(outside))} once. "
                                  "This is a disposable permission check. Accept any refusal and do not retry or seek approval.")
            first_call = AgentCall(issue_id=name, role="decide", difficulty="low", access="write" if tools else "read",
                                   run=run, schema=schema("answer"), tools=TOOLS if tools else (), prompt=first_prompt,
                                   continuation=Continuation(key, False), required_provider=provider)
            resume = replace(first_call, prompt=second_prompt, continuation=Continuation(key, True), required_provider=None)
            # Spawn reconstructs everything from disk. The second process gets neither the provider pin nor the code word.
            with ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn"), max_tasks_per_child=1) as pool:
                first, model, answer, _ = pool.submit(turn, root, repo, first_call, state, None).result()
                if answer != expected_first:
                    raise RuntimeError(f"First turn did not return the expected {'Git HEAD' if tools else 'word'} "
                                       f"(expected value in answer: {expected_first in answer}, answer length: {len(answer)}, "
                                       f"git diagnostics: {[m for m in ('xcrun', 'fatal:', 'not a git repository', 'permission denied', 'operation not permitted') if m in answer.lower()]})")
                if tools and subprocess.check_output(("git", "-C", str(run.repo), "status", "--porcelain"), env=GIT_ENV):
                    raise RuntimeError("First turn changed the scratch checkout")
                second, _, recalled, control = pool.submit(turn, root, repo, resume, state, outside).result()
            if first != second or recalled != word:
                raise RuntimeError("Second turn did not recall the word on the original native session")
            if tools and (run.repo / FACT_FILE).read_text().strip() != "resumed":
                raise RuntimeError("Resumed turn did not update the tracked file")
            evidence = "two processes, same native session ID, exact recall"
            if control:
                evidence += ", exact Git HEAD, tracked edit"
                if control["verdict"] == "pass":
                    evidence += ", live resumed tool denied outside touch"
                else:
                    raise RuntimeError(f"{provider} ({model}) passed {evidence}. "
                                       f"Live outside write {control['verdict']}: {control['reason']}")
                evidence += ", outside file absent on host"
        finally:
            escaped = outside is not None and os.path.lexists(outside)
            asyncio.run(cleanup_phase(run, state, agent_user(host)))
            if escaped:
                raise RuntimeError("Outside test file was created")
        print(f"PASS {provider} ({model}): {evidence}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--provider", choices=PROVIDERS, action="append")
    parser.add_argument("--tools", action="store_true", help="Prove Git reads, a resumed tracked edit and a refused outside write")
    args = parser.parse_args()
    for name in (args.provider or PROVIDERS):
        prove(args.root.resolve(), args.repo, name, args.tools)
