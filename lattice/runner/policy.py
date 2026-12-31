"""Session eligibility and private paths excluded from folder copies and eval."""

from pathlib import Path
from typing import Literal

from lattice.worker.oracle import NativeContinuation

from .rundir import Run

CLAUDE, CODEX, ANTIGRAVITY, OLLAMA = "claude", "codex", "antigravity", "ollama"
type Access = Literal["read", "write"]
ACCESS_LEVELS = ("read", "write")
# The owner's standard credential files in HOME (the session's HOME is theirs): named files, not a boundary.
HOME_CREDENTIAL_FILES = (".git-credentials", ".config/git/credentials", ".netrc", ".npmrc", ".pypirc")
CONTINUATION = "The conversation belongs to another executor"
EMPTY_RUN = "An empty decision directory requires a read-only call without tools or added paths"


def home_credentials(home: Path, claude_config: Path) -> tuple[list[Path], list[Path]]:
    """Sensitive paths that the controller excludes from copies and eval."""
    return ([claude_config, home / ".ssh", home / ".config/gh", home / ".codex", home / ".gemini",
             home / ".local/share/lattice-antigravity"],  # A retired profile may still hold credentials.
            [home / name for name in HOME_CREDENTIAL_FILES])


def refusal(
    provider: str, access: str, *, tools: tuple[str, ...] = (), add_dirs: tuple[Path, ...] = (),
    continuation: NativeContinuation | None = None, run: Run | None = None,
) -> str | None:
    if continuation is not None and continuation.provider != provider:
        return CONTINUATION
    if run is not None and run.empty and (access != "read" or tools or add_dirs):
        return EMPTY_RUN
    return None
