"""The design check of a verify: the controller runs the pinned Impeccable engine on the web UI files a change adds or edits, and
the findings the change introduces go to the verify session as a criterion."""

from collections import Counter
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
import tempfile

from pydantic import BaseModel, TypeAdapter, ValidationError

from lattice.domain.scrub import cut
from lattice.runner.rundir import RunDirError, ui_changes
from lattice.runner.session import Controller
from lattice.worker.processes import ProcessError, run_bounded

ENGINE = "0.1.32"
VERSION = f"{ENGINE}+engine"
SUFFIXES = (".html", ".htm", ".css", ".scss", ".less", ".jsx", ".tsx", ".vue", ".svelte", ".astro")
MAX_FILES = 200
MAX_BLOB_BYTES = 256 * 1024
_VERSION_DEADLINE_MS = 5_000
_DEADLINE_MS = 60_000
_OUTPUT_BYTES = 8 * 1024 * 1024
_PRIMARY = ("warning", "error")


class DesignCheckError(RuntimeError):
    """The engine is not the pinned one, or could not give a trusted answer; the verify is retried, never passed."""


class Found(BaseModel):
    file: str
    antipattern: str
    name: str
    severity: str
    line: int
    snippet: str
    advisory: bool | None = None


_FOUND = TypeAdapter(list[Found])


@dataclass(frozen=True, slots=True)
class Design:
    scanned: int
    skipped: tuple[str, ...]  # `path: reason`
    new: tuple[Found, ...]  # the primary findings the change introduces, `file` its repository path


def _run(binary: str, args: tuple[str, ...], directory: Path, deadline_ms: int):
    """The engine in `directory` as its cwd and HOME, with nothing of the host's environment and no network use it asks for."""
    env = {"PATH": "/usr/bin:/bin", "HOME": str(directory), "IMPECCABLE_NO_TELEMETRY": "1", "IMPECCABLE_NO_UPDATE_CHECK": "1",
           "IMPECCABLE_NO_TASTE": "1", "DO_NOT_TRACK": "1"}
    try:
        return run_bounded((binary, *args), cwd=directory, env=env, deadline_ms=deadline_ms, max_output_bytes=_OUTPUT_BYTES)
    except ProcessError as error:
        raise DesignCheckError(f"the engine could not run: {error}") from None


def check_engine(binary: str) -> None:
    """Refuse a binary that does not print exactly the pinned version."""
    with tempfile.TemporaryDirectory(prefix="design-check-") as directory:
        done = _run(binary, ("--version",), Path(directory).resolve(), _VERSION_DEADLINE_MS)
    if done.timed_out or done.status != 0 or done.stdout.strip() != VERSION:
        raise DesignCheckError(f"{binary} is not the pinned engine: `--version` must print {VERSION}")


def _scan(binary: str, directory: Path, texts: dict[int, tuple[str, str]]) -> dict[int, list[Found]]:
    """The primary findings of the engine on these (repository path, text) files, by the key of each. A file goes under
    `directory/<key>/<name>`, and the engine must name it by that path."""
    paths = {}
    for key, (path, text) in texts.items():
        file = directory / str(key) / PurePosixPath(path).name
        file.parent.mkdir()
        file.write_text(text, encoding="utf-8")
        paths[str(file)] = key
    done = _run(binary, ("detect", "--json", "--no-config", "--no-advisory", *paths), directory, _DEADLINE_MS)
    if done.timed_out:
        raise DesignCheckError("the engine did not answer in time")
    if done.status not in (0, 2):
        raise DesignCheckError(f"the engine exited {done.status}: {cut(done.stderr.strip(), 200)}")
    try:
        found = _FOUND.validate_json(done.stdout)
    except ValidationError:
        raise DesignCheckError("the engine's output is not a list of findings") from None
    if any(item.file not in paths for item in found):
        raise DesignCheckError("the engine reported a file it was not given")
    flagged: dict[int, list[Found]] = {}
    for item in found:
        if item.severity in _PRIMARY and not item.advisory:
            flagged.setdefault(paths[item.file], []).append(item)
    return flagged


def design_check(binary: str, controller: Controller, clone: Path, base: str, head: str) -> Design:
    """The primary findings in the UI files `head` changed since its merge-base with `base` that the merge-base's versions of those
    files do not have: per file, the (rule, snippet) pairs at the head beyond those at the base, so a moved line is not new and a
    second copy is. The engine never sees the repository, its config or inline ignores: only these blobs, in a directory of its own."""
    try:
        files, skipped = ui_changes(clone, controller, base, head, SUFFIXES, limit=MAX_BLOB_BYTES, max_files=MAX_FILES)
    except RunDirError as error:
        raise DesignCheckError(f"git failed: {error}") from None
    if not files:
        return Design(0, tuple(skipped), ())
    with tempfile.TemporaryDirectory(prefix="design-check-") as raw:  # resolved: the engine names files by their real path
        directory = Path(raw).resolve()
        (directory / "head").mkdir()
        flagged = _scan(binary, directory / "head", {index: (file.path, file.head) for index, file in enumerate(files)})
        again = {index: (files[index].path, text) for index in flagged if (text := files[index].base) is not None}
        (directory / "base").mkdir()
        before = _scan(binary, directory / "base", again) if again else {}
    new = []
    for index, items in flagged.items():
        seen = Counter((item.antipattern, item.snippet) for item in before.get(index, ()))
        for item in items:
            key = (item.antipattern, item.snippet)
            if seen[key] > 0:
                seen[key] -= 1
                continue
            new.append(item.model_copy(update={"file": files[index].path}))
    return Design(len(files), tuple(skipped), tuple(new))
