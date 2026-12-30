"""Compose a trace story from stored transitions without exposing raw run data."""

import json
import re
from itertools import islice
from unicodedata import iter_graphemes

from ..domain.merged import is_merge
from ..domain.waits import milliseconds, run_interval
from ..worker.scope import carried_scope
from ..worker.scope_playback import _playback_body, played_back
from .board import _clean, _park_reason, hold_label
from .park import _TRIM, CLOSED, REDIRECTED, is_park, park_kind, park_priority, parse_park_record
from .ownership import LIVE_CHECK_FAILED
from .result_json import iter_result_json
from .worker_history import decided_whys, redirect_of

_PLAN_OPENING = re.compile(r"(?:^|\n)[ \t]*(?:`{3,}|~{3,})[ \t]*json[ \t]+plan[ \t]*\r?(?=\n|\Z)", re.IGNORECASE)
_PLAN_FENCE = re.compile(r"(?:^|\n)```json plan\r?\n([\s\S]*?)\r?\n```\r?(?=\n|\Z)")
_SPACE = re.compile("[" + re.escape(_TRIM) + "]+")
_SENTENCE = re.compile(r"^.*?[.!?](?=\s|$)")
_STAGES = ("plan", "build", "verify", "merge", "close")


def _object(value):
    return value if isinstance(value, dict) else {}


def _strings(value):
    return [item for item in value if isinstance(item, str) and item] if isinstance(value, list) else []


def _first(value):
    return value[0] if isinstance(value, list) and value else None


def _sentence(value: str) -> str:
    line = _SPACE.sub(" ", value).strip(" ")
    sentence = match[0] if (match := _SENTENCE.match(line)) else line
    graphemes = list(map(str, islice(iter_graphemes(sentence), 161)))
    return sentence if len(graphemes) <= 160 else "".join(graphemes[:159]).rstrip(_TRIM) + "…"


def _stored_result(run):
    return "".join(iter_result_json(run["result"]))


def _record(run):
    return parse_park_record(_stored_result(run))


def pull_number(run):
    result = _object(run["result"])
    for value in (result.get("pr"), _object(result.get("context")).get("pr")):
        if type(value) in (int, float) and 1 <= value <= 2**53 - 1 and value % 1 == 0:
            return int(value)
    return None


def _display(result: dict, outside: str | None = None) -> dict:
    """What the planner wrote around the plan: its prose (else `outside`, the legacy markdown beside the fence), whether the stored
    prose was cut, and the critic's rounds. A stored value of the wrong type is as if absent."""
    prose, rounds = result.get("prose"), result.get("rounds")
    return {"prose": prose if isinstance(prose, str) and prose else outside, "proseCut": result.get("proseCut") is True,
            "rounds": [row for row in rounds if isinstance(row, dict)] if isinstance(rounds, list) else []}


def _chunk(row: dict) -> dict:
    return {"id": row["id"], "title": row["title"], "depends": _strings(row.get("depends")), "files": _strings(row.get("files")),
            "demo": row["demo"] if isinstance(row.get("demo"), str) else None,
            "size": row["size"] if isinstance(row.get("size"), str) else None}


def _criteria(value) -> list[dict]:
    return [{"id": row["id"], "check": row["check"]} for row in (value if isinstance(value, list) else [])
            if isinstance(row, dict) and all(isinstance(row.get(key), str) for key in ("id", "check"))]


def _plan(plan: dict, run: dict, display: dict) -> dict:
    if not isinstance(goal := plan.get("goal"), str) or not goal:
        return {"unreadable": True, "runId": run["id"], **display}
    chunks = plan.get("chunks")
    return {"goal": goal, "runId": run["id"], "doneWhen": _strings(plan.get("done_when")), "outOfScope": _strings(plan.get("out_of_scope")),
            "criteria": _criteria(plan.get("criteria")),
            "chunks": [_chunk(row) for row in (chunks if isinstance(chunks, list) else [])
                       if isinstance(row, dict) and all(isinstance(row.get(key), str) and row[key] for key in ("id", "title"))],
            **display}


def plan_summary(runs: list[dict]) -> dict | None:
    run = next((item for item in reversed(runs) if (item["stage"], item["state"]) == ("plan", "completed")), None)
    if run is None:
        return None
    result = _object(run["result"])
    markdown = result.get("plan")
    if isinstance(markdown, str):
        blocks, openings = _PLAN_FENCE.findall(markdown), len(_PLAN_OPENING.findall(markdown))
        plan = {}
        if len(blocks) == 1 and openings == 1:
            try:
                plan = _object(json.loads(blocks[0]))
            except (ValueError, RecursionError):
                pass
        readable = openings == 0 or (openings == 1 and len(blocks) == 1)  # an opening that is not one complete fence leaves its JSON in the text
        return _plan(plan, run, _display(result, (_PLAN_FENCE.sub("", markdown).strip() or None) if readable else None))
    scope = _object(result.get("scope"))
    if "plan" not in result and isinstance(goal := scope.get("goal"), str) and goal:
        return {"scope": {"goal": goal, "doneWhen": _strings(scope.get("done_when")),
                          "outOfScope": _strings(scope.get("out_of_scope"))}, "runId": run["id"], **_display(result)}
    if run["nextStage"] == "close":  # a publication: the plan stage completes with the plan itself as its result
        return _plan(result, run, _display(result))
    return None


def classify_run(run: dict) -> dict:
    stage, state, next_stage = run["stage"], run["state"], run["nextStage"]
    reason = run["endReason"] or ""
    cls, label = "progress", "Done"
    if state == "active":
        label = "Running"
    elif state == "expired":
        cls, label = "interrupted", "Lease expired"
    elif state == "revoked":
        cls, label = "interrupted", f"Revoked · {_clean(reason) or 'no reason'}"
    elif state == "completed":
        if (stage, next_stage) == ("build", "plan"):
            trigger = _object(run["result"]).get("trigger")
            if trigger == "intake":
                label = "Sent to planner"
            else:
                cls, label = "replan", "Replanning"
        elif stage == "plan":
            label = "Scoped" if next_stage == "build" else "Planned"
        elif next_stage == "build":
            cls, label = "rework", "Sent back to build"
        elif is_merge(stage, state, _object(run["result"])):
            label = "Merged"
        elif (stage, next_stage) == ("verify", "verify"):
            label = "Head moved, verifying again"
        elif (stage, next_stage) == ("verify", None):  # a verify that settles done is the live check: no other verify ends there
            label = "Live check passed"
        elif stage == "build" and pull_number(run) is None:
            label = "Built"
        else:
            label = {"build": "PR opened", "answer": "Answered", "verify": "Verified"}.get(
                stage, f"Moved to {next_stage}" if next_stage else "Done",
            )
    elif run["code"] == REDIRECTED:
        cls, label = "replan", "Redirected by you"
    elif run["kind"] == "owner":
        return _park_reason({"code": run["code"], "result": _stored_result(run), "end_reason": reason})
    elif run["kind"] == "usage":
        cls, label = "usage-hold", hold_label(reason)
    elif run["kind"] == "blocked":
        label = "Live check failed · waiting on its repair" if reason == LIVE_CHECK_FAILED else "Blocked · waiting on a prerequisite"
    elif run["kind"] == "wait":
        label = f"Waiting · {run['code'] if run['code'] is not None else 'unknown'}"
    else:
        cls, label = "infra", reason
    return {"class": cls, "label": _clean(label), "action": None}


def _first_finding(run) -> object:
    """The first finding a failed live check's repair lists, from its stored record."""
    return _first(_object(_object(run["result"]).get("blocked")).get("listed"))


def _park_event(run, part, at):
    record = _record(run) or {}
    if run["code"] == CLOSED:
        return {"at": at, "part": part, "runId": run["id"], "stage": run["stage"], "kind": "closed", "why": record["questions"][0]["q"]}
    answered = bool(record.get("answers") and record.get("answeredAt"))
    answers = {row["index"]: row["answer"] for row in record.get("answers", ())} if answered else {}
    whys = decided_whys(record) if answered else {}
    items = [{"q": question["q"], "answer": answers.get(index), "decided": {"why": whys[index] or None} if index in whys else None}
             for index, question in enumerate(record.get("questions", ()))]
    event = {"at": at, "part": part, "runId": run["id"], "stage": run["stage"], "items": items,
             "by": record.get("answeredBy", "owner") if answered else None, "why": None}
    if any((body := _playback_body(item["q"])) and played_back(body) is not None for item in items):  # ty: ignore[invalid-argument-type]
        return event | {"kind": "scoped"}
    if answered:
        return event | {"kind": "answered", "at": record["answeredAt"]}
    reason = classify_run(run)["label"].removeprefix("Needs you · ")
    reason = _sentence(reason[:1].upper() + reason[1:])
    if park_priority(run["code"], run["stage"], run["endReason"]) == "P3":
        return {"at": at, "part": part, "runId": run["id"], "stage": run["stage"], "kind": "waiting", "why": reason}
    if park_kind(run["code"]).cls == "cause-clears":  # its cause was cleared, not its question answered
        items = event["items"] = []
    return event | {"kind": "asked", "why": None if items else reason}


def duration(run, now):
    start, end, _ = run_interval(run, now)
    return 0 if end is None else end - start  # ty: ignore[unsupported-operator]


def source_story(issue, part, children, runs, cut, now) -> list[dict]:
    events = []
    attempt = None
    live = False  # the work has merged, so a verify from here on is its live check
    number = 0

    def send_back(current, by, why, fallback):
        current.update(outcome="sent-back", by=by,
                       why=_sentence(why) if isinstance(why, str) and why.strip(_TRIM) else fallback)
        before = events[-2] if len(events) > 1 else None
        if (events[-1] is current and before and before["kind"] == "attempt" and before["outcome"] == "sent-back"
                and (before["by"], before["why"]) == (by, current["why"])):
            before["count"] += current["count"]
            before["at"] = current["at"]
            before["runIds"].extend(current["runIds"])  # ty: ignore[missing-union-attribute]
            if current["pr"] is not None:
                before["pr"] = current["pr"]
            events.pop()

    def join(row, run, at):  # an attempt row carries the time of the latest run in it
        row["runIds"].append(run["id"])
        row["at"] = at

    ordered = sorted(runs, key=lambda row: milliseconds(row["claimedAt"]) or 0)
    for run in ordered:
        if cut is not None and (milliseconds(run["claimedAt"]) or 0) >= (milliseconds(cut) or 0):
            continue
        at = run["endedAt"] or run["claimedAt"]
        base = {"at": at, "part": part, "runId": run["id"]}
        result = _object(run["result"])
        stage, state, destination = run["stage"], run["state"], run["nextStage"]
        if state == "completed" and stage == "build" and destination == "plan":
            if result.get("trigger") == "intake":
                continue
            attempt = None
            why = _sentence(result["reason"]) if isinstance(result.get("reason"), str) else None
            events.append(base | {"kind": "replanned", "why": why})
        elif run["code"] == REDIRECTED:  # the attempt under way was stopped: it is sent back, no longer open or running
            if attempt is not None:
                attempt.pop("working", None)
                send_back(attempt, None, None, "redirected by you")
            attempt = None
            events.append(base | {"kind": "replanned", "why": _sentence(redirect_of(run) or "")})
        elif run["code"] == CLOSED:
            events.append(_park_event(run, part, at))
        elif stage == "verify" and live and (state in ("active", "completed") or run["kind"] == "blocked"):
            outcome = {"active": "open", "completed": "passed"}.get(state, "failed")
            found = _first_finding(run)
            events.append(base | {"kind": "live-check", "outcome": outcome,
                                  "why": _sentence(found) if outcome == "failed" and isinstance(found, str) else None})
        elif ((state, stage, destination) == ("completed", "build", "verify")
              or state == "active" and attempt is None and stage in ("build", "verify", "merge")):
            number += 1
            attempt = {"kind": "attempt", "at": at, "part": part, "number": number, "count": 1,
                       "pr": pull_number(run) if state == "completed" else None,
                       "built": {"ms": duration(run, now), "runId": run["id"]},
                       "verified": None, "outcome": "open", "by": None, "why": None, "runIds": [run["id"]]}
            if state == "active":
                attempt.update(working=stage, at=run["claimedAt"])
            events.append(attempt)
        elif state == "completed" and stage == "verify" and attempt is not None:
            join(attempt, run, at)
            if destination == "verify":  # the head moved: the same attempt is verified again at the new head
                continue
            attempt["verified"] = {"verdict": "rework" if destination == "build" else "verified", "runId": run["id"]}
            if destination == "build":
                finding = _object(_first(_object(result.get("output")).get("findings")))
                send_back(attempt, "verify", finding.get("claim") or _first(result.get("reasons")), "sent back by the verifier")
                attempt = None
        elif state == "completed" and stage == "merge":
            merged = is_merge(stage, state, result)
            live = live or merged
            if attempt is not None:
                join(attempt, run, at)
                if merged:
                    attempt["outcome"] = "merged"
                elif destination == "verify":  # the branch was brought up to date or pushed to: the same attempt is verified again, its new head not yet checked
                    attempt["verified"] = None
                    continue
                else:
                    send_back(attempt, "merge", _first(result.get("reasons")), "sent back by the merge step")
            elif merged:
                events.append(base | {"kind": "merged", "pr": pull_number(run)})
            attempt = None
        elif state == "completed" and stage == "plan":
            live = live or destination == "close"
            events.append(base | {"kind": "planned", "nextStage": destination, "parts": children if destination == "close" else []})
        elif state == "completed" and stage == "answer":
            events.append(base | {"kind": "answered-question"})
        elif run["kind"] == "owner":
            event = _park_event(run, part, at)
            tail = events[-1] if events else None
            if (event["kind"] == "answered" and tail and tail["kind"] == "answered"
                    and (tail["stage"], tail["by"]) == (stage, event["by"])):
                tail["items"].extend(event["items"])  # ty: ignore[missing-union-attribute]
                tail["count"] = tail.get("count", 1) + 1  # ty: ignore[unsupported-operator]
            else:
                events.append(event)
        elif attempt is not None:
            join(attempt, run, at)
            if state == "active" and stage in ("verify", "merge"):
                attempt["working"] = stage
            if run["kind"] == "retry" and run["endReason"]:
                attempt["why"] = _sentence(run["endReason"])
    if cut is not None:
        events.append({"kind": "canceled", "at": cut, "part": part})
    if (part is None or children) and issue["status"] == "done" and issue["completedAt"]:  # a part with parts of its own ends on a row too
        events.append({"kind": "done", "at": issue["completedAt"], "part": part})
    return events


def run_said(run):
    """The summary a plan, build, verify or answer agent gave, cleaned when the queue stored it; a merge run never counts, its
    result.output is a copy of verify's."""
    if run["stage"] not in ("plan", "build", "verify", "answer"):
        return None
    result = _object(run["result"])
    said = (_object(result.get("output")) if run["stage"] in ("build", "verify") else result).get("summary")
    return said if isinstance(said, str) else None  # an old or malformed result may hold a number or an object


def _finished(run):
    return milliseconds(run["endedAt"] or run["claimedAt"]) or 0


def agent_words(story, histories, transcribed, ask) -> str | None:
    """Set `said` on every story event: the newest summary among its runs, and `transcripts`: its runs, oldest first, that have a stored
    transcript (`transcribed` holds those claim ids), each as {claim, issue} with the identifier of the issue that owns the run
    (a part's, or `ask` for the ask itself): a run shown on another issue's row is still read under its own. Returns the newest summary of all, by when its run finished.
    A finished run no event names (a no-build final verify, a build released for retry) joins its part's next event
    by time, else the part's last event, else the ask's last event, so every such run is reachable from some row.
    `histories` maps a part's identifier (None for the ask itself) to its runs."""
    by_part = {}
    for event in story:
        by_part.setdefault((event["part"] or {}).get("identifier"), []).append(event)
    named = {run_id for event in story for run_id in [*event.get("runIds", ()), event.get("runId")]}
    for part, history in histories.items():
        for run in history:
            events = by_part.get(part) or by_part.get(None, [])[-1:]
            if run["id"] in named or run["state"] == "active" or not events:
                continue
            at = _finished(run)
            target = next((event for event in events if (milliseconds(event["at"]) or 0) >= at), events[-1])
            target.setdefault("runIds", [target["runId"]] if "runId" in target else []).append(run["id"])
    runs = {run["id"]: run for history in histories.values() for run in history}
    owner = {run["id"]: part or ask for part, history in histories.items() for run in history}
    for event in story:
        ids = event.get("runIds") or [event.get("runId")]
        found = [run for run in map(runs.get, ids) if run and run_said(run) is not None]
        event["said"] = run_said(max(found, key=_finished)) if found else None
        event["transcripts"] = [{"claim": run_id, "issue": owner[run_id]} for run_id in sorted(
            (run_id for run_id in ids if run_id in transcribed), key=lambda run_id: milliseconds(runs[run_id]["claimedAt"]) or 0)]
    spoke = [run for run in runs.values() if run["state"] != "active" and run_said(run) is not None]
    return run_said(max(spoke, key=_finished)) if spoke else None


def progress(parts, histories, planned):
    def count(stage, index):
        done = skipped = 0
        for part in parts:
            history = histories.get(part["id"], ())
            has_plan = index == 0 and (planned or any(run["stage"] == "plan" and run["state"] == "completed"
                                                    for run in history))
            later = part["stage"] in _STAGES and _STAGES.index(part["stage"]) > index
            if part["status"] == "done" or later or has_plan:
                if ((index == 0 and (planned or part["origin"] == "publication"))
                        or any(run["stage"] == stage for run in history)):
                    done += 1
                else:
                    skipped += 1
        return {"done": done, "skipped": skipped, "total": len(parts)}

    return {stage: count(stage, index) for index, stage in enumerate(_STAGES[:4])}


def owner_wait(runs, cut, end_at) -> int:
    ordered = sorted(runs, key=lambda run: milliseconds(run["claimedAt"]) or 0)
    total = 0
    for index, run in enumerate(ordered):
        if not is_park(run["kind"], run["code"]) or not run["endedAt"]:
            continue
        record = _record(run) or {}
        end = record.get("answeredAt") if record.get("answers") else None
        if end is None:
            end = ordered[index + 1]["claimedAt"] if index + 1 < len(ordered) else cut or end_at
        total += max(0, (milliseconds(end) or 0) - (milliseconds(run["endedAt"]) or 0))
    return total


def answered_decisions(runs: list[dict]) -> list[dict]:
    decisions = []
    for run in runs:
        record = _record(run) or {}
        if not record.get("answers") or not record.get("answeredAt"):
            continue
        questions = record["questions"]
        answers = {answer["index"]: answer["answer"] for answer in record["answers"]}
        if any(index >= len(questions) for index in answers):
            continue
        decisions.append({"stage": run["stage"], "answeredAt": record["answeredAt"],
                          "answeredBy": record.get("answeredBy", "owner"), "overridden": "overridden" in record,
                          "items": [{"q": item["q"], "answer": answers.get(index, "No answer")}
                                    for index, item in enumerate(questions)]})
    return sorted(decisions, key=lambda row: milliseconds(row["answeredAt"]) or 0, reverse=True)


def scope_words(description: str) -> dict:
    """The words a page shows for an issue: a published part's own goal and done-when, else the description as written."""
    own = carried_scope(description)
    if own is not None:
        return {"words": "\n".join([own.goal, *(f"Done when: {item}" for item in own.done_when)]), "agreedScope": None}
    lines = re.split(r"\r?\n", description)
    first = next((index for index, line in enumerate(lines) if line.strip(_TRIM)), None)
    if first is not None and re.fullmatch(r"##\s+agreed scope\s*", lines[first].strip(_TRIM), re.IGNORECASE):
        rule = next((index for index in range(first + 1, len(lines)) if lines[index].strip(_TRIM) == "---"), None)
        if rule is not None:
            return {"words": "\n".join(lines[rule + 1:]).strip(_TRIM),
                    "agreedScope": "\n".join(lines[first + 1:rule]).strip(_TRIM) or None}
    return {"words": description, "agreedScope": None}


def child_edges(pairs, visible: dict[str, str]) -> tuple[list[dict], dict[str, list[str]]]:
    """The dependencies among a trace's descendants (`pairs` of (dependent, blocker) issue ids) as edges among its direct children
    (`visible` maps each descendant to the identifier of the child it sits under), with a dependency cycle between children
    folded away: the edges inside one strongly connected group are dropped and each member lists the others, so what is left is
    acyclic. Returns the edges, and every child's linked identifiers."""
    found = {(visible[a], visible[b]) for a, b in pairs if a in visible and b in visible and visible[a] != visible[b]}
    onward: dict[str, set[str]] = {}
    for dependent, blocker in found:
        onward.setdefault(dependent, set()).add(blocker)

    def reach(start: str) -> set[str]:
        seen, pending = set(), [start]
        while pending:
            for nxt in onward.get(pending.pop(), ()):
                if nxt not in seen:
                    seen.add(nxt)
                    pending.append(nxt)
        return seen

    reached = {child: reach(child) for child in set(visible.values())}
    linked = {child: sorted(other for other in seen if child in reached[other] and other != child) for child, seen in reached.items()}
    edges = [{"issue": a, "dependsOn": b} for a, b in sorted(found) if b not in linked[a]]
    return edges, linked


def _texted(row: dict) -> bool:
    return all(isinstance(row.get(key), str) and row[key].strip() for key in ("check", "result"))


def _evidence_of(output: dict) -> list[dict] | None:
    """A verified output's evidence rows when it passes (a gate that exited 0, else, with no gate, a row with a check and a result), else None."""
    rows = output.get("evidence", [])
    if output.get("verdict") != "verified" or not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return None
    if "gate" in output:
        gate = output["gate"]
        return rows if isinstance(gate, dict) and type(gate.get("exit")) is int and gate["exit"] == 0 else None
    return rows if any(map(_texted, rows)) else None


def _same_tree(recorded: object, tree: set[str]) -> bool:
    return isinstance(recorded, list) and all(isinstance(item, str) for item in recorded) and set(recorded) == tree


def _scenarios(row: dict) -> dict | None:
    if row.get("scenario") not in ("ordinary", "adverse") or row.get("outcome") not in ("pass", "fail", "untested"):
        return None
    return {key: row[key] for key in ("scenario", "outcome", "case", "check", "result") if isinstance(row.get(key), str)}


def _proof(run: dict, tree: set[str]) -> dict | None:
    """Read a checked or refused verification against the exact Done when and tree it recorded."""
    result = _object(run["result"])
    output, done_when = _object(result.get("output")), result.get("doneWhen")
    reason = result.get("unproven")
    rows = _evidence_of(output)
    if isinstance(reason, str):
        rows = result.get("evidence")
    elif output.get("verdict") == "rework":
        rows = output.get("evidence")
        reason = _object(_first(output.get("findings"))).get("claim", "A change is needed.")
    if not isinstance(rows, list) or not isinstance(done_when, list) or not done_when or not all(isinstance(text, str) for text in done_when):
        return None
    if "tree" in result and not _same_tree(result["tree"], tree):
        return None
    criteria: dict[str, dict] = {f"d{number}": {"id": f"d{number}", "text": text, "state": "unknown", "check": None, "result": None}
                for number, text in enumerate(done_when, 1)}
    for row in rows:
        key = _object(row).get("criterion")
        if not isinstance(key, str) or key not in criteria:
            continue
        item = criteria[key]
        if scenario := _scenarios(row):
            item.setdefault("scenarios", []).append(scenario)
        elif not reason and "scenario" not in row and _texted(row):  # historical proof
            item.update(state="met", check=row["check"], result=row["result"])
    for item in criteria.values():
        cases = item.get("scenarios")
        if not cases:
            continue
        passed = {case["scenario"] for case in cases if case["outcome"] == "pass" and _texted(case)}
        if not reason and len(passed) == 2 and all(case["outcome"] == "pass" for case in cases):
            ordinary = next(case for case in cases if case["scenario"] == "ordinary")
            item.update(state="met", check=ordinary["check"], result=ordinary["result"])
        elif not reason:
            reason = "Incomplete or failed scenarios"
    return {"state": "failed" if reason else "met", "runId": run["id"], "reason": reason if isinstance(reason, str) else None,
            "criteria": list(criteria.values())}


def live_check_ids(runs: list[dict]) -> set[str]:
    """The verify runs that are the live check, judged as the controller does (`VerifyStage.run`) over the claims before each, in
    insertion order (`seq`, not the clock): a plan that advanced to close has completed, or the latest completed merge landed.
    A twin of `latest`/`landed` in lattice/stages/handoff.py, which state does not import."""
    live, published, landed = set(), False, False
    for run in sorted(runs, key=lambda row: row["seq"]):
        stage, state = run["stage"], run["state"]
        if stage == "verify" and (published or landed):
            live.add(run["id"])
        elif stage == "plan" and state == "completed" and run["nextStage"] == "close" and isinstance(run["result"], dict):
            published = True
        elif stage == "merge" and state == "completed" and isinstance(run["result"], dict):
            landed = is_merge(stage, state, run["result"])
    return live


def _verify_start(run: dict) -> int:
    """When a verify began, as far as the real clock tells: a claim stamped after its issue's latest (the clock having stepped back)
    may begin after it ended, so the earlier of the two."""
    start = milliseconds(run["claimedAt"]) or 0
    return min(start, milliseconds(run["endedAt"]) or start)


def proof_of(runs: list[dict], changed_at: list[int], tree: set[str]) -> dict | None:
    """How the issue's own work is known to meet its Done when, from its own runs only. In time order each completed verify replaces
    the proof before it, and a build, an owner's redirect, or a merge that sent the work back, voids it: that proof was for work that has since changed. A
    failed live check or a verifier's refused proof shows the scenarios it checked. A plain retry, park, hold or wait checked
    nothing, and a verify still running changes nothing. None when there
    is no proof. `changed_at` is when (ms) each descendant last changed (created, attached, claimed, built, reopened): a proof whose verify began
    before any of them was for a tree that has since changed, and is void; so is a met proof whose verify settled over descendants
    other than `tree`, the ids of the issue's descendants now, as when one was detached or deleted since."""
    proof, verified_at = None, 0
    for run in sorted(runs, key=lambda row: milliseconds(row["claimedAt"]) or 0):
        stage, state = run["stage"], run["state"]
        if stage == "build" or redirect_of(run) is not None or (stage == "merge" and state == "completed" and run["nextStage"] is not None and not is_merge(stage, state, run["result"])):
            proof = None
        if stage != "verify":
            continue
        if state == "completed":  # a verify that moved to verify judged nothing: the proof before it was for another head
            proof, verified_at = (None if run["nextStage"] == "verify" else _proof(run, tree)), _verify_start(run)
        elif run["kind"] == "retry" and "unproven" in _object(run["result"]):
            proof, verified_at = _proof(run, tree), _verify_start(run)
        elif run["kind"] == "blocked" and run["endReason"] == LIVE_CHECK_FAILED:
            found = _first_finding(run)
            check = _object(_object(_object(run["result"]).get("blocked")).get("check"))
            proof = {"state": "failed", "runId": run["id"], "reason": found if isinstance(found, str) else None, "criteria": []}
            if "doneWhen" in check:
                proof = _proof({**run, "result": {**check, "unproven": found}}, tree)
            verified_at = _verify_start(run)
    return None if any(at > verified_at for at in changed_at) else proof
