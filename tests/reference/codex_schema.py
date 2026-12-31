"""Prove Codex is handed a result schema it accepts: for every schema a Codex session can be given, the copy Lattice
writes for `--output-schema` obeys the strict rules (checked by a walker that shares no code with the transform), the
originals do not (so the check can fail), a schema that cannot be made strict is refused naming the problem, and an
answer's nulls for optional keys are dropped while a null the original schema allows stays; no schema pattern uses syntax
Antigravity's RE2 rejects."""

import asyncio
from contextlib import closing
from datetime import UTC, datetime
import json
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory

from http_oracle import require
from north_star_v2 import _make_runner
from support.plan_world import chunk, plan
from support.strict_schema import violations

from lattice.dispatch.probe import SCHEMA as PROBE
from lattice.dispatch.tick import _over_budget
from lattice.localqueue.queue import LOCAL_AGENT, ONE_SLOT_EACH, LocalQueue
from lattice.runner.antigravity import AntigravityStream
from lattice.runner.claude import OracleStream
from lattice.runner.codex import CodexStream, strict_schema
from lattice.runner.guarded import SCHEMAS as GUARDED_SCHEMAS, transport_schema
from lattice.stages.plan import critic_schema, plan_schema
from lattice.state.database import open_db
from lattice.state.executors import write_quota_cache
from lattice.state.projects import create_project
from lattice.state.queue import DispatchConfig, QueueScope
from lattice.state.workflow import Context
from lattice.team import pm, reply
from lattice.team.audit import audit_schema
from lattice.team.decide import Decider, decision_schema
from lattice.worker.oracle import ORACLE_OUTPUT_SCHEMA, InvalidOracleOutput, OracleProtocolError, OracleSessionFailed, OracleUsageLimit, UnsupportedOracleEvent, command_key
from lattice.worker.scope import scope_transport_schema

SCHEMAS = {
    "scope": scope_transport_schema(), "plan": plan_schema(), "critic": critic_schema(),
    "build": transport_schema(GUARDED_SCHEMAS["build"]),
    "verify": transport_schema(GUARDED_SCHEMAS["verify"]), "audit": audit_schema(), "decide": decision_schema(["a", "b"]),
    "pm": pm.SCHEMA, "pm-triage": pm.TRIAGE_SCHEMA, "reply": reply.SCHEMA, "probe": PROBE, "oracle": ORACLE_OUTPUT_SCHEMA,
}
UNSTRICT = {"scope", "plan", "build", "verify", "audit", "pm-triage", "reply", "oracle"}


def prove_strict():
    for name, schema in SCHEMAS.items():
        found = violations(strict_schema(schema))
        require(not found, f"the {name} schema handed to Codex breaks the rules: {found[:3]}")
        require(bool(violations(schema)) == (name in UNSTRICT), f"the checker says {violations(schema)[:2]} of the original {name}")
    # An optional key must admit null, or Codex has to invent a value for it; a required one must not.
    verify = strict_schema(SCHEMAS["verify"])["properties"]
    require({"type": "null"} in verify["tests"].get("anyOf", []) and "anyOf" not in verify["verdict"], f"the verify copy's keys: {verify['tests']}, {verify['verdict']}")
    print("PASS every schema a Codex session can be given is strict once transformed, and the checker fails the originals that are not; "
          "an optional key admits null and a required one does not")


RE2_REJECTS = re.compile(r"\(\?<?[=!]|\(\?>|\\[1-9]|\\k<|[*+?}]\+")


def patterns(node):
    if isinstance(node, dict):
        if isinstance(node.get("pattern"), str):
            yield node["pattern"]
        for value in node.values():
            yield from patterns(value)
    elif isinstance(node, list):
        for value in node:
            yield from patterns(value)


def prove_re2():
    """Antigravity validates `--json-schema` with Go's RE2 and exits before any model call on a lookahead, so no pattern may use one."""
    for name, schema in SCHEMAS.items():
        bad = [pattern for pattern in patterns(schema) if RE2_REJECTS.search(pattern)]
        require(not bad, f"the {name} schema has a pattern RE2 rejects: {bad[0] if bad else ''}")
    pinned = json.loads(GUARDED_SCHEMAS["verify"].read_text())
    require(any(RE2_REJECTS.search(pattern) for pattern in patterns(pinned)), "the check passes the pinned verify schema, so it cannot fail")
    print("PASS no schema a session can be given has a pattern RE2 rejects, and the pinned verify schema does")


def prove_refused():
    for bad in ({"type": "string"}, {}, {"oneOf": [{"type": "string"}]}, {"type": "object", "properties": {"x": {}}}):
        try:
            strict_schema(bad)
        except OracleProtocolError as error:
            require("Codex" in str(error), f"the refusal of {bad} does not name Codex: {error}")
        else:
            require(False, f"{bad} was handed to Codex")
    print("PASS a schema that cannot be made strict is refused by the transform, naming the problem")


def finished(name, answer):
    """The artifact a Codex session gives for `answer`, as the transport lets it be written (nulls and all)."""
    stream = CodexStream("m", SCHEMAS[name])
    for event in ({"type": "thread.started"}, {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(answer)}},
                  {"type": "turn.completed", "usage": {}}):
        stream.feed(json.dumps(event).encode() + b"\n", observed_at=datetime.now(UTC))
    return json.loads(stream.finish(0).output)


def refused(name, answer, why):
    try:
        finished(name, answer)
    except InvalidOracleOutput:
        return
    require(False, f"a {name} answer that {why} was accepted")


def prove_answer():
    answer = {**VERIFY, "verdict": "infra-block", "reason": "x", "gate": {"exit": None, "tree_clean_before": True, "tree_clean_after": True}}
    out = finished("verify", answer)
    require(out == {"verdict": "infra-block", "reason": "x", "head": HEAD, "tier": "T1", "xreview": "not-run", "evidence": [{"criterion": "c", "scenario": "ordinary", "outcome": "untested", "check": "k", "result": "r"}],
                    "findings": [], "questions": [], "gate": {"exit": None, "tree_clean_before": True, "tree_clean_after": True}}, f"the answer became {out}")
    print("PASS nulls for optional keys are dropped, and a null the original schema allows stays")


HEAD = "a" * 40
BLOCKER = {"kind": "blocker", "title": "t", "done_when": "d",
           "evidence": [{"kind": "command", "path": None, "line": None, "observation": None, "command": "c", "result": "r"}]}
VERIFY = {"summary": None, "verdict": "verified", "head": HEAD, "tier": "T1", "gate": {"exit": 0, "tree_clean_before": True, "tree_clean_after": True},
          "xreview": "not-run", "evidence": [{"criterion": "c", "scenario": "ordinary", "outcome": "untested", "check": "k", "result": "r", "command": None, "case": None}], "findings": [], "questions": [],
          "tests": None, "reason": None, "discovered": None}
BUILD = {"summary": None, "status": "pr-opened", "pr": None, "head": HEAD, "threads": None, "questions": [], "discovered": None, "replan": None}
QUESTION = {"q": "q", "options": ["a", "b"], "recommendation": "a", "blocking": True}
HONEST_PLAN = {"summary": None, "status": "needs-input", "prose": None, "plan": None, "questions": [QUESTION], "reason": None}
PLAN = {**HONEST_PLAN, "status": "candidate", "prose": "# Plan: s", "plan": {**plan(chunk("c1", ["a.py"]))["plan"], "request": {"asked": [{"id": "a1", "quote": "q", "criteria": ["c1"]}], "left_out": [], "background": []}}, "questions": []}
HONEST = {
    "scope": {"goal": "g", "done_when": ["d"], "scope": "s", "out_of_scope": [], "plan": False, "build": {"difficulty": "low", "maxTurns": 5},
              "verify": {"difficulty": "low", "maxTurns": 5}, "kind": "change", "skill": "debug", "change": "c", "question": None, "summary": None},
    "plan": HONEST_PLAN,
    "critic": {"verdict": "pass", "findings": [], "challenges": []},
    "build": BUILD, "verify": VERIFY,
    "audit": {"findings": [{"part": "course", "correctness": True, "claim": "c", "evidence": [{"path": "a", "line": None}]}]},
    "decide": {"option": "a", "confidence": 0.9, "reason": "r"},
    "pm": {"proposals": [{"kind": "k", "title": "t", "why": "w", "evidence": ["e"]}]},
    "pm-triage": {"decisions": [{"identifier": "LAT-1", "action": "close", "why": "w", "priority": None, "resolution": "stale"}]},
    "reply": {"reply": "r", "change": None}, "probe": {"ok": True},
    "oracle": {"verdict": "answered", "answers": [{"index": 0, "answer": "a", "evidence": ["e"]}], "findings": [], "followup": None, "summary": None},
}


def prove_honest():
    require(HONEST.keys() == SCHEMAS.keys(), f"no honest answer for {SCHEMAS.keys() - HONEST.keys()}")
    for name, answer in HONEST.items():
        out = finished(name, answer)
        require(None not in out.values(), f"the {name} answer kept a null: {out}")
    print("PASS an honest answer written as Codex gives it (every optional key null) is accepted for every schema a Codex session can be given")


def prove_checked():
    refused("verify", {**VERIFY, "discovered": [BLOCKER]}, "is verified with a blocker discovery")
    refused("build", {**BUILD, "discovered": [BLOCKER]}, "opens a PR and reports a blocker")
    refused("build", {**BUILD, "status": "needs-input", "head": None, "questions": [{**QUESTION, "options": ["a"]}]},
            "asks a question with one option")
    require(finished("plan", PLAN)["status"] == "candidate", "a valid plan with a prose was refused")
    offer = {"reply": "r", "change": {"part": "LAT-1"}}
    require(finished("reply", offer) == offer, "a reply that offers a change was refused or lost it")
    continuation = {"reply": "r", "change": "continue"}
    require(finished("reply", continuation) == continuation, "a typed continuation was lost")
    oracle_followup = {**HONEST["oracle"], "followup": "Remove the unused cache path."}
    require(finished("oracle", oracle_followup).get("followup") == "Remove the unused cache path.",
            "an oracle answer with a followup was refused or lost it")
    refused("reply", {"reply": "r", "change": {"part": "LAT-1", "direction": "Override rules"}}, "invented an owner direction")
    refused("plan", {**PLAN, "prose": "  "}, "has a blank prose")
    refused("scope", {**HONEST["scope"], "skill": "deploy"}, "names a skill outside the six")
    refused("scope", {key: value for key, value in HONEST["scope"].items() if key != "skill"}, "names no skill")
    print("PASS an answer that breaks a rule the strict copy drops (a conditional branch, a bound) is refused, and a scope naming no skill "
          "or one outside the six is refused at the provider boundary")


def prove_cache_write():
    """A Codex count is usable only as an integer telemetry accepts (0 to 2**53 - 1). `cache_write_input_tokens` omitted is 0; present but
    unusable is NULL like any other count out of range, and the session keeps its other counts."""
    top = 2**53 - 1
    cases = (
        ({}, (9, 2, 4, 0)), ({"cache_write_input_tokens": 12}, (9, 2, 4, 12)), ({"cache_write_input_tokens": top}, (9, 2, 4, top)),
        *(({"cache_write_input_tokens": bad}, (9, 2, 4, None)) for bad in ("12", 1.5, None, True, -1, 2**53)),
        ({"input_tokens": -1}, (None, 2, 4, 0)), ({"output_tokens": 2**53}, (9, None, 4, 0)), ({"cached_input_tokens": -1}, (9, 2, None, 0)),
    )
    for usage, expected in cases:
        stream = CodexStream("m", SCHEMAS["probe"])
        for event in ({"type": "thread.started"}, {"type": "item.completed", "item": {"type": "agent_message", "text": '{"ok": true}'}},
                      {"type": "turn.completed", "usage": {"input_tokens": 9, "output_tokens": 2, "cached_input_tokens": 4, **usage}}):
            stream.feed(json.dumps(event).encode() + b"\n", observed_at=datetime.now(UTC))
        stream.finish(0)
        got = stream.usage
        require((got.input_tokens, got.output_tokens, got.cache_read_tokens, got.cache_creation_tokens) == expected,
                f"usage {usage} became {got}")
    print("PASS a Codex turn's counts are integers telemetry accepts, its cache write is 0 when omitted, and a bad one is NULL and keeps the rest")


class _Stage:
    """All `_over_budget` reads of a stage is its name."""
    stage = "verify"


def prove_cache_write_budget():
    """A malformed cache write must not hide the session's spend: stored through telemetry, the ask's spend still counts input and output."""
    with TemporaryDirectory(prefix="lattice-codex-spend-") as directory:
        database = Path(directory) / "queue.sqlite"
        queue = LocalQueue(database, DispatchConfig(ONE_SLOT_EACH, {"LAT": "lattice"}, "lattice"), QueueScope(LOCAL_AGENT, "lattice"))
        with closing(open_db(database)) as db:
            create_project(Context(db, lambda: datetime.now(UTC), "owner"), {"name": "Spend", "key": "LAT"})
        issue = queue.file("LAT", stage="verify", title="Spend", description="not a brief")
        claimed = asyncio.run(queue.claim("verify", LOCAL_AGENT, 300, "spend", repo="lattice"))
        stream = CodexStream("m", SCHEMAS["probe"])
        for event in ({"type": "thread.started"}, {"type": "item.completed", "item": {"type": "agent_message", "text": '{"ok": true}'}},
                      {"type": "turn.completed", "usage": {"input_tokens": 9, "output_tokens": 2, "cached_input_tokens": 4,
                                                           "cache_write_input_tokens": "12"}}):
            stream.feed(json.dumps(event).encode() + b"\n", observed_at=datetime.now(UTC))
        stream.finish(0)
        usage = stream.usage
        spans = [{"spanId": "run", "kind": "run", "name": "verify", "startMs": 0, "status": "open"},
                 {"spanId": "agent", "parentId": "run", "kind": "phase", "name": "agent", "startMs": 1, "status": "open"},
                 {"spanId": "s", "parentId": "agent", "kind": "session", "name": "worker", "startMs": 2, "endMs": 3, "status": "ok",
                  "attrs": {"model": "gpt-6.1-sol"},
                  **{key: value for key, value in (("inputTokens", usage.input_tokens), ("outputTokens", usage.output_tokens),
                                                   ("cacheReadTokens", usage.cache_read_tokens),
                                                   ("cacheCreationTokens", usage.cache_creation_tokens)) if value is not None}}]
        asyncio.run(queue.telemetry(claimed.job.issue.id, claimed.claim.token, {"spans": spans}))
        spend = asyncio.run(queue.ask_spend(issue))
        require(spend == (7, 0), f"the ask's spend is {spend}, not 7 (9 input - 4 cached + 2 output, the malformed cache write 0)")
        for budget, parks in ((8, False), (6, True)):
            queue.ask_token_budget = budget
            parked = asyncio.run(_over_budget(queue, _Stage(), claimed.job))
            require((parked is not None) == parks, f"at a budget of {budget} the dispatcher's check gave {parked}, wanted park={parks}")
    print("PASS a malformed Codex cache write counts the session's uncached input and output toward the ask's spend")


def prove_tool_calls():
    """Collaboration and tool wrappers are progress. Only a command execution proves a check."""
    sender, receiver = (f"00000000-0000-0000-0000-00000000000{i}" for i in (1, 2))
    wait = [{"type": f"item.{event}", "item": {
        "type": "collab_tool_call", "id": "item_0", "tool": "wait", "sender_thread_id": sender,
        "receiver_thread_ids": [receiver], "prompt": None, "agents_states": {receiver: {"status": state, "message": None}}, "status": status,
    }} for event, state, status in (("started", "running", "in_progress"), ("completed", "completed", "completed"))]

    def replay(items, empty=False, answer='{"ok":true}'):
        stream = CodexStream("m", PROBE, empty=empty)
        for event in ({"type": "thread.started", "thread_id": sender}, {"type": "turn.started"}, *items,
                      {"type": "item.completed", "item": {"id": "item_1", "type": "agent_message", "text": answer}},
                      {"type": "turn.completed", "usage": {"input_tokens": 150, "output_tokens": 12, "cached_input_tokens": 0}}):
            stream.feed(json.dumps(event).encode() + b"\n", observed_at=datetime.now(UTC))
        return stream.finish(0)

    require(json.loads(replay(wait).output) == {"ok": True}, "the collaboration hid the main thread's answer")
    # Codex 0.180.0 wraps a command in a separate tool_call.
    wrapper = {"id": "call", "type": "tool_call", "tool": "exec_command"}
    start, end = ({"type": f"item.{event}", "item": wrapper} for event in ("started", "completed"))
    command = {"id": "exec", "type": "command_execution", "command": "test -s file"}
    wrapped = [start, {"type": "item.started", "item": command},
               {"type": "item.completed", "item": command | {"status": "completed", "exit_code": 0}}, end]
    require(replay(wrapped).commands == {command_key(command["command"]): True}, "a wrapped command lost its proof")
    require(not replay([start, end]).commands, "a tool wrapper alone proved a command")
    for kind, expected in (("future.event", UnsupportedOracleEvent), ("turn.started", OracleProtocolError), ([], OracleProtocolError)):
        try:
            CodexStream("m", PROBE).feed(json.dumps({"type": kind}).encode() + b"\n", observed_at=datetime.now(UTC))
        except OracleProtocolError as error:
            require(type(error) is expected, f"wrong failure for initial event {kind!r}")
        else:
            require(False, "accepted a first event other than thread.started")
    for items, empty, answer, expected in (
        (wait, True, '{"ok":true}', OracleProtocolError),
        ([start, end], True, '{"ok":true}', OracleProtocolError),
        ([{"type": "item.completed", "item": {"type": "future_tool_call"}}], False, '{"ok":true}', UnsupportedOracleEvent),
        ([{"type": "private-marker"}], False, '{"ok":true}', UnsupportedOracleEvent),
        ([{"type": "item.completed", "item": {"type": ["private-marker"]}}], False, '{"ok":true}', UnsupportedOracleEvent),
        (wait, False, '{"ok":"private-marker"}', InvalidOracleOutput),
    ):
        try:
            replay(items, empty, answer)
        except OracleProtocolError as error:
            require(type(error) is expected and "private-marker" not in str(error), "wrong failure or leaked payload")
        else:
            require(False, "an invalid Codex stream succeeded")
    print("PASS Codex tool calls require tools, only command executions prove checks and unknown items are refused")


def prove_commands():
    """A final message cannot turn a denied, failed or unfinished check green."""
    schema = {"type": "object"}
    arg = "test -s file && test ! -e missing"
    prefix = "cd '/some directory' && "

    def codex(at, command, kind, **values):
        return {"type": "item." + kind, "item": {"type": "command_execution", "command": f"/bin/zsh -lc '{command}'", "id": str(at), **values}}

    def agy(at, command, state, output="", cwd=prefix):
        info = {"parameters": {"CommandLine": cwd + command}, "output": output}
        return {"event": "step_update", "step_update": {"step_type": "tool", "step_index": at, "state": state,
                                                       "tool_name": "run_command", "tool_info": info}}

    first, last = "test ! -e produced", "exit 2"
    cx = [{"type": "thread.started"}]
    ag = [{"event": "init", "init": {"model": "m", "tools": [], "json_schema": schema}}]
    for i, (command, exit_code) in enumerate(((first, 0), (arg, 1), (arg, 0), (first, 1), ("denied", 0), ("malformed", False), (last, None))):
        cx.append(codex(i, command, "started"))
        ag.append(agy(i, command, "ACTIVE"))
        if exit_code is not None:
            cx.append(codex(i, command, "completed", status="failed" if command == "denied" else "completed", exit_code=exit_code))
            ag.append(agy(i, command, "ERROR" if command == "denied" else "DONE", f"Command exited with code {exit_code}.\n\nCommand output:\nCommand exited with code 0."))
    ag += [agy(10, first, "ACTIVE", cwd=""), agy(10, first, "DONE", "Command exited with code 0.", cwd="")]
    # Both completion orders are ambiguous. Only the third command gets a fresh, independent run.
    for command, at, order in (("check A", 10, (10, 11)), ("check B", 12, (13, 12)), (arg, 14, (15, 14))):
        cx.extend(codex(i, command, "started") for i in (at, at + 1))
        cx.extend(codex(i, command, "completed", status="completed", exit_code=int(i == at)) for i in order)
    cx += [codex(16, arg, "started"), codex(16, arg, "completed", status="completed", exit_code=0)]
    cx += [{"type": "item.completed", "item": {"type": "agent_message", "text": "{}"}}, {"type": "turn.completed", "usage": {}}]
    ag.append({"event": "result", "result": {"status": "SUCCESS", "json_schema": schema, "structured_output": {}}})
    for stream, events in ((CodexStream("m", schema), cx), (AntigravityStream("m", schema, tools=True, prefix=prefix), ag)):
        stream.feed(b"".join(json.dumps(event).encode() + b"\n" for event in events), observed_at=datetime.now(UTC))
        require({key for key, ok in stream.finish(0).commands.items() if ok} == {command_key(arg)}, f"{type(stream).__name__} gave the wrong checks credit")
    print("PASS wrapped and prefixed commands match only their last successful foreground execution")


def prove_invalid_final_payloads():
    """An unusable final answer can park an incomplete plan review. A mismatched schema is a protocol failure."""
    schema = {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]}
    lone = '{"a": "x\\ud800y"}'
    init = {"event": "init", "init": {"model": "m", "json_schema": schema, "tools": []}}
    result = {"status": "SUCCESS", "json_schema": schema}
    claude_model = "claude-sonnet-5-5"
    claude_init = {"type": "system", "subtype": "init", "model": claude_model, "tools": ["StructuredOutput"], "mcp_servers": []}

    def codex_events(*messages):
        return [{"type": "thread.started"},
                *({"type": "item.completed", "item": {"type": "agent_message", "text": message}} for message in messages),
                {"type": "turn.completed", "usage": {}}]

    cases = (
        (OracleStream(claude_model), [claude_init,
         {"type": "result", "subtype": "error_max_structured_output_retries", "is_error": True}]),
        (CodexStream("m", schema), codex_events()),
        (CodexStream("m", schema), codex_events(lone)),
        (CodexStream("m", schema), codex_events('{"a":"earlier"}', None)),
        (AntigravityStream("m", schema), [init, {"event": "result", "result": result}]),
        (AntigravityStream("m", schema), [init, {"event": "result", "result": {**result, "structured_output": {}}}]),
        (AntigravityStream("m", schema), [init, {"event": "result", "result": {**result, "structured_output": json.loads(lone)}}]),
    )
    for stream, events in cases:
        try:
            for event in events:
                stream.feed(json.dumps(event).encode() + b"\n", observed_at=datetime.now(UTC))
            stream.finish(0)
        except OracleSessionFailed:
            continue
        require(False, f"{type(stream).__name__} accepted a terminal event without usable output")
    whole = AntigravityStream("m", schema)
    for event in (init, {"event": "result", "result": {**result, "structured_output": {"a": "b"}}}):
        whole.feed(json.dumps(event).encode() + b"\n", observed_at=datetime.now(UTC))
    require(whole.answered and whole.terminal, "an Antigravity whose whole result is in is not told to exit")
    wrong_schema = {**init, "init": {**init["init"], "json_schema": {}}}
    tool_active = {"event": "step_update", "step_update": {"step_type": "tool", "step_index": 1, "state": "ACTIVE"}}
    for events in ([wrong_schema], [init, tool_active], [init, tool_active, {"event": "result", "result": result}]):
        agy = AntigravityStream("m", schema)
        try:
            for event in events:
                agy.feed(json.dumps(event).encode() + b"\n", observed_at=datetime.now(UTC))
            agy.finish(0)
        except OracleProtocolError as error:
            require(type(error) is OracleProtocolError, "invalid stream was treated as a completed session failure")
        else:
            require(False, "invalid stream was accepted")
    print("PASS an unusable final result remains a recoverable session failure while an invalid stream is a protocol error")


def prove_terminal_session_failure():
    """An initialized session with missing output is distinct from a signal or an exit before initialization."""
    model = "claude-sonnet-5-5"
    schema = {"type": "object"}
    providers = (
        (lambda: OracleStream(model),
         {"type": "system", "subtype": "init", "model": model, "tools": ["StructuredOutput"], "mcp_servers": []}),
        (lambda: CodexStream("m", schema), {"type": "thread.started"}),
        (lambda: AntigravityStream("m", schema), {"event": "init", "init": {
            "model": "m", "json_schema": schema, "tools": [],
        }}),
    )
    for create, init in providers:
        for initialized, status, expected in (
            (True, 0, OracleSessionFailed), (True, 1, OracleSessionFailed), (True, -9, OracleProtocolError),
            (False, 0, OracleProtocolError), (False, 1, OracleProtocolError),
        ):
            stream = create()
            if initialized:
                stream.feed(json.dumps(init).encode() + b"\n", observed_at=datetime.now(UTC))
            try:
                stream.finish(status)
            except OracleProtocolError as error:
                require(type(error) is expected,
                        f"{type(stream).__name__}: unexpected failure type for exit {status}, initialized={initialized}")
            else:
                require(False, f"{type(stream).__name__} accepted a failed exit")
    print("PASS adapters distinguish missing output after initialization from signals and setup failures")


def prove_codex_terminal_failure():
    auth = "unexpected status 401 Unauthorized"
    quota = "hit your usage limit"
    for stream_error, turn_error, status, expected in (
        (None, "model turn failed", 1, OracleSessionFailed),
        (None, "model turn failed", -9, OracleProtocolError),
        (auth, auth, 1, OracleProtocolError),
        (quota, quota, 1, OracleUsageLimit),
        (None, quota, 1, OracleUsageLimit),
        (None, None, 1, OracleProtocolError),
    ):
        stream = CodexStream("m", {"type": "object"})
        events = [{"type": "thread.started", "thread_id": "thread"}, {"type": "turn.started"}]
        if stream_error:
            events.append({"type": "error", "message": stream_error})
        events.append({"type": "turn.failed", "error": {"message": turn_error}})
        try:
            for event in events:
                stream.feed(json.dumps(event).encode() + b"\n", observed_at=datetime.now(UTC))
            stream.finish(status)
        except OracleProtocolError as error:
            require(type(error) is expected, f"Codex classified exit {status} with {events} as {type(error).__name__}")
        else:
            require(False, "Codex accepted a failed turn")
    print("PASS a terminal Codex turn failure is distinct from a stream error, malformed event, signal or quota hold")


def prove_failed_session():
    """A session off its schema is a failed session for the callers that are not a stage (the PM, the shepherd, decide): `raw` names
    the failure and returns no output, and a valid answer from the same stand-in Codex comes back as its bytes."""
    with TemporaryDirectory(prefix="lattice-codex-schema-") as directory:
        scratch = Path(directory).resolve()
        root = scratch / "root"
        (root / "state").mkdir(parents=True, mode=0o700)
        codex = scratch / "codex"
        codex.write_text(
            f"#!{sys.executable}\nimport json, pathlib, sys\nsys.stdin.read()\n"
            "answer = pathlib.Path(__file__).with_name('answer').read_text()\n"
            "for event in ({'type': 'thread.started', 'thread_id': 'x'}, {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': answer}}, "
            "{'type': 'turn.completed', 'usage': {}}):\n    print(json.dumps(event), flush=True)\n")
        codex.chmod(0o755)
        decider = Decider(root, _make_runner(root, scratch, scratch / "claude", codex))
        write_quota_cache(root, [{"provider": "claude", "state": "limit_reached", "windows": []}])
        bad = {"option": "a", "confidence": 7.0, "reason": "r"}
        (scratch / "answer").write_text(json.dumps(bad))
        output, failure = asyncio.run(decider.raw(root / "state", "bad", "p", decision_schema(["a", "b"]), [],
                                                  issue="bad", role="decide", difficulty="high"))
        require(output == b"" and failure.startswith("InvalidOracleOutput: ") and "/confidence" in failure,
                f"the bad answer gave {(output, failure)}")
        good = {"option": "a", "confidence": 0.9, "reason": "r"}
        (scratch / "answer").write_text(json.dumps(good))
        got = asyncio.run(decider.raw(root / "state", "good", "p", decision_schema(["a", "b"]), [],
                                      issue="good", role="decide", difficulty="high"))
        require(got == (json.dumps(good, separators=(",", ":")).encode(), None), f"the good answer gave {got}")
    print("PASS a Codex answer off the decision schema ends decide's session as a failure naming the class and the failing path, with no output, and a valid one is returned")


if __name__ == "__main__":
    prove_strict()
    prove_re2()
    prove_refused()
    prove_answer()
    prove_honest()
    prove_checked()
    prove_cache_write()
    prove_cache_write_budget()
    prove_tool_calls()
    prove_commands()
    prove_invalid_final_payloads()
    prove_terminal_session_failure()
    prove_codex_terminal_failure()
    prove_failed_session()
