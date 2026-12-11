"""The pinned ai-skills the wheel ships, checked against PIN.json before any agent runs them."""

import hashlib
import json
from pathlib import Path
from typing import Literal, get_args

SKILLS: Path = Path(__file__).resolve().parent.parent / "ai_skills"

# The skills an ask routes by: the owner may force one (an issue's executionSettings.skill), else scope picks one.
type SkillName = Literal["none", "debug", "refactor", "tests", "answer", "audit"]
SKILL_NAMES: tuple[str, ...] = get_args(SkillName.__value__)
MODES = tuple(name for name in SKILL_NAMES if name != "none")  # "none" is no mode: the base pipeline, no playbook
READ_ONLY = ("answer", "audit")  # answered from the code; never a build

# The playbook a skill layers after its route's own skill (build or answer), which keeps owning delivery; none and answer add none.
PLAYBOOKS = {"debug": "skills/debug/SKILL.md", "refactor": "skills/refactor/SKILL.md", "tests": "skills/tests/SKILL.md",
             "audit": "skills/answer/audit.md"}

# Held from the last successful check, so a PIN.json rewritten later on disk cannot launder a changed file.
_pinned: list[tuple[Path, dict[str, str]]] = []


def playbook(skill: str) -> tuple[str, ...]:
    """The prompt section quoting `skill`'s pinned playbook, or none ("" is a record from before skills; "none" is no mode)."""
    path = PLAYBOOKS.get(skill)
    return () if path is None else (f"--- {path} ---\n{(SKILLS / path).read_text(encoding='utf-8').strip()}",)


class PinError(RuntimeError):
    """A pinned skills file is missing or differs from PIN.json."""


def _check(root: Path, sha256: dict[str, str]) -> None:
    for path, expected in sha256.items():
        try:
            if Path(path).is_absolute():
                raise OSError(path)
            actual = hashlib.sha256((root / path).read_bytes()).hexdigest()
        except OSError:
            raise PinError(f"pinned ai-skills file missing: {path}") from None
        if actual != expected:
            raise PinError(f"pinned ai-skills file differs from PIN.json: {path}")


def require_pinned_skills(root: Path = SKILLS) -> None:
    """Every file listed in PIN.json must exist and match its sha256."""
    sha256 = json.loads((root / "PIN.json").read_text())["sha256"]
    _check(root, sha256)
    _pinned[:] = [(root, sha256)]


def recheck_pinned_skills() -> None:
    """Re-hash the files against the in-memory pin map, never the PIN.json on disk."""
    if not _pinned:
        raise PinError("pinned ai-skills were never checked")
    _check(*_pinned[0])
