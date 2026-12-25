"""Prove the shared stage lease through LocalQueue over a real SQLite issue database, from an installed wheel."""

import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from http_oracle import require
from support.project_http import install_wheel

from lattice.localqueue.queue import LOCAL_AGENT, ONE_SLOT_EACH, LocalQueue
from lattice.state import wake
from lattice.state.database import open_db
from lattice.state.events import iso_timestamp
from lattice.state.queue import DispatchConfig, QueueScope
from lattice.state.transcript import read_transcript
from lattice.state.workflow import Context
from lattice.worker import lease
from lattice.worker.control import locked_state
from lattice.worker.journal import read_journal, write_journal
from lattice.worker.lease import WorkerCleanupError, WorkerLeaseError, claim_stage, recover_stage, run_with_lease
from lattice.worker.wire import Fenced, QueueBusy, QueueTransportError

SCRIPT = Path(__file__).resolve()
PROOF_SECONDS = 60


async def prove_shared_lease(queue, issue_db, root):
    queue.ensure_project("Lease fixture", "LAT")
    whole = lease.LEASE_SECONDS
    for case in ("complete", "cancel", "fenced", "busy", "lapsed", "unsafe cleanup"):
        queue.file("LAT", stage="plan", title=case, description=case)
        entered, finish, lost, armed, deliver_loss, cleaned = (asyncio.Event() for _ in range(6))
        beats = asyncio.Queue()

        class ObserveHeartbeat:
            async def heartbeat(self, issue_id, token, _):
                try:
                    receipt = await queue.heartbeat(issue_id, token, whole)
                except (Fenced, QueueTransportError):
                    lost.set()
                    if armed.is_set():
                        await deliver_loss.wait()
                    raise
                beats.put_nowait(receipt)
                return receipt

        async def work():
            return "prepared"

        async def cleanup():
            entered.set()
            await finish.wait()
            cleaned.set()
            if case == "unsafe cleanup":
                raise RuntimeError("synthetic ownership loss")

        with locked_state(root, 1) as state:
            path = state / "journal.json"
            idle = {"infraStreak": 0}
            claimed = await claim_stage(path, queue, stage="plan", agent=LOCAL_AGENT, repo="lattice", slot=1)
            require(claimed is not None, "plan claim missing")
            run, job = claimed
            require(job.issue.title == case and read_journal(path)["run"] == run,
                    "stage helper lost its typed job or durable claim")
            del run["unlaunched"]
            write_journal(path, {**idle, "run": run})
            try:
                await claim_stage(path, queue, stage="answer", agent=LOCAL_AGENT, repo="lattice", slot=1)
            except WorkerLeaseError:
                pass
            else:
                raise AssertionError("a new claim replaced an existing journal run")
            try:
                await recover_stage(path, read_journal(path), queue, stage="answer", agent=LOCAL_AGENT, repo="lattice",
                                    cleanup=lambda *_: cleanup(), release={"kind": "retry", "reason": "fixture"})
            except WorkerLeaseError:
                pass
            else:
                raise AssertionError("answer recovery touched a plan lease")

            if case == "lapsed":
                lease.LEASE_SECONDS = 2  # less than the queue waits for a busy database, so nothing is left of it after one wait
            attempt = asyncio.create_task(
                run_with_lease(ObserveHeartbeat(), run, work=work, cleanup=cleanup, heartbeat_seconds=.02)
            )
            try:
                async with asyncio.timeout(20):
                    await entered.wait()
                    first = await beats.get()
                    if case == "cancel":
                        attempt.cancel()
                        await asyncio.sleep(0)
                        attempt.cancel()
                    during = await beats.get()
                    require(during.claimId == first.claimId and during.leaseExpiresAt > first.leaseExpiresAt,
                            "renewal stopped while cleanup was held")
                    with closing(sqlite3.connect(issue_db, autocommit=True)) as db:
                        stored, = db.execute("SELECT lease_expires_at FROM claims WHERE id = ?",
                                             (run["claimId"],)).fetchone()
                        require(stored >= during.leaseExpiresAt, "cleanup heartbeat was not durable")
                        if case in ("fenced", "unsafe cleanup"):
                            db.execute("UPDATE claims SET state = 'revoked' WHERE id = ?", (run["claimId"],))
                    if case in ("busy", "lapsed"):
                        # Hold the write lock until a renewal gives up on the database's busy timeout.
                        with closing(sqlite3.connect(issue_db, autocommit=True)) as holder:
                            holder.execute("BEGIN IMMEDIATE")
                            armed.set()
                            await lost.wait()
                    if case in ("fenced", "busy", "lapsed", "unsafe cleanup"):
                        await lost.wait()
                    require(not attempt.done() and read_journal(path)["run"] == run,
                            "cleanup released work or discarded the journal early")
            except TimeoutError:
                raise AssertionError(f"{case}: lease proof timed out before the expected fence") from None
            finally:
                finish.set()
                try:
                    if case == "lapsed":
                        # Cleanup returns while the renewal failure is still in flight; only then deliver it.
                        async with asyncio.timeout(5):
                            await cleaned.wait()
                        await asyncio.wait({attempt}, timeout=.2)
                finally:
                    deliver_loss.set()
                expected = {"cancel": asyncio.CancelledError, "fenced": Fenced,
                            "lapsed": QueueBusy, "unsafe cleanup": WorkerCleanupError}
                try:
                    async with asyncio.timeout(5):
                        result = await attempt
                except (asyncio.CancelledError, Fenced, QueueTransportError, WorkerCleanupError) as error:
                    require(case in expected and type(error) is expected[case],
                            f"{case}: incorrect fence or cleanup priority")
                else:
                    require(case in ("complete", "busy") and result == "prepared", f"{case}: unsafe work escaped its fence")
            lease.LEASE_SECONDS = whole
            if case in ("complete", "busy"):
                receipt = await queue.complete(run["issueId"], run["token"], "advanced", "fixture", {}, next_stage="build")
                require(receipt.issue.stage == "build", "confirmed cleanup did not allow plan settlement")
            elif case in ("cancel", "lapsed"):
                await recover_stage(path, read_journal(path), queue, stage="plan", agent=LOCAL_AGENT, repo="lattice",
                                    cleanup=lambda *_: cleanup(), release={"kind": "retry", "reason": "fixture"})
                # Do not let the released plan become the next test's selected job.
                with closing(sqlite3.connect(issue_db, autocommit=True)) as db:
                    db.execute("UPDATE issues SET status = 'backlog' WHERE id = ?", (run["issueId"],))
            with closing(sqlite3.connect(issue_db, autocommit=True)) as db:
                claim_state, = db.execute("SELECT state FROM claims WHERE id = ?", (run["claimId"],)).fetchone()
            expected_state = {"complete": "completed", "busy": "completed", "cancel": "released", "lapsed": "released"}.get(case, "revoked")
            require(claim_state == expected_state, f"{case}: an unsafe settlement changed the real lease")
            write_journal(path, idle)
    print("PASS shared plan lease renews through cleanup, outlives a renewal that met a busy database, fences loss, and retains cancellation or unsafe cleanup")


class Waketime:
    """libc at the sysctl boundary: `kern.waketime` reads `seconds` ago, or zero when None."""

    def __init__(self, seconds):
        self.seconds = seconds

    def sysctlbyname(self, name, value, size, new, new_size):
        require(name == b"kern.waketime", "an unexpected sysctl was read")
        if self.seconds is not None:
            woke = datetime.now(UTC) - timedelta(seconds=self.seconds)
            value._obj.tv_sec, value._obj.tv_usec = int(woke.timestamp()), woke.microsecond
        return 0


def ago(seconds):
    return iso_timestamp(datetime.now(UTC) - timedelta(seconds=seconds))


async def prove_sleep(queue, other, issue_db, root):
    """A lease counts only awake time: after a sleep past it, a write by another connection keeps the claim."""
    # case: (sysctl, claimed seconds ago, lease expired seconds ago, revoked while asleep, claim survives)
    cases = {
        "woke after a long sleep": (Waketime(5), 900, 600, False, True),
        "two sleeps with no write between": (Waketime(5), 2000, 1700, False, True),
        "dead worker awake a full lease": (Waketime(301), 2000, 1700, False, False),
        "revoked during the sleep": (Waketime(5), 900, 600, True, False),
        "no waketime sysctl": (SimpleNamespace(), 900, 600, False, False),
        "zero waketime": (Waketime(None), 900, 600, False, False),
        "claimed after the wake": (Waketime(200), 100, 50, False, False),
    }
    for case, (libc, claimed, expired, revoked, survives) in cases.items():
        queue.file("LAT", stage="plan", title=case, description=case)
        with locked_state(root, 1) as state:
            path = state / "journal.json"
            claimed_job = await claim_stage(path, queue, stage="plan", agent=LOCAL_AGENT, repo="lattice", slot=1)
            require(claimed_job is not None and claimed_job[1].issue.title == case, f"{case}: claim missing")
            run, _ = claimed_job
            with closing(sqlite3.connect(issue_db, autocommit=True)) as db:
                db.execute("UPDATE claims SET claimed_at = ?, lease_expires_at = ?, state = ? WHERE id = ?",
                           (ago(claimed), ago(expired), "revoked" if revoked else "active", run["claimId"]))
            wake._LIBC = libc
            with closing(open_db(issue_db)) as db:
                transcript = read_transcript(Context(db, lambda: datetime.now(UTC), "owner"), run["issueId"], run["claimId"])
            require(transcript["live"] == survives, f"{case}: before any write the transcript reads live {transcript['live']}")
            other.file("LAT", stage="plan", title=f"{case}: the API writes first", description="-", status="backlog")
            with closing(sqlite3.connect(issue_db, autocommit=True)) as db:
                claim_state, expiry = db.execute("SELECT state, lease_expires_at FROM claims WHERE id = ?",
                                                 (run["claimId"],)).fetchone()
            require((claim_state == "active") == survives,
                    f"{case}: the other connection's write left the claim {claim_state} ({expiry})")

            async def work():
                return "prepared"

            async def no_cleanup():
                return None

            try:
                result = await run_with_lease(queue, run, work=work, cleanup=no_cleanup, heartbeat_seconds=.02)
            except Fenced:
                require(not survives, f"{case}: the renewal after the wake was fenced")
                with closing(sqlite3.connect(issue_db, autocommit=True)) as db:
                    db.execute("UPDATE issues SET status = 'backlog' WHERE id = ?", (run["issueId"],))
            else:
                require(survives and result == "prepared", f"{case}: a lost claim ran its work")
                receipt = await queue.complete(run["issueId"], run["token"], "advanced", "fixture", {}, next_stage="build")
                require(receipt.issue.stage == "build", f"{case}: the kept claim did not settle")
                with closing(sqlite3.connect(issue_db, autocommit=True)) as db:
                    ended, = db.execute("SELECT state FROM claims WHERE id = ?", (run["claimId"],)).fetchone()
                require(ended == "completed", f"{case}: the run did not complete on its own claim")
            write_journal(path, {"infraStreak": 0})
    print("PASS a lease counts only awake time: a slept claim renews and completes; dead, revoked and later claims do not")


def installed(scratch):
    require(Path(lease.__file__).is_relative_to(sys.prefix), "worker did not import from installed wheel")
    root = scratch / "slot"
    root.mkdir(mode=0o700)
    issue = scratch / "issue.sqlite"
    queue = LocalQueue(issue, DispatchConfig(ONE_SLOT_EACH, {"LAT": "lattice"}, "lattice"), QueueScope(LOCAL_AGENT, "lattice"))
    asyncio.run(prove_shared_lease(queue, issue, root))
    other = LocalQueue(issue, DispatchConfig(ONE_SLOT_EACH, {"LAT": "lattice"}, "lattice"), QueueScope(LOCAL_AGENT, "lattice"))
    asyncio.run(prove_sleep(queue, other, issue, root))


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--installed":
        installed(Path(sys.argv[2]))
    else:
        uv = shutil.which("uv")
        require(uv is not None, "uv is required to build the wheel proof")
        with TemporaryDirectory(prefix="lattice-lease-") as directory:
            scratch = Path(directory)
            python = install_wheel(uv, scratch)
            env = {"PATH": os.defpath, "HOME": directory, "TMPDIR": directory}
            # A renewal that never returns blocks run_with_lease's shielded cleanup, so bound the whole proof.
            try:
                subprocess.run([python, "-B", SCRIPT, "--installed", scratch], cwd=scratch, env=env, check=True,
                               timeout=PROOF_SECONDS)
            except subprocess.TimeoutExpired:
                raise AssertionError(f"lease proof timed out after {PROOF_SECONDS}s: a heartbeat or cleanup never returned") from None
