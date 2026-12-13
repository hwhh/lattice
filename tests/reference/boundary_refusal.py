"""Prove boundaries name the offending field, echo no value and write nothing, through the real entry points."""

import asyncio
from contextlib import closing
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from urllib.parse import unquote

from http_oracle import OracleFailure, require
from support.claims import snapshot

from lattice.api.app import create_app
from lattice.api.http import MAX_BODY_BYTES
from lattice.auth.github import GitHubOAuth
from lattice.auth.routes import SESSION_COOKIE
from lattice.auth.store import AuthStore
from lattice.localqueue.queue import LOCAL_AGENT, ONE_SLOT_EACH, LocalQueue
from lattice.state.database import open_db
from lattice.state.queue import DispatchConfig, QueueScope
from lattice.worker.wire import HttpStatusError

SECRET = "private-value-sentinel"
LONE = "\ud800"  # SQLite cannot store it
LONE_FORMS = (LONE, "\\ud800")  # the raw code point and its escaped six-character spelling
ORIGIN = "https://lattice.test"
OWNER_ID = 9007199254740993
NOW = 1_790_000_000.0
CHILD = {"key": "a", "title": "T", "description": "", "stage": "build"}
EVIDENCE = {"kind": "file", "path": "src/a.py", "line": 1, "observation": "o"}
ITEM = {"kind": "follow-up", "title": "t", "done_when": "d", "evidence": [EVIDENCE]}
RETRY = {"reason": "r", "kind": "retry"}
QUESTION = {"q": "q", "options": ["a", "b"], "recommendation": "a", "blocking": True}
OWNER = RETRY | {"kind": "owner", "code": "needsOwner", "questions": [QUESTION]}
ANSWER = {"index": 0, "answer": "a", "evidence": ["e"]}
BLOCKED = RETRY | {"kind": "blocked", "blocked": {"discovered": [ITEM | {"kind": "blocker"}], "result": {}}}


async def asgi(app, target, *, method, headers, frames):
    path, _, query = target.partition("?")
    messages = []
    incoming = iter(frames)

    async def receive():
        chunk = next(incoming, None)
        require(chunk is not None, "rejected request read an unexpected body frame")
        return {"type": "http.request", "body": chunk[0], "more_body": chunk[1]}

    async def send(message):
        messages.append(message)

    scope = {
        "type": "http", "http_version": "1.1", "method": method, "scheme": "http", "path": unquote(path),
        "raw_path": path.encode(), "query_string": query.encode(),
        "headers": [(name.encode(), value.encode()) for name, value in headers],
    }
    await app(scope, receive, send)
    return messages[0]["status"], messages[1]["body"]


async def refuse(app, headers, method, path, body, field, *, frames=None):
    """The route answers 400 invalid_request, its message names the field and no value reaches the response."""
    frames = ((json.dumps(body).encode(), False),) if frames is None else frames
    status, raw = await asgi(app, path, method=method, headers=headers, frames=frames)
    error = json.loads(raw)["error"]
    require(status == 400 and error["code"] == "invalid_request", f"{field}: expected HTTP 400 invalid_request")
    require(field in error["message"], f"{field}: refusal did not name the field: {error['message']}")
    require(SECRET.encode() not in raw, f"{field}: refusal echoed the submitted value")


async def refused(call, field, *forbidden):
    """The queue raises the client's 400 and its state-error cause, both naming the field and echoing no value."""
    try:
        await call
    except HttpStatusError as error:
        cause = str(error.__cause__)
        require(error.status == 400 and field in cause, f"{field}: {error!r} from {error.__cause__!r}")
        require(field in str(error), f"{field}: the client error the caller shows omits the field: {error}")
        require(all(value.casefold() not in str(error).casefold() and value.casefold() not in cause.casefold()
                    for value in (SECRET, *forbidden)),
                f"{field}: refusal echoed the submitted value")
    else:
        raise OracleFailure(f"{field}: accepted")


async def prove_queue(queue, issues):
    """The validators LocalQueue runs refuse each body naming its field, then a live claim's own refusals do the same."""
    with closing(open_db(issues)) as db:
        before = snapshot(db)
        for call, field, *forbidden in (
            (queue.claim("build", SECRET * 20, 60, "r"), "agent"),
            (queue.claim("build", LOCAL_AGENT, 60, "r", repo=SECRET * 20), "repo"),
            (queue.claim(SECRET, LOCAL_AGENT, 60, "r"), "stage"),
            (queue.claim("build", LOCAL_AGENT, SECRET, "r"), "leaseSeconds"),
            (queue.claim("build", LOCAL_AGENT, 60, 1), "requestId"),
            (queue.claim("build", LOCAL_AGENT, 60, "r", project_id=LONE), "projectId", *LONE_FORMS),
            (queue.claim("build", LOCAL_AGENT, 60, LONE), "requestId", *LONE_FORMS),
            (queue.heartbeat("target", 1, 60), "token"),
            (queue.heartbeat("target", "x", 1), "leaseSeconds"),
        ):
            await refused(call, field, *forbidden)
        require(snapshot(db) == before, "refused claim or heartbeat wrote to SQLite")

        def complete(**change):
            return queue.complete("target", **({"token": "t", "outcome": "done", "reason": "r", "result": {}} | change))

        def close(**publication):
            return complete(outcome="advanced", next_stage="close", publication={"children": [CHILD], "edges": []}
                            | publication)

        def follow(items):
            return complete(outcome="advanced", next_stage="verify", publication={"discovered": items})

        def release(**change):
            return queue.release("target", "t", RETRY | change)

        # The bad input: one unknown key carrying a secret-looking value and one wrong-typed field.
        await refused(complete(publication={"surprise": SECRET}, reason=1), "surprise")
        await refused(complete(publication={LONE: True}), "(unnamed key)", *LONE_FORMS)
        await refused(release(**OWNER | {"questions": [QUESTION | {"recommendation": "x" + LONE + "y"}]}),
                      "questions.0.recommendation", *LONE_FORMS)
        for call, field in (
            (complete(reason=1), "reason"),
            (complete(reason="r" * 1001), "reason"),
            (complete(token=1), "token"),
            (complete(outcome=SECRET), "outcome"),
            (complete(next_stage="verify"), "nextStage"),
            (complete(result=SECRET * 4000), "result"),
            (close(children=[CHILD | {"key": SECRET.upper()}]), "children.0.key"),
            (close(children=[CHILD, CHILD]), "children.1.key"),
            (close(children=[CHILD | {"title": 1}]), "children.0.title"),
            (close(children=[CHILD | {"stage": SECRET}]), "children.0.stage"),
            (close(children=[{"key": "a"}]), "children.0.title"),
            (close(edges=[{"issue": "a", "dependsOn": "a"}]), "edges.0"),
            (close(edges=SECRET), "edges"),
            (follow([ITEM | {"kind": "blocker"}]), "discovered"),
            (follow([ITEM | {"title": 1}]), "discovered.0.title"),
            (follow([ITEM | {"surprise": SECRET}]), "discovered.0.surprise"),
            (follow([ITEM | {"evidence": [EVIDENCE | {"line": SECRET}]}]), "discovered.0.evidence.0.line"),
            (follow([ITEM | {"evidence": [EVIDENCE | {"path": "/" + SECRET}]}]), "discovered.0.evidence.0.path"),
            (follow([ITEM | {"evidence": [{"kind": "command", "command": "c"}]}]), "discovered.0.evidence.0.result"),
            (release(kind=SECRET), "kind"),
            (release(reason=1), "reason"),
            (release(reason="r" * 1001), "reason"),
            (release(**OWNER | {"code": SECRET.upper()}), "code"),
            (release(**OWNER | {"code": "redirected"}), "code"),  # only the owner's redirect writes it
            (release(**OWNER | {"questions": [QUESTION | {"blocking": SECRET}]}), "questions.0.blocking"),
            (release(**OWNER | {"questions": [QUESTION | {"options": ["a", 1]}]}), "questions.0.options.1"),
            (release(**OWNER | {"questions": [QUESTION | {"recommendation": "r" * 301}]}), "questions.0.recommendation"),
            (release(**OWNER | {"questions": [QUESTION | {"q": ""}]}), "questions.0.q"),
            (release(**OWNER | {"oracle": {"verdict": SECRET}}), "oracle.verdict"),
            (release(**OWNER | {"oracle": {"verdict": "owner-only", "reason": "r" * 1001}}), "oracle.reason"),
            (release(**OWNER | {"oracle": {"verdict": "answered", "answers": [ANSWER | {"index": SECRET}]}}),
             "oracle.answers.0.index"),
            (release(**OWNER | {"oracle": {"verdict": "answered", "answers": [ANSWER | {"index": 1}]}}),
             "oracle.answers"),
            (release(**BLOCKED | {"blocked": {"discovered": []}}), "blocked.result"),
            (release(**BLOCKED | {"blocked": {"discovered": [ITEM | {"evidence": [EVIDENCE | {"kind": SECRET}]}],
                                              "result": {}}}), "blocked.discovered.0.evidence.0.kind"),
        ):
            await refused(call, field)
        require(snapshot(db) == before, "refused settlement request wrote to SQLite")

        claimed = await queue.claim("build", LOCAL_AGENT, 300, "request", repo="lattice")
        require(claimed.job is not None, "claim the probe issue")
        ref, claim_id, token = claimed.job.issue.id, claimed.claim.id, claimed.claim.token
        span = {"kind": "run", "name": "build", "spanId": "a", "startMs": 0, "status": "open"}
        model = {"kind": "session", "name": "worker", "spanId": "s", "parentId": "p", "startMs": 0, "status": "open"}

        def telemetry(*spans):
            return queue.telemetry(ref, token, {"spans": list(spans)})

        # The queue admits a blocked record of exactly the limit; the owner answer or the filed targets then overflow it.
        full = SECRET + "x" * (65_536 - len(json.dumps({"blocked": {"k": SECRET}}, separators=(",", ":"))))
        blocked = RETRY | {"kind": "blocked", "blocked": {"discovered": [], "result": {"k": full}}}
        filed = blocked | {"blocked": {"discovered": [ITEM | {"kind": "blocker"}], "result": {"k": full}}}
        claimed_state = snapshot(db)
        await refused(telemetry(span | {"name": "plan"}), "spans.0.run.name")
        require(snapshot(db) == claimed_state, "refused first telemetry wrote to SQLite")
        await telemetry(span)
        before = snapshot(db)
        await refused(queue.complete(ref, token=LONE, outcome="done", reason="r", result={}), "token", *LONE_FORMS)
        require(snapshot(db) == before, "a lone-surrogate completion token wrote to SQLite")
        for call, field in (
            (queue.release(ref, token, blocked), "blocked.result leaves insufficient room"),
            (queue.release(ref, token, filed), "blocked.result exceeds"),
            (telemetry({"kind": "phase", "spanId": "b", "startMs": 0, "status": "open"}), "spans.0.phase.parentId"),
            (telemetry(span | {SECRET: 1}), "spans.0.run"),
            (telemetry(span, span), "spans"),
            (telemetry(span | {"name": "plan"}), "spans.0.run"),
            (telemetry(span | {"spanId": "c"}), "spans"),
            (telemetry(model | {"parentId": "zz"}), "spans.0.session.parentId"),
        ):
            await refused(call, field)
        await refused(telemetry(span, model | {"attrs": {"model": "m" + token}}), "spans.1.session.attrs.model", token)
        require(snapshot(db) == before, "refused request wrote to SQLite")
        await queue.release(ref, token, OWNER | {"questions": [QUESTION | {"q": SECRET + "\U0001d11e" * 3900}] * 3})
    print("PASS queue inputs refused naming the field, no value echoed, nothing written")
    return ref, claim_id


async def prove_browser(app, issues, session, ref, claim_id):
    """Every browser route's invalid_request names a field, or says what was wrong with the body or query."""
    # ASGI servers lower-case header names; Starlette reads cookies and origin only under that spelling.
    browser = (("cookie", f"{SESSION_COOKIE}={session}"), ("origin", ORIGIN))
    answer = {"claimId": claim_id, "answers": [{"index": 0, "answer": "a"}]}
    route = f"/api/issues/{ref}/answers"
    huge = [{"index": at, "answer": "\U0001d11e" * 2000} for at in range(3)]  # a stored record is bytes, not characters
    with closing(open_db(issues)) as db:
        before = snapshot(db)
        for method, path, body, field in (
            ("POST", route, answer | {"answers": [{"index": 0, "answer": SECRET * 100}]}, "answers.0.answer"),
            ("POST", route, answer | {"answers": [{"index": 0, "answer": "a"}, {"index": 0, "answer": "b"}]},
             "answers.1.index"),
            ("POST", route, answer | {"answers": [{"index": 0, "answer": "a", "surprise": SECRET}]}, "answers.0"),
            ("POST", route, answer | {"claimId": 1}, "claimId"),
            ("POST", route, answer | {"answers": [{"index": 3, "answer": "a"}]}, "answers holds an index beyond"),
            ("POST", route, answer | {"answers": huge}, "answers is too large"),
            ("PATCH", "/api/stages", {"paused": SECRET}, "paused"),
            ("PATCH", "/api/stages", {"paused": True, "stage": SECRET}, "field: stage"),
            ("PATCH", "/api/models", {"difficulty": "high", "model": SECRET, "effort": "high"}, "model"),
            ("PATCH", "/api/models", {"difficulty": "high", "model": "opus", "effort": SECRET}, "effort"),
            ("PATCH", "/api/models", {"difficulty": SECRET, "model": "opus", "effort": "high"}, "difficulty"),
            ("PATCH", "/api/models", {"difficulty": "high", "model": "opus", "effort": "high", "surprise": SECRET}, "surprise"),
            ("POST", "/api/projects", {"name": "N", "key": "AB", "surprise": SECRET}, "surprise"),
            ("PATCH", "/api/projects/a", {"color": SECRET}, "color"),
            ("POST", "/api/issues", {"title": "t", "priority": SECRET}, "priority"),
            ("POST", "/api/issues", {"title": "t", "surprise": SECRET}, "surprise"),
            ("PATCH", "/api/issues/target", {"stage": "plan", "parkClaimId": SECRET * 10, "direction": "d"}, "parkClaimId"),
            ("PATCH", "/api/issues/target", {"stage": SECRET, "parkClaimId": "c", "direction": "d"}, "stage"),
            ("PATCH", "/api/issues/target", {"status": "todo", "parkClaimId": "c", "surprise": SECRET}, "surprise"),
            ("POST", "/api/issues/retry", {"items": [{"id": "a", "claimId": SECRET * 10}]}, "items.0.claimId"),
            ("POST", "/api/issues/retry", {"items": SECRET}, "items"),
            ("POST", "/api/issues/target/dependencies", {"dependsOn": 1}, "dependsOn"),
            ("POST", "/api/issues/target/duplicate", {"duplicateOf": " "}, "duplicateOf"),
        ):
            await refuse(app, browser, method, path, body, field)
        for target, field in (
            ("/api/events?limit=" + SECRET, "limit"),
            ("/api/decisions?limit=" + SECRET, "limit"),
            ("/api/work?repo=X" + SECRET, "repo"),
            ("/api/events?topic=" + "x" * 9000, "too large"),
        ):
            await refuse(app, browser, "GET", target, {}, field, frames=())
        require(snapshot(db) == before, "refused browser request wrote to SQLite")
    print("PASS project, issue, stage, answer and query refusals name the field, nothing written")


async def prove_bodies(app, issues, session):
    """The shared body reader refuses bad and oversized bodies on a route that has one, writing no issue."""
    browser = (("cookie", f"{SESSION_COOKIE}={session}"), ("origin", ORIGIN))
    deep = b"[" * 524_288 + b"]" * 524_288
    with closing(open_db(issues)) as db:
        before = snapshot(db)
        for body, problem in (
            (b"{" + SECRET.encode(), "valid JSON"),
            (json.dumps([SECRET]).encode(), "issue object"),
            (deep, "valid JSON"),
        ):
            await refuse(app, browser, "POST", "/api/issues", None, problem, frames=((body, False),))
        # Streamed with no Content-Length, as a chunked body arrives: the limit must hold on what was read.
        status, raw = await asgi(app, "/api/issues", method="POST", headers=browser,
                                 frames=((b" " * MAX_BODY_BYTES, True), (b" ", True)))
        require(status == 413 and json.loads(raw)["error"]["code"] == "too_large", f"streamed oversize answered {status}")
        require(snapshot(db) == before, "refused body wrote to SQLite")
    print("PASS bad, deep and streamed oversize bodies refused on POST /api/issues, nothing written")


def main():
    with TemporaryDirectory(prefix="lattice-boundary-") as directory:
        scratch = Path(directory)
        issues, auth = scratch / "issue.sqlite", scratch / "auth.sqlite"
        store = AuthStore(auth)
        require(store.bootstrap_owner(OWNER_ID) is not None, "bootstrap synthetic owner")
        session = store.create_session(OWNER_ID, now=int(NOW), ttl=3600)
        require(session is not None, "mint synthetic owner session")
        queue = LocalQueue(issues, DispatchConfig(ONE_SLOT_EACH, {"LAT": "lattice"}, "lattice"),
                           QueueScope(LOCAL_AGENT, "lattice"))
        queue.ensure_project("Boundary", "LAT")
        queue.file("LAT", stage="build", title="Probe", description="d")
        app = create_app(
            store, GitHubOAuth("synthetic-app", "synthetic-oauth", ORIGIN + "/auth/github/callback"),
            open_issue_db=lambda: open_db(issues), default_repo="lattice", project_repos={"LAT": "lattice"},
            clock=lambda: NOW,
        )
        ref, claim_id = asyncio.run(prove_queue(queue, issues))
        asyncio.run(prove_browser(app, issues, session, ref, claim_id))
        asyncio.run(prove_bodies(app, issues, session))


if __name__ == "__main__":
    try:
        main()
    except OracleFailure as exc:
        sys.exit(f"Boundary refusal proof failed: {exc}")
