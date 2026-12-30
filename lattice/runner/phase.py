"""Run one agent session in its run directory, and prove nothing of it is left."""

import asyncio
from dataclasses import dataclass, field, replace
from math import ceil
import os
from pathlib import Path
import shlex
from tempfile import gettempdir
from time import monotonic
from typing import Any, Literal

from lattice.state.executors import write_session_quota
from lattice.worker.oracle import NativeContinuation, OracleArtifact, OracleProtocolError, Session
from lattice.runner.claude import PROVIDER, OracleStream, claude_argv, compact_json, readonly_settings, write_settings
from lattice.worker.oracle_process import OracleCleanupError, OracleProcessError, cleanup_oracle_process, run_readonly_process
from lattice.worker.agent_user import AgentUser
from lattice.worker.provider_usage import ANTIGRAVITY_AUTH_ENV, ANTIGRAVITY_LOGIN, ANTIGRAVITY_PROFILE
from lattice.worker.routing import FallbackPolicy, Route

from .antigravity import (
    PROVIDER as ANTIGRAVITY, AntigravityStream, agent_tools, prepare_antigravity, prepare_tools, restore_tool_policy,
    session_home, tool_authority, tool_settings, unproven,
)
from .codex import (
    CONTAINER_OPTIONS, EMPTY_RUN_OPTIONS, PROVIDER as CODEX, CodexStream, codex_argv, read_overrides, runtime_note,
    strict_schema, write_overrides,
)
from .confined import Hidden, confined_readonly_argv
from .inrun import InRunError, make_dir, write_file
from .kept import is_kept
from .policy import OLLAMA, Policy, build_policy, refusal, tool_session
from .rundir import Run, remove
from .session import HELD_OUT, HELD_OUT_FILES, Controller, Host, session_env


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
    sandbox_exec: Path | None = None
    health: dict[str, Any] = field(default_factory=dict, repr=False, compare=False, hash=False)
    ollama_url: str | None = None
    ollama_routing: FallbackPolicy = FallbackPolicy()

    def policy(self, spec: SessionSpec) -> Policy:
        """The one policy of this call, which every adapter states in its own CLI's settings."""
        return build_policy(
            spec.access, spec.run, held=[self.root / name for name in HELD_OUT],
            held_files=[self.root / "host.json", *(self.root / name for name in HELD_OUT_FILES)], home=self.host.home,
            claude_config=self.host.claude_config, controller_gh=self.controller.gh_config,
            add_dirs=spec.add_dirs,
        )

    def launch(self, spec: SessionSpec) -> tuple[bytes, tuple[str, ...]]:
        """The session's settings (or schema for Codex/Antigravity) and argv."""
        provider = spec.route.provider
        if reason := refusal(provider, spec.access, tools=spec.tools, add_dirs=spec.add_dirs,
                             continuation=spec.continuation, run=spec.run):
            raise OracleProtocolError(reason)
        if provider not in (PROVIDER, CODEX, ANTIGRAVITY, OLLAMA):
            raise OracleProtocolError("Route is not a registered executor route")
        if provider == OLLAMA and self.ollama_url is None:
            raise OracleProtocolError("No Ollama URL is configured")
        policy = self.policy(spec)
        if provider == CODEX:
            return self._launch_codex(spec, policy)
        if provider == ANTIGRAVITY:
            return self._launch_antigravity(spec, policy)
        if spec.access == "read":
            settings = readonly_settings(spec.tools, policy)
        else:
            settings = write_settings(spec.tools)
        argv = claude_argv(
            self.claude_bin, spec.run.settings, spec.route, tools=spec.tools, max_turns=spec.max_turns,
            schema=spec.schema, add_dirs=spec.add_dirs,
            continuation=spec.continuation,
        )
        return settings, argv

    def _launch_antigravity(self, spec: SessionSpec, policy: Policy) -> tuple[bytes, tuple[str, ...]]:
        """Launch Antigravity. A read call with tools or added folders runs on the CLI's own sandbox, a write call without
        it; a tool-free one under seatbelt confinement. Both hide its own login folder `~/.gemini` and the controller's home."""
        if self.sandbox_exec is None:
            raise OracleProtocolError("Antigravity requires sandboxExecBin confinement")
        if reason := unproven(self.antigravity_bin, spec.access, spec.tools, spec.add_dirs, self.controller.agent):
            raise OracleProtocolError(reason)
        hidden_dirs = [*policy.hidden_dirs, self.host.home / ".gemini", self.controller.home]
        if tool_session(spec.access, spec.tools, spec.add_dirs):
            login = self.host.home / ANTIGRAVITY_PROFILE / ANTIGRAVITY_LOGIN
            settings = tool_settings(
                spec.run, policy, access=spec.access, host_tmp=Path(gettempdir()), hidden_dirs=hidden_dirs,
                hidden_files=[*policy.hidden_files, login],
            )
            schema, argv = prepare_tools(spec.run, self.antigravity_bin, spec.route, spec.schema, settings, spec.add_dirs, spec.continuation,
                                          sandbox=spec.access == "read")
            if spec.continuation and spec.continuation.resume:
                home = spec.run.path / "tmp" / f"agy-{spec.continuation.scope_key}"
                env = self._env(spec)
                self._antigravity_env(spec, env, home)
                tool_authority(spec.run, argv, env, spec.access, spec.tools, spec.add_dirs, spec.continuation)
            return schema, argv
        hidden = Hidden(hidden_dirs, policy.hidden_files)
        schema_bytes, inner = prepare_antigravity(spec.run, self.antigravity_bin, spec.route, spec.schema, spec.continuation)
        return schema_bytes, confined_readonly_argv(spec.run, hidden, self.sandbox_exec, inner,
                                                     self.host.home / ANTIGRAVITY_PROFILE)

    def _codex_extra_read(self, codex: Path) -> list[Path]:
        """Host runtime directories (`CommandLineTools`, `path_prepend`) a Codex read session needs for `git` and `python3`."""
        extra: list[Path] = []
        clt = Path("/Library/Developer/CommandLineTools")
        if clt.is_dir():
            extra.append(clt)
        for raw in self.host.path_prepend:
            path = Path(raw)
            if path.is_absolute() and path.exists() and not path.is_relative_to(self.root):
                extra.append(path)
        if any(Path(p).is_relative_to("/opt/homebrew") for p in (*self.host.path_prepend, str(codex))):
            extra.append(Path("/opt/homebrew"))
        return extra

    def _launch_codex(self, spec: SessionSpec, policy: Policy) -> tuple[bytes, tuple[str, ...]]:
        """Launch Codex in read or write mode."""
        if self.codex_bin is None:
            raise OracleProtocolError("No Codex binary is configured")
        codex = self.codex_bin.resolve()
        if spec.access == "read":
            overrides = read_overrides(spec.run, codex, policy, (*self._codex_extra_read(codex), *spec.add_dirs))
        else:
            overrides = write_overrides(spec.run)
        if spec.run.empty:
            overrides += EMPTY_RUN_OPTIONS
        elif not os.path.lexists(spec.run.repo / ".git"):
            overrides += CONTAINER_OPTIONS
        argv = codex_argv(codex, spec.route, spec.run.settings, overrides, spec.continuation)
        return compact_json(strict_schema(spec.schema)), argv

    def _arm(self, spec: SessionSpec) -> tuple[str, ...]:
        settings, argv = self.launch(spec)
        run = spec.run
        try:
            if spec.access != "read":
                make_dir(run.path, run.cache)
            if spec.route.provider == ANTIGRAVITY:
                make_dir(run.path, run.path / "tmp")
            write_file(run.path, run.settings, settings)
        except InRunError as error:  # a session left a link where the owner writes
            raise OracleProtocolError(f"The run directory holds {error}") from error
        return argv

    def _env(self, spec: SessionSpec) -> dict[str, str]:
        return session_env(self.host, spec.run.gh, gh_bin=self.controller.gh_bin, cache=None if spec.access == "read" else spec.run.cache)

    @staticmethod
    def _antigravity_env(spec: SessionSpec, env: dict[str, str], home: Path) -> None:
        env.pop("CLAUDE_CONFIG_DIR", None)
        env.update(ANTIGRAVITY_AUTH_ENV)
        env["TMPDIR"] = str(spec.run.cache if spec.access != "read" else spec.run.path / "tmp")
        env["HOME"] = str(home)

    def _stream(self, spec: SessionSpec, env: dict[str, str]):
        provider, model = spec.route.provider, spec.route.model
        if provider == CODEX:
            env.pop("CLAUDE_CONFIG_DIR", None)
            env["CODEX_HOME"] = str(self.host.home / ".codex")
            return CodexStream(model, spec.schema, empty=spec.run.empty)
        if provider == ANTIGRAVITY:
            tools = tool_session(spec.access, spec.tools, spec.add_dirs)
            home = session_home(spec.run.path, self.host.home, spec.continuation, agent_tools(spec.access, spec.tools) if tools else None)
            self._antigravity_env(spec, env, home)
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
        return OracleStream(model, spec.tools, spec.run.repo, resumed=spec.continuation is not None and spec.continuation.resume)

    @staticmethod
    def _prefix(spec: SessionSpec) -> str:
        return f"cd {shlex.quote(str(spec.run.repo))} && "

    def _prompt(self, spec: SessionSpec) -> str:
        if spec.route.provider == ANTIGRAVITY and tool_session(spec.access, spec.tools, spec.add_dirs):
            # Any added folder moves the CLI's shell off the clone (spike A10b): each command starts there again.
            return f"{spec.prompt}\n\nRuntime note: the shell does not start in the clone. Begin every command with `{self._prefix(spec).rstrip()}`."
        if spec.route.provider != CODEX:
            return spec.prompt
        return f"{spec.prompt}\n\n{runtime_note(spec.access, bool(spec.tools))}"

    async def run(
        self, spec: SessionSpec, state_dir: Path, sessions: list[Session], *, deadline: float | None = None, launch_floor_ms: int = 0,
    ) -> OracleArtifact:
        """Failures are the stream's and the process's own exceptions; the caller maps them."""
        argv = await asyncio.to_thread(self._arm, spec)
        env = self._env(spec)
        stream = self._stream(spec, env)
        authority = None
        if spec.route.provider == ANTIGRAVITY and spec.continuation and tool_session(spec.access, spec.tools, spec.add_dirs):
            authority = tool_authority(spec.run, argv, env, spec.access, spec.tools, spec.add_dirs, spec.continuation)
        cwd = spec.run.repo
        prompt = self._prompt(spec)
        if spec.route.provider == ANTIGRAVITY:
            if not tool_session(spec.access, spec.tools, spec.add_dirs):
                cwd = Path(env["HOME"]) / "work"
            prompt += "\nReturn only one JSON object matching this JSON Schema.\n" + compact_json(spec.schema).decode()
            prompt = compact_json({"event": "user", "message": {"content": prompt}}).decode() + "\n"
        remaining_ms = spec.deadline_ms if deadline is None else (deadline - monotonic()) * 1000
        if remaining_ms <= 0 or remaining_ms < launch_floor_ms:
            raise LaunchDeadline("Agent call has insufficient time to launch")
        session = Session(stream, spec.fallback, spec.role, spec.refused)
        sessions.append(session)
        try:
            artifact = await run_readonly_process(
                state_dir, spec.run.path.name, argv=argv, cwd=cwd, env=env, prompt=prompt,
                deadline_ms=ceil(remaining_ms), stream=stream, agent=self.controller.agent,
            )
        except (OracleProtocolError, OracleProcessError) as error:
            # The supervisor has torn down the process group unless it reports unproven cleanup.
            if authority is not None and not isinstance(error, OracleCleanupError):
                restore_tool_policy(spec.run.path, Path(env["HOME"]), agent_tools(spec.access, spec.tools))
            raise
        else:
            if authority is not None:
                restore_tool_policy(spec.run.path, Path(env["HOME"]), agent_tools(spec.access, spec.tools))
                return replace(artifact, tool_authority=authority)
            return artifact
        finally:
            session.ended = monotonic()
            if spec.route.provider == PROVIDER and isinstance(stream, OracleStream) and stream.quota:
                await asyncio.to_thread(write_session_quota, self.root, stream.quota, stream.quota_at)


async def cleanup_phase(run: Run, state_dir: Path, agent: AgentUser) -> None:
    """Prove the process group gone, then remove the run directory unless its build may carry on; unproven keeps the directory. Repeatable."""
    await cleanup_oracle_process(state_dir, run.path.name, agent)
    if not is_kept(run.root, run.path.name):
        remove(run, agent)
