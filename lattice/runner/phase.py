"""Run one agent session in its run directory, and prove nothing of it is left."""

import asyncio
from dataclasses import dataclass, field, replace
from math import ceil
from pathlib import Path
import shlex
from time import monotonic
from typing import Any, Literal

from lattice.state.executors import write_session_quota
from lattice.worker.oracle import NativeContinuation, OracleArtifact, OracleProtocolError, Session
from lattice.runner.claude import PROVIDER, OracleStream, claude_argv, compact_json
from lattice.worker.oracle_process import OracleProcessError, cleanup_oracle_process, run_readonly_process
from lattice.worker.agent_user import AgentUser
from lattice.worker.routing import FallbackPolicy, Route

from .antigravity import PROVIDER as ANTIGRAVITY, AntigravityStream, antigravity_argv, tool_authority
from .codex import PROVIDER as CODEX, CodexStream, codex_argv, strict_schema
from .inrun import InRunError, make_dir, write_file
from .kept import is_kept
from .policy import OLLAMA, refusal
from .rundir import Run, remove
from .session import Controller, Host, session_env


class LaunchDeadline(OracleProcessError):
    """The shared call deadline leaves too little time to start another session."""


@dataclass(frozen=True, slots=True)
class SessionSpec:
    """One session, whatever runs it: `run` holds the work directory; `access` is `read` or `write` (may edit its clone,
    never holds a GitHub credential)."""

    run: Run
    prompt: str
    schema: dict
    tools: tuple[str, ...]
    route: Route
    max_turns: int
    deadline_ms: int
    access: Literal["read", "write"] = "read"
    add_dirs: tuple[Path, ...] = ()
    fallback: bool = False
    continuation: NativeContinuation | None = None
    role: str = "build"
    refused: dict[str, str] = field(default_factory=dict)  # providers refused as ineligible for this call, and why


@dataclass(frozen=True, slots=True)
class SessionRunner:
    """The one place a session is started across Claude, Codex, Antigravity, and Ollama."""

    root: Path
    host: Host
    controller: Controller
    claude_bin: Path
    codex_bin: Path | None = None
    antigravity_bin: Path | None = None
    health: dict[str, Any] = field(default_factory=dict, repr=False, compare=False, hash=False)
    ollama_url: str | None = None
    ollama_routing: FallbackPolicy = FallbackPolicy()

    def launch(self, spec: SessionSpec) -> tuple[bytes | None, tuple[str, ...]]:
        """The schema file, if any, and the native invocation."""
        provider = spec.route.provider
        if reason := refusal(provider, spec.access, tools=spec.tools, add_dirs=spec.add_dirs,
                             continuation=spec.continuation, run=spec.run):
            raise OracleProtocolError(reason)
        if provider not in (PROVIDER, CODEX, ANTIGRAVITY, OLLAMA):
            raise OracleProtocolError("Route is not a registered executor route")
        if provider == OLLAMA and self.ollama_url is None:
            raise OracleProtocolError("No Ollama URL is configured")
        run = spec.run
        work_dirs = tuple(path for path in spec.add_dirs if path != run.pictures)
        if any(path not in (run.path / "brief", run.build_git) or spec.access != "write" for path in work_dirs):
            raise OracleProtocolError("Unexpected session workspace")
        if provider == ANTIGRAVITY:
            argv = antigravity_argv(self.antigravity_bin, spec.route, run, spec.add_dirs, spec.continuation)
            if spec.continuation and spec.continuation.resume:
                authority = tool_authority(run, Path(argv[0]), self._env(spec), spec.add_dirs)
                if spec.continuation.tool_authority != authority:
                    raise OracleProtocolError("Antigravity conversation workspace changed")
            return compact_json(spec.schema), argv
        if provider == CODEX:
            if self.codex_bin is None:
                raise OracleProtocolError("No Codex binary is configured")
            argv = codex_argv(self.codex_bin, spec.route, run, work_dirs, spec.continuation)
            return compact_json(strict_schema(spec.schema)), argv
        return None, claude_argv(
            self.claude_bin, spec.route, max_turns=spec.max_turns, schema=spec.schema,
            add_dirs=spec.add_dirs, continuation=spec.continuation,
        )

    def _arm(self, spec: SessionSpec) -> tuple[str, ...]:
        schema, argv = self.launch(spec)
        run = spec.run
        try:
            if spec.access != "read":
                make_dir(run.path, run.cache)
            if any(not path.is_dir(follow_symlinks=False) for path in spec.add_dirs):
                raise OracleProtocolError("Missing or linked session workspace")
            if schema is not None:
                write_file(run.path, run.settings, schema)
        except InRunError as error:  # a session left a link where the owner writes
            raise OracleProtocolError(f"The run directory holds {error}") from error
        return argv

    def _env(self, spec: SessionSpec) -> dict[str, str]:
        return session_env(self.host, spec.run.gh, gh_bin=self.controller.gh_bin, cache=None if spec.access == "read" else spec.run.cache)

    def _stream(self, spec: SessionSpec, env: dict[str, str]):
        provider, model = spec.route.provider, spec.route.model
        if provider == CODEX:
            env.pop("CLAUDE_CONFIG_DIR", None)
            return CodexStream(model, spec.schema, empty=spec.run.empty)
        if provider == ANTIGRAVITY:
            env.pop("CLAUDE_CONFIG_DIR", None)
            tools = spec.access == "write" or bool(spec.tools or spec.add_dirs)
            return AntigravityStream(model, spec.schema, spec.continuation, tools=tools, prefix=self._prefix(spec))
        if provider == OLLAMA:
            if self.ollama_url is None:
                raise OracleProtocolError("No Ollama URL is configured")
            env.pop("CLAUDE_CONFIG_DIR", None)
            env.update(
                ANTHROPIC_BASE_URL=self.ollama_url,
                ANTHROPIC_AUTH_TOKEN="ollama",
                ANTHROPIC_API_KEY="ollama",
                ANTHROPIC_DEFAULT_HAIKU_MODEL=model,
                ANTHROPIC_DEFAULT_SONNET_MODEL=model,
                ANTHROPIC_DEFAULT_OPUS_MODEL=model,
                CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
            )
        return OracleStream(model, spec.run.repo, empty=spec.run.empty, resumed=spec.continuation is not None and spec.continuation.resume)

    @staticmethod
    def _prefix(spec: SessionSpec) -> str:
        return f"cd {shlex.quote(str(spec.run.repo))} && "

    def _prompt(self, spec: SessionSpec) -> str:
        prompt = spec.prompt
        if spec.access == "read":
            prompt += "\n\nThis task is read-only. Do not modify files or external state."
            if not spec.tools:
                prompt += " Answer from the provided information without calling tools except to return the structured result."
            elif spec.route.provider in (CODEX, ANTIGRAVITY):
                # Pinned roles assume named file tools and no shell.
                prompt += (
                    " Use native read tools or read-only shell commands within your CLI permissions to inspect the repository. "
                    "This replaces the no-shell restriction and the Read, Grep and Glob instructions for inspection only."
                )
        if spec.route.provider == CODEX:
            prompt += "\nReturn the final JSON object directly, matching the response schema with no output wrapper."
        if spec.route.provider == ANTIGRAVITY and (spec.access == "write" or spec.tools):
            # Added folders can change the shell's starting directory. Require the same explicit checkout in receipts.
            prompt += f"\n\nBegin every shell command with `{self._prefix(spec).rstrip()}`."
        return prompt

    async def run(
        self, spec: SessionSpec, state_dir: Path, sessions: list[Session], *, deadline: float | None = None, launch_floor_ms: int = 0,
    ) -> OracleArtifact:
        """Failures are the stream's and the process's own exceptions; the caller maps them."""
        argv = await asyncio.to_thread(self._arm, spec)
        env = self._env(spec)
        stream = self._stream(spec, env)
        authority = None
        if spec.route.provider == ANTIGRAVITY and spec.continuation and not spec.continuation.resume:
            authority = tool_authority(spec.run, Path(argv[0]), env, spec.add_dirs)
        prompt = self._prompt(spec)
        if spec.route.provider == ANTIGRAVITY:
            prompt += "\nReturn only one JSON object matching this JSON Schema.\n" + compact_json(spec.schema).decode()
            prompt = compact_json({"event": "user", "message": {"content": prompt}}).decode() + "\n"
        remaining_ms = spec.deadline_ms if deadline is None else (deadline - monotonic()) * 1000
        if remaining_ms <= 0 or remaining_ms < launch_floor_ms:
            raise LaunchDeadline("Agent call has insufficient time to launch")
        session = Session(stream, spec.fallback, spec.role, spec.refused)
        sessions.append(session)
        try:
            artifact = await run_readonly_process(
                state_dir, spec.run.path.name, argv=argv, cwd=spec.run.repo, env=env, prompt=prompt,
                deadline_ms=ceil(remaining_ms), stream=stream, agent=self.controller.agent,
            )
            return replace(artifact, tool_authority=authority) if authority else artifact
        finally:
            session.ended = monotonic()
            if spec.route.provider == PROVIDER and isinstance(stream, OracleStream) and stream.quota:
                await asyncio.to_thread(write_session_quota, self.root, stream.quota, stream.quota_at)


async def cleanup_phase(run: Run, state_dir: Path, agent: AgentUser) -> None:
    """Prove the process group gone, then remove the run directory unless its build may carry on; unproven keeps the directory. Repeatable."""
    await cleanup_oracle_process(state_dir, run.path.name, agent)
    if not is_kept(run.root, run.path.name):
        remove(run, agent)
