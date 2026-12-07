"""Prove verify infra-block parking, Codex provider switching, recorded difficulty floors, autopilot escalation and builder
continuation from an installed wheel."""

from contextlib import closing
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from http_oracle import require
from support.agent_host import agent_in
from support.project_http import install_wheel
from support.worker_world import require_exit
from worker_scope import query
from worker_verify import HONEST, MEDIUM, OPUS, REWORK, SONNET, TOKEN, TWO, built, case, completed, launched, printed, report

from lattice.cli import worker as cli_worker
from lattice.runner.session import Controller
from lattice.state.executors import write_quota_cache
from lattice.team import builder_resume
from lattice.worker.journal import write_journal
from lattice.worker.oracle import Continuation, OracleProtocolError

SCRIPT = Path(__file__).resolve()
CODEX = "gpt-6.1-sol"
LONG = "sandbox gone " + "z" * 270 + f"{TOKEN} " + "z" * 1600  # the token straddles the 300-character cut
LONG_SHOWN = LONG.replace(TOKEN, "[hidden]")[:300]
SAID = ("  \t ", f"sandbox still down {TOKEN}", LONG)
BLOCK = "the verify session reported an infra block"
UNRELATED = ({"verdict": "verified"}, report("rework"), {**report("verified"), "head": "0" * 40})


def recorded(scratch, name, edit, model):
    """A medium build whose handoff result (and run record) `edit` changes before its verify claims: the verify's launch."""
    world, root = case(scratch, name, [built(2), {"output": report("infra-block"), "model": model}], scoped=MEDIUM)
    db = root.path / "db/lattice.sqlite"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("UPDATE stages SET paused = 1 WHERE name = 'verify'")
    require(root.ticks(2) == [f"advance {root.identifier} plan", f"advance {root.identifier} build"], f"{name}: no build")
    with closing(sqlite3.connect(db)) as conn, conn:
        claim, result = conn.execute("SELECT id, result FROM claims WHERE stage = 'build' AND state = 'completed'").fetchone()
        result = json.loads(result)
        require(result["difficulty"] == "medium", f"{name}: the build recorded {result}")
        edit(conn, claim, result)
        conn.execute("UPDATE claims SET result = ? WHERE id = ?", (json.dumps(result).encode(), claim))
        conn.execute("UPDATE stages SET paused = 0 WHERE name = 'verify'")
    seen = root.ticks(1)
    require(seen == [f"retry {root.identifier} verify"], f"{name}: the verify did not run, the worker printed {seen}")
    return launched(world, 2)


def parked_infra(scratch, name, spans=None, unrelated=(), legacy=False):
    """A verify that reports an infra block with different words each time: the `unrelated` outputs first (each a retry of
    its own kind), then two blocks and (the worker's streak cleared by hand, as a success between would) a third that parks.
    The stand-in's sessions are always Claude; `spans` is what their spans are then edited to say, as a claim that held a
    session of another provider would. With `legacy` the two stored retries are rewritten as ones from before a provider was
    recorded, the first with free text that mimics a provider's attribution."""
    reports = [{"output": output, "model": SONNET} for output in unrelated]
    reports += [{"output": {**report("infra-block"), "reason": said}, "model": SONNET} for said in SAID]
    world, root = case(scratch, name, [built(2), *reports], scoped=MEDIUM)
    require(len(root.ticks(2 + len(unrelated) + 2)) == 4 + len(unrelated), f"{name}: the first retries did not run")
    if spans:
        with closing(sqlite3.connect(root.path / "db/lattice.sqlite")) as conn, conn:
            conn.execute("UPDATE run_spans SET attrs = json_set(attrs, '$.model', ?) WHERE kind = 'session' AND claim_id IN "
                         "(SELECT id FROM claims WHERE stage = 'verify')", (spans,))
    if legacy:
        with closing(sqlite3.connect(root.path / "db/lattice.sqlite")) as conn, conn:
            conn.execute("UPDATE claims SET end_reason = ? || '; the session said: relay down; the codex session said: gone' "
                         "WHERE kind = 'retry' AND stage = 'verify'", (BLOCK,))
    write_journal(root.state / "journal.json", {**root.journal(), "infraStreak": 0})
    require(root.ticks(1) == [f"park {root.identifier} verify"], f"{name}: the third report did not park")
    reasons = [reason for state, kind, code, reason in root.claims() if kind == "retry" and reason.startswith(BLOCK)]
    require(legacy or reasons == [BLOCK + "; the claude session said:", BLOCK + "; the claude session said: sandbox still down [hidden]"],
            f"{name}: the retries ended {reasons} of {root.claims()}")
    (park,) = [json.loads(result) for (result,) in query(root, "SELECT result FROM claims WHERE code = 'run-cap'")]
    root.require_clean(name)
    return root, park["questions"][0], root.claims()[-1][3]


def dismissed_by_its_command(root, text):
    """The dismiss command, as the question prints it, run against the parked issue."""
    printed_cmd = re.findall(r"`([^`]+)`", text)[-1]
    done = root.run_printed(printed_cmd)
    require_exit(done, 0, f"the printed command {printed_cmd!r}")
    require(root.show().splitlines()[0] == "status: canceled", f"show printed {root.show()!r}")


def prove_infra_legacy(scratch):
    """Two stored retries from before the provider was recorded, whose free text mimics `; the codex session said:`, are
    reports of no known provider: the park neither blames codex nor offers the switch."""
    root, question, _ = parked_infra(scratch, "infra-legacy", unrelated=UNRELATED, legacy=True)
    text = question["q"]
    require("Reported by: claude (the reporter" in text and "codex" not in text and "switch" not in text, f"legacy: question {text!r}")
    print("PASS stored infra retries without a recorded provider are not attributed to a provider their free text names, and earn no switch step")


def codex_verify(path, claims):
    """A stand-in Codex whose verify sessions report an infra block in the `claims` words, one per launch, the last again after them."""
    path.write_text(
        f"#!{sys.executable}\nimport json, pathlib, subprocess, sys\n"
        "sys.stdin.read()\n"
        "log = pathlib.Path(__file__).with_name('codex.runs')\n"
        "runs = log.read_text().splitlines() if log.exists() else []\n"
        "log.write_text('\\n'.join([*runs, 'run']) + '\\n')\n"
        f"words = {list(claims)!r}\n"
        "head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()\n"
        "out = {'summary': None, 'verdict': 'infra-block', 'head': head, 'tier': 'T1', 'xreview': 'not-run', 'evidence': [], 'findings': [],\n"
        "       'questions': [], 'tests': None, 'reason': words[min(len(runs), len(words) - 1)], 'discovered': None,\n"
        "       'gate': {'exit': None, 'tree_clean_before': True, 'tree_clean_after': True}}\n"
        "for event in ({'type': 'thread.started', 'thread_id': 'x'}, {'type': 'item.completed', 'item': {'type': 'agent_message', 'text': json.dumps(out)}},\n"
        "              {'type': 'turn.completed', 'usage': {'input_tokens': 2, 'output_tokens': 1}}):\n"
        "    print(json.dumps(event), flush=True)\n")
    path.chmod(0o700)


def prove_codex_switch(scratch):
    """Verify sessions on Codex report the infra block until the park, whose question prints the switch. Its two provider
    commands, run as printed, turn Claude on and Codex off; answering Retry then sends the next verify to Claude."""
    world, root = case(scratch, "codex-switch", [built(2), {**HONEST, "model": SONNET}], scoped=MEDIUM)
    codex = world.host / "codex"
    codex_verify(codex, SAID)
    sandbox = world.host / "sandbox-exec"
    sandbox.write_text('#!/bin/sh\nshift 2\nexec "$@"\n')
    sandbox.chmod(0o700)
    host_file = root.path / "host.json"
    host_file.write_text(json.dumps({**json.loads(host_file.read_text()), "codexBin": str(codex), "sandboxExecBin": str(sandbox)}))
    write_quota_cache(root.path, [{"provider": provider, "state": "connected", "windows": [{"window": "weekly", "usedPercent": 10}]}
                                  for provider in ("claude", "codex")])
    require(root.run("provider", "codex", "off").returncode == 0, "codex-switch: Codex did not go off")  # Codex would also take the scope
    require(root.ticks(2) == [f"advance {root.identifier} plan", f"advance {root.identifier} build"], "codex-switch: scope and build did not run")
    require(root.run("provider", "codex", "on").returncode == 0, "codex-switch: Codex did not come back on")
    require(len(root.ticks(2)) == 2, "the first reports did not run")
    write_journal(root.state / "journal.json", {**root.journal(), "infraStreak": 0})  # as a success between would
    require(root.ticks(1) == [f"park {root.identifier} verify"], f"codex-switch: the third report did not park: {root.claims()}")
    runs = (codex.parent / "codex.runs").read_text().splitlines()
    require(len(runs) == 3, f"codex-switch: Codex verified {len(runs)} times")
    text = json.loads(query(root, "SELECT result FROM claims WHERE code = 'run-cap'")[0][0])["questions"][0]["q"]
    require("Reported by: codex" in text, f"codex-switch: question {text!r}")
    switch = re.findall(r"`([^`]+)`", text)[:2]
    require(len(switch) == 2 and switch[0].endswith("provider claude on") and switch[1].endswith("provider codex off"), f"codex-switch: commands {switch}")
    for printed_cmd, said in zip(switch, ("claude -> on\n", "codex -> off\n")):
        done = root.run_printed(printed_cmd)
        require_exit(done, 0, f"the printed command {printed_cmd!r}")
        require(done.stdout == said, f"{printed_cmd!r} printed {done.stdout!r}")
    answered = root.run("answer", root.identifier, "Retry")
    require_exit(answered, 0, "answer Retry")
    require(root.ticks(1) == [f"advance {root.identifier} verify"], f"codex-switch: the retried verify did not advance: {root.claims()}")
    require(len((codex.parent / "codex.runs").read_text().splitlines()) == 3, "codex-switch: the next verify went to Codex")
    require(launched(world, 2) == (SONNET, "high"), f"codex-switch: the next verify launched {launched(world, 2)}")
    root.require_clean("codex-switch")
    print("PASS Codex-only infra reports park with a switch step; its printed provider commands, run as printed, turn Claude on and "
          "Codex off, and the retried verify runs on Claude and advances")


def prove_infra_park(scratch):
    """Verify reports of an infra block, in different words, are one failure that the infra streak governs, never the same-failure cap: the backstop parks run-cap, after three unrelated failures and two reports, with a question
    that names the words, the reporter and the way out, and `show` prints it with its one option. The reporter is the
    provider each retry recorded, not the spans the claim holds: a Codex span beside the Claude reports is not named, and
    a Claude reporter has no switch step (a Codex-only one is in the ladder table). The infra question is chosen under the
    backstop, and the printed dismiss command, run as printed, cancels the parked issue."""
    for name, spans, unrelated in (("infra-claude", None, UNRELATED), ("infra-spans", CODEX, UNRELATED)):
        root, question, reason = parked_infra(scratch, name, spans, unrelated)
        text = question["q"]
        require(question["options"] == ["Retry"] and question["recommendation"] == "", f"{name}: question {question}")
        for part in ("The latest verify attempts produced no verdict", f"It said: {LONG_SHOWN}.", "Reported by: claude (the reporter"):
            require(part in text, f"{name}: {part!r} is not in {text!r}")
        require("switch" not in text and "codex" not in text, f"{name}: a switch step or another provider in {text!r}")
        require(reason.count("sandbox gone") == 1 and reason.endswith(f"; the claude session said: {LONG_SHOWN}") and len(reason) <= 1000,
                f"{name}: reason {reason!r}")
        shown = root.show()
        require(f"question: {text}" in shown and "option: Retry" in shown, f"{name}: show printed {shown!r}")
        require(TOKEN[:10] not in shown + text + reason + repr(root.claims()), f"{name}: the session's token reached show, the question or a claim")
        dismissed_by_its_command(root, text)
    print("PASS verify infra-block reports in different words park run-cap at the backstop, never as a repeat: the question "
          "names the session's words and the provider each report recorded, never a span's, and a dismiss command that works as printed")


def prove_recorded_floor(scratch):
    """The verify never runs below the difficulty its build recorded launching at, nor, for a build recorded before builds
    recorded it, below high when that build ran a Claude Opus model; a recorded value that is no difficulty is ignored."""
    def setting(value):
        return lambda conn, claim, result: result.update(difficulty=value)

    def historical(conn, claim, result):
        del result["difficulty"]
        conn.execute("UPDATE run_spans SET attrs = json_set(attrs, '$.model', ?) WHERE claim_id = ? AND kind = 'session'",
                     (OPUS, claim))

    for name, edit, row in (("recorded-high", setting("high"), (OPUS, "high")), ("historical-opus", historical, (OPUS, "high")),
                            ("recorded-ultra", setting("ultra"), (SONNET, "high")), ("recorded-7", setting(7), (SONNET, "high"))):
        require(recorded(scratch, name, edit, row[0]) == row, f"{name}: the verify was not launched at {row}")
    print("PASS a scope rating build and verify medium launches the verify at the high row when its build recorded "
          "difficulty high, or recorded none but ran claude-opus-5-5; a recorded 'ultra' or 7 is ignored (the medium row)")


def prove_autopilot(scratch):
    """Under an autopilot envelope of high, a rework's rebuild of a medium build launches at high, records it, and its
    verify launches at high although the scope rated verify medium. An old or unknown envelope is refused at start."""
    sessions = [built(3), {**REWORK, "model": SONNET}, {**built(2), "model": OPUS}, {**HONEST, "model": OPUS}]
    world, root = case(scratch, "autopilot", sessions, scoped=MEDIUM)
    host = json.loads((root.path / "host.json").read_text())
    (root.path / "host.json").write_text(json.dumps({**host, "autopilot": {"maxDifficulty": "high", "maxTurns": 400}}))
    result = root.worker()
    require_exit(result, 0, "autopilot")
    ticks = ("advance plan", "advance build", "advance verify", "advance build", "advance verify", "park merge")
    require(result.stdout == printed(root, *ticks), f"autopilot: the worker printed {result.stdout!r}")
    lines = [json.loads(line) for line in (root.state / "autopilot.jsonl").read_text().splitlines()]
    require([(line["laws"], line["outcome"], line["to"]["difficulty"]) for line in lines] == [(["difficulty"], "applied", "high")],
            f"autopilot: the log holds {lines}")
    builds = [run[2] for run in completed(root) if run[:2] == ("build", "verify")]
    require([build["difficulty"] for build in builds] == ["medium", "high"], f"autopilot: the builds recorded {builds}")
    require([launched(world, number) for number in (1, 2, 3, 4)] == [(SONNET, "high"), (SONNET, "high"), (OPUS, "high"), (OPUS, "high")],
            "autopilot: the sessions were launched as " + repr([launched(world, number) for number in (1, 2, 3, 4)]))
    sessions = [built(3), {**REWORK, "model": SONNET}, {**built(2), "model": SONNET}, {**HONEST, "model": SONNET}]
    world, root = case(scratch, "autopilot-capped", sessions, scoped=MEDIUM)
    host = json.loads((root.path / "host.json").read_text())
    (root.path / "host.json").write_text(json.dumps({**host, "autopilot": {"maxDifficulty": "medium", "maxTurns": 400}}))
    result = root.worker()
    require_exit(result, 0, "autopilot-capped")
    require(result.stdout == printed(root, *ticks), f"autopilot-capped: the worker printed {result.stdout!r}")
    lines = [json.loads(line) for line in (root.state / "autopilot.jsonl").read_text().splitlines()]
    require([(line["laws"], line["outcome"], line["to"]["difficulty"]) for line in lines] == [(["difficulty"], "refused", "high")],
            f"autopilot-capped: the log holds {lines}")
    builds = [run[2] for run in completed(root) if run[:2] == ("build", "verify")]
    require([build["difficulty"] for build in builds] == ["medium", "medium"], f"autopilot-capped: the builds recorded {builds}")
    require([launched(world, number) for number in (1, 2, 3, 4)] == [(SONNET, "high")] * 4,
            "autopilot-capped: the sessions were launched as " + repr([launched(world, number) for number in (1, 2, 3, 4)]))
    for name, envelope in (("old-envelope", {"maxModel": "opus", "maxTurns": 400}), ("unknown-envelope", {"maxDifficulty": "extreme", "maxTurns": 400}),
                           ("mixed-envelope", {"maxDifficulty": "high", "maxTurns": 400, "maxModel": "opus"}),
                           ("null-envelope", None)):
        world, root = case(scratch, name, [built(2)], scoped=MEDIUM)
        host = json.loads((root.path / "host.json").read_text())
        (root.path / "host.json").write_text(json.dumps({**host, "autopilot": envelope}))
        result = root.worker()
        require_exit(result, 2, name)
        require("autopilot" in result.stderr and not Path(f"{world.claude}.taken").exists() and not list(world.host.glob("claude.argv-*")),
                f"{name}: the worker started or did not name autopilot ({result.stderr!r})")
    print("PASS under an autopilot envelope of high, the rebuild after a rework of a medium build launches at the high row, the "
          "log holds one applied difficulty line, the rebuild records difficulty high and its verify launches at high although "
          "the scope rated verify medium; under an envelope of medium the raise is refused and logged, and the rebuild launches "
          "and records medium; an envelope naming maxModel (alone or beside maxDifficulty) or maxDifficulty extreme, or a null envelope, is refused at start naming autopilot")


def prove_retry_ceiling(scratch):
    for name, cap, start, expected in (("default", None, "high", "high"), ("opt-in", "max", "xhigh", "max")):
        choice = {"difficulty": start, "maxTurns": 20}
        sessions = [{**built(3), "model": OPUS}, {**REWORK, "model": OPUS},
                    {"turn_limit": True, "model": OPUS}, {**built(2), "model": OPUS}]
        world, root = case(scratch, f"retry-{name}", sessions, scoped={**TWO, "build": choice, "verify": choice})
        if cap:
            file = root.path / "host.json"
            file.write_text(json.dumps({**json.loads(file.read_text()), "autopilot": {"maxDifficulty": cap, "maxTurns": 400}}))
        ticks = root.ticks(5)
        require(ticks[-1] == f"advance {root.identifier} build", f"{name}: rebuild failed {ticks}")
        require(launched(world, 4) == (OPUS, expected), f"{name}: retry launched {launched(world, 4)}")
        argv = Path(f"{world.claude}.argv-4").read_text().splitlines()
        require(argv[argv.index("--max-turns") + 1] == "40", f"{name}: the difficulty ceiling suppressed turn doubling")
    print("PASS default High retry ceiling holds and an owner Max cap raises an X-high rebuild to Max")


def prove_continuation(scratch):
    """The real `builder_resume.launch` starts a conversation cold, resumes it after a rework under the same key, and starts
    cold when the record names another issue; a continuation needs a key."""
    try:
        Continuation("", True)
    except OracleProtocolError:
        pass
    else:
        raise AssertionError("an empty-key continuation was accepted")
    root = scratch / "continuation"
    repo = root / "clone"
    env = {"PATH": os.defpath, "HOME": str(root), "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
    repo.mkdir(parents=True)
    for args in (("init", "-q"), ("commit", "-q", "--allow-empty", "-m", "x")):
        subprocess.run(["git", *args], cwd=repo, env=env, check=True)
    controller = Controller(home=root, gh_bin=root / "gh", gh_config=root / "gh-config", runs=root / "runs", agent=agent_in(root))
    run = SimpleNamespace(repo=repo, path=root / "runs" / "one")
    first = {"id": "claim-1", "stage": "build", "claimedAt": 1}
    rework = {"id": "claim-2", "stage": "verify", "state": "completed", "nextStage": "build", "claimedAt": 2}

    def launch(issue, claim, runs):
        attempt = SimpleNamespace(job=SimpleNamespace(issue=SimpleNamespace(id=issue)), claim_id=claim, runs=tuple(runs))
        return builder_resume.launch(root, controller, attempt, run, "branch", "prompt")[0]

    key = "9c10a37a-3b19-5ba8-bfa3-ce6b85257d96"
    cold = launch("issue-1", "claim-1", [first])
    require(cold == Continuation(key, False), f"the first build did not start cold under the old key: {cold}")
    resumed = launch("issue-1", "claim-3", [first, rework, {"id": "claim-3", "stage": "build", "claimedAt": 3}])
    require(resumed == Continuation(key, True), f"the rework did not resume the same conversation: {resumed}")
    other = launch("issue-2", "claim-3", [first, rework, {"id": "claim-3", "stage": "build", "claimedAt": 3}])
    require(other.resume is False and other.key != key, f"a record naming another issue was resumed: {other}")
    print("PASS an empty-key continuation is refused at construction; the real builder-resume launch starts cold under the "
          "session key it always had, resumes it after a rework, and starts cold when the record names another issue")


def installed(scratch):
    require(Path(cli_worker.__file__).is_relative_to(sys.prefix), "not the installed wheel")
    for prove in (prove_infra_park, prove_infra_legacy, prove_codex_switch, prove_recorded_floor, prove_autopilot, prove_retry_ceiling, prove_continuation):
        prove(scratch)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--installed":
        installed(Path(sys.argv[2]))
    else:
        uv = shutil.which("uv")
        require(uv is not None, "uv is required to build the wheel proof")
        with TemporaryDirectory(prefix="lattice-verify-routing-") as directory:
            scratch = Path(directory).resolve()
            python = install_wheel(uv, scratch)
            env = {"PATH": os.defpath, "HOME": directory, "TMPDIR": directory}
            subprocess.run([python, "-B", SCRIPT, "--installed", scratch], cwd=scratch, env=env, check=True)
