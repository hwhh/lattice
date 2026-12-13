"""The window's time ledger, biggest lever, vitals and oracle answers, read under one refreshed snapshot."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from math import floor

from ..domain.merged import is_merge
from ..domain.waits import classify_waits, milliseconds
from .board import STAGES, refreshed_snapshot
from .events import iso_timestamp
from .trace import _events, read_statuses
from .workflow import Context

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
WINDOWS = {"24h": 86_400_000, "7d": 7 * 86_400_000, "30d": 30 * 86_400_000}
# Below this many samples a vital is shown but flagged "few".
SMALL_N = 5
# The fixed tie-break order. Unknown time is the system's: running + system + you add up to the lead time.
_TONE = {"parked": "you", "paused": "you", "queued": "system", "usage-hold": "system", "blocked": "system",
         "unknown": "system"}
# North Star section 6. Lead times exclude quota holds.
_TARGETS = {"lead-p50": ("max", 30 * 60_000), "lead-p90": ("max", 2 * 3_600_000), "completion": ("min", 0.9),
            "rework": ("max", 1)}
_LABELS = {"lead-p50": "Lead time p50, excluding quota holds", "lead-p90": "Lead time p90, excluding quota holds",
           "completion": "Completion", "rework": "Reworks per delivery, median",
           "tokens": "Tokens per merged issue, median"}
_LEVER_TEXT = {
    "parked": lambda hours, count: f"Work waited on you for {hours} across {count} {'stop' if count == 1 else 'stops'}.",
    "paused": lambda hours, _: f"Paused stages held work for {hours}.",
    "queued": lambda hours, _: f"Work sat {hours} in the queue before an agent picked it up.",
    "usage-hold": lambda hours, _: f"Usage holds stopped agents for {hours}.",
    "blocked": lambda hours, _: f"Work waited {hours} on other work.",
}


@dataclass(frozen=True, slots=True)
class _Delivery:
    identifier: str
    title: str
    merged_at: str
    lead: int
    running: int
    waits: list
    skewed: int
    reworks: int

    def tone(self, tone: str) -> int:
        return sum(wait["ms"] for wait in self.waits if _TONE[wait["class"]] == tone)

    def hold(self) -> int:
        return sum(wait["ms"] for wait in self.waits if wait["class"] == "usage-hold")


def _round_half_up(value: float, places: int = 0) -> Decimal:
    # JavaScript's Math.round and toFixed on the exact binary value, which the ledger's wording was written against.
    return Decimal(value).quantize(Decimal(1).scaleb(-places), ROUND_HALF_UP)


def _hours(ms: float) -> str:
    """Coarse on purpose: "19h", "2.5h", "45m", "12s"."""
    total = max(ms, 0)
    hours = total / 3_600_000
    if hours >= 999.5:
        return f"{_round_half_up(hours / 24)}d"
    if hours >= 10:
        return f"{_round_half_up(hours)}h"
    if hours >= 1:
        return f"{float(_round_half_up(hours, 1)):g}h"
    if total >= 60_000:
        return f"{int(total // 60_000)}m"
    return "<1s" if 0 < total < 1000 else f"{int(total // 1000)}s"


def _quantile(values: list[int], p: float) -> float | None:
    """Linear-interpolated quantile (R type 7); None when there is nothing to measure."""
    if not values:
        return None
    ordered = sorted(values)
    rank = (len(ordered) - 1) * p
    low = floor(rank)
    value = ordered[low] + (rank - low) * (ordered[min(low + 1, len(ordered) - 1)] - ordered[low])
    return int(value) if value == int(value) else value


def _apportion(values: list[int], total: int = 100) -> list[int]:
    """Integer shares by largest remainder, so they sum to `total`; all zeros when there is nothing to share."""
    whole = sum(values)
    if whole <= 0:
        return [0] * len(values)
    exact = [value / whole * total for value in values]
    result = [floor(share) for share in exact]
    by_remainder = sorted(range(len(values)), key=lambda index: (result[index] - exact[index], index))
    for index in by_remainder[:total - sum(result)]:
        result[index] += 1
    return result


def _read(db) -> tuple[list[tuple], dict[str, list[dict]]]:
    issues = db.execute(
        """SELECT i.id, p.key || '-' || i.number, i.title, i.status, i.stage, i.created_at
             FROM issues i JOIN projects p ON p.id = i.project_id""",
    ).fetchall()
    runs = defaultdict(list)
    for issue_id, stage, state, outcome, next_stage, kind, claimed, ended, merge in db.execute(
        """SELECT issue_id,stage,state,outcome,next_stage,kind,claimed_at,ended_at,
                  CASE WHEN json_valid(result) THEN json_extract(result,'$.merge') END
           FROM claims ORDER BY claimed_at,rowid""",
    ):
        runs[issue_id].append({"stage": stage, "state": state, "outcome": outcome, "nextStage": next_stage,
                               "kind": kind, "claimedAt": claimed, "endedAt": ended, "result": {"merge": merge}})
    return issues, runs


def _merge(run: dict) -> bool:
    return is_merge(run["stage"], run["state"], run["result"])


def _reworks(runs: list[dict]) -> int:
    """Completed runs that sent the issue back to an earlier stage; one to verify is a merge that landed or a head verified again, not a rework."""
    position = {stage: index for index, stage in enumerate(STAGES)}
    return sum(run["state"] == "completed" and run["nextStage"] in position
               and position[run["nextStage"]] < position.get(run["stage"], -1) and run["nextStage"] != "verify" for run in runs)


def _delivery(db, issue: tuple, runs: list[dict], merged_at: str, merged: int, created: int) -> _Delivery:
    issue_id, identifier, title, _, stage, created_at = issue
    timing = classify_waits(created_at=created_at, end_at=merged_at, current_stage=stage, runs=runs,
                            events=_events(db, issue_id), statuses=read_statuses(db, created_at, merged_at))
    return _Delivery(identifier, title, merged_at, merged - created, timing["activeMs"], timing["waits"],
                     timing["skewed"], _reworks(runs))


def _merged_at(issue: tuple, runs: list[dict]) -> str | None:
    """When the completed merge run that delivered the issue ended."""
    merge = next((run for run in reversed(runs) if _merge(run)), None)
    return merge["endedAt"] if merge else None


def _load(db, now: int, window: int) -> tuple[list[_Delivery], list[str], int]:
    """Deliveries ended in `[now - window, now)`, the status of every issue first claimed there, and the skipped."""
    start = now - window
    issues, runs = _read(db)
    deliveries, started, skipped = [], [], 0
    for issue in issues:
        history = runs.get(issue[0], [])
        claimed = milliseconds(history[0]["claimedAt"]) if history else None
        if claimed is not None and start <= claimed < now:
            started.append(issue[3])
        merged_at = _merged_at(issue, history)
        if merged_at is None:
            continue
        merged, created = milliseconds(merged_at), milliseconds(issue[5])
        if merged is not None and not start <= merged < now:
            continue
        if merged is None or created is None or merged < created:
            skipped += 1
            continue
        deliveries.append(_delivery(db, issue, history, merged_at, merged, created))
    return deliveries, started, skipped


def _ledger(deliveries: list[_Delivery], skipped: int) -> dict:
    by_class = {cls: {"ms": 0, "count": 0} for cls in _TONE}
    for delivery in deliveries:
        for wait in delivery.waits:
            by_class[wait["class"]]["ms"] += wait["ms"]
            by_class[wait["class"]]["count"] += 1
    ledger = {
        "n": len(deliveries), "leadMs": sum(d.lead for d in deliveries), "runningMs": sum(d.running for d in deliveries),
        "youMs": sum(d.tone("you") for d in deliveries), "systemMs": sum(d.tone("system") for d in deliveries),
        "byClass": by_class, "skewed": sum(d.skewed for d in deliveries) + skipped,
    }
    return {**ledger, "shares": _apportion([ledger["runningMs"], ledger["systemMs"], ledger["youMs"]])}


def _lever(ledger: dict) -> dict | None:
    """The class that held work longest; unknown is left out because it names no cause."""
    top = None
    for cls, held in ledger["byClass"].items():
        if cls != "unknown" and held["ms"] > 0 and (top is None or held["ms"] > ledger["byClass"][top]["ms"]):
            top = cls
    if top is None:
        return None
    ms, count = ledger["byClass"][top]["ms"], ledger["byClass"][top]["count"]
    tone = _TONE[top]
    return {"class": top, "tone": tone, "ms": ms, "share": ms / ledger["leadMs"], "count": count, "desk": tone == "you",
            "text": _LEVER_TEXT[top](_hours(ms), count)}


def _sentence(ledger: dict) -> str | None:
    if ledger["n"] == 0:
        return None
    issues = f"{ledger['n']} {'issue' if ledger['n'] == 1 else 'issues'} shipped"
    if ledger["leadMs"] == 0:
        return f"{issues} with no lead time."
    running, system, you = ledger["shares"]
    percent, verb = max([(you, "waited on you"), (system, "waited on the system"), (running, "was running")],
                        key=lambda part: part[0])
    return f"{issues} in {_hours(ledger['leadMs'])} of lead time. {percent}% of it {verb}."


def _status(key: str, value: float | None, n: int) -> str:
    if n == 0 or value is None:
        return "none"
    if n < SMALL_N:
        return "few"
    goal, limit = _TARGETS[key]
    return "met" if (value <= limit if goal == "max" else value >= limit) else "missed"


def _vitals(deliveries: list[_Delivery], started: list[str]) -> list[dict]:
    lead = [d.lead - d.hold() for d in deliveries]
    completion = sum(status == "done" for status in started) / len(started) if started else None
    # Merge runs have no agent session, so no honest tokens figure exists.
    rows = [("lead-p50", _quantile(lead, 0.5), len(lead)), ("lead-p90", _quantile(lead, 0.9), len(lead)),
            ("completion", completion, len(started)),
            ("rework", _quantile([d.reworks for d in deliveries], 0.5), len(deliveries)), ("tokens", None, 0)]
    return [{"key": key, "label": _LABELS[key], "value": value,
             "target": {"goal": _TARGETS[key][0], "limit": _TARGETS[key][1]} if key in _TARGETS else None,
             "status": _status(key, value, n) if key in _TARGETS else "none", "n": n} for key, value, n in rows]


def _parks(db, start: int, now: int) -> tuple[set[str], dict[str, list]]:
    """Claims of question parks released in the window, and the actors that answered each."""
    parks, answers = set(), defaultdict(list)
    events = db.execute(
        """SELECT type, created_at, json_extract(payload, '$.actor'), json_extract(payload, '$.claimId'),
                  json_extract(payload, '$.questions')
             FROM outbox WHERE type IN ('job.released', 'job.answered') ORDER BY seq""",
    ).fetchall()
    for kind, created, _, claim, questions in events:
        at = milliseconds(created)
        if kind == "job.released" and questions and at is not None and start <= at < now:
            parks.add(claim)
    for kind, _, actor, claim, _ in events:
        if kind == "job.answered" and claim in parks:
            answers[claim].append(actor)
    return parks, answers


def _oracle(db, start: int, now: int) -> list[dict]:
    """Question parks released in the window and how each was answered, read from actor-stamped outbox rows."""
    parks, answers = _parks(db, start, now)
    answered = {claim for claim, in db.execute("SELECT id FROM claims WHERE oracle_verdict = 'answered'")}
    measured = resolved = overrides = 0
    for claim in parks:
        actors = answers[claim]
        if not actors or any(actor not in ("oracle", "owner") for actor in actors):
            continue
        measured += 1
        overrides += actors[0] == "oracle" and "owner" in actors
        resolved += claim in answered and "owner" not in actors
    detail = f"parks {len(parks)}, measured {measured}, oracle-resolved {resolved}, overridden {overrides}"
    units = (("oracle-resolved", "share of question parks"), ("owner-overrides", "overrides"))
    if measured == 0:
        why = "no question park was released in the window" if not parks else "no question park has a known answer"
        return [{"id": name, "value": None, "unit": unit, "samples": 0, "of": len(parks),
                 "evidence": f"no evidence: {why} ({detail})"} for name, unit in units]
    values = (resolved / measured, overrides)
    return [{"id": name, "value": value, "unit": unit, "samples": measured, "of": len(parks), "evidence": detail}
            for (name, unit), value in zip(units, values, strict=True)]


def get_insights(ctx: Context, window: str) -> dict:
    with refreshed_snapshot(ctx) as frozen:
        now = frozen.now()
        now_ms = (now - _EPOCH) // timedelta(milliseconds=1)
        start = now_ms - WINDOWS[window]
        deliveries, started, skipped = _load(frozen.db, now_ms, WINDOWS[window])
        ledger = _ledger(deliveries, skipped)
        rows = sorted(deliveries, key=lambda d: (-d.lead, d.identifier))
        return {
            "window": window, "from": iso_timestamp(now - timedelta(milliseconds=WINDOWS[window])),
            "to": iso_timestamp(now), "sentence": _sentence(ledger), "ledger": ledger, "lever": _lever(ledger),
            "vitals": _vitals(deliveries, started),
            "deliveries": [{"identifier": d.identifier, "title": d.title, "mergedAt": d.merged_at, "leadMs": d.lead,
                            "runningMs": d.running, "systemMs": d.tone("system"), "youMs": d.tone("you")}
                           for d in rows],
            "oracle": _oracle(frozen.db, start, now_ms),
        }
