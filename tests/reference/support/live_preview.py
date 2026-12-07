"""Show the built UI on seeded data with one live run, then step it to its end.

Run after `pnpm build`, from the repo root:
    PYTHONPATH=tests/reference uv run --locked --no-python-downloads --python 3.15.2 \
        python tests/reference/support/live_preview.py [--period 3] [--auto 20] [--member] [--at-cap]

The live run is the verify of one build, claimed and held, saying a line and naming a tool every --period seconds. Open the
build attempt's feed row on that ask and its transcript. Phase lines on stdout: `ready <url>`, `dripped <n>`, `final sent`
(the session closed, the claim still active: reads say live), `settled` (the claim completed: reads say not live). Each step
waits for a line on stdin, or for --auto seconds."""

import argparse
import asyncio
from queue import Empty, Queue
import signal
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic
from pathlib import Path

from http_oracle import LOOPBACK, ROOT
from support.ui_preview import PROOF, Seeder, api, forwarder, seed_full

CUT = {"kind": "truncated", "text": "The rest of this session was not kept."}
TOOLS = ("Read", "Grep", "Bash")


def say(text):
    return {"kind": "assistant", "text": text}


def use(name):
    return {"kind": "assistant", "text": "", "tool": name}


def batch(stage, rows, status, tokens=None):
    """What a worker sends: the run, its agent and one session with the whole transcript so far. The final batch closes all three."""
    end = {} if status == "open" else {"endMs": 90_000}
    spans = [{"spanId": "run", "kind": "run", "name": stage, "startMs": 0, "status": status} | end,
             {"spanId": "agent", "parentId": "run", "kind": "phase", "name": "agent", "startMs": 0, "status": status} | end,
             {"spanId": "session1", "parentId": "agent", "kind": "session", "name": "worker", "startMs": 0, "status": status,
              "transcript": rows} | end | (tokens or {})]
    return {"final": status != "open", "spans": spans}


def steps(auto):
    """A function that waits for the next stdin line, or `auto` seconds, calling `between` every `period` seconds until then."""
    lines = Queue()

    def read():
        for line in sys.stdin:
            lines.put(line)

    Thread(target=read, daemon=True).start()

    def wait(period, between=None):
        deadline = monotonic() + auto if auto else None
        while True:
            try:
                lines.get(timeout=period)
                return
            except Empty:
                if deadline is not None and monotonic() >= deadline:
                    return
                if between:
                    between()

    return wait


def options():
    parser = argparse.ArgumentParser(description="Preview the built UI with one live run.")
    parser.add_argument("--period", type=float, default=3, help="seconds between new lines")
    parser.add_argument("--auto", type=float, metavar="SECONDS", help="take each step after this long instead of waiting for a stdin line")
    parser.add_argument("--member", action="store_true", help="forward with an admitted member's session, not the owner's")
    parser.add_argument("--at-cap", action="store_true", help="the live session already holds 200 rows and the notice that the rest is not kept")
    return parser.parse_args()


def main():
    chosen = options()
    ui = ROOT / "out"
    if not (ui / "index.html").is_file():
        sys.exit(f"live_preview: {ui / 'index.html'} is missing; run `pnpm build` first")
    for stop in (signal.SIGINT, signal.SIGTERM):
        signal.signal(stop, lambda *_: sys.exit(0))
    wait = steps(chosen.auto)
    with TemporaryDirectory(prefix="lattice-live-preview-") as directory, api(Path(directory), ui) as (port, session, member, db):
        seed = Seeder(port, session, db)
        seed_full(seed)
        quiet = next(id for id, key in seed.keys.items() if key == "QUIET")
        issue = seed.ask(quiet, "Watch a live check", "build", priority=1)  # first in line for the build claim
        seed.advance(issue, "build", "verify", {"pr": 90}, talk=["I wrote the live check."])
        queue, claim = seed.claim(issue, "verify")
        rows = [say("I opened the page to check it."), use("Read")]

        def send(body):
            asyncio.run(queue.telemetry(issue["id"], claim.token, body))

        if chosen.at_cap:
            rows = [say(f"Line {n}.") for n in range(200)] + [CUT]
        send(batch("verify", rows, "open"))
        dripped = 0

        def drip():
            nonlocal dripped
            dripped += 1
            if not chosen.at_cap:
                rows.extend([say(f"Checked step {dripped}."), use(TOOLS[dripped % len(TOOLS)])])
            send(batch("verify", rows, "open"))
            print(f"dripped {dripped}", flush=True)

        server = forwarder(port, member if chosen.member else session, argparse.Namespace(
            failing=None, refuse_answers=None, delay_answers=None, no_session=False))
        Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://{LOOPBACK}:{server.server_address[1]}"
        print(f"issue {issue['identifier']}\ntranscript {url}/api/issues/{issue['identifier']}/runs/{claim.id}/transcript", flush=True)
        print(f"ready {url}/", flush=True)
        wait(chosen.period, drip)
        tokens = {"inputTokens": 1200, "outputTokens": 340, "cacheReadTokens": 5000, "cacheCreationTokens": 800}
        send(batch("verify", rows, "ok", tokens))
        print("final sent", flush=True)
        wait(chosen.period)
        asyncio.run(queue.complete(issue["id"], claim.token, "advanced", "advanced", {"pr": 90, "output": PROOF}, next_stage="merge"))
        print("settled", flush=True)
        Event().wait()


if __name__ == "__main__":
    main()
