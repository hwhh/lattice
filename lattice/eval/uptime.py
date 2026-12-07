"""The Unattended gate's evidence: one record per worker invocation, `<root>/eval/evidence/unattended/<started>.json`, rewritten
whole on each report with the silences it could not publish listed as `gaps`. Only the worker writes it, from its own clock and its
own write results; `gates` reads it."""

from datetime import datetime
from pathlib import Path

from lattice.eval.evidence import TIME_FORMAT, write_evidence

# Twice the worker's report interval, which is how long the dispatcher counts a worker live. Fixed, not a threshold: a worker that read
# thresholds.json would refuse to start on a bad file.
SILENCE_SECONDS = 30
END_WORDS = ("paused", "idle", "usage")  # the tick words that stop a worker (`STOP_EXIT` in lattice/cli/worker.py)


class Uptime:
    """The record of one worker invocation. `started` and the file are fixed at the start, so a failed write never opens a second
    file; the published `seen` and `gaps` move only when a write was reported done, so the next record states the whole silence since
    the last one the gate could have read."""

    def __init__(self, root: Path, service: bool, paused: bool, started: datetime) -> None:
        self.root, self.service, self.paused = root, service, paused
        self.started = started.strftime(TIME_FORMAT)
        self.seen: datetime = started
        self.gaps: list[list[str]] = []

    def beat(self, now: datetime) -> None:
        self._publish(now, {})

    def end(self, now: datetime, word: str) -> None:
        self._publish(now, {"end": word})

    def _publish(self, now: datetime, extra: dict) -> None:
        gaps = self.gaps
        if (now - self.seen).total_seconds() > SILENCE_SECONDS:
            gaps = [*gaps, [self.seen.strftime(TIME_FORMAT), now.strftime(TIME_FORMAT)]]
        record = {"started": self.started, "seen": now.strftime(TIME_FORMAT), "service": self.service, "pausedAtStart": self.paused,
                  "gaps": gaps, **extra}
        if write_evidence(self.root, "unattended", self.started, record):
            self.seen, self.gaps = now, gaps

