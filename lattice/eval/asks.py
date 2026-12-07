"""The eval's asks: one private JSON file each under `<root>/eval/asks`, held out from stage sessions by HELD_OUT."""

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re

from lattice.runner.session import ASKS_DIR
from lattice.worker.profile import _JS_SPACE, ProfileError, read_private_file

KINDS = ("question", "change", "multi")
ASK_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_FIELDS = {"id", "kind", "repo", "text", "acceptance", "plantedDefect"}
_TEXT_FIELDS = ("text", "acceptance")


class AskError(ValueError):
    """An ask file cannot be used."""




@dataclass(frozen=True, repr=False)
class Ask:
    """What a run needs: the profile to run it on, the text to hand Lattice, and the command that decides the result."""

    id: str
    kind: str
    repo: str
    text: str
    acceptance: str
    planted_defect: bool


def ask_texts(root: Path) -> dict[str, str]:
    """Each ask file's name and text, read once."""
    texts = {}
    for path in sorted((root / ASKS_DIR).glob("*.json")):
        try:
            texts[path.name] = read_private_file(path, f"ask file {path}")
        except ProfileError as error:
            raise AskError(str(error)) from None
    return texts


def digest(texts: dict[str, str]) -> str:
    """One sha256 over the ask files' names and texts: what a record was measured against."""
    hashed = hashlib.sha256()
    for name, text in texts.items():
        hashed.update(f"{name}\0{text}\0".encode())
    return hashed.hexdigest()


def load_ask(path: Path, text: str) -> Ask:
    label = f"ask file {path}"
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        raise AskError(f"{label} is not valid JSON") from None
    if not isinstance(data, dict):
        raise AskError(f"{label}: <root> must be an object")
    problems = []
    if data.get("id") != path.stem or not ASK_ID.fullmatch(path.stem):
        problems.append("id: must equal the file name, lowercase letters, digits and '-'")
    if data.get("kind") not in KINDS:
        problems.append(f"kind: must be one of {', '.join(KINDS)}")
    if not isinstance(data.get("repo"), str) or not ASK_ID.fullmatch(data["repo"]):
        problems.append("repo: must be a profile name")
    problems += [f"{key}: must be a non-blank string" for key in _TEXT_FIELDS
                 if not isinstance(data.get(key), str) or not data[key].strip(_JS_SPACE)]
    if not isinstance(data.get("plantedDefect", False), bool):
        problems.append("plantedDefect: must be true or false")
    if data.keys() - _FIELDS:
        problems.append("<root>: unknown key")
    if problems:
        raise AskError(f"{label}: {'; '.join(problems)}")
    return Ask(data["id"], data["kind"], data["repo"], data["text"], data["acceptance"], data.get("plantedDefect", False))


def read_asks(root: Path) -> tuple[list[Ask], str]:
    """Every ask under the root, by id, and the digest of the very texts they were parsed from; the first bad file refuses them all."""
    texts = ask_texts(root)
    return [load_ask(root / ASKS_DIR / name, text) for name, text in texts.items()], digest(texts)


def load_asks(root: Path) -> list[Ask]:
    return read_asks(root)[0]
