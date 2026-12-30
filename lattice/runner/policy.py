"""What every agent session may reach, decided once per call, and the one table of calls a provider cannot honour.

Each adapter states the `Policy` in its own CLI's settings. An adapter may hide more than the policy (the paths only it
needs hidden), never less."""

from collections.abc import Iterable
from dataclasses import dataclass
import os
from pathlib import Path
from typing import Literal

from lattice.worker.oracle import NativeContinuation, OracleProtocolError
from lattice.worker.provider_usage import ANTIGRAVITY_PROFILE

from .rundir import Run

CLAUDE, CODEX, ANTIGRAVITY, OLLAMA = "claude", "codex", "antigravity", "ollama"
type Access = Literal["read", "write"]
ACCESS_LEVELS = ("read", "write")
# The owner's standard credential files in HOME (the session's HOME is theirs): named files, not a boundary.
HOME_CREDENTIAL_FILES = (".git-credentials", ".config/git/credentials", ".netrc", ".npmrc", ".pypirc")
# What each CLI loads from a folder it works in (Claude: nothing, it reads user settings only; Antigravity: hooks, in a tool session).
LOADS = {CODEX: (".codex",), ANTIGRAVITY: (".agents",)}

CONTINUATION = "The conversation belongs to another executor"
ANTIGRAVITY_CONTINUATION = "Unknown or changed Antigravity conversation tool policy"
CLONE_CONFIG = "The clone carries config its CLI would load"
EMPTY_RUN = "An empty decision directory requires a read-only call without tools or added paths"
HIDDEN_PATH = "A hidden path contains a pattern character"


@dataclass(frozen=True, slots=True)
class Policy:
    """`hidden_dirs` and `hidden_files` are unreadable and unwritable; `write` is all a session may write (the clone, the
    cache and each added folder but the run's pictures, which are an input).
    No session holds a GitHub credential, so there is none to name here."""

    hidden_dirs: tuple[Path, ...]
    hidden_files: tuple[Path, ...]
    write: tuple[Path, ...]


def home_credentials(home: Path, claude_config: Path) -> tuple[list[Path], list[Path]]:
    """The owner's credential directories and files that no agent session may read."""
    return ([claude_config, home / ".ssh", home / ".config/gh", home / ".codex", home / ANTIGRAVITY_PROFILE],
            [home / name for name in HOME_CREDENTIAL_FILES])


def tool_session(access: str, tools: tuple[str, ...], add_dirs: tuple[Path, ...]) -> bool:
    """A call that runs tools, writes or adds folders; Antigravity serves it on its own sandbox, else tool-free."""
    return bool(tools or add_dirs) or access != "read"


def carries_config(provider: str, access: str, tools: tuple[str, ...], add_dirs: tuple[Path, ...], run: Run | None) -> bool:
    """Whether the run's clone, an added folder or (Codex only) a member checkout holds config the provider's CLI would load.
    Antigravity loads hooks from the clone root and each added folder only, never from a member checkout (spike A10a)."""
    names = LOADS.get(provider, ())
    if run is None or not names or (provider == ANTIGRAVITY and not tool_session(access, tools, add_dirs)):
        return False
    members = [path for path in run.repo.iterdir() if os.path.lexists(path / ".git")] if provider == CODEX and run.repo.is_dir() else []
    return any(os.path.lexists(root / name) for root in (run.repo, *add_dirs, *members) for name in names)


def refusal(
    provider: str, access: str, *, tools: tuple[str, ...] = (), add_dirs: tuple[Path, ...] = (),
    continuation: NativeContinuation | None = None, run: Run | None = None,
) -> str | None:
    """Why `provider` cannot honour a call, or None. Every pairing that cannot be honoured is a row here."""
    empty = run is not None and run.empty and (access != "read" or bool(tools) or bool(add_dirs))
    rows = (
        (continuation is not None and continuation.provider != provider, CONTINUATION),
        (provider == ANTIGRAVITY and continuation is not None and continuation.resume
         and tool_session(access, tools, add_dirs) != bool(continuation.tool_authority), ANTIGRAVITY_CONTINUATION),
        (carries_config(provider, access, tools, add_dirs, run), CLONE_CONFIG),
        (empty, EMPTY_RUN),
    )
    return next((reason for hit, reason in rows if hit), None)


def build_policy(
    access: Access, run: Run, *, held: Iterable[Path], held_files: Iterable[Path], home: Path, claude_config: Path,
    controller_gh: Path | None, add_dirs: Iterable[Path] = (),
) -> Policy:
    """The one policy of a call: the host's held-out folders and credentials are hidden from everyone, the run's own `gh`
    folder from a session that only reads."""
    credential_dirs, credential_files = home_credentials(home, claude_config)
    github = (controller_gh,) if controller_gh else ()
    hidden = (*held, *credential_dirs, *github, *((run.gh,) if access == "read" else ()))
    files = (*held_files, *credential_files)
    if any("*" in str(path) for path in (*hidden, *files)):
        raise OracleProtocolError(HIDDEN_PATH)
    # The staged pictures are an input for every provider: an added folder to read, never to write.
    write = () if access == "read" else (run.repo, run.cache, *(path for path in add_dirs if path != run.pictures))
    return Policy(tuple(dict.fromkeys(hidden)), tuple(dict.fromkeys(files)), write)
