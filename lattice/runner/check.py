"""Check installed CLI versions without starting a model session or changing provider selection."""

from datetime import UTC, datetime
import json
from pathlib import Path
import re

from lattice.runner.antigravity import PROVIDER as ANTIGRAVITY
from lattice.runner.claude import PROVIDER as CLAUDE
from lattice.runner.phase import CODEX, SessionRunner
from lattice.runner.policy import OLLAMA
from lattice.runner.session import Controller
from lattice.state.executors import drop_session_quota
from lattice.worker.agent_user import GUARDIAN_ENV, agent_argv, kill_agent_group
from lattice.worker.processes import ProcessError, run_bounded
from lattice.worker.profile import read_private_file
from lattice.worker.provider_usage import ANTIGRAVITY_AUTH_ENV, ANTIGRAVITY_PROFILE


_VERSION = r"v?[0-9]+(?:\.[0-9]+)+(?:[-+][\w.-]+)?"
_CLAUDE_VERSION = rf"{_VERSION} \(Claude Code\)"
_VERSION_LINES = {
    CLAUDE: _CLAUDE_VERSION,
    OLLAMA: _CLAUDE_VERSION,
    CODEX: rf"codex-cli {_VERSION}",
    ANTIGRAVITY: _VERSION,
}


def _version(root: Path, controller: Controller, provider: str, executable: Path, *, deadline_ms: int = 5_000) -> str:
    agent = controller.agent
    env = {"PATH": "/usr/bin:/bin", "HOME": str(agent.home)}
    if provider == ANTIGRAVITY:
        env.update(ANTIGRAVITY_AUTH_ENV, HOME=str(agent.home / ANTIGRAVITY_PROFILE))
    argv = agent_argv(agent, (str(executable), "--version"), env)
    try:
        done = run_bounded(argv, cwd=root, env=GUARDIAN_ENV, deadline_ms=deadline_ms, max_output_bytes=1 << 16,
                           also_kill=lambda pgid: kill_agent_group(agent, pgid))
    except ProcessError:
        return ""
    if done.status != 0 or done.timed_out:
        return ""
    line = done.stdout.strip()
    return line if re.fullmatch(_VERSION_LINES[provider], line) else ""


def provider_warning(runner: SessionRunner) -> str | None:
    """An advisory only. Never execute the path from a check record, nor launch an unchecked install."""
    executable = runner.codex_bin
    if executable is None:
        return None
    try:
        record = json.loads(read_private_file(runner.root / "check/codex.json", "Codex check"))
    except (ValueError, RecursionError):
        return None
    if not isinstance(record, dict) or record.get("provider") != CODEX:
        return None
    version = record.get("version")
    if not isinstance(version, str) or not version:
        return None
    if (record.get("executable") == str(executable.resolve())
            and version == _version(runner.root, runner.controller, CODEX, executable, deadline_ms=2_000)):
        return None
    return "Warning: Could not confirm the Codex executable and version match the last check. With the worker stopped, run `lattice --root <root> provider check codex`."


def configured(runner: SessionRunner) -> dict[str, Path]:
    executables = {
        CLAUDE: runner.claude_bin, CODEX: runner.codex_bin, ANTIGRAVITY: runner.antigravity_bin,
        OLLAMA: runner.claude_bin if runner.ollama_url is not None else None,
    }
    return {name: path for name, path in executables.items() if path is not None}


def run_check(runner: SessionRunner, provider: str, executable: Path) -> str:
    """Keep a record for the worker's drift warning under the caller's slot lock."""
    if provider == CLAUDE:
        drop_session_quota(runner.root)
    version = _version(runner.root, runner.controller, provider, executable)
    record = {"provider": provider, "executable": str(executable.resolve()), "version": version,
              "checked_at": datetime.now(UTC).isoformat(timespec="seconds")}
    path = runner.root / "check" / f"{provider}.json"
    path.parent.mkdir(mode=0o700, exist_ok=True)
    path.write_text(json.dumps(record, indent=2) + "\n")
    path.chmod(0o600)
    return version
