"""Prove the shared stage lease through LocalQueue over a real SQLite issue database, from an installed wheel."""

import asyncio
from contextlib import closing
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

from http_oracle import require
from support.project_http import install_wheel

from lattice.localqueue.queue import LOCAL_AGENT, ONE_SLOT_EACH, LocalQueue
from lattice.state.queue import DispatchConfig, QueueScope
from lattice.worker import lease
from lattice.worker.control import locked_state
from lattice.worker.journal import read_journal, write_journal
from lattice.worker.lease import WorkerCleanupError, WorkerLeaseError, claim_stage, recover_stage, run_with_lease
from lattice.worker.wire import Fenced, QueueBusy, QueueTransportError

SCRIPT = Path(__file__).resolve()
PROOF_SECONDS = 60


async def prove_shared_lease(queue, issue_db, root):
    queue.ensure_project("Lease fixture", "LAT")
    for case in ("complete", "cancel", "fenced", "unavailable", "unsafe cleanup"):
        queue.file("LAT", stage="plan", title=case, description=case)
        entered, finish, lost, armed, deliver_loss, cleaned = (asyncio.Event() for _ in range(6))
        beats = asyncio.Queue()

        class ObserveHeartbeat:
            async def heartbeat(self, *args):
                try:
                    receipt = await queue.heartbeat(*args)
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
                    if case == "unavailable":
                        # Hold the write lock until the renewal gives up on the database's busy timeout.
                        with closing(sqlite3.connect(issue_db, autocommit=True)) as holder:
                            holder.execute("BEGIN IMMEDIATE")
                            armed.set()
                            await lost.wait()
                    if case in ("fenced", "unavailable", "unsafe cleanup"):
                        await lost.wait()
                    require(not attempt.done() and read_journal(path)["run"] == run,
                            "cleanup released work or discarded the journal early")
            except TimeoutError:
                raise AssertionError(f"{case}: lease proof timed out before the expected fence") from None
            finally:
                finish.set()
                try:
                    if case == "unavailable":
                        # Cleanup returns while the renewal failure is still in flight; only then deliver it.
                        async with asyncio.timeout(5):
                            await cleaned.wait()
                        await asyncio.wait({attempt}, timeout=.2)
                finally:
                    deliver_loss.set()
                expected = {"cancel": asyncio.CancelledError, "fenced": Fenced,
                            "unavailable": QueueBusy, "unsafe cleanup": WorkerCleanupError}
                try:
                    async with asyncio.timeout(5):
                        result = await attempt
                except (asyncio.CancelledError, Fenced, QueueTransportError, WorkerCleanupError) as error:
                    require(case in expected and type(error) is expected[case],
                            f"{case}: incorrect fence or cleanup priority")
                else:
                    require(case == "complete" and result == "prepared", f"{case}: unsafe work escaped its fence")
            if case == "complete":
                receipt = await queue.complete(run["issueId"], run["token"], "advanced", "fixture", {}, next_stage="build")
                require(receipt.issue.stage == "build", "confirmed cleanup did not allow plan settlement")
            elif case in ("cancel", "unavailable"):
                await recover_stage(path, read_journal(path), queue, stage="plan", agent=LOCAL_AGENT, repo="lattice",
                                    cleanup=lambda *_: cleanup(), release={"kind": "retry", "reason": "fixture"})
                # Do not let the released plan become the next test's selected job.
                with closing(sqlite3.connect(issue_db, autocommit=True)) as db:
                    db.execute("UPDATE issues SET status = 'backlog' WHERE id = ?", (run["issueId"],))
            with closing(sqlite3.connect(issue_db, autocommit=True)) as db:
                claim_state, = db.execute("SELECT state FROM claims WHERE id = ?", (run["claimId"],)).fetchone()
            expected_state = {"complete": "completed", "cancel": "released", "unavailable": "released"}.get(case, "revoked")
            require(claim_state == expected_state, f"{case}: an unsafe settlement changed the real lease")
            write_journal(path, idle)
    print("PASS shared plan lease renews through cleanup, fences loss, and retains cancellation or unsafe cleanup")


def installed(scratch):
    require(Path(lease.__file__).is_relative_to(sys.prefix), "worker did not import from installed wheel")
    root = scratch / "slot"
    root.mkdir(mode=0o700)
    issue = scratch / "issue.sqlite"
    queue = LocalQueue(issue, DispatchConfig(ONE_SLOT_EACH, {"LAT": "lattice"}, "lattice"), QueueScope(LOCAL_AGENT, "lattice"))
    asyncio.run(prove_shared_lease(queue, issue, root))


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
