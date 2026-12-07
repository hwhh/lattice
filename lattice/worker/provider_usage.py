"""Token-free usage reads from the configured provider CLIs over stdio, and allowlist decoders for their replies.

Nothing a CLI prints is returned, logged or put in an exception: only allowlisted fields and fixed detail sentences."""

from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from http.client import HTTPException
import ipaddress
import json
from math import isfinite
import os
from pathlib import Path
import re
import selectors
import signal
import socket
import subprocess
from time import monotonic, sleep
from urllib.error import URLError
from urllib.request import ProxyHandler, build_opener

from .agent_user import GUARDIAN_ENV, AgentUser, agent_argv, kill_agent_group
from .processes import ProcessError, run_bounded

DEADLINE_SECONDS = 10
_TOTAL_CAP = 1 << 20
_LINE_CAP = 256 << 10
_LEADER_EXIT_SECONDS = 1

NO_REPLY = f"No reply within {DEADLINE_SECONDS} s"
EXITED = "The CLI exited without a reply"
TOO_LARGE = "The CLI's reply was too large"
NOT_STARTED = "The CLI could not be started"
UNEXPECTED = "Unexpected reply"
CLI_ERROR = "The CLI reported an error"
USAGE_UNAVAILABLE = "Usage isn't available for this sign-in"
OLLAMA_TIMEOUT_SECONDS = 3
OLLAMA_UNREACHABLE = "Ollama server is unreachable"
_MAC_RE = re.compile(r"(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}")


def parse_mac(value: object) -> bytes | None:
    """Parse a colon- or hyphen-delimited 6-octet MAC address, or None."""
    if not isinstance(value, str) or _MAC_RE.fullmatch(value) is None:
        return None
    return bytes.fromhex(value.replace(":", "").replace("-", ""))


def wake_ollama(mac: str, broadcast: str = "255.255.255.255", port: int = 9) -> None:
    """Broadcast a Wake-on-LAN magic packet for the configured Ollama host."""
    raw_mac = parse_mac(mac)
    if raw_mac is None:
        raise ValueError("Invalid MAC address")
    target = str(ipaddress.IPv4Address(broadcast))
    packet = b"\xff" * 6 + raw_mac * 16
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.sendto(packet, (target, port))

CLAUDE_PLANS = frozenset({"pro", "max", "team", "enterprise"})
# codex_protocol::account::PlanType at rust-v0.171.0, without `unknown`.
CODEX_PLANS = frozenset({
    "free", "go", "plus", "pro", "prolite", "promax", "team", "self_serve_business_prolite",
    "self_serve_business_usage_based", "business", "ent26", "enterprise_cbp_automation", "enterprise_cbp_usage_based",
    "enterprise", "edu", "edu_plus", "edu_pro", "sci", "sci_plus",
})
_WINDOW_ORDER = ("five_hour", "weekly")
_CODEX_WINDOWS = {300: "five_hour", 10080: "weekly"}

ANTIGRAVITY_PROFILE = Path(".local/share/lattice-antigravity")
ANTIGRAVITY_LOGIN = Path(".gemini/antigravity-cli/antigravity-oauth-token")
ANTIGRAVITY_AUTH_ENV = {"AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "1"}
CREDIT_SETTINGS = '{"useG1Credits":false}'

CLAUDE_ARGS = (
    "--print", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
    "--safe-mode", "--setting-sources", "user", "--settings", '{"disableAllHooks":true}',
    "--tools", "", "--permission-mode", "dontAsk",
    "--no-session-persistence", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
)


class ProbeFailure(Exception):
    """Carries one of this module's fixed detail sentences."""


@dataclass(frozen=True)
class Reading:
    state: str
    plan: str | None = None
    detail: str | None = None
    windows: list[dict] = field(default_factory=list)
    manualResetsAvailable: int | None = None


type Step = tuple[Sequence[dict], object]


class _Lines:
    """Newline-delimited stdout under one deadline and the total and per-line caps."""

    def __init__(self, fd: int, deadline: float):
        self._fd, self._deadline = fd, deadline
        self._buffer = bytearray()
        self._total = 0
        self._selector = selectors.DefaultSelector()
        self._selector.register(fd, selectors.EVENT_READ)

    def close(self) -> None:
        self._selector.close()

    def next(self) -> bytes:
        while (end := self._buffer.find(b"\n")) < 0:
            if len(self._buffer) > _LINE_CAP:
                raise ProbeFailure(TOO_LARGE)
            remaining = self._deadline - monotonic()
            if remaining <= 0:
                raise ProbeFailure(NO_REPLY)
            if not self._selector.select(remaining):
                continue
            chunk = os.read(self._fd, 65536)
            if not chunk:
                raise ProbeFailure(EXITED)
            self._total += len(chunk)
            if self._total > _TOTAL_CAP:
                raise ProbeFailure(TOO_LARGE)
            self._buffer.extend(chunk)
        if end > _LINE_CAP:
            raise ProbeFailure(TOO_LARGE)
        line = bytes(self._buffer[:end])
        del self._buffer[:end + 1]
        return line


def _message(line: bytes) -> dict | None:
    try:
        message = json.loads(line)
    except (ValueError, RecursionError):
        return None
    return message if isinstance(message, dict) else None


def _end_group(child: subprocess.Popen[bytes], deadline: float, agent: AgentUser) -> None:
    """Give the leader a short grace, never past the deadline, then kill its whole group, descendants that outlived it
    included, and reap it.

    Until the leader is reaped it pins its pid, and with it the group id, so the signal cannot reach a recycled group."""
    until = min(monotonic() + _LEADER_EXIT_SECONDS, deadline)
    while monotonic() < until and os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is None:
        sleep(0.01)
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass  # The group has already exited.
    except PermissionError:
        pass  # macOS refuses a group of only zombies, and the owner may not signal the agent user's processes.
    kill_agent_group(agent, child.pid)
    child.wait()


def exchange(
    agent: AgentUser, argv: Sequence[str], *, env: Mapping[str, str], steps: Sequence[Step], reply_id: Callable[[dict], object],
) -> list[dict]:
    """Send each step's messages, then skip lines until the reply whose id is the step's; return each step's reply."""
    deadline = monotonic() + DEADLINE_SECONDS
    try:
        child = subprocess.Popen(
            agent_argv(agent, argv, dict(env)), cwd="/", env=GUARDIAN_ENV, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        raise ProbeFailure(NOT_STARTED) from None
    assert child.stdin is not None and child.stdout is not None
    lines = _Lines(child.stdout.fileno(), deadline)
    try:
        replies: list[dict] = []
        for messages, wanted in steps:
            try:
                child.stdin.write(b"".join(json.dumps(message).encode() + b"\n" for message in messages))
                child.stdin.flush()
            except BrokenPipeError:
                raise ProbeFailure(EXITED) from None
            while (message := _message(lines.next())) is None or reply_id(message) != wanted:
                pass
            replies.append(message)
        return replies
    finally:
        lines.close()
        try:
            child.stdin.close()  # EOF lets a healthy CLI exit within the grace.
        except BrokenPipeError:
            pass  # Unflushed bytes for a child that is gone.
        _end_group(child, deadline, agent)
        child.stdout.close()


def _percent(value: object) -> int:
    """A finite non-negative number, floored, so a reading just under a limit never shows 100."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value) or value < 0:
        raise ProbeFailure(UNEXPECTED)
    return int(value)


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _reading(
    plan: str | None, windows: list[dict], *, exhausted: bool, manual_resets_available: int | None = None,
) -> Reading:
    windows = sorted(windows, key=lambda window: _WINDOW_ORDER.index(window["window"]))
    state = "limit_reached" if exhausted or any(window["usedPercent"] >= 100 for window in windows) else "connected"
    return Reading(state, plan, windows=windows, manualResetsAvailable=manual_resets_available)


def _plan(value: object, allowed: frozenset[str]) -> str | None:
    return value if isinstance(value, str) and value in allowed else None


def _iso_reset(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ProbeFailure(UNEXPECTED)
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        raise ProbeFailure(UNEXPECTED) from None
    if moment.utcoffset() is None:
        raise ProbeFailure(UNEXPECTED)
    return _iso(moment)


def _claude_window(value: object, label: str) -> dict | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ProbeFailure(UNEXPECTED)
    if "utilization" in value and value["utilization"] is None:
        return None  # Nullable in Claude Code 2.1.323's get_usage schema: the window has no reading.
    return {"window": label, "usedPercent": _percent(value.get("utilization")), "resetsAt": _iso_reset(value.get("resets_at"))}


def _claude_payload(message: dict) -> dict:
    response = message.get("response")
    if not isinstance(response, dict) or response.get("subtype") != "success" or not isinstance(response.get("response"), dict):
        raise ProbeFailure(UNEXPECTED)
    return response["response"]


def _claude_signed_out(initialize: dict) -> bool:
    """get_usage reads the same for a setup-token login and for none; initialize's account.tokenSource tells them apart."""
    account = _claude_payload(initialize).get("account")
    token_source = account.get("tokenSource") if isinstance(account, dict) else None
    if not isinstance(token_source, str) or not token_source:
        raise ProbeFailure(UNEXPECTED)
    return token_source == "none"


def claude_reading(initialize: dict, message: dict) -> Reading:
    """Decode the initialize and get_usage control_responses."""
    usage = _claude_payload(message)
    available = usage.get("rate_limits_available")
    subscription = usage.get("subscription_type")
    plan = _plan(subscription, CLAUDE_PLANS)
    if available is False:
        # A login without profile scope or a setup-token login has no usage. Only expose known plan names.
        if not (isinstance(subscription, str) and subscription.strip()) and _claude_signed_out(initialize):
            return Reading("signed_out", detail="No Claude sign-in")
        return Reading("connected", plan, USAGE_UNAVAILABLE)
    limits = usage.get("rate_limits")
    if available is not True or not isinstance(limits, dict):
        raise ProbeFailure(UNEXPECTED)
    windows = [window for name, label in (("five_hour", "five_hour"), ("seven_day", "weekly"))
               if (window := _claude_window(limits.get(name), label)) is not None]
    return _reading(plan, windows, exhausted=False)


def _codex_window(value: object) -> dict | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ProbeFailure(UNEXPECTED)
    used, minutes, reset = value.get("usedPercent"), value.get("windowDurationMins"), value.get("resetsAt")
    if type(used) is not int or used < 0 or not (minutes is None or type(minutes) is int) or not (reset is None or type(reset) is int):
        raise ProbeFailure(UNEXPECTED)
    label = _CODEX_WINDOWS.get(minutes)
    if label is None:
        return None
    try:
        resets_at = None if reset is None else _iso(datetime.fromtimestamp(reset, UTC))
    except (OverflowError, OSError, ValueError):
        raise ProbeFailure(UNEXPECTED) from None
    return {"window": label, "usedPercent": used, "resetsAt": resets_at}


def codex_reading(message: dict) -> Reading:
    """Decode an account/rateLimits/read reply. Only the account-wide `codex` bucket supplies windows."""
    error = message.get("error")
    if error is not None:
        text = error.get("message") if isinstance(error, dict) else None
        if isinstance(text, str) and "authentication required" in text:
            return Reading("signed_out", detail="No Codex sign-in")
        raise ProbeFailure(CLI_ERROR)
    result = message.get("result")
    if not isinstance(result, dict) or not isinstance(limits := result.get("rateLimits"), dict):
        raise ProbeFailure(UNEXPECTED)
    allowed = result.get("ordinaryUsageAllowed")
    if not (allowed is None or type(allowed) is bool):
        raise ProbeFailure(UNEXPECTED)
    windows = []
    if limits.get("limitId") in (None, "codex"):
        windows = [window for key in ("primary", "secondary") if (window := _codex_window(limits.get(key))) is not None]
    summary = result.get("rateLimitResetCredits")
    count = summary.get("availableCount") if isinstance(summary, dict) else None
    # Malformed counts leave the windows usable. Use the browser's exact integer range.
    count = count if type(count) is int and 0 <= count < 2**53 else None
    return _reading(_plan(limits.get("planType"), CODEX_PLANS), windows,
                    exhausted=allowed is False, manual_resets_available=count)


def _claude_reply_id(message: dict) -> object:
    response = message.get("response")
    return response.get("request_id") if message.get("type") == "control_response" and isinstance(response, dict) else None


def probe_claude(agent: AgentUser, binary: Path, env: Mapping[str, str]) -> Reading:
    def control(request_id: str, request: dict) -> Step:
        return [{"type": "control_request", "request_id": request_id, "request": request}], request_id

    initialize, usage = exchange(
        agent, (str(binary), *CLAUDE_ARGS), env=env, reply_id=_claude_reply_id,
        steps=(control("initialize", {"subtype": "initialize", "hooks": {}}),
               control("usage", {"subtype": "get_usage", "skip_behaviors": True})),
    )
    return claude_reading(initialize, usage)


def probe_codex(agent: AgentUser, binary: Path, env: Mapping[str, str]) -> Reading:
    initialize = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                  "params": {"clientInfo": {"name": "lattice", "version": "1"}}}
    read = [{"jsonrpc": "2.0", "method": "initialized"}, {"jsonrpc": "2.0", "id": 2, "method": "account/rateLimits/read"}]
    _, reply = exchange(
        agent, (str(binary), "app-server"), env=env, reply_id=lambda message: message.get("id"),
        steps=(([initialize], 1), (read, 2)),
    )
    return codex_reading(reply)


def antigravity_reading(message: object) -> Reading:
    """Only Gemini Models supplies the limits for the Gemini tiers that Lattice can launch."""
    if not isinstance(message, dict) or message.get("status") != "SUCCESS":
        raise ProbeFailure(CLI_ERROR)
    command = message.get("command")
    if not isinstance(command, dict) or command.get("name") not in ("/usage", "usage"):
        raise ProbeFailure(UNEXPECTED)
    data = command.get("data")
    if not isinstance(data, dict) or not isinstance(groups := data.get("groups"), list):
        raise ProbeFailure(UNEXPECTED)
    gemini = [group for group in groups if isinstance(group, dict) and group.get("name") == "Gemini Models"]
    if len(gemini) != 1 or not isinstance(buckets := gemini[0].get("buckets"), list):
        raise ProbeFailure(UNEXPECTED)
    labels = {"5h": "five_hour", "weekly": "weekly"}
    windows = []
    for bucket in buckets:
        if not isinstance(bucket, dict) or not isinstance(kind := bucket.get("window"), str) or kind not in labels:
            continue
        remaining = bucket.get("remaining_fraction")
        if type(remaining) not in (int, float) or not 0 <= remaining <= 1:
            raise ProbeFailure(UNEXPECTED)
        windows.append({"window": labels[kind], "usedPercent": round((1 - remaining) * 100, 6),
                        "resetsAt": _iso_reset(bucket.get("reset_time"))})
    if {window["window"] for window in windows} != set(labels.values()) or len(windows) != 2:
        raise ProbeFailure(UNEXPECTED)
    return _reading("cli", windows, exhausted=False)


def _executable(settings: dict, key: str) -> Path | Reading:
    value = settings.get(key)
    if value is None:
        return Reading("not_set_up", detail=f"host.json has no {key}")
    path = Path(value) if isinstance(value, str) else None
    if path is None or not path.is_absolute() or not path.is_file() or not os.access(path, os.X_OK):
        return Reading("error", detail=f"{key} is not an executable file")
    return path


def _agent(settings: dict) -> AgentUser | Reading:
    """The agent user host.json names; the keys are the ones `HostConfig` validates, which this reads unvalidated."""
    name, home, sudo = (settings.get(key) for key in ("agentUser", "agentHome", "sudoBin"))
    if not (isinstance(name, str) and isinstance(home, str) and isinstance(sudo, str)):
        return Reading("error", detail="host.json has no agentUser, agentHome and sudoBin")
    return AgentUser(name, Path(home), Path(sudo))


def _env(binary: Path, home: Path, user: str) -> dict[str, str]:
    """Built from nothing: the agent's HOME and user, and a PATH of the binary's own folder and the system's."""
    return {"HOME": str(home), "USER": user, "PATH": f"{binary.parent}:/usr/bin:/bin"}


def _claude(settings: dict, agent: AgentUser) -> Reading:
    binary = _executable(settings, "claudeBin")
    if isinstance(binary, Reading):
        return binary
    config = settings.get("claudeConfigDir")
    if not isinstance(config, str) or not Path(config).is_absolute():
        return Reading("error", detail="claudeConfigDir is not an absolute path")
    return probe_claude(agent, binary, {**_env(binary, agent.home, agent.name), "CLAUDE_CONFIG_DIR": config})


def _codex(settings: dict, agent: AgentUser) -> Reading:
    binary = _executable(settings, "codexBin")
    if isinstance(binary, Reading):
        return binary
    return probe_codex(agent, binary, {**_env(binary, agent.home, agent.name), "CODEX_HOME": str(agent.home / ".codex")})


def _antigravity(settings: dict, agent: AgentUser) -> Reading:
    binary = _executable(settings, "antigravityBin")
    if isinstance(binary, Reading):
        return binary
    # A built-in status command runs in an empty working directory, outside any project configuration.
    env = {**_env(binary, agent.home / ANTIGRAVITY_PROFILE, agent.name), **ANTIGRAVITY_AUTH_ENV}
    result = run_bounded(
        agent_argv(agent, (str(binary), "--settings", CREDIT_SETTINGS, "--print", "/usage", "--output-format", "json"), env),
        env=GUARDIAN_ENV, cwd="/", deadline_ms=DEADLINE_SECONDS * 1000, max_output_bytes=_TOTAL_CAP,
        also_kill=lambda pgid: kill_agent_group(agent, pgid),
    )
    if result.timed_out:
        raise ProbeFailure(NO_REPLY)
    if result.status != 0:
        raise ProbeFailure(CLI_ERROR)
    try:
        message = json.loads(result.stdout)
    except (ValueError, RecursionError):
        raise ProbeFailure(UNEXPECTED) from None
    return antigravity_reading(message)


def _ollama(settings: dict, _agent: AgentUser) -> Reading:
    url = settings.get("ollamaUrl")
    if url is None:
        return Reading("not_set_up", detail="host.json has no ollamaUrl")
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        return Reading("error", detail="ollamaUrl is not an http or https URL")
    try:
        with build_opener(ProxyHandler({})).open(f"{url.rstrip('/')}/api/tags", timeout=OLLAMA_TIMEOUT_SECONDS) as response:
            raw = response.read(_TOTAL_CAP + 1)
    except (URLError, HTTPException, TimeoutError, OSError):
        raise ProbeFailure(OLLAMA_UNREACHABLE) from None
    if len(raw) > _TOTAL_CAP:
        raise ProbeFailure(TOO_LARGE)
    try:
        payload = json.loads(raw)
    except (ValueError, RecursionError):
        raise ProbeFailure(UNEXPECTED) from None
    if not isinstance(payload, dict) or not isinstance(payload.get("models"), list):
        raise ProbeFailure(UNEXPECTED)
    return Reading("connected", plan="local")


def provider_cards(settings: dict) -> list[dict]:
    """Read the host's configured providers concurrently, as the agent user. One failed probe only affects its own card."""
    providers = {"claude": _claude, "codex": _codex}
    if settings.get("antigravityBin") is not None:
        providers["antigravity"] = _antigravity
    if settings.get("ollamaUrl") is not None:
        providers["ollama"] = _ollama
    agent = _agent(settings)

    def card(name: str) -> dict:
        try:
            reading = agent if isinstance(agent, Reading) else providers[name](settings, agent)
        except ProbeFailure as error:
            reading = Reading("error", detail=str(error))
        except (ProcessError, OSError, OverflowError):
            reading = Reading("error", detail="The check failed")
        return {"provider": name, **asdict(reading)}

    with ThreadPoolExecutor(max_workers=len(providers)) as pool:
        return list(pool.map(card, providers))
