"""What `show` and `list` print about an issue's outcome and its place in the queue."""

import asyncio
from collections.abc import Mapping, Sequence
from datetime import datetime

from lattice.cli.printable import printable_line
from lattice.eval.usage import beneath, issue_usage, tokens
from lattice.localqueue.queue import LocalQueue
from lattice.worker.scope import carried_scope


def worker_lines(status: Mapping) -> list[str]:
    """One line once a worker has reported on this root: its state while live, else when it was last seen."""
    if status["status"] is None:
        return []
    if status["liveness"] == "live":
        return [f"worker live {printable_line(status['status']['state'])}"]
    return [f"worker stale since {printable_line(status['status']['seenAt'])}"]


def question_lines(questions: Sequence[Mapping], indent: str = "") -> list[str]:
    """Each question, then its options and its recommendation when it has one."""
    lines = []
    for question in questions:
        lines.append(f"{indent}question: {printable_line(question['q'])}")
        lines.extend(f"{indent}option: {printable_line(option)}" for option in question.get("options") or ())
        if question.get("recommendation"):
            lines.append(f"{indent}recommended: {printable_line(question['recommendation'])}")
    return lines


def _answer_items(result: Mapping) -> list[tuple[str, Sequence[str]]]:
    """The (text, evidence) of each answer a result holds: a bare string is the text, and an item with no text is skipped. Only a
    list of answers and a list of evidence strings are read; any other shape is ignored."""
    answers = result.get("answers")
    items = []
    for item in answers if isinstance(answers, list) else ():
        if isinstance(item, str):
            items.append((item, ()))
        elif isinstance(item, Mapping) and isinstance(item.get("answer"), str):
            evidence = item.get("evidence")
            items.append((item["answer"], [cite for cite in evidence if isinstance(cite, str)] if isinstance(evidence, list) else ()))
    return items


def outcome_lines(run: Mapping) -> list[str]:
    """The retry reason of a retried run, the park reason and questions of a parked one (the owner's replies once answered), else
    the cited answers of a done one."""
    result = run["result"] or {}
    if (run["state"], run["kind"]) == ("released", "retry"):
        return [f"last retry: {printable_line(run['endReason'] or '')}"]
    if result.get("questions") and (run["state"], run["kind"]) == ("released", "owner"):
        if "answers" in result:  # the owner's replies, which carry no citations
            return [f"answered: {printable_line(text)}" for text in dict.fromkeys(text for text, _ in _answer_items(result))]
        return [f"park: {printable_line(run['endReason'] or '')}", *question_lines(result["questions"])]
    lines = [f"note: {printable_line(str(result['note']))}"] if "note" in result else []
    for text, evidence in _answer_items(result):
        lines.append(f"answer: {printable_line(text)}")
        lines.extend(f"evidence: {printable_line(cite)}" for cite in evidence)
    return lines


def cost_lines(queue: LocalQueue, identifier: str) -> list[str]:
    """The seconds the ended runs of the issue and of every issue beneath it took, then their usage; an issue with no ended run
    shows neither line, and usage is left out when there is none."""
    seconds = [
        max(0, (datetime.fromisoformat(run["endedAt"]) - datetime.fromisoformat(run["claimedAt"])).total_seconds())
        for issue in beneath(queue.owners(), identifier)
        for run in asyncio.run(queue.runs(issue))
        if run["endedAt"]
    ]
    if not seconds:
        return []
    usage = tokens(issue_usage(queue, identifier))
    return [f"seconds: {round(sum(seconds))}"] + ([f"usage: {usage}"] if usage != "no usage" else [])


# Build, verify and merge results hold a pr; answer and scope results hold a head of their own that is not a PR's.
SHOWN = (("pr", "pr"), ("head", "head"), ("merge", "merged"), ("branch", "branch"), ("gate", "gate"))


def result_lines(runs: Sequence[Mapping]) -> list[str]:
    """The pr, head and merge of the latest run whose result holds a pr, or a merge (a local folder's has no pr), and the branch a folder's change is on."""
    result = next((run["result"] for run in reversed(runs) if any(key in (run["result"] or {}) for key in ("pr", "merge", "branch"))), {})
    return [f"{label}: {printable_line(str(result[key]))}" for key, label in SHOWN if key in result]


def waiting_text(issue: Mapping) -> str:
    """` waiting on` the open dependencies of an issue that cannot start, or its leaves, else nothing."""
    if "waiting" not in issue:
        return ""
    return f" waiting on {printable_line(', '.join(issue['waitingOn']) or 'its leaves')}"


def issue_lines(issues: Sequence[Mapping], parked_only: bool) -> list[str]:
    """One line per open issue (its status, stage, title, and what it waits on); a parked one says `parked` and its code, then
    its reason and questions."""
    lines = []
    for issue in issues:
        park = issue.get("park")
        title = f'"{printable_line(issue["title"])}"'
        paused = " paused" if "paused" in issue else ""
        if park is None:
            if not parked_only:
                lines.append(f"{printable_line(issue['identifier'])} {printable_line(issue['status'])} {printable_line(issue['stage'] or 'none')} {title}{waiting_text(issue)}{paused}")
                lines.extend(f"  held: {printable_line(reason)}" for reason in issue.get("held", ()))
            continue
        code = printable_line(park["code"] or "none")
        lines.append(f"{printable_line(issue['identifier'])} parked {printable_line(issue['stage'] or 'none')} {code} {title}{paused}")
        lines.append(f"  park: {printable_line(park['endReason'] or '')}")
        lines.append(f"  remedy: {printable_line(park['remedy'])} ({printable_line(park['class'])})")
        lines.extend(question_lines(park["result"].get("questions", ()), "  "))
    return lines


def structure_lines(queue: LocalQueue, issue: Mapping) -> list[str]:
    """A parent's leaves, one line each in dependency order; a leaf's title, dependencies and the brief its description carries."""
    structure = queue.structure(issue["identifier"])
    lines = [
        f"leaf: {printable_line(leaf['identifier'])} {printable_line(leaf['status'])} {printable_line(leaf['stage'] or 'none')} "
        f"\"{printable_line(leaf['title'])}\"" + (f" needs {printable_line(', '.join(leaf['needs']))}" if leaf["needs"] else "")
        for leaf in structure["leaves"]
    ]
    if structure["parent"] is None:
        return lines
    lines.append(f"title: {printable_line(issue['title'])}")
    if structure["needs"]:
        lines.append(f"needs: {printable_line(', '.join(structure['needs']))}")
    scope = carried_scope(issue["description"])
    if scope is None:
        return lines
    lines.append(f"goal: {printable_line(scope.goal)}")
    lines.extend(f"done when: {printable_line(item)}" for item in scope.done_when)
    lines.append(f"files: {printable_line(scope.scope)}")
    return lines
