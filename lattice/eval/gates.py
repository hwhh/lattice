"""The owner's eight MVP gates (features/vision.md), not the merge gate in `lattice.gate`. Four are computed from the newest eval
record against thresholds in the private root; the Parks, Unattended, Any repo and Safe gates are computed from the evidence records under `eval/evidence`. A gate with no evidence
never passes. None of this re-runs a bad input: the proofs in CI do that, and the planted-defect ask is the one the eval carries."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import re
from typing import NamedTuple

from lattice.eval.any_repo import measure
from lattice.eval.asks import KINDS, AskError, ask_texts, digest
from lattice.eval.evidence import TIME_FORMAT, parse_time, read_evidence
from lattice.eval.record import word
from lattice.eval.safe import verdict as safe_verdict
from lattice.eval.uptime import END_WORDS, SILENCE_SECONDS
from lattice.runner.session import EVIDENCE_DIR, RUNS_DIR, THRESHOLDS
from lattice.state.park import park_kind
from lattice.worker.profile import ProfileError, read_private_file

class ThresholdError(ValueError):
    """The thresholds file cannot be used."""


class Verdict(NamedTuple):
    word: str  # pass, fail or no evidence
    detail: str
    path: Path | None = None  # the record read


_ISSUE = re.compile(r"[A-Z][A-Z0-9]*-[0-9]+")
_CODE = re.compile(r"[a-z][a-z0-9-]{0,63}")


def _parks_valid(path: Path, record: dict | None, now: datetime) -> bool:
    """A record this module's writers could have written: `probe-` or `answer-` by name, with an issue identifier, a time that
    is not in the future and, for a probe, a code in code form. Nothing outside these patterns is ever printed."""
    kind = path.name.partition("-")[0]
    if record is None or kind not in ("probe", "answer"):
        return False
    issue = record.get("issue")
    time = parse_time(record.get("time"))
    code = record.get("code")
    return (isinstance(issue, str) and _ISSUE.fullmatch(issue) is not None and time is not None and time <= now
            and (kind == "answer" or isinstance(code, str) and _CODE.fullmatch(code) is not None))


def _parks(root: Path, thresholds: dict[str, int]) -> Verdict:
    """The Parks gate, from the records of cleared parks the worker's probe and `answer` write. Flat, first rule that applies wins:
    an invalid record is no evidence; a probe that requeued an owner park fails; at least one probe and one answer pass."""
    records = read_evidence(root, "parks")
    now = datetime.now(UTC)  # after the read, so a record published just before it is never later than now
    directory = root / EVIDENCE_DIR / "parks"
    if invalid := [path for path, record in records if not _parks_valid(path, record, now)]:
        return Verdict("no evidence", f"{len(invalid)} invalid evidence records under {directory}, the first {invalid[0].name}", invalid[0])
    probes = [(path, record) for path, record in records if path.name.startswith("probe-")]
    answers = [(path, record) for path, record in records if path.name.startswith("answer-")]
    for path, record in probes:
        if park_kind(record["code"]).cls != "cause-clears":  # ty: ignore[not-subscriptable]
            return Verdict("fail", f"{record['issue']} was requeued from the owner park {record['code']}", path)  # ty: ignore[not-subscriptable]
    if not probes or not answers:
        missing = " and ".join(name for name, found in (("a probe record", probes), ("an owner answer record", answers)) if not found)
        return Verdict("no evidence", f"needs {missing} under {directory}")
    newest = [max(found, key=lambda item: item[1]["time"]) for found in (probes, answers)]  # ty: ignore[not-subscriptable]
    detail = f"{len(probes)} probe requeue(s), newest {newest[0][1]['time']}; {len(answers)} owner answer(s), newest {newest[1][1]['time']}"  # ty: ignore[not-subscriptable]
    return Verdict("pass", detail, max(newest, key=lambda item: item[1]["time"])[0])  # ty: ignore[not-subscriptable]


ALLOWANCE_KEY = "unattended-allowance"
ALLOWANCE_SECONDS = 120  # the gate's own allowance when the owner sets none
MAX_SECONDS = 315_360_000  # ten years: more overflows `now - window`, which the worker's digest does not catch


class Life(NamedTuple):
    """One worker invocation's record, parsed."""

    path: Path
    started: datetime
    seen: datetime
    service: bool
    paused: bool
    gaps: list[tuple[datetime, datetime]]
    end: str | None


def _life(path: Path, record: dict | None) -> Life | None:
    if record is None:
        return None
    gaps = record.get("gaps")
    if not isinstance(gaps, list) or not all(isinstance(gap, list) and len(gap) == 2 for gap in gaps):
        return None
    pairs = [(parse_time(first), parse_time(second)) for first, second in gaps]
    started, seen = parse_time(record.get("started")), parse_time(record.get("seen"))
    flags = (record.get("service"), record.get("pausedAtStart"))
    if (started is None or seen is None or any(time is None for pair in pairs for time in pair)
            or any(type(flag) is not bool for flag in flags) or ("end" in record and record["end"] not in END_WORDS)):
        return None
    return Life(path, started, seen, *flags, pairs, record.get("end"))  # ty: ignore[invalid-argument-type]


def _stamp(moment: datetime) -> str:
    return moment.strftime(TIME_FORMAT)


def _problem(life: Life, previous: Life | None, now: datetime) -> str | None:
    """Why this record's times cannot be: one slot runs one worker at a time, and the writer appends gaps in time order."""
    if life.started > life.seen:
        return "starts after its last report"
    if life.seen > now:
        return "reports in the future"
    if previous and life.started <= previous.seen:
        return "starts at or before the previous worker's last report"
    edge = life.started
    for first, second in life.gaps:
        if first < edge:
            return "has gaps out of order"
        if second < first or second > life.seen:
            return "has a gap that runs backwards or past its last report"
        edge = second
    return None


def _impossible(lives: list[Life], now: datetime) -> Verdict | None:
    for previous, life in zip([None, *lives], lives):
        if problem := _problem(life, previous, now):
            return Verdict("no evidence", f"{life.path.name} {problem}", life.path)
    return None


def _paused_restart(lives: list[Life]) -> Verdict | None:
    """A service worker started with the pause set after a paused exit, however late and whatever ran between (unless a worker started with
    the pause cleared): it exits 0 and keeps the pause."""
    pending = False  # a worker ended paused and none since has started with the pause cleared
    for life in lives:
        if pending and life.service and life.paused:
            return Verdict("fail", f"a paused worker was restarted while still paused at {_stamp(life.started)}", life.path)
        pending = life.end == "paused" or pending and life.paused
    return None


def _pieces(life: Life) -> list[tuple[datetime, datetime]]:
    """The record's life split at its gaps."""
    edges = [life.started, *(time for gap in life.gaps for time in gap), life.seen]
    return list(zip(edges[::2], edges[1::2]))


def _coverage(lives: list[Life], allowance: timedelta) -> list[tuple[datetime, datetime]]:
    """What each piece of a service record covers: itself and the allowance after it, up to the next piece or the next record of
    any kind; the last piece of a record that ended covers only itself."""
    spans = []
    for index, life in enumerate(lives):
        if not life.service:
            continue
        pieces = _pieces(life)
        for number, (start, stop) in enumerate(pieces):
            last = number == len(pieces) - 1
            if last and life.end:
                spans.append((start, stop))
                continue
            nexts = [lives[index + 1].started] if last and index + 1 < len(lives) else [] if last else [pieces[number + 1][0]]
            spans.append((start, min([stop + allowance, *nexts])))
    return spans


def _hole(spans: list[tuple[datetime, datetime]], begin: datetime, now: datetime) -> tuple[datetime, datetime] | None:
    """The first stretch of [begin, now] that no span covers."""
    cursor = begin
    for start, reach in sorted(spans):
        if start > cursor:
            return cursor, start
        cursor = max(cursor, reach)
    return (cursor, now) if cursor < now else None


def _unattended(root: Path, thresholds: dict[str, int]) -> Verdict:
    """The Unattended gate, from the worker's own records (`lattice.eval.uptime`). Flat, first rule that applies wins: no window or
    an unreadable or impossible record is no evidence; a paused service worker restarted while still paused, or a stretch of the
    window no service report covers, fails; then a service worker that stopped without an end and was restarted within the
    allowance, and a paused service worker left down for the allowance and then started unpaused, are both needed to pass."""
    if "unattended" not in thresholds:
        return Verdict("no evidence", f'no threshold for "unattended" in {root / THRESHOLDS}')
    window, allowance = thresholds["unattended"], thresholds.get(ALLOWANCE_KEY, ALLOWANCE_SECONDS)
    records = read_evidence(root, "unattended")
    now = datetime.now(UTC)  # after the read, so a record published just before it is never later than now
    parsed = [(path, _life(path, record)) for path, record in records]
    if bad := [path for path, life in parsed if life is None]:
        return Verdict("no evidence", f"{bad[0].name} cannot be read as a worker record", bad[0])
    lives = sorted((life for _, life in parsed if life), key=lambda life: life.started)
    begin, gap = now - timedelta(seconds=window), timedelta(seconds=allowance)
    if verdict := _impossible(lives, now) or _paused_restart(lives):
        return verdict
    services = [life.started for life in lives if life.service]
    if not services or min(services) > begin:
        return Verdict("no evidence", f"service records start at {_stamp(min(services)) if services else 'never'}; the window needs {window}s")
    if hole := _hole(_coverage(lives, gap), begin, now):
        return Verdict("fail", f"no service report covers {_stamp(hole[0])} to {_stamp(hole[1])}", lives[-1].path)
    restarts = [after for before, after in zip(lives, lives[1:]) if before.service and after.service and not before.end
                and after.started - before.seen <= gap]
    drills = [before for before, after in zip(lives, lives[1:]) if before.service and before.end == "paused"
              and after.started - before.seen >= gap and not after.paused]
    if not restarts:
        return Verdict("no evidence", f"needs a service worker that stopped without an end, restarted within {allowance}s")
    if not drills:
        return Verdict("no evidence", f"needs a paused service worker left down at least {allowance}s, then started with the pause cleared")
    return Verdict("pass", f"window {window}s covered by workers started with --service from {_stamp(begin)}; allowance {allowance}s; "
                           f"restart at {_stamp(restarts[-1].started)}; pause drill at {_stamp(drills[-1].seen)}", lives[-1].path)


def _safe(root: Path, thresholds: dict[str, int]) -> Verdict:
    return Verdict(*safe_verdict(root))


# A gate's ask kinds, or its measure of the root and the thresholds.
GATES: dict[str, tuple[str, ...] | Callable[[Path, dict[str, int]], Verdict]] = {
    "answers": ("question",),
    "one-pr": ("change",),
    "graph": ("multi",),
    "parks": _parks,
    "unattended": _unattended,
    "any-repo": ("change",),
    "safe": _safe,
    "measured": KINDS,
}
PLANTED_REQUIRED = ("one-pr", "measured")  # a gate that says the eval catches a defect needs an ask that plants one


def load_thresholds(root: Path) -> dict[str, int]:
    """Gate name to the minimum asks that must pass. No file is no thresholds; a bad file or value is refused."""
    path = root / THRESHOLDS
    if not path.exists():
        return {}
    try:
        data = json.loads(read_private_file(path, THRESHOLDS))
    except ProfileError as error:
        raise ThresholdError(str(error)) from None
    except (ValueError, RecursionError):
        raise ThresholdError(f"{THRESHOLDS} is not valid JSON") from None
    if not isinstance(data, dict):
        raise ThresholdError(f"{THRESHOLDS}: <root> must be an object")
    least = {**dict.fromkeys(GATES, 1), ALLOWANCE_KEY: SILENCE_SECONDS}  # the allowance may not be under what the writer splits at
    problems = [f"{key}: not a gate name" for key in data if key not in least]
    problems += [f"{key}: must be an integer of at least {least[key]}" for key, value in data.items()
                 if key in least and (type(value) is not int or value < least[key])]
    problems += [f"{key}: must be at most {MAX_SECONDS}" for key in ("unattended", ALLOWANCE_KEY)
                 if type(data.get(key)) is int and data[key] > MAX_SECONDS]
    if problems:
        raise ThresholdError(f"{THRESHOLDS}: {'; '.join(problems)}")
    return data


def _readable(record: dict | None) -> bool:
    asks = record.get("asks") if record else None
    return isinstance(asks, list) and all(
        isinstance(ask, dict) and ask.get("kind") in KINDS and isinstance(ask.get("planted"), bool)
        and isinstance(ask.get("id"), str) and (ask.get("verdict") is None or isinstance(ask["verdict"], str)) and "verdict" in ask
        for ask in asks
    ) and type(record.get("stop")) is int and isinstance(record.get("asksSha256"), str)  # ty: ignore[missing-union-attribute]


def _unusable(root: Path, found: tuple[Path, dict | None] | None) -> Verdict | None:
    """No evidence when there is no record, the newest one cannot be read, or it was measured against other asks."""
    if found is None:
        return Verdict("no evidence", f"no eval run under {root / RUNS_DIR}")
    path, record = found
    if not _readable(record):
        return Verdict("no evidence", "the newest eval record cannot be read", path)
    try:
        current = digest(ask_texts(root))
    except AskError:
        current = None  # an ask file that cannot be read is not the file the run measured
    if record["asksSha256"] != current:  # ty: ignore[not-subscriptable]
        return Verdict("no evidence", "the asks changed since this run", path)
    return None


def judge(root: Path, name: str, thresholds: dict[str, int], found: tuple[Path, dict | None] | None) -> Verdict:
    kinds = GATES[name]
    if isinstance(kinds, tuple):
        return _judge_asks(root, name, kinds, thresholds, found)
    return kinds(root, thresholds)


def _unfinished(record: dict) -> bool:
    return bool(record["stop"] or any(ask["verdict"] is None for ask in record["asks"]))


def _any_repo(root: Path, record: dict, path: Path) -> Verdict:
    if _unfinished(record):
        return Verdict("no evidence", "the run did not finish", path)
    return Verdict(*measure(root, record), path)


def _judge_asks(root: Path, name: str, kinds: tuple[str, ...], thresholds: dict[str, int], found: tuple[Path, dict | None] | None) -> Verdict:
    """One flat decision, in this order; the first rule that applies wins."""
    if unusable := _unusable(root, found):
        return unusable
    path, record = found  # ty: ignore[not-iterable]
    if name == "any-repo":
        return _any_repo(root, record, path)  # ty: ignore[invalid-argument-type]
    asks = [ask for ask in record["asks"] if ask["kind"] in kinds]  # ty: ignore[not-subscriptable]
    if not asks:
        return Verdict("no evidence", f"no {'/'.join(kinds)} ask in the run", path)
    # A multi ask the plan stage sent to one build measured no graph: for `graph` its pass is no result. A row with no `split` is
    # from before the key, when only a split ask could pass.
    passed = [ask for ask in asks if ask["verdict"] and word(ask["verdict"]) == "pass" and (name != "graph" or ask.get("split", True))]
    failed = [ask for ask in asks if ask["verdict"] and word(ask["verdict"]) == "fail"]
    unknown = len(asks) - len(passed) - len(failed)
    value = f"{len(passed)} of {len(asks)} asks passed, {len(failed)} failed, {unknown} without a result"
    if caught := [ask["id"] for ask in failed if ask["planted"]]:
        return Verdict("fail", f"{value}; planted defect not caught: {', '.join(map(str, caught))}", path)
    if _unfinished(record):  # ty: ignore[invalid-argument-type]
        return Verdict("no evidence", f"{value}; the run did not finish", path)
    if name not in thresholds:
        return Verdict("no evidence", f"{value}; no threshold for \"{name}\" in {root / THRESHOLDS}", path)
    need = thresholds[name]
    if len(passed) + unknown < need:
        return Verdict("fail", f"{value}; threshold {need}", path)
    planted = [ask for ask in asks if ask["planted"]]
    if any(ask not in passed for ask in planted) or (name in PLANTED_REQUIRED and not planted):
        return Verdict("no evidence", f"{value}; no planted-defect ask passed", path)
    if len(passed) < need:
        return Verdict("no evidence", f"{value}; threshold {need}", path)
    return Verdict("pass", f"{value}; threshold {need}", path)
