"""Build the browser work lanes, desk, and controller projections."""

from collections.abc import Mapping
from datetime import datetime

from lattice.domain.graph import RESOLVED_STATUSES

from .board import (
    STAGES, _clean, _status, history_by_issue, latest_pr, leaf_projection,
    merged_run, paused_stages, refreshed_snapshot, result_object,
)
from .dispatcher import dispatcher_report, report_current, report_is_live, report_state
from .errors import not_found
from .ownership import workflows
from .park import PARK_INPUT_ACTIONS, PARK_RECURRING_HINTS, park_priority, parse_park_record
from .result_json import iter_result_json
from .rows import get_issues_by_id, load_graph
from .workflow import Context

_BUILD_DONE = "The build is already done; changing the description now would make the next run stop with 'plan changed'."
_APPROVE = "This change touches owner paths. Review the PR, then answer with exactly the line the question gives (approve and the head) to let Lattice merge that head."


def _age(value: str | None) -> float:
    try:
        date = datetime.fromisoformat(value or "")
        return date.timestamp() if date.tzinfo else 2**53 - 1
    except (ValueError, OSError, OverflowError):
        return 2**53 - 1


def _step(park, reason, history, pr):
    label = reason["label"].removeprefix("Needs you · ")
    cause = label[:1].upper() + label[1:]
    code, stage = park["code"], park["stage"]
    action = reason["action"]
    question = {"question": reason["question"]} if reason.get("question") else {}
    base = {"cause": cause}
    if recurring := PARK_RECURRING_HINTS.get(code):
        return base | {"kind": "stuck", "hint": recurring}
    if action in PARK_INPUT_ACTIONS:
        if code == "approve-merge" and question:
            return base | question | {"kind": "stuck", "hint": _APPROVE}
        verify_answer = action == "Answer" and stage == "verify" and question
        built = any(
            run["stage"] == "build" and run["state"] == "completed"
            and (run["next_stage"] != "plan" or result_object(run["result"]).get("trigger") != "intake")
            for run in history
        )
        if built and not verify_answer:
            return base | question | {"kind": "stuck", "hint": _BUILD_DONE}
        action = "Answer" if action == "Answer" else "Edit description"
        hint = "Reply in the description." if action == "Answer" else "Edit the description."
        return base | question | {"kind": "edit", "action": action, "hint": f"{hint} Saving sends it back to the {stage} queue."}
    action = action or "Investigate"
    target = f"PR #{pr}" if pr is not None else "the PR"
    hint = {"Review PR": f"Review {target}.", "Check CI": f"Get CI green on {target}.",
            "Plan again": "The planner gave up after two tries.", "Split the ask": "Split it into smaller issues."}
    return base | {"kind": "send-back", "action": action,
                   "hint": f"{hint.get(action, 'Look into what happened.')} Sends it back to the {stage} queue."}


def _is_ask(issue, histories) -> bool:
    return not issue["parentId"] and not issue["publishFor"] and issue["status"] != "canceled" and (
        issue["stage"] is not None or issue["id"] in histories
    )


def _desk(issues, roots, histories, lane_leaves):
    groups = {}
    for identifier, issue in issues.items():
        leaf = lane_leaves.get(identifier)
        if not leaf or leaf["state"] != "needs-you":
            continue
        history = histories[identifier]
        park = history[0]
        step = _step(park, leaf["reason"], history, leaf["pr"])
        cause = _clean(step["cause"], 121)
        if _clean(cause, 120) != cause:
            cause = _clean(cause, 119) + "…"
        action = step.get("action")
        key = "".join(iter_result_json([step["kind"], action, cause, step["hint"]]))
        root = issues[roots[identifier]]
        ask = {name: root[name] for name in ("identifier", "title")} if _is_ask(root, histories) else None
        item = {name: leaf[name] for name in ("identifier", "title", "since")}
        item.update(claimId=park["id"], stage=park["stage"], reason=park["end_reason"], ask=ask,
                    priority=park_priority(park["code"], park["stage"], park["end_reason"]))
        record = parse_park_record(park["result"])
        if record is not None and "answers" not in record:
            item["questions"] = [
                {name: question[name] for name in ("q", "options", "recommendation")}
                for question in record["questions"]
            ]
        group = groups.setdefault(key, {"key": key, "kind": step["kind"], "action": action,
                                        "cause": cause, "hint": step["hint"], "items": []})
        group["items"].append(item)
    for group in groups.values():
        group["items"].sort(key=lambda item: _age(item["since"]))
    return sorted(groups.values(), key=lambda group: (
        group["kind"] == "stuck", -len(group["items"]), _age(group["items"][0]["since"]),
    ))


def _ask_row(root, leaf, tasks, history):
    state, reason, since = leaf["state"], leaf["reason"], leaf["since"]
    running = [task for task in tasks if task["state"] == "running"]
    progress = {"total": len(tasks), "done": sum(task["state"] == "done" for task in tasks),
                "running": len(running), "needsYou": sum(task["state"] == "needs-you" for task in tasks)} if tasks else None
    if progress and state not in ("done", "paused", "running", "needs-you"):
        tally = f'{progress["done"]} of {progress["total"]} parts done'
        since = max((since, *(task["since"] for task in tasks)), key=_age)
        if progress["needsYou"]:
            state, reason = "needs-you", _status(f'{tally} · {progress["needsYou"]} need you')
        elif running:
            extra = f" +{len(running) - 1}" if len(running) > 1 else ""
            state, reason = "running", _status(f'{tally} · {running[0]["reason"]["label"]}{extra}')
        else:
            state, reason = "queued", _status(tally)
    stage = root["stage"]
    if progress and stage == "close":
        open_stages = {task["stage"] for task in tasks if task["state"] != "done"}
        stage = next((candidate for candidate in STAGES if candidate in open_stages), None)
    kind = "question" if root["stage"] == "answer" or any(run["stage"] == "answer" for run in history) else "change"
    return {"identifier": root["identifier"], "title": root["title"], "kind": kind, "state": state, "filedBy": root["filedBy"],
            "stage": stage, "progress": progress, "reason": reason,
            "pr": leaf["pr"] or max((task["pr"] for task in tasks if task["pr"] is not None), default=None), "since": since}


def _controller(report, live, issues):
    if report is None:
        return None, "unknown", "not-reporting", None
    current = report_current(report)
    active = issues.get(current["issueId"]) if current else None
    state, reason = report_state(report)
    observed = None
    if active and active["claim"] and active["claim"]["id"] == current["claimId"]:  # ty: ignore[not-subscriptable]
        observed = {name: active[name] for name in ("identifier", "stage")} | {"phase": current["phase"]}  # ty: ignore[not-subscriptable]
    controller = {"state": state, "reason": reason, "since": report["since"],
                  "seenAt": report["seen_at"], "push": bool(report["push"]) if live and report["push"] is not None else None,
                  "current": observed}
    quota = None
    if live and (report["usage_remaining"] is not None or report["hold_until"] is not None):
        quota = {"remainingPercent": report["usage_remaining"], "holdUntil": report["hold_until"]}
    return controller, "live" if live else "stale", state if live else "not-reporting", quota


def _work(ctx, repo, default_repo, repos, capacities):
    db = ctx.db
    graph, graph_rows = load_graph(db)
    issue_fields = get_issues_by_id(db, list(graph_rows))
    issues = {id_: issue_fields[id_] for id_ in graph_rows}
    roots, groups = workflows(db, graph, graph_rows)
    histories = history_by_issue(db, list(issues))
    paused = paused_stages(db)
    report = dispatcher_report(db)
    live = report_is_live(report, ctx.now())
    to_leaf = leaf_projection(graph, graph_rows, paused=paused, live=live)
    leaves = {id_: to_leaf(issue, histories.get(id_, ()), graph.readiness(id_)) for id_, issue in issues.items()}
    scope = {id_ for id_, row in graph_rows.items()
             if repo is None or repos.get(row["project_key"].upper(), default_repo) == repo}
    dependencies = db.execute("SELECT issue_id,depends_on_id FROM dependencies").fetchall()

    def lane(root, members):
        ids = set(members)
        cards = [leaves[id_] for id_ in members]
        return {"identifier": root["identifier"] if root else None, "title": root["title"] if root else "Standalone",
                "done": sum(card["state"] == "done" for card in cards), "total": len(cards), "leaves": cards,
                "edges": [{"from": graph.label(blocker), "to": graph.label(dependent)}
                          for dependent, blocker in dependencies if dependent in ids and blocker in ids]}

    def task(id_):
        return issues[id_]["status"] != "canceled" and (
            not graph.children(id_) or issues[id_]["stage"] in STAGES
        )

    lanes, lane_leaves, standalone, parts = [], {}, [], []
    for id_, root in issues.items():
        if id_ not in scope or root["status"] in RESOLVED_STATUSES:
            continue
        if root["publishFor"]:
            parts.append(id_)
            continue
        if roots[id_] != id_:
            continue
        if id_ not in groups:
            if root["stage"] in STAGES:
                standalone.append(id_)
            continue
        members = [node for node in [id_, *groups[id_]] if node in scope and task(node)]
        if any(issues[node]["stage"] in STAGES for node in members):
            lanes.append(lane(root, members))
            lane_leaves.update((node, leaves[node]) for node in members)
    if standalone:
        lanes.append(lane(None, standalone))
    lane_leaves.update((node, leaves[node]) for node in [*standalone, *parts])
    desk = _desk(issues, roots, histories, lane_leaves)
    # Local completion unlocks Publish. The ask stays open on the desk until every publication settles.
    publishing = {roots[part] for part in parts}
    part_names = {issues[part]["identifier"] for part in parts}
    stopped = {item["ask"]["identifier"] for group in desk for item in group["items"]
               if item["ask"] and item["priority"] != "P3" and item["identifier"] in part_names}

    asks_open, asks_done, shipped = [], [], []
    threshold = ctx.now().timestamp() - 86400
    for id_, issue in issues.items():
        if id_ not in scope:
            continue
        history = histories.get(id_, ())
        for index, run in enumerate(history):
            if (merged_run(run) and run["ended_at"] and threshold <= _age(run["ended_at"]) < 2**53 - 1):
                shipped.append({"identifier": issue["identifier"], "title": issue["title"],
                                "pr": latest_pr(history[index:]), "at": run["ended_at"]})
                break
        if roots[id_] != id_ or not _is_ask(issue, histories):
            continue
        tasks = [leaves[node] for node in groups.get(id_, ()) if task(node)]
        row = _ask_row(issue, leaves[id_], tasks, history)
        if issue["status"] == "done" and id_ in publishing:
            state, label = ("needs-you", "Needs you · Publishing stopped") if issue["identifier"] in stopped else ("queued", "Publishing")
            asks_open.append((issue["completedAt"] or issue["createdAt"], {**row, "state": state, "reason": _status(label)}))
        elif issue["status"] == "done":
            asks_done.append(row)
        else:
            asks_open.append((issue["createdAt"], row))
    asks_open.sort(key=lambda item: _age(item[0]), reverse=True)
    asks_done.sort(key=lambda row: _age(row["since"]), reverse=True)
    shipped.sort(key=lambda row: _age(row["at"]), reverse=True)
    controller, liveness, pulse, quota = _controller(report, live, issues)
    return {
        "asks": {"open": [row for _, row in asks_open], "done": asks_done[:20]},
        "controller": controller, "liveness": liveness, "pulse": pulse, "quota": quota, "shippedToday": shipped,
        "desk": desk, "lanes": lanes,
        "stages": [{"name": stage, "paused": stage in paused, "capacity": capacities[stage],
                    "inFlight": sum(leaf["state"] == "running" and leaf["stage"] == stage for leaf in lane_leaves.values())}
                   for stage in STAGES],
    }


def get_work(
    ctx: Context, repo: str | None, *, default_repo: str, repos: Mapping[str, str], capacities: Mapping[str, int],
    refresh_leases: bool = True,
) -> dict:
    if repo is not None and repo != default_repo and repo not in repos.values():
        raise not_found(f"Repo {repo}")
    with refreshed_snapshot(ctx, refresh_leases=refresh_leases) as frozen:
        return _work(frozen, repo, default_repo, repos, capacities)
