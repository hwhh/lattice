"""The shepherd: a build session that is stuck may ask one question with fixed options through the pinned `ask` tool
(lattice/ai_skills/scripts/ask); a watcher beside the session answers each one with decide() from the issue's status and
context, before one absolute deadline fixed when the question is first read. Only an accepted option is ever delivered;
anything else reaches the session as `blocked: <code>`. Every ask handled is one `kind: "ask"` line of the team log."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
import json
import os
import shlex
import stat
import time
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from lattice.runner.inrun import write_file
from lattice.runner.rundir import Run
from lattice.worker.oracle import OracleArtifact
from lattice.worker.oracle_process import _shield_cleanup
from lattice.worker.scope import Scope
from lattice.worker.skills import SKILLS

from .decide import LAUNCH_FLOOR_MS, LATE, Decider
from .log import append

if TYPE_CHECKING:
    from lattice.stages.outcome import Attempt

ASK = "ask"  # the tool's copy in the run directory
SLOTS = 3  # asks per build session; the tool takes slot n with its own lock, ask-<n>.lock
MAX_BYTES = 8192  # a question or an answer file; the tool holds the same bounds
MIN_WAIT = 2  # a decide is launched only with a second left, so a 1-second wait could never be answered
MAX_WAIT = 90
POLL_SECONDS = 0.5
STATE_BYTES = 8192
STATUS_BYTES, TITLE_BYTES, GOAL_BYTES, DONE_BYTES = 2048, 512, 1536, 1536
REASON_CHARS = 200
MALFORMED = "malformed question"


def _one_line(option: str) -> bool:
    """An option the tool may print as its one answer line: printable, and not mistakable for a refusal."""
    return bool(option) and option.isprintable() and not option.startswith("blocked:")


class Question(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    question: str = Field(min_length=1)
    options: list[str] = Field(min_length=2, max_length=6)
    wait: int = Field(ge=MIN_WAIT, le=MAX_WAIT)

    @field_validator("options")
    @classmethod
    def _distinct(cls, options: list[str]) -> list[str]:
        if not all(map(_one_line, options)) or len(set(options)) != len(options):
            raise ValueError("options must be one printable line, not starting with `blocked:`, and distinct")
        return options


@dataclass(frozen=True, slots=True)
class Entry:
    """A question file that is present: the question when it is valid, and the file's modification time."""

    question: Question | None
    mtime: float


def _entry(dir_fd: int, number: int) -> Entry | None:
    """None while the slot is empty, so looking never consumes a slot. Anything present that is not a valid question comes
    back with none: a link, a FIFO, a directory, a file with more than one link, an oversized or invalid file."""
    try:
        fd = os.open(f"ask-{number}.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError:
        return Entry(None, time.time())
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > MAX_BYTES:
            return Entry(None, info.st_mtime)
        raw = os.read(fd, MAX_BYTES + 1)
    finally:
        os.close(fd)
    try:
        return Entry(Question.model_validate_json(raw) if len(raw) <= MAX_BYTES else None, info.st_mtime)
    except ValidationError:
        return Entry(None, info.st_mtime)


def _publish(dir_fd: int, number: int, reply: Mapping[str, str]) -> None:
    """Write the answer file whole, then rename it into place. The tool reads the name only once it is complete."""
    name = f"ask-{number}.answer"
    try:
        fd = os.open(f"{name}.part", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(reply, handle, ensure_ascii=False)
        os.rename(f"{name}.part", name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except OSError:
        return  # undeliverable: a session's own files in the cache must never pause the worker


def _size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


def _prefix(text: str, fits: Callable[[str], bool]) -> str:
    """The longest prefix of `text` for which `fits` holds; a cut never splits a character."""
    low, high = 0, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        low, high = (middle, high) if fits(text[:middle]) else (low, middle - 1)
    return text[:low]


def _runs(attempt: "Attempt") -> list[dict[str, Any]]:
    """The newest runs that fit the status budget, oldest first."""
    runs: list[dict[str, Any]] = []
    for run in reversed(attempt.runs):
        reason = run["endReason"]
        entry = {"stage": run["stage"], "state": run["state"], "kind": run["kind"], "code": run["code"],
                 "endReason": reason[:REASON_CHARS] if reason else reason}
        if _size({"runs": [entry, *runs]}) > STATUS_BYTES:
            break
        runs.insert(0, entry)
    return runs


def _done_when(items: Sequence[str]) -> list[str]:
    kept: list[str] = []
    for item in items:
        if _size([*kept, item]) > DONE_BYTES:
            break
        kept.append(item)
    return kept


def _context(state: dict[str, Any], entries: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """`state` with the context entries, newest first: the newest one's text cut to what is left of the budget, older ones
    whole while they fit, and the count of those left out."""
    def fits(shown: list[dict[str, str]]) -> bool:
        return _size({**state, "context": shown, "left_out": len(entries) - len(shown)}) <= STATE_BYTES

    shown: list[dict[str, str]] = []
    for entry in reversed(entries):
        item = {"kind": entry["kind"], "text": entry["text"]}
        if not shown:
            item["text"] = _prefix(item["text"], lambda text: fits([{**item, "text": text}]))
        if not fits([*shown, item]):
            break
        shown.append(item)
    return {**state, "context": shown, "left_out": len(entries) - len(shown)}


def state_for(attempt: "Attempt", scope: Scope) -> str:
    """What decide may know: the run status, the issue's title, goal and done-when, and its context. The budget is the final
    serialization, whole JSON in at most STATE_BYTES UTF-8 bytes, so no part can crowd out the context."""
    title, goal = attempt.job.issue.title, scope.goal
    state = {
        "status": {"runs": _runs(attempt)},
        "title": _prefix(title, lambda text: _size(text) <= TITLE_BYTES),
        "goal": _prefix(goal, lambda text: _size(text) <= GOAL_BYTES),
        "done_when": _done_when(scope.done_when),
    }
    return json.dumps(_context(state, attempt.context), ensure_ascii=False)


def _line(run: Run) -> str:
    command = f"python3 -I {shlex.quote(str(run.path / ASK))} --dir {shlex.quote(str(run.cache))}"
    return (f"Shepherd: only for a choice the ask, the scope and the context above do not settle, you may ask Lattice's shepherd "
            f"(at most {SLOTS} questions) by running `{command} \"<question>\" \"<option>\" \"<option>\"` with 2 to 6 options "
            f"(`--wait SECONDS`, {MIN_WAIT} to {MAX_WAIT}, before the question; default {MAX_WAIT}). It prints the chosen option. Any line "
            "that starts with `blocked:` is no answer: do not guess; return needs-input with that question.")


@dataclass(frozen=True, slots=True)
class Watcher:
    decider: Decider
    attempt: "Attempt"
    scope: Scope
    run: Run
    stop: asyncio.Event

    async def _decide(self, name: str, found: Entry) -> dict[str, Any]:
        """The ask's record, less its id and run: what was asked, the answer or the blocked code, and the decide log id."""
        asked = found.question
        if asked is None:
            return {"blocked": MALFORMED, "decide": None}
        deadline = min(found.mtime, time.time()) + asked.wait
        logged, decided = None, None
        if (deadline - time.time()) * 1000 >= LAUNCH_FLOOR_MS:
            logged, decided = await self.decider.decide(
                self.attempt.state, name, asked.question, asked.options, state_for(self.attempt, self.scope),
                self.attempt.sessions, self.attempt.job.issue.id, deadline=deadline,
            )
        late = time.time() > deadline
        match (late, decided):
            case (True, _) | (_, None):
                outcome = {"blocked": LATE}
            case (_, verdict) if verdict.refused:
                outcome = {"blocked": verdict.refused}
            case (_, verdict):
                outcome = {"answer": verdict.option}
        return {"question": asked.question, "options": asked.options, **outcome, "decide": logged}

    async def handle(self, dir_fd: int, number: int) -> bool:
        """Answer slot `number` if its question file is present; whether it was."""
        found = _entry(dir_fd, number)
        if found is None:
            return False
        name = f"{self.attempt.request_id}-a{number}"
        record = await self._decide(name, found)
        append(self.decider.root, {"kind": "ask", "run": name, **record})
        _publish(dir_fd, number, {"option": record["answer"]} if "answer" in record else {"blocked": record["blocked"]})
        return True

    async def _poll(self, pending: list[int]) -> None:
        try:
            dir_fd = os.open(self.run.cache, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            return  # no asks this poll
        try:
            for number in list(pending):
                if self.stop.is_set():
                    return
                if await self.handle(dir_fd, number):
                    pending.remove(number)
        finally:
            os.close(dir_fd)

    async def watch(self) -> None:
        pending = list(range(1, SLOTS + 1))
        while not self.stop.is_set():
            await self._poll(pending)
            with suppress(TimeoutError):
                await asyncio.wait_for(self.stop.wait(), POLL_SECONDS)


async def alongside(
    decider: Decider, attempt: "Attempt", scope: Scope, run: Run, prompt: str,
    converse: Callable[[str], Awaitable[OracleArtifact]],
) -> OracleArtifact:
    """The session's result, with the shepherd's line added to the prompt and its watcher answering asks until the session ends.
    The watcher is joined through the shield helper, so a cancellation of the stage never interrupts a decide in flight."""
    watcher = Watcher(decider, attempt, scope, run, asyncio.Event())
    task = asyncio.create_task(watcher.watch())
    try:
        write_file(run.path, run.path / ASK, (SKILLS / "scripts/ask").read_bytes(), 0o644)  # the session runs as another user, who cannot read the package
        return await converse(f"{prompt}\n{_line(run)}")
    finally:
        watcher.stop.set()
        await _shield_cleanup(task)
