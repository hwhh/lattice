"""Native CLI environment and separate controller Git configuration."""

from collections.abc import Sequence
from dataclasses import dataclass
import os
from pathlib import Path
import shlex

from .app_token import AppTokenError, GithubApp, ensure

GITHUB_REQUIRED = "Configure ghBin and controllerGithubConfigDir in host.json to use GitHub."

ASKS_DIR = "eval/asks"
RUNS_DIR = "eval/runs"
EVIDENCE_DIR = "eval/evidence"
THRESHOLDS = "eval/thresholds.json"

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
    """Controller GitHub settings, run storage and paths excluded from local folder copies."""

    home: Path
    gh_bin: Path | None
    gh_config: Path | None
    runs: Path
    app: GithubApp | None = None  # the App whose key is `gh_config/app.pem`; none while the host still logs in as a user
    protected: tuple[Path, ...] | None = None

    @property
    def github_enabled(self) -> bool:
        return self.gh_bin is not None and self.gh_config is not None


def config_env(entries: Sequence[tuple[str, str]], base: dict[str, str] | None = None) -> dict[str, str]:
    env = dict(base or {})
    first = int(env.get("GIT_CONFIG_COUNT", "0"))
    env["GIT_CONFIG_COUNT"] = str(first + len(entries))
    for index, (key, value) in enumerate(entries, first):
        env[f"GIT_CONFIG_KEY_{index}"] = key
        env[f"GIT_CONFIG_VALUE_{index}"] = value
    return env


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
    if controller.gh_config is None or controller.gh_bin is None:
        raise AppTokenError(GITHUB_REQUIRED)
    if controller.app is None:
        return controller.gh_config
    tokens = app_tokens(controller.home, controller.app)
    ensure(controller.gh_config, tokens, controller.app)
    return tokens


def controller_env(controller: Controller, *, login: bool = True) -> dict[str, str]:
    """Controller git authenticates as the controller identity through `gh`, after the owner's login is reset (`AppTokenError`). Git that
    reads or writes only files on this Mac passes `login=False`: it asks for no token, so a token that cannot be minted stops nothing there."""
    env = {
        "HOME": str(controller.home),
        "PATH": "/usr/bin:/bin",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_LAZY_FETCH": "1",  # a local folder's own config could name a command as the remote its missing objects come from
        "GH_PROMPT_DISABLED": "1",
    }
    if not login:
        return {**env, **git_config_env()}
    return {**env, "GH_CONFIG_DIR": str(controller_gh_config(controller)), **git_config_env(controller.gh_bin)}


def session_env(path_prepend: Sequence[str]) -> dict[str, str]:
    """The owner's environment, with any explicit project search paths first."""
    env = os.environ.copy()
    env.setdefault("HOME", str(Path.home()))
    env["PATH"] = os.pathsep.join((*path_prepend, *os.get_exec_path(env)))
    return env
