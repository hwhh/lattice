"""Distribute one issue's tool-free runs by usable quota and honor fresh account and window exclusions."""

import asyncio
from collections import Counter
from contextlib import closing
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory

from support.agent_host import agent_in
from support.stand_in_providers import CODEX_ERRORS, claude_initialize, claude_usage

from lattice.runner.phase import SessionRunner
from lattice.runner.rundir import run_at
from lattice.runner.service import AgentCall, AgentService, NoConfiguredExecutor
from lattice.runner.session import Controller, Host
from lattice.state.database import open_db
from lattice.state.executors import read_quota_cache, write_quota_cache
from lattice.worker.oracle import OracleUsageLimit
from lattice.worker.provider_usage import claude_reading, codex_reading


def card(provider, *, five_hour=100, weekly=100, state="connected"):
    return {"provider": provider, "state": state, "windows": [
        {"window": "five_hour", "usedPercent": 100 - five_hour}, {"window": "weekly", "usedPercent": 100 - weekly},
    ]}


def sample(service, call, weights):
    counts = Counter()
    root = service.runner.root
    for i in range(420):
        run = run_at(root, root / "runs", f"run-{i}")
        counts[service.to_spec(replace(call, run=run)).route.provider] += 1
    assert set(counts) == set(weights), counts
    for provider, weight in weights.items():
        assert abs(counts[provider] / 420 - weight / sum(weights.values())) <= 0.10, (weights, counts)
    print(f"PASS 420 decisions on one issue: {dict(counts)}, expected proportional weights {weights}")


async def held(service, call, error=OracleUsageLimit):
    sessions = []
    try:
        await service.execute(call, service.runner.root / "state", sessions)
    except error:
        assert not sessions, sessions
        return
    raise AssertionError(f"Expected {error.__name__} without launching a session")


async def prove(root):
    (root / "state").mkdir(mode=0o700)
    (root / "db").mkdir()
    # All three binaries are present. Any unexpected model invocation fails.
    binary = Path("/usr/bin/false")
    runner = SessionRunner(root, Host(root, "proof", root / "claude", ()), Controller(root, binary, root / "gh", root / "runs", agent_in(root)),
                           binary, codex_bin=binary, antigravity_bin=binary, sandbox_exec=binary)
    service = AgentService(runner)
    call = AgentCall("one-issue", "plan", "high", "read", run_at(root, root / "runs", "run-0"), "Plan.", {})
    with closing(open_db(root / "db/lattice.sqlite")) as db:
        db.execute("UPDATE executor_tiers SET enabled = 0")
        db.commit()
        await held(service, call, NoConfiguredExecutor)
        _, providers = read_quota_cache(root)
        assert providers["codex"]["state"] == "not_set_up"
        db.execute("UPDATE executor_tiers SET enabled = 1")
        db.commit()
    assert service.to_spec(replace(call, required_provider="codex")).route.provider == "codex"
    print("PASS disabled executors start zero sessions, and enabling Codex takes effect with the old cache")

    healthy = [card("claude", weekly=65), card("codex", weekly=35)]
    preferred = replace(call, preferred_provider="antigravity")

    write_quota_cache(root, [*healthy, card("antigravity", weekly=15)])
    sample(service, call, {"claude": 60, "codex": 30, "antigravity": 10})
    assert AgentService(replace(runner, health={})).resolve_route(call) == service.resolve_route(call)
    same_run = {service.to_spec(replace(call, issue_id=f"issue-{i}")).route.provider for i in range(48)}
    assert len(same_run) > 1, same_run

    write_quota_cache(root, [*healthy, card("antigravity", five_hour=7)])
    sample(service, call, {"claude": 60, "codex": 30, "antigravity": 2})
    assert service.to_spec(preferred).route.provider == "antigravity"

    for excluded in (card("antigravity", state="signed_out"), card("antigravity", weekly=3), card("antigravity", five_hour=5)):
        write_quota_cache(root, [*healthy, excluded])
        assert service.to_spec(preferred).route.provider != "antigravity"
        await held(service, replace(call, required_provider="antigravity"))
    write_quota_cache(root, [*healthy, card("antigravity", five_hour=100)])
    assert service.to_spec(preferred).route.provider == "antigravity"
    print("PASS preferred and required routing at both quota windows, account exclusions and readmission after reset")

    _, message = CODEX_ERRORS["auth-error"]
    signed_out = {"provider": "codex", **asdict(codex_reading({"error": {"message": message}}))}
    push = replace(call, role="build", access="write")
    for scenario in ("no-plan", "unlisted-no-usage"):
        initialize, usage = ({"response": {"subtype": "success", "response": payload}}
                             for payload in (claude_initialize(scenario), claude_usage(scenario)))
        reading = claude_reading(initialize, usage)
        write_quota_cache(root, [{"provider": "claude", **asdict(reading)}, signed_out])
        assert service.to_spec(push).route.provider == "claude"
        await held(service, replace(call, required_provider="codex"))
    write_quota_cache(root, [card("claude", state="signed_out")])  # A pre-upgrade, indeterminate Claude reading.
    assert service.to_spec(push).route.provider == "claude"
    write_quota_cache(root, [card("claude", state="limit_reached"), signed_out, card("antigravity", weekly=3)])
    await held(service, call)
    write_quota_cache(root, [card("antigravity", state="error")])
    sample(service, call, {"claude": 1, "codex": 1, "antigravity": 1})
    print("PASS all denied starts zero sessions; missing and failed readings share equally")


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        asyncio.run(prove(Path(directory).resolve()))
