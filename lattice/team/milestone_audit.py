"""The milestone audit: right after a published root parent's verify settles done, one read-only audit session over the
finished ask, the same one the `audit` command runs. The controller files every finding whose evidence checks out at
backlog, never at todo, and refuses the rest."""

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from lattice.cli.printable import printable_line
from lattice.dispatch.budget import over
from lattice.dispatch.worker import Worker
from lattice.runner.rundir import RunDirError
from lattice.runner.session import Controller
from lattice.state.errors import DomainError
from lattice.stages.readonly import ReadOnlySession
from lattice.worker.oracle import OracleProtocolError
from lattice.worker.oracle_process import OracleCleanupError, OracleProcessError
from lattice.worker.journal import pause_on_file
from lattice.worker.processes import ProcessError
from lattice.worker.wire import WorkerQueueError

from .audit import AuditRefused, audit

if TYPE_CHECKING:
    from lattice.localqueue.queue import LocalQueue


@dataclass(frozen=True, slots=True)
class MilestoneAudit:
    session: ReadOnlySession | None  # none, with no clone, unless the project has exactly one member that can deliver, to a base branch: the audit reads one repo there, so it is skipped
    controller: Controller
    clone: Path | None
    project: str

    async def _held(self, queue: "LocalQueue", run: Mapping[str, Any]) -> str | None:
        """Why the ask may not spend a session now (the rule of the dispatcher's own check), else None."""
        budget = queue.ask_token_budget
        if budget is None:
            return None
        spend, answered = await queue.ask_spend(run["issueId"])
        return f"over budget: spent {spend} of {budget * (1 + answered)}" if over(spend, budget, answered) else None

    async def run(self, state: Path, slot: int, worker: Worker, queue: "LocalQueue", run: Mapping[str, Any]) -> list[str] | None:
        """The worker's lines for the audit of `run`, the claim of a parent's verify that just settled done on `slot`, whose
        state directory `state` the session runs with; None for a nested parent, which is no event. No session starts while
        the `worker` is pausing or no longer admitting (a peer slot met a usage limit or failed), as read once, before the audit prepares. A failure of the session, a provider usage limit too, is a line; a cleanup failure
        and the queue's errors propagate (a refusal of the domain as a queue error)."""
        try:
            return await self._event(state, slot, worker, queue, run)
        except DomainError as error:  # a project deleted under the audit: a queue error, as any other, not usage text
            raise WorkerQueueError(str(error)) from error

    async def _event(self, state: Path, slot: int, worker: Worker, queue: "LocalQueue", run: Mapping[str, Any]) -> list[str] | None:
        issue = await asyncio.to_thread(queue.show, run["identifier"])
        if issue["parentId"] is not None:
            return None
        name = issue["identifier"]
        if self.session is None or self.clone is None:
            return [f"audit {name} skipped: project {self.project} has several members or delivers to a branch of each ask, which the audit cannot read"]
        if (held := await self._held(queue, run)) is not None:
            return [printable_line(f"audit {name} skipped: {held}")]
        if (paused := pause_on_file(worker.journal)) is not None:
            return [f"audit {name} skipped: {paused}"]
        if not worker.admitting:
            return [f"audit {name} skipped: worker not admitting"]
        try:
            lines = [line async for line in audit(self.session, state, slot, queue, project=self.project, issue=issue,
                                                  controller=self.controller, clone=self.clone)]
        except AuditRefused:
            return [f"audit {name} malformed"]
        except OracleCleanupError:  # the worker's own stop: before its superclass
            raise
        except (OracleProtocolError, OracleProcessError, RunDirError, ProcessError) as error:
            return [f"audit {name} failed: {type(error).__name__}"]
        if not lines:
            return [f"audit {name} no findings"]
        return [f"audit {name} filed {sum(line.startswith('filed ') for line in lines)} of {len(lines)}", *lines]
