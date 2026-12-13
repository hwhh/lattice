"""The token use of an issue and every issue beneath it."""

import asyncio
from collections import Counter

from lattice.localqueue.queue import LocalQueue
from lattice.state.park import is_park, park_kind
from lattice.worker.ladder import is_rework
from lattice.worker.routing import PROVIDERS, provider_of

UNATTRIBUTED = "unattributed"


def beneath(parents: dict[str, str | None], identifier: str) -> list[str]:
    found = [identifier]
    for issue in found:  # the list grows as the children are found
        found += [child for child, parent in parents.items() if parent == issue and child not in found]
    return found


def _runs(queue: LocalQueue, identifier: str) -> list[dict]:
    """Every run of the issue and of each issue beneath it, the issues root-first and each one's runs in claim order."""
    return [run for issue in beneath(queue.parents(), identifier) for run in asyncio.run(queue.runs(issue))]


def _provider(run: dict) -> str:
    """The one provider every recorded model of the run belongs to; no model, an unknown model or two providers is `unattributed`."""
    providers = {provider_of(model) for model in run["models"]}
    return providers.pop() or UNATTRIBUTED if len(providers) == 1 else UNATTRIBUTED


def _add_tokens(usage: dict[str, Counter], run: dict) -> None:
    counts = usage.setdefault(_provider(run), Counter())
    if run["tokens"] is None:
        counts["missing"] += 1
    else:
        counts.update(run["tokens"])


def add_usage(into: dict[str, Counter], usage: dict[str, Counter]) -> None:
    for name, counts in usage.items():
        into.setdefault(name, Counter()).update(counts)


def issue_usage(queue: LocalQueue, identifier: str) -> dict[str, Counter]:
    """The tokens of every run of the issue and of each issue beneath it, by provider; `missing` counts the runs with no usage."""
    usage: dict[str, Counter] = {}
    for run in _runs(queue, identifier):
        _add_tokens(usage, run)
    return usage


def _owner_park(run: dict) -> bool:
    """A released run the owner must answer: not a cause that clears by itself, not a park the oracle answered."""
    if run["state"] != "released" or not is_park(run["kind"], run["code"]) or park_kind(run["code"]).cls != "owner":
        return False
    result = run["result"] or {}
    return result.get("answeredBy") != "oracle" and not isinstance(result.get("overridden"), dict)


def stage_counts(queue: LocalQueue, identifier: str) -> dict[str, dict]:
    """What the runs `issue_usage` walks did at each stage, in the order each stage is first met: `runs`, `sendBacks` (the
    verifier's or the merge stage's rework), `parks` (released runs the owner must answer: a wait on a blocker,
    a cause that clears by itself and a park the oracle answered are none) and `tokens`."""
    stages: dict[str, dict] = {}
    for run in _runs(queue, identifier):
        counts = stages.setdefault(run["stage"], {"runs": 0, "sendBacks": 0, "parks": 0, "tokens": {}})
        counts["runs"] += 1
        counts["sendBacks"] += is_rework(run)
        counts["parks"] += _owner_park(run)
        _add_tokens(counts["tokens"], run)
    return stages


def tokens(usage: dict[str, Counter]) -> str:
    groups = [f"{name} {c['input']} in, {c['output']} out, {c['cacheRead']} cache read, {c['cacheCreation']} cache write"
              for name in (*PROVIDERS, UNATTRIBUTED) if (c := usage.get(name)) and c.keys() - {"missing"}]
    if not groups:
        return "no usage"
    missing = sum(counts["missing"] for counts in usage.values())
    return "; ".join(groups) + (f" ({missing} runs without usage)" if missing else "")
