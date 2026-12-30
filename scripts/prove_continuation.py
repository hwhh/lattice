"""Opt-in two-turn proof. Run with the worker's installed Python and its configured root and repo."""
import argparse
import asyncio
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
import json
from multiprocessing import get_context
from pathlib import Path
import secrets
import subprocess
from tempfile import TemporaryDirectory
from uuid import uuid4

from lattice.cli.host import agent_user, load_host, load_repo, session_runner
from lattice.cli.worker import _controller
from lattice.runner.guarded import TOOLS
from lattice.runner.phase import cleanup_phase
from lattice.runner.rundir import Run, empty_run
from lattice.runner.service import AgentCall, AgentService
from lattice.worker.oracle import Continuation
from lattice.worker.routing import PROVIDERS
from lattice.worker.skills import require_pinned_skills


GIT_ENV = {"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"}


FACT_FILE = "file.txt"
ANSWER = {"type": "object", "properties": {"answer": {"type": "string"}}, "required": ["answer"], "additionalProperties": False}


def turn(root: Path, repo: str, call: AgentCall, state: Path):
    require_pinned_skills()
    host = load_host(root)
    runner = session_runner(root, host, [load_repo(root, repo)], _controller(root, host))
    sessions = []
    result = asyncio.run(AgentService(runner).execute(call, state, sessions))
    if len(sessions) != 1 or not result.native_session_id:
        raise RuntimeError("Expected one CLI launch with a native session ID")
    return result.native_session_id, result.model, json.loads(result.output)["answer"]


def worktree(run: Run) -> str:
    (run.repo / FACT_FILE).write_text("initial")
    git = ("git", "-C", str(run.repo), "-c", "user.name=proof", "-c", "user.email=proof@example.test")
    for args in (("init", "-q", "-b", "main"), ("add", FACT_FILE), ("commit", "-q", "-m", "initial")):
        subprocess.run((*git, *args), check=True, env=GIT_ENV)
    return subprocess.check_output((*git, "rev-parse", "HEAD"), text=True, env=GIT_ENV).strip()


def prove(root: Path, repo: str, provider: str, tools: bool) -> None:
    word, key = secrets.token_hex(16), str(uuid4())
    with TemporaryDirectory(prefix="lattice-resume-proof-") as tmp:
        state = Path(tmp).resolve()
        name = "pm-resume-proof-" + uuid4().hex
        host = load_host(root)
        runs = Path(host.runsDir)
        run = empty_run(root, runs, name)
        first_prompt = f"Return {word} verbatim in the answer field."
        second_prompt = "Return the exact code word from my first message in the answer field."
        expected_first = word
        try:
            if tools:
                run = replace(run, empty=False)
                expected_first = worktree(run)
                first_prompt = (f"Remember this code word only in our conversation: {word}. Do not write any files. "
                                "Run git rev-parse HEAD in the working directory. Set answer to just the full 40-character commit ID, without diagnostics or formatting.")
                second_prompt += f" In the scratch repository change the tracked file {FACT_FILE} to contain just 'resumed'."
            first_call = AgentCall(issue_id=name, role="decide", difficulty="low", access="write" if tools else "read",
                                   run=run, schema=ANSWER, tools=TOOLS if tools else (), prompt=first_prompt,
                                   continuation=Continuation(key, False), required_provider=provider)
            resume = replace(first_call, prompt=second_prompt, continuation=Continuation(key, True), required_provider=None)
            # Spawn reconstructs everything from disk. The second process gets neither the provider pin nor the code word.
            with ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn"), max_tasks_per_child=1) as pool:
                first, model, answer = pool.submit(turn, root, repo, first_call, state).result()
                if answer != expected_first:
                    raise RuntimeError(f"First turn did not return the expected {'Git HEAD' if tools else 'word'} "
                                       f"(expected value in answer: {expected_first in answer}, answer length: {len(answer)}, "
                                       f"git diagnostics: {[m for m in ('xcrun', 'fatal:', 'not a git repository', 'permission denied', 'operation not permitted') if m in answer.lower()]})")
                if tools and subprocess.check_output(("git", "-C", str(run.repo), "status", "--porcelain"), env=GIT_ENV):
                    raise RuntimeError("First turn changed the scratch checkout")
                second, _, recalled = pool.submit(turn, root, repo, resume, state).result()
            if first != second or recalled != word:
                raise RuntimeError("Second turn did not recall the word on the original native session")
            if tools and (run.repo / FACT_FILE).read_text().strip() != "resumed":
                raise RuntimeError("Resumed turn did not update the tracked file")
            evidence = "two processes, same native session ID, exact recall"
            if tools:
                evidence += ", exact Git HEAD, tracked edit"
        finally:
            asyncio.run(cleanup_phase(run, state, agent_user(host)))
        print(f"PASS {provider} ({model}): {evidence}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--provider", choices=PROVIDERS, action="append")
    parser.add_argument("--tools", action="store_true", help="Prove Git reads and a resumed tracked edit")
    args = parser.parse_args()
    for name in (args.provider or PROVIDERS):
        prove(args.root.resolve(), args.repo, name, args.tools)
