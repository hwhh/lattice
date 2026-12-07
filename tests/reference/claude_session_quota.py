"""Claude's quota comes from its own sessions when its usage read is unavailable, as it is for a `setup-token` login.

The Claude binary is the stand-in: its usage read answers `rate_limits_available: false`, and each session replays a
recording whose `rate_limit_event` carries the CLI's `unifiedWindows`. Every call goes through `AgentService.execute`."""

import asyncio
from dataclasses import replace
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from http_oracle import require
from support.agent_host import agent_in
from support.stand_in_claude import ALIASES

from lattice.runner.phase import SessionRunner, cleanup_phase
from lattice.runner.rundir import empty_run
from lattice.runner.service import AgentCall, AgentService
from lattice.runner.session import Controller, Host
from lattice.state.database import open_db
from lattice.state.executors import read_quota_cache, read_session_quota, write_session_quota
from lattice.worker.oracle import OracleUsageLimit

STAND_IN = Path(__file__).resolve().parent / "support/stand_in_claude.py"
SCHEMA = {"type": "object", "additionalProperties": False, "required": ["ok"], "properties": {"ok": {"type": "boolean"}}}
UNAVAILABLE = {"subscription_type": "max", "rate_limits_available": False}
FUTURE, PAST = 4102444800, 1000000000  # 2100-01-01 and 2001-09-09


def windows(seven_day, reset=FUTURE):
    return {"five_hour": {"utilization": 0.1, "resetsAt": reset, "status": "allowed"},
            "seven_day": {"utilization": seven_day, "resetsAt": reset, "status": "allowed"}}


def windows_of(seven_day):
    return [{"window": "weekly", "usedPercent": seven_day * 100, "resetsAt": "2100-01-01T00:00:00+00:00"}]


def recording(path: Path, model: str, unified: dict) -> Path:
    """One answered session that reports `unified` in a rate_limit_event, as Claude CLI 2.1.323 does on each call."""
    session = {"session_id": "quota-session"}
    events = [
        {"type": "system", "subtype": "init", **session, "model": ALIASES.get(model, model), "tools": ["StructuredOutput"],
         "mcp_servers": [], "permissionMode": "dontAsk"},
        {"type": "rate_limit_event", **session, "rate_limit_info": {
            "status": "allowed", "resetsAt": FUTURE, "rateLimitType": "seven_day", "isUsingOverage": False, "unifiedWindows": unified}},
        {"type": "result", "subtype": "success", "is_error": False, **session, "structured_output": {"output": {"ok": True}},
         "usage": {"input_tokens": 1, "output_tokens": 1, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}},
    ]
    path.write_text("".join(json.dumps(event) + "\n" for event in events))
    return path


async def launched(service: AgentService, call: AgentCall, name: str) -> bool:
    """Whether a call starts a session; a quota hold starts none."""
    root, sessions = service.runner.root, []
    run = empty_run(root, service.runner.controller.runs, name)
    try:
        await service.execute(replace(call, run=run), root / "state", sessions)
    except OracleUsageLimit:
        require(not sessions, "a quota hold started a session")
        return False
    finally:
        await cleanup_phase(run, root / "state", service.runner.controller.agent)
    require(len(sessions) == 1, f"one call started {len(sessions)} sessions")
    return True


async def prove(root: Path) -> None:
    for folder in ("state", "db", "runs", "claude"):
        (root / folder).mkdir(mode=0o700)
    open_db(root / "db/lattice.sqlite").close()
    claude = root / "claude-bin"
    claude.write_text(f"#!{sys.executable}\n{STAND_IN.read_text()}")
    claude.chmod(0o700)
    sidecar = root / "claude-bin.json"
    runner = SessionRunner(root, Host(root, "proof", root / "claude", ()),
                           Controller(root, Path("/usr/bin/false"), root / "gh", root / "runs", agent_in(root)), claude)
    service = AgentService(runner)
    call = AgentCall("quota-issue", "decide", "low", "read", empty_run(root, runner.controller.runs, "preview"), "Answer.", SCHEMA)
    model = service.to_spec(call).route.model

    def session_reports(name: str, unified: dict) -> None:
        sidecar.write_text(json.dumps({"recording": str(recording(root / f"{name}.jsonl", model, unified)), "usage": UNAVAILABLE}))

    session_reports("malformed", {"seven_day": {"utilization": "95%", "resetsAt": FUTURE}})
    require(await launched(service, call, "run-1"), "the first call was held")
    _, providers = read_quota_cache(root)
    require(providers["claude"] == {"state": "connected", "windows": []}, f"the usage read was not unavailable: {providers['claude']}")
    session_reports("expired", windows(0.95, PAST))
    require(await launched(service, call, "run-2"), "a malformed rate_limit_event changed Claude's quota")
    before = read_session_quota(root)
    for name, huge in (("oversized", 10**400), ("infinite", 1e308), ("negative", -1e-9)):
        session_reports(name, windows(huge))
        require(await launched(service, call, f"run-{name}"), f"a {name} utilization held or broke the call")
        require(read_session_quota(root) == before, f"a {name} utilization became a kept reading")
    session_reports("near-limit", windows(0.95))
    require(await launched(service, call, "run-3"), "a rate_limit_event whose windows had reset changed Claude's quota")
    print("PASS a malformed or reset rate_limit_event leaves Claude's quota unknown, so the next call still launches")

    require(not await launched(service, call, "run-4"), "a session at 95% of its seven-day window did not hold the next call")
    kept = json.loads((root / "state/claude-session-quota.json").read_text())
    write_session_quota(root, windows_of(0.1), kept["observedAt"] - 1)
    require(read_session_quota(root) == kept["windows"], "an older reading replaced a newer one")
    require(not list((root / "state").glob("claude-session-quota.json.*.tmp")), "a write left its temp file behind")
    for malformed in ("1e999", '"9999999999"'):
        (root / "state/claude-session-quota.json").write_text(f'{{"windows": [], "observedAt": {malformed}}}')
        write_session_quota(root, windows_of(0.1), kept["observedAt"])
        require(read_session_quota(root) == windows_of(0.1), f"a stored time of {malformed} blocked every later reading")
    print("PASS a session that reports 95% of its seven-day window holds the next call at the 5% reserve, as for Codex at 95%")
    print("PASS a reading observed before the stored one does not replace it, and an oversized, infinite or negative utilization is ignored")


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        asyncio.run(prove(Path(directory).resolve()))
