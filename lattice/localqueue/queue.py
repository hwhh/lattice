"""The queue calls the lease code makes, run in process on the state functions."""

import asyncio
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
import sqlite3
from types import MappingProxyType
from typing import Any, Literal

from lattice.domain.graph import RESOLVED_STATUSES, Status
from lattice.domain.scrub import scrub_all
from lattice.domain.timeline import ScopePolicy, parse_execution_settings, resolve_policy
from lattice.state.assignments import Landed, LeafAssignment, NativeCompletion, for_stage, landed_members
from lattice.state.attachments import pictures_for
from lattice.state.board import history_by_issue, parked_at, paused_stages, result_object
from lattice.state.budget import AskSpend, ask_spend
from lattice.state.comments import (
    add_comment, apply_triage, backlog_due_for_pm, changeable, claim_backlog_for_pm, count_reply_try, list_comments, notify_backlog_overlap,
    owed_message, refusal, reply_history, reply_to_message,
)
from lattice.state.database import open_db
from lattice.state.discovery import repair_of
from lattice.state.dispatcher import dispatcher_status, record_dispatcher_status
from lattice.state.dropped import dropped_dependents
from lattice.state.completion_inputs import completion_input
from lattice.state.entries import assemble_brief, record_entry
from lattice.state.entry_inputs import entry_input, role_kinds
from lattice.state.errors import DomainError
from lattice.state.executors import list_executors, set_executor_tier
from lattice.state.continuation import stage_answers
from lattice.state.issue_runs import list_runs
from lattice.state.landing import begin_landing
from lattice.state.planner import send_to_planner
from lattice.state.issues import CreateIssueInput, create_issue
from lattice.state.decisions import decision_summary
from lattice.state.park import answer_current_park, dismiss_current_park, park_kind, requeue_cleared
from lattice.state.projects import ProjectInput, create_project, get_project, update_project
from lattice.state.queue import DispatchConfig, QueueScope, claim_next, heartbeat, prerequisite_of
from lattice.state.queue_inputs import claim_input, heartbeat_input
from lattice.state.release_inputs import release_input
from lattice.state.rows import closing_reply, get_issue, get_issues_by_id, load_graph
from lattice.state.settlement import complete_stage_job, release_stage_job, settlement_receipt
from lattice.state.telemetry import record_telemetry, telemetry_input
from lattice.state.trace import get_trace
from lattice.state.try_again import try_again
from lattice.state.ownership import OWNED
from lattice.state.shared import shared
from lattice.state.workflow import Actor, Context, closing_verdict, write
from lattice.worker import wire
from lattice.worker.dispatcher_models import DispatcherReport
from lattice.worker.queue_models import (
    ClaimResponse, HeartbeatResponse, IssueStage, SettlementResponse, Stage,
)

LOCAL_AGENT = "local"
ONE_SLOT_EACH = MappingProxyType(dict.fromkeys(("plan", "build", "verify", "merge", "answer"), 1))


def capacity_for(slots: int) -> Mapping[str, int]:
    """Merge stays one at a time; every other stage takes one claim per slot."""
    return MappingProxyType({**dict.fromkeys(ONE_SLOT_EACH, slots), "merge": 1})


def _failure(error: DomainError, refusable: bool) -> wire.WorkerQueueError:
    """The queue error for the status the state function refused with, holding its message."""
    if error.status != 409:
        return wire.HttpStatusError(error.status, str(error))
    return wire.conflict_error({"error": {"code": error.code, "message": str(error)}}, refusable)


def _checked[T](check: Callable[[Any], T], body: Any, *, refusable: bool = False) -> T:
    """Run this body's validator; a refusal is the queue's HTTP-status error for a 400.

    Its cause is the state error, which names the refused field.
    """
    try:
        return check(body)
    except DomainError as error:
        raise _failure(error, refusable) from error


def _rename_project(ctx: Context, key: str, name: str) -> None:
    if get_project(ctx.db, key)["name"] != name:
        update_project(ctx, key, {"name": name})


class LocalQueue:
    """Each call checks its body, then opens, uses and closes the database."""

    def __init__(
        self, database: Path, config: DispatchConfig, scope: QueueScope, ask_token_budget: int | None = None, *,
        members: Mapping[str, str] | None = None,
    ):
        """`members` maps each deliverable member's key to its origin in a project of several."""
        self.members = members
        self._database, self._config, self._scope = database, config, scope
        self.ask_token_budget = ask_token_budget

    def _connect(self) -> sqlite3.Connection:
        try:
            return open_db(self._database)
        except ValueError as error:  # a schema newer than this build supports
            raise wire.QueueTransportError(str(error)) from None

    def _run[T](self, action: Callable[[Context], T], actor: Actor = "dispatcher") -> T:
        try:
            with closing(self._connect()) as db:
                return action(Context(db, lambda: datetime.now(UTC), actor))
        except sqlite3.OperationalError as error:
            if getattr(error, "sqlite_errorcode", None) != sqlite3.SQLITE_BUSY:
                raise
            raise wire.QueueBusy("local queue database is busy") from None

    async def _call[T](self, action: Callable[[Context], T], *, refusable: bool = False) -> T:
        try:
            return await asyncio.to_thread(self._run, action)  # ty: ignore[invalid-explicit-return]
        except DomainError as error:
            raise _failure(error, refusable) from error

    def _authorize(self, agent: str, repo: str | None) -> QueueScope:
        if agent != self._scope.agent or (repo or self._config.default_repo) != self._scope.repo:
            raise wire.HttpStatusError(403)
        return self._scope

    async def claim(
        self, stage: Stage, agent: str, lease_seconds: int, request_id: str, *,
        project_id: str | None = None, repo: str | None = None, over: Collection[str] = (),
    ) -> ClaimResponse:
        body = {"stage": stage, "agent": agent, "leaseSeconds": lease_seconds, "requestId": request_id}
        if project_id is not None:
            body["projectId"] = project_id
        if repo is not None:
            body["repo"] = repo
        fields = _checked(claim_input, body)
        scope = self._authorize(fields["agent"], fields.get("repo"))
        return ClaimResponse.model_validate(await self._call(lambda ctx: claim_next(
            ctx, self._config, scope, stage=fields["stage"], project_id=fields.get("projectId"),
            lease_seconds=fields.get("leaseSeconds"), request_id=fields.get("requestId"), budget=self.ask_token_budget, over=over,
        )))

    async def heartbeat(self, issue_id: str, token: str, lease_seconds: int) -> HeartbeatResponse:
        fields = _checked(heartbeat_input, {"token": token, "leaseSeconds": lease_seconds})
        return HeartbeatResponse.model_validate(await self._call(lambda ctx: heartbeat(
            ctx, self._config, self._scope, issue_id, token, fields["leaseSeconds"],
        )))

    async def begin_landing(self, issue_id: str, token: str) -> bool:
        """`lattice.state.landing.begin_landing`: True when the claim is marked landing, False for not yet; a claim no longer live is fenced."""
        return await self._call(lambda ctx: begin_landing(ctx, self._config, self._scope, issue_id, token))

    async def complete(
        self, issue_id: str, token: str, outcome: Literal["advanced", "done"], reason: str, result: Any, *,
        next_stage: IssueStage | None = None, publication: Mapping[str, Any] | None = None,
        native: NativeCompletion | None = None,
    ) -> SettlementResponse:
        body = scrub_all(dict(publication or {}))
        body.update(token=token, outcome=outcome, reason=scrub_all(reason), result=scrub_all(result))
        if next_stage is None:
            body.pop("nextStage", None)
        else:
            body["nextStage"] = next_stage
        request = _checked(completion_input, body, refusable=True)
        return SettlementResponse.model_validate(settlement_receipt(await self._call(lambda ctx: complete_stage_job(
            ctx, issue_id, request, machine=(self._config, self._scope), native=native,
        ), refusable=True)))

    async def release(self, issue_id: str, token: str, body: Mapping[str, Any]) -> SettlementResponse:
        request = _checked(release_input, {**scrub_all(body), "token": token}, refusable=True)
        return SettlementResponse.model_validate(settlement_receipt(await self._call(lambda ctx: release_stage_job(
            ctx, issue_id, request, machine=(self._config, self._scope),
        ), refusable=True)))

    async def telemetry(self, issue_id: str, token: str, batch: Mapping[str, Any]) -> None:
        """Store spans on the live claim. Every span name here is the worker's own."""
        spans = _checked(lambda body: telemetry_input(body), {**batch, "token": token})
        await self._call(lambda ctx: record_telemetry(ctx, self._config, self._scope, issue_id, spans))

    async def runs(self, issue: str) -> list[dict]:
        """The issue's run history for the failure ladder, leases not refreshed."""
        return await self._call(lambda ctx: list_runs(ctx, issue, refresh_leases=False))

    async def building(self, issue_id: str) -> bool:
        """Whether the issue is open and stands at stage build, whatever project it is in."""
        issue = (await self._call(lambda ctx: get_issues_by_id(ctx.db, [issue_id]))).get(issue_id)
        return issue is not None and issue["stage"] == "build" and issue["status"] not in RESOLVED_STATUSES

    async def assignment(self, issue: str, stage: str, runs: Sequence[Mapping[str, Any]]) -> LeafAssignment | None:
        if stage not in ("build", "verify", "merge"):
            return None
        projects = [key for key, repo in self._config.repos.items() if repo == self._scope.repo]
        return await self._call(lambda ctx: for_stage(ctx.db, issue, projects, stage, runs))

    async def landed(self, issue: str) -> tuple[Landed, ...]:
        return await self._call(lambda ctx: landed_members(ctx.db, issue))

    async def repair_of(self, issue: str) -> str | None:
        """The title of the issue whose failed live check filed this issue, or an ancestor of it, as its repair; else None."""
        return await self._call(lambda ctx: repair_of(ctx.db, issue))

    async def ask_usage(self, issue: str) -> AskSpend:
        return await self._call(lambda ctx: ask_spend(ctx.db, get_issue(ctx.db, issue)["id"]))

    async def ask_spend(self, issue: str) -> tuple[int, int]:
        """Tokens spent (excluding cache reads) and the number of answered over-budget parks."""
        usage = await self.ask_usage(issue)
        return usage.tokens, usage.answered

    async def pictures(self, issue_ids: Sequence[str]) -> tuple[tuple[str, bytes], ...]:
        """The stored type and bytes of the issues' pictures, in the order the issues are given."""
        return await self._call(lambda ctx: pictures_for(ctx, issue_ids))

    async def write_entry(self, issue_id: str, token: str, entry: Mapping[str, Any]) -> dict:
        """Store a context entry from the live claim on the issue."""
        fields = _checked(entry_input, scrub_all(entry))
        return await self._call(lambda ctx: record_entry(ctx, self._config, self._scope, issue_id, token, fields))

    async def brief(self, issue: str, role: str) -> list[dict]:
        """The context entries the role reads for the issue, then what the other parts of its ask have learned. A checker gets no project note
        from the ask it checks."""
        kinds = _checked(role_kinds, role)
        return await self._call(lambda ctx: [*assemble_brief(ctx, issue, kinds, apart=role == "verifier"), *shared(ctx, issue, role)])

    async def shared(self, issue: str, role: str) -> list[dict]:
        """What the other parts of the issue's ask have learned, of the kinds the role reads."""
        return await self._call(lambda ctx: shared(ctx, issue, role))

    def report(self, report: DispatcherReport) -> None:
        """Record that the worker is alive: the dispatcher status every other view reads."""
        self._run(lambda ctx: record_dispatcher_status(ctx, self._config, self._scope, report))

    def worker_status(self) -> dict:
        return self._run(lambda ctx: dispatcher_status(ctx, agent=LOCAL_AGENT))

    def ensure_project(self, name: str, key: str, *, rename: bool = False) -> bool:
        """Create the project for the command line unless it exists; True when this call created it. State errors propagate as they are.

        The key is the identity: an existing project holding the key is the profile's project, whatever its name. With `rename`
        it is named `name` in place, keeping its id, and left untouched when it already has that name.
        """
        fields: ProjectInput = {"name": name, "key": key}
        created = True
        try:
            self._run(lambda ctx: create_project(ctx, fields), "owner")
        except DomainError as error:
            if error.code != "key_taken":
                raise
            created = False
        if rename:
            self._run(lambda ctx: _rename_project(ctx, key, name), "owner")
        return created

    def file(self, project: str, *, stage: Stage, title: str, description: str, status: Status = "todo") -> str:
        """File an issue for the command line and return its identifier. A `backlog` issue waits for the owner to move it
        to todo. State errors propagate as they are."""
        fields: CreateIssueInput = {
            "projectId": project, "title": scrub_all(title), "description": scrub_all(description), "stage": stage, "status": status,
        }
        return self._run(lambda ctx: create_issue(ctx, fields), "owner")["identifier"]

    def show(self, identifier: str) -> dict:
        return self._run(lambda ctx: get_issue(ctx.db, identifier))

    def prerequisite_of(self, identifier: str) -> dict | None:
        """The whole ask this issue was filed to serve, as a prerequisite or the repair of a failed live check (`{id, identifier}`), None when it serves its own."""
        def read(ctx: Context) -> dict | None:
            graph, _ = load_graph(ctx.db)
            ask = prerequisite_of(ctx.db, graph, get_issue(ctx.db, identifier)["id"])
            return None if ask is None else {"id": ask, "identifier": graph.label(ask)}
        return self._run(read)

    def closure(self, identifier: str) -> str | None:
        """The reply Lattice closed the ask with (its latest system closure comment), None when Lattice did not close it."""
        return self._run(lambda ctx: closing_reply(ctx.db, get_issue(ctx.db, identifier)["id"]))

    def try_again(self, identifier: str, text: str) -> str:
        """Try a failed or stopped ask again, for the command line: the identifier of the ask filed, or of the open one an identical
        retry filed. State errors propagate as they are."""
        return self._run(lambda ctx: try_again(ctx, identifier, text), "owner")["identifier"]

    def answer(self, identifier: str, text: str) -> dict | None:
        """Answer the issue's park with one text, given to every question, for the command line, and requeue it: the issue's
        identifier, status and stage as the answer left them when it requeued it, None for a replay. State errors propagate as
        they are."""
        return self._run(lambda ctx: answer_current_park(ctx, identifier, text), "owner")

    def redirect(self, identifier: str, text: str) -> dict:
        """Answer the issue's current park with the owner's direction and send it back to planning, for the command line, and
        stop an open leaf that is not parked by revoking its claim; the issue as it left it. State errors propagate as they are."""
        return self._run(lambda ctx: send_to_planner(ctx, identifier, None, text), "owner")

    def dismiss(self, identifier: str) -> str:
        """Cancel the issue while it is parked, for the command line: its identifier. State errors propagate as they are."""
        return self._run(lambda ctx: dismiss_current_park(ctx, identifier), "owner")

    def decisions(self) -> list[dict]:
        """The open parks and the parks Lattice's own decision answered, most pressing first."""
        return self._run(decision_summary)

    def requeue_cleared(self, identifier: str, claim_id: str) -> bool:
        """Return a parked issue to Todo, unanswered, only while it is parked under that claim and unanswered; False otherwise."""
        return self._run(lambda ctx: requeue_cleared(ctx, identifier, claim_id))

    def parents(self) -> dict[str, str | None]:
        """Every issue, done or not, with the identifier of its parent."""
        def read(ctx: Context) -> dict[str, str | None]:
            _, rows = load_graph(ctx.db)
            name = {id_: f'{row["project_key"]}-{row["number"]}' for id_, row in rows.items()}
            return {name[id_]: name.get(row["parent_id"]) for id_, row in rows.items()}
        return self._run(read)

    def owners(self) -> dict[str, str | None]:
        """Like `parents`, and a failed live check's repair with the issue that check judged: the work that belongs to an ask."""
        def read(ctx: Context) -> dict[str, str | None]:
            owned = dict(ctx.db.execute(f"WITH {OWNED} SELECT id, parent_id FROM owned"))
            name = {id_: f'{row["project_key"]}-{row["number"]}' for id_, row in load_graph(ctx.db)[1].items()}
            return {name[id_]: name.get(owned[id_]) for id_ in name}
        return self._run(read)

    def done_count(self) -> int:
        """The issues in the root that are done."""
        return self._run(lambda ctx: sum(row["status"] == "done" for row in load_graph(ctx.db)[1].values()))

    def executors(self) -> list[dict]:
        return self._run(lambda ctx: list_executors(ctx.db))

    def switch_provider(self, name: str, enabled: bool) -> None:
        """Turn a provider on or off for the command line, as Settings -> Models does."""
        self._run(lambda ctx: write(ctx, lambda tx: set_executor_tier(tx, name, None, None, None, enabled)), "owner")

    def paused_stages(self) -> set[str]:
        return self._run(lambda ctx: paused_stages(ctx.db))

    def is_paused(self, identifier: str) -> bool:
        """Whether the issue's ask is paused, so nothing of it is claimed."""
        def read(ctx: Context) -> bool:
            graph, _ = load_graph(ctx.db)
            return graph.readiness(get_issue(ctx.db, identifier)["id"]).state == "paused"
        return self._run(read)

    def still_open(self, ids: Collection[str]) -> set[str]:
        """Which of these ids are issues neither done nor canceled."""
        return self._run(lambda ctx: {id_ for id_, issue in get_issues_by_id(ctx.db, list(ids)).items() if issue["status"] not in RESOLVED_STATUSES})

    def open_issues(self) -> list[dict]:
        """Every issue not done or canceled, by project, then number, with the run that parked it when it is parked, `paused` when
        its ask is paused, and
        `waiting` when it is open work that cannot be claimed until another issue resolves (a parent on its children, a block on
        its dependency), with `waitingOn`: the identifiers of the open dependencies, empty for a parent waiting on its children; and
        `held` for a parent that would close cancelled now, why it cannot."""
        def read(ctx: Context) -> list[dict]:
            graph, rows = load_graph(ctx.db)
            name = {id_: f'{row["project_key"]}-{row["number"]}' for id_, row in rows.items()}
            open_ids = [id_ for id_, row in rows.items() if row["status"] not in RESOLVED_STATUSES]
            histories = history_by_issue(ctx.db, open_ids)
            issues = []
            for id_ in open_ids:
                row, latest = rows[id_], next(iter(histories.get(id_, ())), None)
                issue = {"identifier": name[id_], "title": row["title"], "status": row["status"], "stage": row["stage"]}
                if parked_at(row, latest):
                    kind = park_kind(latest["code"])  # ty: ignore[not-subscriptable]
                    issue["park"] = {"claimId": latest["id"], "code": latest["code"], "endReason": latest["end_reason"], "result": result_object(latest["result"]),  # ty: ignore[not-subscriptable]
                                     "class": kind.cls, "remedy": kind.remedy}
                readiness = graph.readiness(id_)
                if readiness.state == "paused":
                    issue["paused"] = True
                if readiness.state in ("blocked", "waiting_on_children"):
                    issue["waiting"] = True
                    issue["waitingOn"] = [name[blocker] for blocker in readiness.blocker_ids]
                if closing_verdict(graph, rows, id_) == "canceled":
                    issue["held"] = dropped_dependents(ctx.db, graph, [id_]).stuck  # what keeps a cancelled block open
                issues.append(issue)
            return issues
        return self._run(read)

    def structure(self, identifier: str) -> dict:
        """In one read, the identifier of the issue's `parent` (None for a root), the identifiers it `needs`, and its `leaves`: its
        children, each with its title, status, stage and what it `needs`, ordered so a leaf follows every sibling it depends on,
        through any issue (ties by number)."""
        def read(ctx: Context) -> dict:
            graph, rows = load_graph(ctx.db)
            name = {id_: f'{row["project_key"]}-{row["number"]}' for id_, row in rows.items()}
            issue_id = get_issue(ctx.db, identifier)["id"]

            def upstream(id_: str) -> set[str]:
                seen: set[str] = set()
                stack = list(graph.waits_on(id_))
                while stack:
                    if (at := stack.pop()) not in seen:
                        seen.add(at)
                        stack.extend(graph.waits_on(at))
                return seen

            pending = list(graph.children(issue_id))
            after = {id_: upstream(id_) for id_ in pending}
            ordered: list[str] = []
            while pending:
                at = next((id_ for id_ in pending if not after[id_] & set(pending)), pending[0])
                pending.remove(at)
                ordered.append(at)
            leaves = [{"identifier": name[id_], "title": rows[id_]["title"], "status": rows[id_]["status"], "stage": rows[id_]["stage"],
                       "needs": [name[blocker] for blocker in graph.blockers(id_)]} for id_ in ordered]
            return {"parent": name.get(rows[issue_id]["parent_id"]), "needs": [name[blocker] for blocker in graph.blockers(issue_id)], "leaves": leaves}
        return self._run(read)

    def comment(
        self, identifier: str, body: str, *, author_role: str = "owner", author: str = "owner",
        kind: str = "comment", notify_pm: bool = True,
    ) -> dict:
        actor: Actor = "owner" if author_role == "owner" else "dispatcher"
        return self._run(
            lambda ctx: add_comment(ctx, identifier, author_role=author_role, author=author, body=body, kind=kind,
                                    notify_pm=notify_pm),
            actor,
        )

    def comments(self, identifier: str) -> list[dict]:
        return self._run(lambda ctx: list_comments(ctx.db, identifier))

    def trace(self, identifier: str) -> dict:
        """What the issue's page shows of its progress, leases not refreshed."""
        return self._run(lambda ctx: get_trace(ctx, identifier, refresh_leases=False))

    def reply_context(self, issue_id: str, message_id: str) -> tuple[list[dict], list[dict]]:
        return self._run(lambda ctx: (stage_answers(ctx, issue_id) or [], reply_history(ctx, issue_id, message_id)))

    def owed_message(self, projects: Collection[str]) -> dict | None:
        return self._run(lambda ctx: owed_message(ctx.db, projects))

    def count_reply_try(self, message_id: str, by: Literal[1, -1]) -> None:
        self._run(lambda ctx: count_reply_try(ctx, message_id, by))

    def changeable(self, identifier: str) -> dict[str, list[str]]:
        """The work a reply on this ask may offer to change, each with the asks that contain it."""
        return self._run(lambda ctx: changeable(ctx, identifier))

    def refusal(self, issue_id: str, part: str) -> str:
        return self._run(lambda ctx: refusal(ctx, issue_id, part))

    def reply(
        self, message_id: str, body: str, *, author_role: str, part: str | None = None, answer_id: str | None = None,
        admitted: Callable[[], bool] | None = None,
    ) -> dict | None:
        return self._run(lambda ctx: reply_to_message(ctx, message_id, body, author_role=author_role, part=part, answer_id=answer_id, admitted=admitted))

    def backlog_due(self, project: str | None = None, limit: int = 8) -> list[dict]:
        return self._run(lambda ctx: backlog_due_for_pm(ctx.db, ctx.now(), project_key=project, limit=limit))

    def claim_backlog_due(self, project: str | None = None, limit: int = 8, backoff_hours: float = 6.0) -> list[dict]:
        return self._run(
            lambda ctx: claim_backlog_for_pm(ctx, project_key=project, limit=limit, backoff_hours=backoff_hours),
        )

    def triage(
        self, identifier: str, action: Literal["promote", "comment", "defer", "close"], reason: str, *,
        author: str = "pm", author_role: str = "pm", priority: int | None = None,
        resolution: str | None = None, defer_hours: float = 24.0, expected_updated_at: str | None = None,
    ) -> dict:
        actor: Actor = "owner" if author_role == "owner" else "dispatcher"
        return self._run(
            lambda ctx: apply_triage(
                ctx, identifier, action=action, reason=reason, author=author, author_role=author_role,
                priority=priority, resolution=resolution, defer_hours=defer_hours,
                expected_updated_at=expected_updated_at,
            ),
            actor,
        )

    def notify_overlap(
        self, project: str, changed_paths: Sequence[str], merge_label: str, *, merge_key: str | None = None,
    ) -> list[str]:
        return self._run(
            lambda ctx: notify_backlog_overlap(ctx, project, changed_paths, merge_label, merge_key=merge_key),
        )

    async def scope_policy(self, issue_id: str) -> ScopePolicy:
        def read(ctx: Context) -> ScopePolicy:
            rows = ctx.db.execute(
                """WITH RECURSIVE anc(id, parent_id, project_id, settings, ord) AS (
                       SELECT id, parent_id, project_id, execution_settings, 0 FROM issues WHERE id = ?
                       UNION ALL
                       SELECT i.id, i.parent_id, i.project_id, i.execution_settings, anc.ord + 1
                       FROM issues i JOIN anc ON i.id = anc.parent_id WHERE anc.ord < 10
                   )
                   SELECT anc.settings, p.execution_settings
                   FROM anc JOIN projects p ON p.id = anc.project_id ORDER BY anc.ord ASC""",
                (issue_id,),
            ).fetchall()
            if not rows:
                return ScopePolicy()
            issue_override = next((r[0] for r in rows if parse_execution_settings(r[0])), None)
            return resolve_policy(issue_override, rows[0][1])
        return await self._call(read)
