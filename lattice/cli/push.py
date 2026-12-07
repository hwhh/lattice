"""Plain-text pushes to the owner's phone: one when an issue parks or is done (the lines `show` prints), and a daily digest that
leads with the gate verdicts. A push that fails to send is kept in `state/push.json` and tried on later ticks, 3 tries in all."""

import asyncio
from collections.abc import Mapping, Sequence
import http.client
import json
from pathlib import Path
import urllib.error
import urllib.request

from lattice.cli.gate import listing
from lattice.cli.listing import outcome_lines, result_lines
from lattice.cli.printable import printable_line
from lattice.localqueue.queue import LocalQueue
from lattice.state.park import park_priority
from lattice.worker.journal import _write_durable

MAX_BYTES = 4096
TIMEOUT_SECONDS = 5
TRIES = 3


def message(run: Mapping, runs: Sequence[Mapping]) -> str | None:
    """The push for the claim `run` held, else None. Only the tick that held the claim pushes, so a push is never repeated
    and no sent state is kept; a retry, or a run that is not the latest, has none."""
    latest = runs[-1]
    if latest["id"] != run.get("claimId"):
        return None
    identifier, stage = printable_line(run["identifier"]), printable_line(latest["stage"])
    if latest["kind"] == "owner":
        if park_priority(latest["code"], latest["stage"], latest["endReason"]) != "P0":
            return None
        header = f"{identifier} parked {stage} {printable_line(latest['code'] or 'none')}"
    elif latest["outcome"] == "done":
        header = f"{identifier} done {stage}"
    else:
        return None
    return "\n".join([header, *result_lines(runs), *outcome_lines(latest)])


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A 301/302/303 is followed as a bodyless GET, which loses the push: it surfaces as an HTTPError instead."""

    def redirect_request(self, *args, **kwargs):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def deliver(url: str, body: str) -> str | None:
    """POST the body, cut to MAX_BYTES on a character boundary. None on success, else the failure, which never names the URL."""
    data = body.encode("utf-8")[:MAX_BYTES].decode("utf-8", "ignore").encode("utf-8")
    request = urllib.request.Request(url, data=data, headers={"Content-Type": "text/plain; charset=utf-8"})
    # HTTPError and URLError are OSErrors. ValueError too: urllib and http.client parse the host differently from the validator's
    # urlsplit, and a host they cannot encode raises UnicodeError. A URL that cannot be sent is a failed push, never a stopped worker.
    try:
        _OPENER.open(request, timeout=TIMEOUT_SECONDS).close()
    except urllib.error.HTTPError as error:
        return f"HTTP {error.code}"
    except (OSError, ValueError, http.client.HTTPException) as error:
        return type(error).__name__
    return None


async def digest(root: Path, queue: LocalQueue) -> str:
    """The gate lines `gate` prints, without paths, then the issues done and the issues parked now."""
    lines = listing(root, paths=False)
    parked = sum("park" in issue for issue in await asyncio.to_thread(queue.open_issues))
    return "\n".join([*lines, f"done: {await asyncio.to_thread(queue.done_count)}", f"parked: {parked}"])


class Outbox:
    """The pushes not yet delivered and the UTC date the worker last started a day on, in `push.json` under the worker's state directory."""

    def __init__(self, state: Path, url: str):
        self.path, self.url = state / "push.json", url

    def _read(self) -> dict:
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError, RecursionError):
            return {"day": None, "pending": []}
        pending = data.get("pending") if isinstance(data, dict) else None
        if not isinstance(pending, list) or not all(
                isinstance(item, dict) and isinstance(item.get("body"), str) and item["body"] and type(item.get("tries")) is int
                for item in pending):
            return {"day": None, "pending": []}
        return {"day": data.get("day") if isinstance(data.get("day"), str) else None, "pending": pending}

    def add(self, body: str) -> None:
        data = self._read()
        _write_durable(self.path, {**data, "pending": [*data["pending"], {"body": body, "tries": 0}]})

    def new_day(self, today: str) -> bool:
        """True when a digest is due: a digest was last due on an earlier date. The first call only records the date."""
        data = self._read()
        if data["day"] == today:
            return False
        _write_durable(self.path, {**data, "day": today})
        return data["day"] is not None

    async def flush(self) -> None:
        """Send the pending pushes in order until one fails: that one is counted, and dropped on its last try. At most one send
        fails per call, so a stalled receiver holds a tick no longer than TIMEOUT_SECONDS."""
        data = self._read()
        while data["pending"]:
            entry = data["pending"][0]
            header = entry["body"].splitlines()[0]
            failure = await asyncio.to_thread(deliver, self.url, entry["body"])
            if failure is None:
                data["pending"].pop(0)
                _write_durable(self.path, data)
                continue
            print(f"push failed: {header}: {failure}", flush=True)
            entry["tries"] += 1
            if entry["tries"] >= TRIES:
                data["pending"].pop(0)
                print(f"push dropped after {TRIES} tries: {header}", flush=True)
            _write_durable(self.path, data)
            return
