"""Choose among approved routes using fresh, account-bound quota observations."""

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import datetime
from math import isfinite
from pathlib import Path
from random import Random
from time import time

from lattice.state.executors import (
    ANTIGRAVITY_MODELS, EXECUTOR_DEFAULTS, model_family, read_executor_tiers, read_quota_cache, read_session_quota,
)
from lattice.state.model_tiers import Tiers

from .difficulty import DIFFICULTIES

RESERVE = 5
QUOTA_TTL = 60
ROLES = ("build", "verify", "plan", "critic", "oracle", "scope", "decide", "audit", "pm")
PROVIDERS = ("claude", "codex", "antigravity", "ollama")
FALLBACK_PROVIDERS = frozenset({"ollama"})
OFFLOAD_ROLES = frozenset({"oracle", "scope", "decide", "build"})
CODEX: Tiers = dict(EXECUTOR_DEFAULTS["codex"])
ANTIGRAVITY: Tiers = dict(EXECUTOR_DEFAULTS["antigravity"])
OLLAMA: Tiers = dict(EXECUTOR_DEFAULTS["ollama"])


@dataclass(frozen=True)
class FallbackPolicy:
    """When a local fallback provider (e.g. Ollama) takes work proactively to conserve primary quota."""

    roles: frozenset[str] = OFFLOAD_ROLES
    max_difficulty: str = "low"
    low_quota_percent: float = 20.0

    def __post_init__(self) -> None:
        if any(role not in ROLES for role in self.roles):
            raise ValueError("FallbackPolicy roles must be valid Lattice roles")
        if self.max_difficulty != "none" and self.max_difficulty not in DIFFICULTIES:
            raise ValueError("FallbackPolicy max_difficulty must be 'none' or a valid difficulty")
        if not _finite(self.low_quota_percent) or not 0 <= self.low_quota_percent <= 100:
            raise ValueError("FallbackPolicy low_quota_percent must be between 0 and 100")


@dataclass(frozen=True)
class Route:
    provider: str
    model: str
    effort: str

    def __post_init__(self):
        if any(not isinstance(value, str) or not value for value in (self.provider, self.model, self.effort)):
            raise ValueError("Route requires a provider, model and effort")


@dataclass(frozen=True)
class Quota:
    remaining: float
    reserve: float
    observed_at: float
    expires_at: float
    ordinary_allowed: bool


def _finite(value: object) -> bool:
    if type(value) not in (int, float):
        return False
    try:
        return isfinite(value)  # ty: ignore[invalid-argument-type]
    except OverflowError:
        return False


def choose_route(
    request_id: str, candidates: tuple[Route, ...], available: Collection[Route], quotas: Mapping[str, Quota] | None, *,
    now: float, admission_started: float, existing_route: Route | None = None,
) -> Route | None:
    """Sample already-approved exact candidates in configured stable order.

    Available providers without a fresh reading tie below providers with measured headroom.

    existing_route models a bound attempt: even if its quota fails, another
    provider cannot replace it. This is not an instruction to resume a process.
    """
    if not isinstance(candidates, tuple) or any(not isinstance(r, Route) for r in candidates):
        return None
    if len({r.provider for r in candidates}) != len(candidates):
        return None
    if not isinstance(request_id, str) or not request_id:
        return None
    try:
        request_bytes = request_id.encode("utf-8")
    except UnicodeEncodeError:
        return None
    if not _finite(now) or not _finite(admission_started) or admission_started > now:
        return None
    if existing_route is not None and existing_route not in candidates:
        return None
    candidates = (existing_route,) if existing_route is not None else candidates
    scores = []
    for route in candidates:
        if route not in available:
            continue
        quota = quotas.get(route.provider) if quotas else None
        if quota is None:
            scores.append((route, 0.0))
            continue
        if not isinstance(quota, Quota) or quota.ordinary_allowed is not True:
            continue
        if not _finite(quota.remaining) or not 0 <= quota.remaining <= 100:
            continue
        if not _finite(quota.reserve) or not 0 <= quota.reserve <= 100:
            continue
        if not _finite(quota.observed_at) or not _finite(quota.expires_at):
            continue
        if not admission_started <= quota.observed_at <= now < quota.expires_at:
            continue
        if quota.remaining <= quota.reserve:
            continue
        scores.append((route, quota.remaining - quota.reserve))
    if not scores:
        return None
    routes, weights = zip(*scores, strict=True)
    # A fresh generator seeded by this request keeps previews and launches in agreement across workers.
    return Random(request_bytes).choices(routes, weights=weights if any(weights) else None, k=1)[0]


def quota_from(windows: list[tuple[float, float | None]], *, observed_at: float) -> Quota | None:
    """The tightest fresh window limits admission until the next reset or cache expiry."""
    if not windows:
        return None
    remaining = min(value for value, _ in windows)
    expires_at = min([observed_at + QUOTA_TTL, *(reset for _, reset in windows if reset is not None)])
    return Quota(remaining, RESERVE, observed_at, expires_at, True)


def _prefer_fallback(
    role: str, difficulty: str, primary: tuple[Route, ...], quotas: Mapping[str, Quota] | None,
    policy: FallbackPolicy | None,
) -> bool:
    if policy is None or role not in policy.roles or policy.max_difficulty == "none":
        return False
    rank = DIFFICULTIES.index(difficulty)
    limit = DIFFICULTIES.index(policy.max_difficulty)
    if rank <= limit:
        return True
    if rank == limit + 1 and policy.low_quota_percent > 0 and quotas:
        headrooms = [q.remaining for r in primary if (q := quotas.get(r.provider)) is not None and q.ordinary_allowed]
        return bool(headrooms) and max(headrooms) <= policy.low_quota_percent
    return False


def pick(
    request_id: str, difficulty: str, role: str, runnable: Collection[str], quotas: Mapping[str, Quota] | None, *,
    now: float, admission_started: float, claude: Tiers, hint: str | None = None, writer: str | None = None,
    bound: str | None = None, tiers_by_provider: Mapping[str, Tiers] | None = None,
    fallback_policy: FallbackPolicy | None = None,
) -> tuple[Route, bool] | None:
    """Route one piece of LLM work; the bool is True when a critic or verifier fell back to the writer's family.

    Order: a bound attempt keeps its provider; critic and verify prefer a family other than the writer's;
    then an eligible hint; then proactive local offload when policy allows; then primary headroom; then fallback.
    None means hold.
    """
    if difficulty not in DIFFICULTIES or role not in ROLES or any(name not in PROVIDERS for name in runnable):
        return None
    table: dict[str, Tiers] = {"claude": claude, "codex": CODEX, "antigravity": ANTIGRAVITY, "ollama": OLLAMA}
    if tiers_by_provider:
        table.update(tiers_by_provider)
    candidates = tuple(Route(name, *table[name][difficulty]) for name in PROVIDERS if name in runnable)

    def choose(among: tuple[Route, ...], existing: Route | None = None) -> Route | None:
        return choose_route(request_id, among, candidates, quotas, now=now, admission_started=admission_started,
                            existing_route=existing)

    def result(route: Route | None) -> tuple[Route, bool] | None:
        return (route, role in ("critic", "verify") and route.provider == writer) if route else None

    if bound is not None:
        route = next((route for route in candidates if route.provider == bound), None)
        return result(choose(candidates, route) if route else None)
    def preferred(among: tuple[Route, ...]) -> Route | None:
        return choose(tuple(route for route in among if route.provider == hint)) or choose(among)

    primary = tuple(route for route in candidates if route.provider not in FALLBACK_PROVIDERS)
    fallbacks = tuple(route for route in candidates if route.provider in FALLBACK_PROVIDERS)
    if hint in FALLBACK_PROVIDERS and (explicit := choose(tuple(route for route in fallbacks if route.provider == hint))):
        return result(explicit)
    if role in ("critic", "verify") and writer in PROVIDERS:
        picked = (preferred(tuple(route for route in primary if route.provider != writer))
                  or choose(tuple(route for route in primary if route.provider == writer))
                  or choose(tuple(route for route in fallbacks if route.provider != writer))
                  or choose(tuple(route for route in fallbacks if route.provider == writer)))
        return result(picked)
    if hint is None and _prefer_fallback(role, difficulty, primary, quotas, fallback_policy):
        if offloaded := choose(fallbacks):
            return result(offloaded)
    return result(preferred(primary) or choose(fallbacks))


def provider_of(model: str) -> str | None:
    """The provider family of a model id or alias (`claude`, `codex`, `antigravity`, `ollama`, else None)."""
    if model in ANTIGRAVITY_MODELS:
        return "antigravity"
    return model_family(model)


def _live_quotas(root: Path, candidates: Collection[str], now: float) -> dict[str, Quota]:
    """Keep fresh windows per provider. A missing reading cannot undo another provider's denial."""
    cached = read_quota_cache(root)
    if cached is None:
        return {}
    observed, providers = cached
    if not (now - QUOTA_TTL < observed <= now):
        return {}
    built = {}
    for name in candidates:
        entry = providers.get(name)
        if not isinstance(entry, dict):
            continue
        state = entry.get("state")
        # Older Claude probes cached signed_out for missing usage, even on a working login.
        # Local fallback providers fail closed when unreachable so offline servers are skipped.
        if (state == "limit_reached"
                or (name != "claude" and state == "signed_out")
                or (name in FALLBACK_PROVIDERS and state != "connected")):
            built[name] = Quota(0, RESERVE, observed, observed + QUOTA_TTL, False)
            continue
        if state != "connected":
            continue
        windows = entry.get("windows")
        if not isinstance(windows, list):
            windows = []
        if name == "claude" and not windows:
            # A setup-token login's usage read has no windows; its sessions report them on every call.
            windows = read_session_quota(root)
        parsed: list[tuple[float, float | None]] = []
        for win in windows:
            if not isinstance(win, dict):
                continue
            used = win.get("usedPercent")
            if not _finite(used) or used < 0:
                continue
            reset = win.get("resetsAt")
            reset_ts = None
            if reset is not None:
                try:
                    reset_ts = datetime.fromisoformat(reset).timestamp()
                except (TypeError, ValueError, OverflowError, OSError):
                    continue
                if reset_ts <= now:
                    continue
            parsed.append((max(0.0, 100.0 - used), reset_ts))
        quota = quota_from(parsed, observed_at=observed)
        if quota is not None:
            built[name] = quota
    return built


def route(
    role: str, difficulty: str, request_id: str, root: Path, available: Collection[str], *,
    writer: str | None = None, preferred: str | None = None, admit: bool = True,
    fallback_policy: FallbackPolicy | None = None,
) -> tuple[Route, bool] | None:
    """Rank eligible executors by reviewer policy, caller preference and fresh quota headroom."""
    tiers = {name: table for name, (_, table) in read_executor_tiers(root).items()}
    now = time()
    return pick(
        request_id, difficulty, role, available, _live_quotas(root, available, now) if admit else None,
        now=now, admission_started=now - QUOTA_TTL, claude=tiers["claude"], writer=writer, hint=preferred,
        tiers_by_provider=tiers, fallback_policy=fallback_policy,
    )
