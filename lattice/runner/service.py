"""Executor-agnostic AgentService: callers describe role, difficulty, access, and schema; the service routes & executes."""

import asyncio
from collections.abc import Iterator
from contextlib import ExitStack
from dataclasses import dataclass, replace
from itertools import chain
from pathlib import Path
from time import monotonic

from lattice.state.executors import read_executor_tiers
from lattice.worker.fault import SessionFault
from lattice.worker.oracle import (
    Continuation, InvalidOracleOutput, NativeContinuation, OracleArtifact, OraclePermissionDenied, OracleProtocolError, OracleTurnLimit, OracleUsageLimit,
    RoutingDecision, Session,
)
from lattice.worker.oracle_process import OracleCleanupError, OracleExecutableStartError, OracleProcessError
from lattice.worker.quota_refresh import collect_quota
from lattice.worker.difficulty import DIFFICULTIES
from lattice.worker.oracle import ORACLE_TOOLS
from lattice.worker.routing import PROVIDERS, ROLES, Route, route
from lattice.worker.scope import SCOPE_TOOLS

from . import conversation
from .guarded import BUILD_TOOLS
from .phase import LaunchDeadline, SessionRunner, SessionSpec
from .antigravity import unproven
from .policy import ACCESS_LEVELS, CLONE_CONFIG, Access, refusal
from .rundir import Run

# Every tool name Lattice passes a session; a call naming another is a mistake, not a request.
KNOWN_TOOLS = frozenset((*BUILD_TOOLS, *ORACLE_TOOLS, *SCOPE_TOOLS))
COOLDOWN_SECONDS = 120.0
SET_ASIDE_SECONDS = 1800.0  # how long a provider only the owner can put right is left alone before a session tries it again
FAILURE_THRESHOLD = 3
LAUNCH_FLOOR_MS = 1000
type _RoutedAttempt = tuple[Route, bool, dict[str, str]]


class NoConfiguredExecutor(OracleProtocolError):
    """The host has no enabled executor for the requested access and provider."""

    repair = "Configure an eligible executor"


class ExecutorsCoolingDown(OracleProcessError):
    """Every eligible executor waits out its failures, the last of which this carries; no session was started."""


@dataclass(frozen=True, slots=True)
class AgentCall:
    """Provider-neutral agent invocation contract."""

    issue_id: str
    role: str
    difficulty: str
    access: Access
    run: Run
    prompt: str
    schema: dict
    tools: tuple[str, ...] = ()
    max_turns: int = 200
    deadline_ms: int = 900_000
    writer: str | None = None
    add_dirs: tuple[Path, ...] = ()
    continuation: Continuation | None = None
    preferred_provider: str | None = None
    required_provider: str | None = None

    def __post_init__(self) -> None:
        if self.role not in ROLES or self.difficulty not in DIFFICULTIES or self.access not in ACCESS_LEVELS:
            raise OracleProtocolError("Unsupported agent role, difficulty or access")
        if not set(self.tools) <= KNOWN_TOOLS:
            raise OracleProtocolError("Unsupported agent tool")
        if not isinstance(self.issue_id, str) or not self.issue_id:
            raise OracleProtocolError("Agent routing requires an issue id")
        try:
            self.issue_id.encode("utf-8")
        except UnicodeEncodeError:
            raise OracleProtocolError("Invalid issue id") from None
        for provider in (self.preferred_provider, self.required_provider):
            if provider is not None and provider not in PROVIDERS:
                raise OracleProtocolError(f"Unsupported provider: {provider!r}")
        if self.required_provider and self.preferred_provider and self.required_provider != self.preferred_provider:
            raise OracleProtocolError("Conflicting required and preferred providers")
        if self.required_provider and self.role in ("critic", "verify") and self.required_provider == self.writer:
            raise OracleProtocolError("A reviewer cannot require the writer's provider")


@dataclass
class _Health:
    cooldown_until: float = 0.0
    consecutive_failures: int = 0
    failure: SessionFault | None = None  # the last failure since a success or a usage limit
    failed: float = 0.0  # when that was
    succeeded: float = 0.0


@dataclass
class AgentService:
    """Routes `AgentCall` requests across registered executors (Claude, Codex, Antigravity) by difficulty & availability."""

    runner: SessionRunner
    _health: dict[str, _Health] | None = None

    def _states(self) -> dict[str, _Health]:
        return self._health if self._health is not None else self.runner.health

    def _installed(self) -> tuple[str, ...]:
        """Enabled executors installed on this host, whatever a call asks of them."""
        providers = ["claude"]
        if self.runner.codex_bin is not None:
            providers.append("codex")
        if self.runner.sandbox_exec is not None and self.runner.antigravity_bin is not None:
            providers.append("antigravity")
        if self.runner.ollama_url is not None:
            providers.append("ollama")
        enabled = {name for name, (is_on, _) in read_executor_tiers(self.runner.root).items() if is_on}
        return tuple(p for p in providers if p in enabled)

    def configured_providers(self, access: Access) -> tuple[str, ...]:
        """Installed executors that can run `access` at all."""
        return tuple(p for p in self._installed() if self._refusal(p, access) is None)

    def _refusal(
        self, name: str, access: Access, *, tools: tuple[str, ...] = (), add_dirs: tuple[Path, ...] = (),
        continuation: NativeContinuation | None = None, run: Run | None = None,
    ) -> str | None:
        """Why `name` cannot run the call: the shared table, then Antigravity's proven CLI version for a tool session."""
        reason = refusal(name, access, tools=tools, add_dirs=add_dirs, continuation=continuation, run=run)
        if reason is None and name == "antigravity":
            return unproven(self.runner.antigravity_bin, access, tools, add_dirs, self.runner.controller.agent)
        return reason

    def _healthy(self, candidates: tuple[str, ...]) -> tuple[str, ...]:
        now = monotonic()
        states = self._states()
        return tuple(name for name in candidates if name not in states or states[name].cooldown_until <= now)

    def available_providers(self, access: Access) -> tuple[str, ...]:
        return self._healthy(self.configured_providers(access))

    def _bound(self, call: AgentCall) -> tuple[NativeContinuation | None, dict | None]:
        request = call.continuation
        if request is None:
            return None, None
        scope = conversation.scope(call)
        bound = conversation.resolve(self.runner.root, self.runner.controller.runs, call, scope)
        if bound and call.required_provider not in (None, bound.provider):
            raise OracleProtocolError("Required executor conflicts with the conversation's provider")
        return bound, scope

    def _call_candidates(self, call: AgentCall, bound: NativeContinuation | None) -> tuple[tuple[str, ...], dict[str, str]]:
        required = bound.provider if bound else call.required_provider
        installed = self._installed()
        if not installed or (required is not None and required not in installed):
            raise NoConfiguredExecutor(f"No eligible executor for {call.access}" + (f" on {required}" if required else ""))
        # A first turn has no binding yet, but is a conversation all the same: judge it as one on each candidate.
        reasons = {name: self._refusal(name, call.access, tools=call.tools, add_dirs=call.add_dirs,
                                       continuation=bound or (conversation.fresh(name) if call.continuation else None),
                                       run=call.run)
                   for name in installed if required is None or name == required}
        candidates = tuple(name for name, reason in reasons.items() if reason is None)
        if not candidates:
            why = "; ".join(dict.fromkeys(reason for reason in reasons.values() if reason))
            raise NoConfiguredExecutor(f"No eligible executor for {call.access}: {why}")
        return candidates, {name: reason for name, reason in reasons.items() if reason}

    def _routes(self, call: AgentCall, bound: NativeContinuation | None, *, admit: bool = True) -> Iterator[_RoutedAttempt]:
        """Re-evaluate eligibility and quota before every attempt. Each executor gets at most one attempt."""
        request_id = f"{call.issue_id}/{call.run.path.name}"
        tried: set[str] = set()
        while True:
            candidates, refused = self._call_candidates(call, bound)
            remaining = tuple(name for name in candidates if name not in tried)
            if not remaining:
                return
            available = self._healthy(remaining) if admit else remaining
            if not available and all(self._states()[name].failure is not None for name in remaining):
                raise self._cooling(remaining)
            selected = route(call.role, call.difficulty, request_id, self.runner.root, available,
                             writer=call.writer, preferred=call.preferred_provider, admit=admit,
                             fallback_policy=self.runner.ollama_routing if admit else None)
            if selected is None:
                raise OracleUsageLimit()
            routed, fallback = selected
            tried.add(routed.provider)
            yield routed, fallback, refused

    def _cooling(self, names: tuple[str, ...]) -> ExecutorsCoolingDown:
        """The hold of the first of `names` to be tried again, in the words of its failure."""
        name = min(names, key=lambda name: self._states()[name].cooldown_until)
        failure = self._states()[name].failure
        assert failure is not None
        cooling = ExecutorsCoolingDown(str(failure), whose="owner" if failure.whose == "owner" else "provider")
        cooling.provider, cooling.difficulty = name, failure.difficulty
        return cooling

    def resolve_route(self, call: AgentCall) -> tuple[Route, bool]:
        routed, fallback, _ = next(self._routes(call, self._bound(call)[0]))
        return routed, fallback

    @staticmethod
    def _spec(call: AgentCall, bound: NativeContinuation | None, routed: Route, fallback: bool, refused: dict[str, str] | None = None) -> SessionSpec:
        native = bound or (conversation.fresh(routed.provider) if call.continuation else None)
        return SessionSpec(
            run=call.run, prompt=call.prompt, schema=call.schema, tools=call.tools, route=routed,
            max_turns=call.max_turns, deadline_ms=call.deadline_ms, access=call.access, add_dirs=call.add_dirs,
            fallback=fallback, continuation=native, role=call.role, refused=refused or {},
        )

    def to_spec(self, call: AgentCall) -> SessionSpec:
        bound, _ = self._bound(call)
        routed, fallback, _ = next(self._routes(call, bound))
        return self._spec(call, bound, routed, fallback)

    def check(self, call: AgentCall) -> None:
        """Preflight the host's launch configuration independently of temporary availability."""
        last_refusal = None
        bound, _ = self._bound(call)
        for routed, fallback, _ in self._routes(call, bound, admit=False):
            try:
                self.runner.launch(self._spec(call, bound, routed, fallback))
                return
            except OracleProtocolError as refusal:
                last_refusal = refusal
        assert last_refusal is not None
        raise last_refusal

    def note_success(self, provider: str) -> None:
        self._states()[provider] = _Health(succeeded=monotonic())

    def note_usage_limit(self, provider: str) -> None:
        state = self._states().setdefault(provider, _Health())
        state.cooldown_until, state.failure = monotonic() + COOLDOWN_SECONDS, None

    def note_failure(self, provider: str, failure: SessionFault) -> None:
        """A provider's own fault rests it at once, one only the owner can put right for longer, one with no known cause after
        FAILURE_THRESHOLD in a row. The work's own says nothing of the provider."""
        if failure.whose == "work":
            return
        state = self._states().setdefault(provider, _Health())
        state.consecutive_failures += 1
        state.failure, state.failed = failure, monotonic()
        if failure.whose == "owner":
            state.cooldown_until = monotonic() + SET_ASIDE_SECONDS
        elif failure.whose == "provider" or state.consecutive_failures >= FAILURE_THRESHOLD:
            state.cooldown_until = monotonic() + COOLDOWN_SECONDS

    def _retry_failure(self, call: AgentCall, bound: NativeContinuation | None, provider: str, failure: SessionFault) -> bool:
        failure.provider, failure.difficulty = provider, call.difficulty
        if isinstance(failure, (OracleTurnLimit, InvalidOracleOutput, OracleCleanupError, OraclePermissionDenied)):
            return False
        self.note_failure(provider, failure)
        if call.access == "read" or isinstance(failure, OracleExecutableStartError):
            return True
        others = tuple(name for name in self._call_candidates(call, bound)[0] if name != provider)
        failure.elsewhere = bool(self._healthy(others))
        return False

    @staticmethod
    def _next_route(routes: Iterator[_RoutedAttempt], ended: Exception | None) -> _RoutedAttempt | None:
        # A refusal to route after a quota hold or failed session raises that error, keeping its provider.
        try:
            return next(routes, None)
        except (OracleUsageLimit, OracleProcessError):
            if ended is not None:
                raise ended from None
            raise

    async def _refresh_quota(self) -> None:
        runner = self.runner
        enabled = self.configured_providers("read")
        agent = runner.controller.agent
        settings = {"claudeConfigDir": str(runner.host.claude_config), "agentUser": agent.name, "agentHome": str(agent.home), "sudoBin": str(agent.sudo)}
        for provider, binary in (("claude", runner.claude_bin), ("codex", runner.codex_bin),
                                 ("antigravity", runner.antigravity_bin)):
            if provider in enabled and binary is not None:
                settings[provider + "Bin"] = str(binary)
        if "ollama" in enabled and runner.ollama_url is not None:
            settings["ollamaUrl"] = runner.ollama_url
        await asyncio.to_thread(collect_quota, runner.root, settings, only_if_stale=True)

    async def execute(
        self, call: AgentCall, state_dir: Path, sessions: list[Session], *,
        launch_floor_ms: int = 0,
    ) -> OracleArtifact:
        """Run eligible executors within one deadline, retaining every launched session for telemetry."""
        deadline = monotonic() + call.deadline_ms / 1000
        with ExitStack() as locks:
            if call.continuation:
                locks.enter_context(conversation.exclusive(call.run.path))
            bound, scope = self._bound(call)
            await self._refresh_quota()
            routes = self._routes(call, bound)
            first = next(routes)
            if not call.continuation:
                # A stateless call can be refused on policy or quota before its workspace even exists.
                locks.enter_context(conversation.exclusive(call.run.path))
            return await self._execute(call, bound, scope, chain((first,), routes), state_dir, sessions,
                                       launch_floor_ms, deadline)

    async def _execute(
        self, call: AgentCall, bound: NativeContinuation | None, scope: dict | None, routes: Iterator[_RoutedAttempt],
        state_dir: Path, sessions: list[Session], launch_floor_ms: int, deadline: float,
    ) -> OracleArtifact:
        last_error = None
        quota_hold = None
        failed = None
        while (step := self._next_route(routes, quota_hold or failed)) is not None:
            routed, fallback, refused = step
            provider = routed.provider
            spec = self._spec(call, bound, routed, fallback, refused)
            try:
                await asyncio.to_thread(self.runner.launch, spec)
            except OracleProtocolError as refusal:
                refusal.provider = provider
                last_error = refusal
                continue
            try:
                artifact = await self.runner.run(spec, state_dir, sessions, deadline=deadline,
                                                 launch_floor_ms=LAUNCH_FLOOR_MS if quota_hold else launch_floor_ms)
            except LaunchDeadline:
                # A quota hold, or a failed session that spent the deadline, ended the call: keep its provider.
                if (ended := quota_hold or failed) is not None:
                    raise ended from None
                raise
            except OracleUsageLimit as limit:
                limit.provider = provider
                self.note_usage_limit(provider)
                if call.access != "read" and not limit.before_work:
                    raise
                if not launch_floor_ms:
                    quota_hold = limit
                last_error = limit
                continue
            except (OracleProtocolError, OracleProcessError) as failure:
                if not self._retry_failure(call, bound, provider, failure):
                    raise
                last_error = failed = failure
                continue
            conversation.completed(self.runner.root, self.runner.controller.runs, call, scope, spec.continuation, artifact.native_session_id, artifact.tool_authority)
            self.note_success(provider)
            return replace(artifact, routing=RoutingDecision(provider, tuple(name for name, reason in refused.items() if reason == CLONE_CONFIG)))
        assert last_error is not None
        raise last_error
