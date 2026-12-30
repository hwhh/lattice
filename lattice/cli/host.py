"""Read the private root's host.json and repo profile. Returns plain values; nothing below lattice.cli imports it."""

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import stat
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError, model_validator

from lattice.domain.app_return import app_return_url
from lattice.runner.app_token import GithubApp
from lattice.runner.confined import Hidden
from lattice.runner.policy import home_credentials
from lattice.runner.phase import SessionRunner
from lattice.runner.session import Controller, Host
from lattice.team.autopilot import DEFAULT_ENVELOPE, Envelope
from lattice.worker.agent_user import AgentUser, agent_problem
from lattice.worker.profile import ProfileError, RepoProfile
from lattice.worker.project import Project, load_projects, project_named
from lattice.worker.provider_usage import parse_mac
from lattice.worker.routing import OFFLOAD_ROLES, ROLES, FallbackPolicy


SERVES_EVERY_PROJECT = True  # deploy's preflight reads it to tell this build's worker, which serves every project, from older ones


class Refused(Exception):
    """An input the command line refuses; each argument names the argument or field, never a value, and prints as a line."""


def _absolute(check: Callable[[Path], bool], problem: str) -> AfterValidator:
    def validate(value: str) -> str:
        path = Path(value)
        if not path.is_absolute():
            raise ValueError("must be an absolute path")
        if not check(path):
            raise ValueError(problem)
        return value

    return AfterValidator(validate)


# Only stat is used on the Claude and GitHub directories; nothing inside them is opened or listed.
type Executable = Annotated[str, _absolute(lambda p: p.is_file() and os.access(p, os.X_OK), "must be an executable file")]
type Directory = Annotated[str, _absolute(Path.is_dir, "must be an existing directory")]


def _push_url(value: str) -> str:
    if not (value.isascii() and value.isprintable() and " " not in value):
        raise ValueError("must be printable ASCII with no spaces")
    try:
        parts = urlsplit(value)
        valid = parts.scheme in ("http", "https") and parts.username is None and "%" not in parts.netloc and bool(parts.hostname and parts.hostname.encode("idna"))
    except ValueError:  # UnicodeError too: getaddrinfo would raise it for a host the idna codec refuses
        valid = False
    if not valid:
        raise ValueError("must be an http or https URL with a host")
    return value


def _runs_dir(value: str) -> str:
    """Where every run is made: this user's own directory, closed to group and others, and not a link."""
    path = Path(value)
    if not path.is_absolute():
        raise ValueError("must be an absolute path")
    try:
        info = path.lstat()
    except OSError:
        raise ValueError("must be an existing directory") from None
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("must be a directory, not a link")
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise ValueError("must be owned by you and closed to group and others (mode 0700)")
    return value


def _ollama_url(value: str) -> str:
    value = _push_url(value).rstrip("/")
    parts = urlsplit(value)
    if parts.path or parts.query or parts.fragment:
        raise ValueError("must be an http or https origin with no path, query or fragment")
    return value


def _mac_address(value: str) -> str:
    raw = parse_mac(value)
    if raw is None:
        raise ValueError("must be a 6-octet MAC address (e.g. 18:C0:4D:EB:3D:46)")
    return ":".join(f"{octet:02X}" for octet in raw)


def _ipv4_address(value: str) -> str:
    try:
        return str(ipaddress.IPv4Address(value))
    except ValueError:
        raise ValueError("must be an IPv4 address") from None


type RunsDir = Annotated[str, AfterValidator(_runs_dir)]
type PushUrl = Annotated[str, AfterValidator(_push_url)]
type OllamaUrl = Annotated[str, AfterValidator(_ollama_url)]
type AppReturnUrl = Annotated[str, AfterValidator(app_return_url)]
type MacAddress = Annotated[str, AfterValidator(_mac_address)]
type IPv4Host = Annotated[str, AfterValidator(_ipv4_address)]


REMOVED_KEYS = ("agentGithubConfigDir", "githubLogin")


class OllamaRoutingConfig(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    roles: list[str] = Field(default_factory=lambda: sorted(OFFLOAD_ROLES))
    maxDifficulty: Literal["none", "low", "medium", "high", "xhigh", "max"] = "low"
    lowQuotaPercent: Annotated[int, Field(ge=0, le=100)] = 20

    @model_validator(mode="after")
    def validate_roles(self) -> "OllamaRoutingConfig":
        if bad := [role for role in self.roles if role not in ROLES]:
            raise ValueError(f"unknown role(s): {', '.join(bad)}")
        return self

    def to_policy(self) -> FallbackPolicy:
        return FallbackPolicy(frozenset(self.roles), self.maxDifficulty, float(self.lowQuotaPercent))


class HostConfig(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)

    claudeBin: Executable
    ghBin: Executable | None = None
    sandboxExecBin: Executable | None = None  # only `eval` needs it
    codexBin: Executable | None = None  # absent means no Codex CLI
    antigravityBin: Executable | None = None  # optional `agy` CLI binary
    ollamaUrl: OllamaUrl | None = None  # optional Ollama server origin (e.g. http://100.x.x.x:11434)
    ollamaWakeMac: MacAddress | None = None  # optional LAN MAC for Wake-on-LAN from Settings / Models & quota
    ollamaWakeBroadcast: IPv4Host = "255.255.255.255"
    ollamaRouting: OllamaRoutingConfig = OllamaRoutingConfig()
    impeccableBin: Executable | None = None  # the pinned design engine
    claudeConfigDir: Directory
    agentUser: Annotated[str, Field(min_length=1)]  # the macOS user every agent CLI runs as
    agentHome: Directory  # that user's home, outside the owner's
    sudoBin: Executable  # how the worker becomes agentUser: `sudo -n -u`
    controllerGithubConfigDir: Directory | None = None
    runsDir: RunsDir  # the folder every run directory is made in
    githubApp: GithubApp | None = None  # the controller acts as this App, its key at <controllerGithubConfigDir>/app.pem; absent, as the login in that directory
    pushUrl: PushUrl | None = None
    nativeReturnUrl: AppReturnUrl | None = None  # where the API sends the native app after sign-in (read by `python -m lattice.api --host-config`); absent, native sign-in is refused
    providerProbe: bool = False  # a failed session process is first put to a probe session; see lattice/dispatch/probe.py
    slots: Annotated[int, Field(ge=1, le=4)] = 1  # runs at once: more than one needs the queue's file rule, which this switches on
    autopilot: Envelope = DEFAULT_ENVELOPE  # the envelope the autopilot's turn-limit and rework raises stay inside; see lattice/team/autopilot.py

    @model_validator(mode="before")
    @classmethod
    def refuse_removed_keys(cls, data: object) -> object:
        """A host.json from before sessions lost their GitHub credential: say what to do, not just that the key is extra."""
        if isinstance(data, dict) and (named := [key for key in REMOVED_KEYS if key in data]):
            raise ValueError(f"{', '.join(named)}: removed, since no session holds a GitHub credential. Before deleting the key: revoke the agent login's token "
                             "and remove that account's repo access, then delete the old login directory (a session could read one left on disk)")
        return data

    @model_validator(mode="before")
    @classmethod
    def migrate_antigravity_sdk(cls, data: object) -> object:
        if not isinstance(data, dict) or "antigravitySdk" not in data:
            return data
        if type(data["antigravitySdk"]) is not bool or (data["antigravitySdk"] and not data.get("antigravityBin")):
            raise ValueError("replace antigravitySdk with antigravityBin pointing to the official agy executable")
        return {key: value for key, value in data.items() if key != "antigravitySdk"}


def check_root(raw: str) -> Path:
    root = Path(raw)
    try:
        info = root.stat()
    except OSError:
        info = None
    ok = (
        root.is_absolute() and info is not None and stat.S_ISDIR(info.st_mode)
        and stat.S_IMODE(info.st_mode) == 0o700 and info.st_uid == os.getuid()
    )
    if not ok:
        raise Refused("--root: must be an absolute, existing directory with mode 0700 owned by you")
    return root


@contextmanager  # ty: ignore[deprecated]
def root_lock(root: Path, busy: str) -> Iterator[None]:
    """The root's own non-blocking lock, which `service install` and `deploy` take so they never interleave on one root."""
    fd = os.open(root, os.O_RDONLY)
    os.set_inheritable(fd, True)  # a child that outlives a killed command keeps the root busy; see `deploy._run`
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused(busy) from None
        yield
    finally:
        os.close(fd)


def within(path: Path, folder: Path) -> bool:
    """Whether `path` is `folder` or inside it, by file identity: a case-insensitive volume spells one folder many ways."""
    return any(step.samefile(folder) for step in (path, *path.parents))


def load_host(root: Path) -> HostConfig:
    try:
        data = json.loads((root / "host.json").read_bytes())
    except (OSError, ValueError):
        raise Refused("host.json: <root>: missing or not valid JSON") from None
    try:
        host = HostConfig.model_validate(data)
    except ValidationError as error:
        problems = error.errors(include_input=False, include_url=False, include_context=False)
        raise Refused(*(
            f"host.json: {'.'.join(map(str, p['loc'])) or '<root>'}: {p['msg'].removeprefix('Value error, ')}"
            for p in problems
        )) from None
    runs, private = Path(host.runsDir).resolve(), root.resolve()
    try:
        if within(Path(host.agentHome), Path.home()):
            raise Refused("host.json: agentHome: must be outside your home")
        overlap = within(runs, private) or within(private, runs)
    except OSError:
        raise Refused("host.json: runsDir: cannot be compared with the private root") from None
    if overlap:
        raise Refused("host.json: runsDir: must be beside the private root, not the root, inside it or holding it")
    return host


def load_project(root: Path, name: str) -> Project:
    """The named project of a root whose every project file is valid, whatever its number of members."""
    try:
        return project_named(name, root / "repos")
    except ProfileError as error:
        raise Refused(f"--repo: {error}") from None


def load_repo(root: Path, name: str) -> RepoProfile:
    """The one member of the named project, which is what a command that touches a repo works on."""
    project = load_project(root, name)
    try:
        return project.profile
    except ProfileError as error:
        raise Refused(f"--repo: {error}") from None


def load_member(root: Path, name: str, key: str) -> RepoProfile:
    """The profile of one member of the named project, which may hold several, for a command that works on that member's repo."""
    members = load_project(root, name).members
    if key not in members:
        raise Refused(f"--member: {name} has no member {key} (members: {', '.join(members)})")
    if (profile := members[key].profile) is None:
        raise Refused(f"--member: {key} cannot deliver ({members[key].undeliverable})")
    return profile


def load_repos(root: Path) -> list[Project]:
    """What a worker without --repo serves: every project, read only for the members that cannot deliver."""
    try:
        projects = load_projects(root / "repos")
    except ProfileError as error:
        raise Refused(f"repos: {error}") from None
    if not projects:
        raise Refused("repos: no project here")
    return projects


def hidden_paths(root: Path, host: HostConfig) -> Hidden:
    """The root (the controller's home is in it), the runs folder (a run is re-allowed inside it), the controller's GitHub config, and what
    no agent session may read. The API opens no folder in one of these, and a copy of a folder leaves them out."""
    dirs, files = home_credentials(Path.home(), Path(host.claudeConfigDir))
    github = [Path(host.controllerGithubConfigDir)] if host.controllerGithubConfigDir else []
    return Hidden([root, Path(host.runsDir), *github, *dirs], files)


def agent_user(host: HostConfig) -> AgentUser:
    """The user agent CLIs run as, refused before any session when it or the owner's home would let a session reach the owner."""
    agent = AgentUser(host.agentUser, Path(host.agentHome), Path(host.sudoBin))
    if problem := agent_problem(agent):
        raise Refused(problem)
    return agent


def agent_host(host: HostConfig, profiles: Sequence[RepoProfile]) -> Host:
    """The session's host: every member's path_prepend, once each, so a tool only one member's toolchain provides is found."""
    path_prepend = tuple(dict.fromkeys(path for profile in profiles for path in profile.path_prepend))
    return Host(home=Path(host.agentHome), user=host.agentUser, claude_config=Path(host.claudeConfigDir), path_prepend=path_prepend)


def session_runner(
    root: Path, host: HostConfig, profiles: Sequence[RepoProfile], controller: Controller, health: dict[str, Any] | None = None,
) -> SessionRunner:
    return SessionRunner(
        root, agent_host(host, profiles), controller, Path(host.claudeBin),
        Path(host.codexBin) if host.codexBin else None,
        Path(host.antigravityBin) if host.antigravityBin else None,
        Path(host.sandboxExecBin) if host.sandboxExecBin else None,
        health if health is not None else {},
        host.ollamaUrl,
        host.ollamaRouting.to_policy(),
    )
