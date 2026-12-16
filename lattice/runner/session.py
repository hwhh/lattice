"""The environment of one agent session: login directory by path, no token of any kind."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
import shlex

from lattice.worker.agent_user import AgentUser

from .app_token import GithubApp, ensure

# Under the root, what no stage session may read or write: the controller's state, the profiles, the clones, and the eval's held-out asks, run records and gate evidence records, plus the one file of gate thresholds.
ASKS_DIR = "eval/asks"
RUNS_DIR = "eval/runs"
EVIDENCE_DIR = "eval/evidence"
THRESHOLDS = "eval/thresholds.json"
HELD_OUT = ("db", "state", "repos", "clones", ASKS_DIR, RUNS_DIR, EVIDENCE_DIR)
HELD_OUT_FILES = (THRESHOLDS,)

# The owner's git credential helper holds their GitHub login and ~/.ssh their key: reset the helper and
# refuse ssh, so git can authenticate only through what a later chunk adds after these. No background
# maintenance either: a detached `git maintenance` would outlive the process group that cleanup proves gone.
_GIT_CONFIG = (
    ("credential.helper", ""),
    ("url.https://github.com/.insteadOf", "git@github.com:"),
    ("url.https://github.com/.insteadOf", "ssh://git@github.com/"),
    ("protocol.ssh.allow", "never"),
    ("maintenance.auto", "false"),
    ("gc.auto", "0"),
)


@dataclass(frozen=True, slots=True)
class Controller:
    """The controller's own GitHub access: the `gh` binary and the config directory of its identity, by path; and `runs`,
    the folder every run directory is made in; and `agent`, the user every agent CLI runs as. `protected` is what no session may
    read: no local folder in it is read, and a copy of a folder leaves it out. A controller not told it reads no local folder."""

    home: Path
    gh_bin: Path
    gh_config: Path
    runs: Path
    agent: AgentUser
    app: GithubApp | None = None  # the App whose key is `gh_config/app.pem`; none while the host still logs in as a user
    protected: tuple[Path, ...] | None = None


@dataclass(frozen=True, slots=True)
class Host:
    """Explicit values from the host: nothing here is read from the process environment."""

    home: Path
    user: str
    claude_config: Path
    path_prepend: Sequence[str]


def config_env(entries: Sequence[tuple[str, str]]) -> dict[str, str]:
    env = {"GIT_CONFIG_COUNT": str(len(entries))}
    for index, (key, value) in enumerate(entries):
        env[f"GIT_CONFIG_KEY_{index}"] = key
        env[f"GIT_CONFIG_VALUE_{index}"] = value
    return env


def with_config(env: Mapping[str, str], entries: Sequence[tuple[str, str]]) -> dict[str, str]:
    """`env` with `entries` after the git settings it already has; key and value travel apart, so a key may hold any character git allows."""
    first = int(env.get("GIT_CONFIG_COUNT", "0"))
    added = {"GIT_CONFIG_COUNT": str(first + len(entries))}
    for index, (key, value) in enumerate(entries, first):
        added |= {f"GIT_CONFIG_KEY_{index}": key, f"GIT_CONFIG_VALUE_{index}": value}
    return {**env, **added}


def git_config_env(helper_gh: Path | None = None) -> dict[str, str]:
    """The reset every git gets; given a `gh` binary, git then authenticates through its `auth git-credential`."""
    if helper_gh is None:
        return config_env(_GIT_CONFIG)
    helper = ("credential.helper", f"!{shlex.quote(str(helper_gh))} auth git-credential")
    return config_env((*_GIT_CONFIG, helper))


APP_GH = "app-gh"  # in the controller's home, one directory per installation: the App's minted login, apart from any login the owner made in `gh_config`


def app_tokens(home: Path, app: GithubApp) -> Path:
    return home / APP_GH / str(app.installationId)


def controller_gh_config(controller: Controller) -> Path:
    """The `GH_CONFIG_DIR` controller `gh` reads: `gh_config`, or as an App its own directory, whose token is made fresh first
    (`AppTokenError`), so each call that asks for it runs on a token with time left."""
    if controller.app is None:
        return controller.gh_config
    tokens = app_tokens(controller.home, controller.app)
    ensure(controller.gh_config, tokens, controller.app)
    return tokens


def controller_env(controller: Controller) -> dict[str, str]:
    """Controller git authenticates as the controller identity through `gh`, after the owner's login is reset (`AppTokenError`)."""
    gh_config = controller_gh_config(controller)
    return {
        "HOME": str(controller.home),
        "PATH": "/usr/bin:/bin",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_LAZY_FETCH": "1",  # a local folder's own config could name a command as the remote its missing objects come from
        "GH_PROMPT_DISABLED": "1",
        "GH_CONFIG_DIR": str(gh_config),
        **git_config_env(controller.gh_bin),
    }


def session_env(host: Host, gh_config: Path, *, gh_bin: Path, cache: Path | None = None) -> dict[str, str]:
    """`gh_config` is the run's own empty `gh` folder, passed by path and never opened here: no session holds a GitHub
    credential, so `gh` has no login and git has no credential helper. Given a `cache`
    directory, uv and corepack (the session runs the profile's install line) keep their downloads there, not in the
    home the owner's shells read: both fall back to `$XDG_CACHE_HOME` (corepack at `node/corepack`), and pnpm keeps its
    store lock in `$XDG_RUNTIME_DIR` (else `/tmp`, which the sandbox refuses)."""
    return {
        "HOME": str(host.home),
        "USER": host.user,
        "PATH": ":".join((*host.path_prepend, str(gh_bin.parent), "/usr/bin", "/bin")),
        "CLAUDE_CONFIG_DIR": str(host.claude_config),
        "GH_CONFIG_DIR": str(gh_config),
        "GH_PROMPT_DISABLED": "1",
        "GIT_TERMINAL_PROMPT": "0",
        **git_config_env(),
        # The repository's .gitignore has no __pycache__ entry: a session's python must not dirty its tree.
        "PYTHONDONTWRITEBYTECODE": "1",
        **({} if cache is None else {"XDG_CACHE_HOME": str(cache), "XDG_RUNTIME_DIR": str(cache)}),
        "DISABLE_UPDATES": "1",
        "DISABLE_AUTOUPDATER": "1",
        # Node's built-in fetch (corepack's download) ignores the sandbox's HTTPS_PROXY unless told to use it.
        "NODE_USE_ENV_PROXY": "1",
    }
