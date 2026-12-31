"""Prove the worker builds a scoped change end to end, from an installed wheel: `change`, then `worker`, with scripted
stand-in sessions over a project that is a plain git folder. The session commits and writes a bundle; the controller checks it,
fetches it into its own clone as the ask's branch and only then moves the issue to stage verify. A bundle that is not the claim, a
build that changes nothing, one whose history does not hold the base or a head the session did not name is retried, and refused three
times leaves it stuck; a build that cannot proceed parks naming its blocker."""

from contextlib import closing
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Timer
from time import sleep

from http_oracle import require
from support import stand_in_session
from support.project_http import install_wheel
from support.worker_world import Root, World, amend_member, git, require_exit
from worker_scope import BUILD_MODEL as SONNET, CHANGE, SCOPE, SCOPE_MODEL, query

from lattice.cli import worker as cli_worker
from lattice.localqueue.queue import LOCAL_AGENT, capacity_for
from lattice.runner.guarded import TOOLS
from lattice.stages.consult import OWNER_ONLY, PROCEED
from lattice.state.database import open_db
from lattice.state.executors import write_quota_cache
from lattice.state.issues import create_issue, update_issue
from lattice.state.migrations import MIGRATIONS
from lattice.state.park import answer_park
from lattice.state.queue import DispatchConfig, QueueScope, claim_next
from lattice.state.settlement import complete_stage_job
from lattice.state.workflow import Context
from lattice.worker.journal import write_journal
from lattice.worker.scope import SCOPE_TOOLS

SCRIPT = Path(__file__).resolve()
BRANCH = "work/lat-1"
COMMIT = "git -c user.name=agent -c user.email=agent@example.test commit -q -m change"
# The base head is the one the prompt names in its freshness rule.
BASE = "@PROMPT(git merge --no-edit ([0-9a-f]{40}))@"
BUNDLE = [f"git merge -q --no-edit {BASE}", f"git bundle create -q ../brief/change.bundle {BASE}..HEAD"]
FIRST = ["printf 'one\\n' > change.txt", "git add -- change.txt", COMMIT, *BUNDLE]
# A retry continues the pushed branch.
AGAIN = ["printf 'two\\n' >> change.txt", "git add -- change.txt", COMMIT, *BUNDLE]
OPENED = {"status": "pr-opened", "head": "@HEAD", "questions": []}


INFRA = {"verdict": "infra-block", "reason": "held", "head": "@HEAD", "tier": "T1", "xreview": "not-run", "evidence": [],
         "findings": [], "questions": [], "gate": {"exit": None, "tree_clean_before": True, "tree_clean_after": True}}


def case(scratch, name, builds, scoped=SCOPE, filed=True):
    """A world and a root with one change filed (none when not `filed`), whose sessions are the scope, then each of the builds. The project
    is the shared folder, whose `gh` fails every call."""
    (scratch / name).mkdir()
    world = World(scratch / name)
    world.claude.write_text(f"#!{sys.executable}\n{Path(stand_in_session.__file__).read_text()}")
    scope = {"model": SCOPE_MODEL, "effort": "high", "tools": list(SCOPE_TOOLS), "output": scoped}
    sessions = [scope, *({"model": SONNET, "tools": list(TOOLS), **build} for build in builds)]
    Path(f"{world.claude}.json").write_text(json.dumps({"sessions": sessions}))
    return world, Root(world, "root", "change" if filed else None, CHANGE)


def clone_of(root):
    """The controller's clone of the shared folder, where a build's branch is kept until its change is delivered."""
    (clone,) = (root.path / "clones").glob("local-*")
    return clone


def branch_head(world):
    return git(world.home, world.origin, "rev-parse", f"refs/heads/{BRANCH}")


def kept_head(world, root):
    """The commit of a folder build's accepted work in the controller's clone, "" when it has none."""
    return git(world.home, clone_of(root), "for-each-ref", "--format=%(objectname)", f"refs/lattice/{BRANCH}-*")


def gh_called(world):
    """What a folder project asked `gh`, which it never needs."""
    return world.gh_calls.read_text() if world.gh_calls.exists() else ""


def stage(root):
    return root.show().splitlines()[1]


def prove_built(scratch):
    # Verify claims next; its session reports an infra block, a retry that waits 5 seconds, so the third tick is the last read.
    world, root = case(scratch, "built", [{"commands": FIRST, "output": OPENED, "effort": "medium", "observe": "test -f .git"}, {"output": INFRA, "effort": "medium", "observe": "test -d .git"}])  # the low row's effort, the scope having rated build and verify low
    lat = root.identifier
    require(root.ticks(3) == [f"advance {lat} plan", f"advance {lat} build", f"retry {lat} verify"], "the ticks were not scope, build, then verify's retry")
    head = kept_head(world, root)
    require(head != "" and root.show().splitlines()[:2] == ["status: todo", "stage: verify"], f"show printed {root.show()!r}")
    (built,) = query(root, "SELECT result FROM claims WHERE stage = 'build' AND state = 'completed'")
    result = json.loads(built[0])
    require("pr" not in result and result["head"] == head and result["output"] == {**OPENED, "head": head}, f"the build run holds {result}")
    spans = query(root, "SELECT name, input_tokens, json_extract(attrs, '$.model') FROM run_spans WHERE kind = 'session'")
    require(sorted(spans) == sorted([("scope", 12, SCOPE_MODEL), ("worker", 12, SONNET), ("worker", 12, SONNET)]),
            f"the session spans were {spans}")
    argv = Path(f"{world.claude}.argv-1").read_text().splitlines()
    added = {Path(argv[i + 1]) for i, flag in enumerate(argv) if flag == "--add-dir"}
    run = next(iter(added)).parent
    require(run.parent == root.runs and added == {run / "brief", run / "build.git"}, f"the build's workspace includes {added}")
    prompt = Path(f"{world.claude}.prompt-1").read_text()
    told = [text for text in ("git push", "pr create", "mutation") if text in prompt]
    require(not told and "git bundle create ../brief/change.bundle" in prompt, f"the build prompt tells the session {told} or no bundle")
    require(SCOPE["scope"] in prompt, "the build prompt lost the scope")
    require(git(world.home, world.folder, "branch", "--list", BRANCH) == "" and git(world.home, world.folder, "rev-parse", "main") == world.head,
            "the build touched the folder before its change was delivered")
    require(gh_called(world) == "", f"a folder build called gh: {gh_called(world)}")
    require(list((world.host / "controller-gh").iterdir()) == [], "the worker was given a gh login")
    root.require_clean("built")
    print("PASS a scoped change is built on a folder: the session writes a bundle and is told of no push, PR or mutation; the controller keeps "
          "its branch in its own clone, the folder and gh are untouched, the build run holds the head and show prints stage verify")


def prove_changed_files(scratch):
    """A build with no declared overlap uncovers one while a sibling is still verifying."""
    _, root = case(scratch, "changed-files", [{"commands": FIRST, "output": {**OPENED, "changedFiles": ["other.txt"]}}])
    machine = (DispatchConfig(capacity_for(3), {}, file_rule=True), QueueScope(LOCAL_AGENT, "lattice"))
    with closing(open_db(root.path / "db/lattice.sqlite")) as db:
        ctx = Context(db, lambda: datetime.now(UTC), "owner")
        parent = create_issue(ctx, {"projectId": "LAT", "title": "Two changes"})["identifier"]
        update_issue(ctx, root.identifier, {"parentId": parent, "description": json.dumps({"files": ["planned.txt"]})})

        def sibling(path):
            return create_issue(ctx, {"parentId": parent, "stage": "build", "title": path, "description": json.dumps({"files": [path]})})["identifier"]

        def claim(stage):
            return claim_next(ctx, *machine, stage=stage)

        def advance(job, stage, result):
            complete_stage_job(ctx, job["job"]["issue"]["identifier"], {
                "token": job["claim"]["token"], "reason": "proof", "result": result,
                **({"outcome": "advanced", "nextStage": stage} if stage else {"outcome": "done"}),
            }, machine=machine)

        first = sibling("CHANGE.txt")
        advance(claim("build"), "verify", {})
        active = claim("verify")
        require(root.ticks(2) == [f"advance {root.identifier} plan", f"advance {root.identifier} build"], "the second build did not finish")
        require(claim("verify")["job"] is None, "verification ignored a concurrent edit to its undeclared file")
        advance(active, "merge", {})
        require(claim("verify")["job"] is None, "the later build took precedence while the earlier waited for merge")
        prior = claim("merge")
        require(prior["job"]["issue"]["identifier"] == first, "the later build held off the earlier one")
        advance(prior, None, {"merge": "abc"})
        verify = claim("verify")
        require(verify["job"]["issue"]["identifier"] == root.identifier, "the later build did not become claimable")
        advance(verify, "merge", {})
        rival = sibling("change.txt")
        sibling("planned.txt")
        independent = sibling("other.txt")
        require(claim("build")["job"]["issue"]["identifier"] == independent, "idle merge did not hold exactly the planned and edited files")
        merging = claim("merge")
        require(claim("build")["job"] is None, "an active merge dropped its hold")
        advance(merging, None, {"merge": "def"})
        require(claim("build")["job"]["issue"]["identifier"] == rival, "a landed build still held its files")
    print("PASS an undeclared edit waits for an active or earlier build, holds through merge alongside unrelated work and releases on landing")


def first_attempt_on_claude(root):
    # Only Claude has measured headroom. Codex can still take over when the Claude stand-in returns its 429.
    write_quota_cache(root.path, [{"provider": "claude", "state": "connected",
                                  "windows": [{"window": "weekly", "usedPercent": 10}]}])


def local_codex_build(scratch, name, blocker_first=False):
    """A change whose routed Claude process hits quota, so its builds run on a stand-in Codex that answers like the
    real one (strict schema only, every key present). With `blocker_first` its first answer opens no PR yet reports a blocker."""
    world, root = case(scratch, name, [{"usage_limit": True}])
    sandbox = world.host / "sandbox-exec"
    sandbox.write_text('#!/bin/sh\nshift 2\nexec "$@"\n')
    sandbox.chmod(0o700)
    codex = world.host / "codex"
    codex.write_text(
        f"#!{sys.executable}\n"
        f"import json, pathlib, subprocess, sys\nsys.path.insert(0, {str(SCRIPT.parent)!r})\n"
        "from support.strict_schema import violations\n"
        "run = pathlib.Path.cwd().parent\n"
        "assert {pathlib.Path(sys.argv[i+1]) for i,arg in enumerate(sys.argv) if arg == '--add-dir'} == {run/'brief', run/'build.git'}\n"
        "sys.stdin.read()\n"
        # The real Codex refuses a schema outside its strict subset with an error event, turn.failed and exit 1.
        "schema = json.loads(pathlib.Path(sys.argv[sys.argv.index('--output-schema') + 1]).read_text())\n"
        "if violations(schema):\n"
        "    print(json.dumps({'type': 'thread.started', 'thread_id': 'x'}), json.dumps({'type': 'error', 'message': 'invalid_json_schema'}), "
        "json.dumps({'type': 'turn.failed', 'error': {'message': 'invalid_json_schema'}}), sep='\\n', flush=True)\n"
        "    sys.exit(1)\n"
        "runs = pathlib.Path(__file__).with_name('runs')\n"
        "first = not runs.exists()\n"
        "runs.touch()\n"
        "pathlib.Path('change.txt').write_text('local change' if first else 'local change again')\n"
        "subprocess.run(['git', 'add', 'change.txt'], check=True)\n"
        f"subprocess.run({COMMIT.split()!r}, check=True)\n"
        f"subprocess.run(['git', 'bundle', 'create', '../brief/change.bundle', '{world.head}..HEAD'], check=True)\n"
        "head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()\n"
        'output = {"status": "pr-opened", "head": head, "questions": [], "pr": None, "summary": None, "tests": None}\n'
        f"if first and {blocker_first!r}:\n"
        "    output['discovered'] = [{'kind': 'blocker', 'title': 'needs a tool', 'done_when': 'it is installed', 'evidence': "
        "[{'kind': 'command', 'command': 'which tool', 'result': 'none', 'path': None, 'line': None, 'observation': None}]}]\n"
        'for event in ({"type": "thread.started", "thread_id": "local-build"}, '
        '{"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(output)}}, '
        '{"type": "turn.completed", "usage": {"input_tokens": 2, "output_tokens": 1}}):\n'
        "    print(json.dumps(event), flush=True)\n"
    )
    codex.chmod(0o700)
    host_file = root.path / "host.json"
    host = json.loads(host_file.read_text())
    host_file.write_text(json.dumps({**host, "codexBin": str(codex), "sandboxExecBin": str(sandbox)}))
    first_attempt_on_claude(root)
    return world, root


def prove_local_quota_fallback(scratch):
    """A local build whose routed Claude process hits quota advances on Codex with a real bundle."""
    world, root = local_codex_build(scratch, "local-fallback")
    lat = root.identifier
    ticks = root.ticks(2)
    require(ticks == [f"advance {lat} plan", f"advance {lat} build"], f"local quota fallback failed: {ticks}, {root.claims()}")
    argv = Path(f"{world.claude}.argv-1").read_text().splitlines()
    require("--no-session-persistence" in argv and not {"--session-id", "--resume"} & set(argv),
            "the local Claude build was bound to a session")
    require(not (root.state / "builder-resume").exists(), "the local build wrote a resume record")
    (build,) = query(root, "SELECT result FROM claims WHERE stage = 'build' AND state = 'completed'")
    result = json.loads(build[0])
    require("pr" not in result and result["head"] != world.head, f"the local build handoff was {result}")
    require(None not in result["output"].values(), f"the Codex build's null keys reached the handoff: {result['output']}")
    print("PASS a local build reaches verify on Codex after Claude hits quota, with no Claude session or resume state")


def prove_local_contradictory_answer(scratch):
    """A Codex build answer that opens a PR and reports a blocker breaks the build schema, which Codex does not enforce: the
    session is retried, nothing advances to verify and no worker pause starts; the honest answer after it proceeds."""
    world, root = local_codex_build(scratch, "local-contradiction", blocker_first=True)
    lat = root.identifier
    ticks = root.ticks(3)
    require(ticks == [f"advance {lat} plan", f"retry {lat} build", f"advance {lat} build"], f"the contradictory answer was not retried: {ticks}, {root.claims()}")
    require(("released", "retry", None, "invalid oracle output") in root.claims(), f"the refused answer was not a plain retry: {root.claims()}")
    (build,) = query(root, "SELECT result FROM claims WHERE stage = 'build' AND state = 'completed'")
    require("discovered" not in json.loads(build[0])["output"], f"the build handoff was {build[0]}")
    require(Path(world.host / "runs").exists(), "the stand-in Codex never ran")
    root.require_clean("contradictory answer")
    print("PASS a Codex build answer that opens a PR and reports a blocker is refused against the build schema and retried, "
          "and the honest answer after it reaches verify")


def prove_stripped_cache_starts_fresh(scratch):
    """A session that strips the permissions of its run's cache folder (an agent may) leaves a run no other session can be armed in: the next
    build starts in a fresh one. It is never a Lattice defect: the worker is not paused and no Traceback appears."""
    world, root = case(scratch, "stripped-cache", [{"usage_limit": True, "observe": "chmod 000 ../cache"}, {"commands": FIRST, "output": OPENED}])
    try:
        require(root.ticks(2) == [f"advance {root.identifier} plan", f"usage {root.identifier} build"], f"the limit was not a hold: {root.claims()}")
        ticks = root.ticks(1)
        require(ticks == [f"advance {root.identifier} build"], f"the stripped cache folder stopped the next build: {ticks}, {root.claims()}")
        require(not root.journal().get("paused"), f"the journal holds a pause: {root.journal()}")
    finally:
        for cache in root.runs.glob("*/cache"):
            cache.chmod(0o700)
    print("PASS a cache folder a session stripped of permissions does not stop the next build, and the worker is not paused")


def prove_init_refusals(scratch):
    world, root = case(scratch, "init-refusals", [{"commands": FIRST, "output": OPENED}])
    amend_member(root, installDomains=["registry.example.test"])
    result = root.run("init", "--repo", "lattice")
    require(result.returncode == 2 and "installDomains: unknown key" in result.stderr, f"a removed installDomains key was accepted: {result.stderr!r}")
    print("PASS a profile that still carries installDomains is refused at init, naming it")
    world, root = case(scratch, "removed-key", [{"commands": FIRST, "output": OPENED}])
    host = json.loads((root.path / "host.json").read_text())
    (root.path / "host.json").write_text(json.dumps({**host, "agentGithubConfigDir": str(world.host / "controller-gh")}))
    result = root.worker()
    require(result.returncode == 2 and "agentGithubConfigDir" in result.stderr and not Path(f"{world.claude}.argv-1").exists(),
            f"a host.json naming the removed agentGithubConfigDir was accepted: {result.stderr!r}")
    print("PASS a host.json that still names agentGithubConfigDir is refused at worker start, naming the key")


def blocked(count):
    """A blocked result with `count` non-blocking questions and a follow-up, then a blocker, among what it discovered."""
    questions = [{"q": f"note {number}", "options": [], "recommendation": "", "blocking": False} for number in range(count)]
    discovered = [{"kind": "follow-up", "title": "tidy"}, {"kind": "blocker", "title": "no network"}]
    return {"status": "blocked", "pr": None, "head": None, "questions": questions, "discovered": discovered}


def deciding(option, confidence=0.9):
    """A decider's tool-free session answering `option`."""
    return {"effort": "medium", "tools": [], "output": {"option": option, "confidence": confidence, "reason": "the ask settles it"}}


def asking_about(question, options, recommendation="A"):
    return {"status": "needs-input", "pr": None, "head": None, "discovered": [],
            "questions": [{"q": question, "options": options, "recommendation": recommendation, "blocking": True}]}


def owner_parks(root):
    """The parks that wait for the owner: owner releases that are neither answered by Lattice nor a closing."""
    return query(root, "SELECT code, oracle_verdict FROM claims WHERE kind = 'owner' AND oracle_verdict IS NOT 'answered'")


def prove_blocked(scratch):
    """k19: a build `blocked` with no evidenced blocker is decided like a question, offered the one option to proceed and the
    owner-only one, and creates no owner park: the rebuild is told the decision as binding and opens its PR. (An evidenced
    blocker still files its issue: agent_summary.py.)"""
    world, root = case(scratch, "blocked", [{"commands": [], "output": blocked(0)}, deciding(PROCEED), {"commands": FIRST, "output": OPENED}])
    lat = root.identifier
    require(root.ticks(3) == [f"advance {lat} plan", f"park {lat} build", f"advance {lat} build"], f"blocked: claims {root.claims()}")
    require(owner_parks(root) == [] and lat not in root.run("list", "--parked").stdout, f"blocked: a park waits for the owner: {owner_parks(root)}")
    require(stage(root) == "stage: verify", f"blocked: show printed {root.show()!r}")
    asked = Path(f"{world.claude}.prompt-2").read_text()
    require(PROCEED in asked and OWNER_ONLY in asked and "no network" in asked, "blocked: the decider was not offered the proceed and owner-only options")
    rebuild = Path(f"{world.claude}.prompt-3").read_text()
    require("The decision is binding" in rebuild and f"Answer: {PROCEED}" in rebuild, "blocked: the rebuild's prompt lacks the binding decision")
    root.require_clean("blocked")
    print("PASS a blocked build with no evidenced blocker is decided like a question and parks nothing for the owner: the rebuild is "
          "told the decision as binding")


def prove_pm_carries_decisions(scratch):
    first = asking_about("Use A or B?", ["A", "B"])
    second = asking_about("Which format?", ["json", "csv"], "json")
    world, root = case(scratch, "pm", [{"output": first}, deciding("B"), {"output": second}, deciding("csv"),
                                      {"commands": FIRST, "output": OPENED}])
    lat = root.identifier
    require(root.ticks(4) == [f"advance {lat} plan", f"park {lat} build", f"park {lat} build", f"advance {lat} build"],
            f"PM did not unblock both decisions: {root.claims()}")
    state = decided_state(world, 4)
    require(state["workflow"]["ask"] == lat and state["answers"] == [["Use A or B?", "B"]], f"lost PM context: {state}")
    prompt = Path(f"{world.claude}.prompt-5").read_text()
    require("Answer: B" in prompt and "Answer: csv" in prompt and not owner_parks(root), "a choice was lost or sent to the owner")
    root.require_clean("pm")
    print("PASS two distinct PM decisions survive separate worker runs and unblock the same build without owner input")


def prove_decided(scratch):
    """No `decide` key in host.json: a park whose one blocking question offers options goes to the decider's tool-free session.
    A token in an option, straddling the option's 300-character cut, reaches neither the decider nor the stored park."""
    token = "gh" + "p_" + "A1b2" * 9
    leaking = "c" * 264 + " " + token
    asked = {"status": "needs-input", "pr": None, "head": None, "discovered": [],
             "questions": [{"q": "Use A or B?", "options": ["A", "B", leaking], "recommendation": "A", "blocking": True}]}
    first_try = {"model": "claude-sonnet-5-5", "effort": "medium", "tools": [], "usage_limit": True}
    world, root = case(scratch, "decided", [{"commands": [], "output": asked}, first_try, {"commands": [], "output": asked}])  # the rebuild asks again
    codex = world.host / "codex"
    codex.write_text(
        f"#!{sys.executable}\nimport json, sys\n"
        f'prompt = sys.stdin.read()\nassert "Use A or B?" in prompt and {token[:30]!r} not in prompt\n'
        'assert "--skip-git-repo-check" in sys.argv and "--disable" not in sys.argv and "--ignore-user-config" not in sys.argv\n'
        'answer = {"option": "B", "confidence": 0.9, "reason": "B is what the repo uses"}\n'
        'print(json.dumps({"type": "thread.started"}))\n'
        'print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(answer)}}))\n'
        'print(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 7, "output_tokens": 3}}))\n'
    )
    codex.chmod(0o700)
    host_file = root.path / "host.json"
    host_file.write_text(json.dumps({**json.loads(host_file.read_text()), "codexBin": str(codex)}))
    first_attempt_on_claude(root)
    require(root.ticks(2) == [f"advance {root.identifier} plan", f"park {root.identifier} build"],
            f"the parked build's consultation did not complete: {root.claims()}")
    spans = query(root, "SELECT status, input_tokens FROM run_spans WHERE kind = 'session'")
    require(("error", 0) in spans and ("ok", 7) in spans, f"decided: the attempted sessions' usage was {spans}")
    result = root.worker()
    require_exit(result, 0, "decided")
    require(result.stdout == f"park {root.identifier} build\nidle\n", f"decided: the worker printed {result.stdout!r}")
    require(Path(f"{world.claude}.taken").read_text() == "4", "decided: not scope, build, rate-limited Claude decision and the rebuild")
    first, second = query(root, "SELECT result FROM claims WHERE state = 'released' AND kind = 'owner' ORDER BY rowid")
    decided, closing = json.loads(first[0]), json.loads(second[0])
    require(token[:30] not in repr(root.claims()) + first[0] + second[0], f"decided: a park stored the token: {first[0]}")
    require(root.claims()[-1][:3] == ("released", "owner", "needs-input") and "Use A or B?" in closing["questions"][0]["q"] and "answers" not in closing,
            f"decided: the repeat did not reach the owner with its question: {closing}")
    require(owner_parks(root) == [("needs-input", "owner-only")], f"decided: the owner is asked {owner_parks(root)}")
    require("The decision is binding" in Path(f"{world.claude}.prompt-3").read_text() and "Answer: B" in Path(f"{world.claude}.prompt-3").read_text(),
            "decided: the rebuild's prompt lacks the binding decision")
    require(decided["answeredBy"] == "oracle" and decided["answers"] == [{"index": 0, "answer": "B"}], f"decided: the park holds {decided}")
    (record,) = [json.loads(line) for line in (root.state / "team.jsonl").read_text().splitlines()]
    require(record["kind"] == "decide" and record["verdict"]["option"] == "B" and f"decide:{record['id']}" in decided["evidence"][0]["cites"], f"decided: the log holds {record}")
    root.require_clean("decided")
    print("PASS k4: a rate-limited Claude consultation falls back to Codex, records both sessions, and logs the one accepted option; "
          "the rebuild is told it as binding and, asking again, waits for the owner before a second decision")


def prove_undecided(scratch):
    """k5: a question decided below 0.8 is released as a retry that binds nothing, whatever the session recommended: the next prompt
    holds no decision block, and only a second question at the stage reaches the owner."""
    asked = asking_about("Which credentials should the deploy use?", ["A", "B"], recommendation="A: edit the production deploy credentials")
    world, root = case(scratch, "undecided", [{"commands": [], "output": asked}, deciding("A", 0.5), {"commands": [], "output": asked}])
    lat = root.identifier
    result = root.worker()
    require_exit(result, 0, "undecided")
    require(result.stdout.splitlines() == [f"advance {lat} plan", f"retry {lat} build", f"park {lat} build", "idle"], f"undecided: the worker printed {result.stdout!r}")
    require(Path(f"{world.claude}.taken").read_text() == "4", "undecided: not scope, build, one decision and the second build")
    rebuild = Path(f"{world.claude}.prompt-3").read_text()
    require("lattice-decision" not in rebuild and "production deploy credentials" not in rebuild and "binding" not in rebuild, "undecided: the next prompt holds a decision block")
    require(root.claims()[1][1] == "retry" and root.claims()[1][3].startswith("undecided question: ") and owner_parks(root) == [("needs-input", "owner-only")], f"undecided: claims {root.claims()}")
    root.require_clean("undecided")
    print("PASS k5: a question decided below 0.8 is a retry with no decision block, and a second question at the stage waits for the owner")


def prove_owner_only(scratch):
    """k6: a question decide maps to the owner-only option parks with oracle verdict owner-only; the owner's answer re-runs the
    stage, and the resumed session asking for the same thing is the owner's again, with no second decision."""
    asked = asking_about("The deploy needs the production API key: wait or mock it?", ["wait", "mock it"], recommendation="mock it")
    world, root = case(scratch, "owner-only", [{"commands": [], "output": asked}, deciding(OWNER_ONLY), {"commands": [], "output": asked}])
    lat = root.identifier
    require(root.ticks(2) == [f"advance {lat} plan", f"park {lat} build"], f"owner-only: claims {root.claims()}")
    require(owner_parks(root) == [("needs-input", "owner-only")], f"owner-only: parks {owner_parks(root)}")
    again = root.worker()
    require_exit(again, 0, "owner-only")
    require(again.stdout == "idle\n" and Path(f"{world.claude}.taken").read_text() == "3" and len(owner_parks(root)) == 1, f"owner-only: a second run printed {again.stdout!r}")
    require_exit(root.run("answer", lat, "wait: the key is in the CI secrets, use it there"), 0, "owner-only answer")
    resumed = root.worker()
    require_exit(resumed, 0, "owner-only resumed")
    require(resumed.stdout == f"park {lat} build\nidle\n" and Path(f"{world.claude}.taken").read_text() == "4", f"owner-only: the resumed worker printed {resumed.stdout!r}")
    require("owner-answer" in Path(f"{world.claude}.prompt-3").read_text(), "owner-only: the rebuild was not told the owner's answer")
    require(owner_parks(root) == [("needs-input", "owner-only")] * 2, f"owner-only: claims {root.claims()}")
    root.require_clean("owner-only")
    print("PASS k6: the owner-only option parks with oracle verdict owner-only, the owner's answer re-runs the build, and the same request "
          "again is the owner's with no second decision")


def prove_decision_sees_exclusions(scratch):
    """The decider is told what the assigned scope excludes, and that an option outside it must not be chosen."""
    asked = asking_about("Touch the CI workflow too?", ["touch it", "leave it"])
    world, root = case(scratch, "exclusions", [{"commands": [], "output": asked}, deciding("leave it", 0.5)],
                       scoped={**SCOPE, "out_of_scope": ["Editing .github/workflows files"]})
    require(root.ticks(2) == [f"advance {root.identifier} plan", f"retry {root.identifier} build"], f"exclusions: claims {root.claims()}")
    seen = Path(f"{world.claude}.prompt-2").read_text()
    require("Editing .github/workflows files" in seen and "out_of_scope" in seen and "outside its scope" in seen,
            "exclusions: the decider was not told the assigned scope's exclusions")
    root.require_clean("exclusions")
    print("PASS the decider's input carries the assigned scope's exclusions and the rule against choosing an option outside it")


def decided_state(world, number):
    """The state the decider was handed in its prompt: JSON inside the JSON the prompt quotes."""
    prompt = Path(f"{world.claude}.prompt-{number}").read_text()
    asked, _ = json.JSONDecoder().raw_decode(prompt[prompt.index('{"question"'):])
    return json.loads(asked["state"])


EXCLUDED = ["Editing .github/workflows files", "Editing anything under services/api, including its tests and its generated clients"]
BOUNDARY = "Only change the web client. Do not edit the API. " * 40


def prove_state_keeps_exclusions(scratch):
    """Long non-ASCII done_when items are cut to fit; the decider's state stays valid JSON and keeps the full exclusions and boundary."""
    asked = asking_about("Touch the CI workflow too?", ["touch it", "leave it"])
    boundary = BOUNDARY + "é" * 2500  # fits STATE_CHARS as text, not once json.dumps escapes each é to six characters
    world, root = case(scratch, "state-cut", [{"commands": [], "output": asked}, deciding("leave it", 0.5)],
                       scoped={**SCOPE, "done_when": ["é" * 500] * 12, "scope": boundary, "out_of_scope": EXCLUDED})
    require(root.ticks(2) == [f"advance {root.identifier} plan", f"retry {root.identifier} build"], f"state-cut: claims {root.claims()}")
    state = decided_state(world, 2)
    require(state["out_of_scope"] == EXCLUDED and state["recommendation"] == "A", f"state-cut: the decider's state is {state}")
    require(state["scope"] == boundary and "redirect" not in state, f"state-cut: the decider's state is {state}")
    require(0 < len(state["done_when"]) < 12, f"state-cut: done_when was not cut to fit: {len(state['done_when'])} kept")
    root.require_clean("state-cut")
    print("PASS long non-ASCII done_when items are cut before the decider's state is serialised: valid JSON holding the full exclusions")


def prove_redirect_reopens_the_ask(scratch):
    """The owner redirects a build parked as owner-only; the build under the new direction asks again and that question is decided,
    not closed: a redirect ends the window the ladder counts questions in."""
    asked = asking_about("Use A or B?", ["A", "B"])
    world, root = case(scratch, "redirected", [{"commands": [], "output": asked}, deciding(OWNER_ONLY)])
    lat = root.identifier
    require(root.ticks(2) == [f"advance {lat} plan", f"park {lat} build"], f"redirected: claims {root.claims()}")
    tag = {"model": SCOPE_MODEL, "effort": "high", "tools": list(SCOPE_TOOLS), "output": SCOPE}
    build = {"model": SONNET, "tools": list(TOOLS), "commands": [], "output": asked}
    Path(f"{world.claude}.taken").unlink()
    Path(f"{world.claude}.json").write_text(json.dumps({"sessions": [tag, build, {"model": SONNET, **deciding("A")}]}))
    token = "ghp_" + "a" * 36
    require_exit(root.run("redirect", lat, f"Use A, whatever the plan said. {token}"), 0, "redirect")
    require(root.ticks(2) == [f"advance {lat} plan", f"park {lat} build"], f"redirected: claims {root.claims()}")
    require(len((root.state / "team.jsonl").read_text().splitlines()) == 2, "redirected: the question under the new direction was not decided")
    redirect = decided_state(world, 2).get("redirect")
    require(redirect == "Use A, whatever the plan said. [hidden]", f"redirected: the decider was shown the redirect {redirect!r}")
    root.require_clean("redirected")
    print("PASS a redirect ends the ladder's window: the first build question under the owner's new direction is decided, not closed")


def prove_overridden_decision(scratch):
    """An owner's override of the decided answer does not make the stage's next question a first one: it is the owner's."""
    asked = asking_about("Use A or B?", ["A", "B"])
    world, root = case(scratch, "overridden", [{"commands": [], "output": asked}, deciding("B"), {"commands": [], "output": asked}])
    lat = root.identifier
    require(root.ticks(2) == [f"advance {lat} plan", f"park {lat} build"], f"overridden: claims {root.claims()}")
    ((park,),) = query(root, "SELECT id FROM claims WHERE kind = 'owner' AND state = 'released'")
    with closing(open_db(root.path / "db/lattice.sqlite")) as db:
        answer_park(Context(db, lambda: datetime.now(UTC), "owner"), lat, park, [{"index": 0, "answer": "A"}])
    result = root.worker()
    require_exit(result, 0, "overridden")
    require(result.stdout == f"park {lat} build\nidle\n", f"overridden: the worker printed {result.stdout!r}")
    require(len((root.state / "team.jsonl").read_text().splitlines()) == 1, "overridden: the question was decided a second time")
    root.require_clean("overridden")
    print("PASS a decided answer the owner overrode still counts as the stage's asked question: the repeat is the owner's, with one decision logged")


def prove_refusals_count_to_the_issue(scratch):
    # A bundle whose head is not the claim, refused twice in a row, is the issue's own failure: the ask, of one block and so never planned again, is stuck
    # and the slot stays open.
    other = {"commands": FIRST, "output": {**OPENED, "head": "0" * 40}}
    world, root = case(scratch, "refused", [other] * 2)
    with closing(open_db(root.path / "db/lattice.sqlite")) as db, db:
        db.execute("UPDATE issues SET execution_settings = ?", (json.dumps({"maxBlocks": 1}),))
    result = root.worker()
    require_exit(result, 0, "two refusals")
    lat = root.identifier
    require(result.stdout.splitlines() == [f"advance {lat} plan", f"retry {lat} build", f"park {lat} build", "idle"],
            f"the worker printed {result.stdout!r}")
    require([claim[3] for claim in root.claims()[1:2]] == ["build check failed: head"], f"claims {root.claims()}")
    require(root.journal()["infraStreak"] == 0 and not root.journal().get("paused"), f"journal {root.journal()}")
    require(root.claims()[-1][:3] == ("released", "owner", "stuck"), f"claims {root.claims()}")
    require(kept_head(world, root) == "" and gh_called(world) == "", f"a refused bundle was kept or gh was called: {gh_called(world)}")
    require(root.show().splitlines()[0] == "status: backlog" and "question: The build stage failed the same way repeatedly. The last failure was `build check failed: head`"
            in root.show(), f"show printed {root.show()!r}")
    root.require_clean("two refusals")
    print("PASS a bundle whose head is not the claimed head is retried as `build check failed: head`, never pushed; two such "
          "refusals count toward the issue's failure window only: it is stuck on the second and the slot never pauses")


def prove_unusable_bundles(scratch):
    """A build that changes nothing (no commit past the base, so no bundle) and one whose commit is not on the ask's base (an unrelated
    history) are retried, keep nothing in the clone and call no gh."""
    unrelated = ["git checkout -q --orphan elsewhere", "printf 'x\\n' > change.txt", "git add -- change.txt", COMMIT, "git bundle create -q ../brief/change.bundle HEAD"]
    for name, commands, field in (("nothing-built", [], "bundle"), ("off-base", unrelated, "baseCommit")):
        world, root = case(scratch, name, [{"commands": commands, "output": OPENED}])
        lat = root.identifier
        require(root.ticks(2) == [f"advance {lat} plan", f"retry {lat} build"], f"{name}: claims {root.claims()}")
        require(root.claims()[-1][3] == f"build check failed: {field}", f"{name}: claims {root.claims()}")
        require(kept_head(world, root) == "" and gh_called(world) == "", f"{name}: a branch was kept or gh called: {gh_called(world)}")
        root.require_clean(name)
    print("PASS a build that changes nothing is retried as `build check failed: bundle`, and one whose commit is not on the base as "
          "`build check failed: baseCommit`, with no branch kept")


def prove_build_infra_close(scratch):
    """Two build reports of an infra block stop nothing; the third, in different words, leaves the ask stuck with a question that names
    the stage, the words and the provider (the worker's streak cleared by hand, as a success between would)."""
    said = ("registry unreachable", "registry still unreachable", "registry down", "registry is down", "registry offline", "registry gone")
    blocks = [{"commands": [], "output": {"status": "infra-block", "questions": [{"q": words, "options": [], "recommendation": "", "blocking": True}]}}
              for words in said]
    world, root = case(scratch, "build-infra", blocks)
    require(len(root.ticks(3)) == 3, "the plan and first two build reports did not run")
    require(not query(root, "SELECT 1 FROM claims WHERE kind = 'owner'"), "two reports stopped the issue")
    write_journal(root.state / "journal.json", {**root.journal(), "infraStreak": 0})
    require(root.ticks(1) == [f"park {root.identifier} build"], f"build-infra: the third report did not stop it: {root.claims()}")
    (stuck,) = [json.loads(result) for (result,) in query(root, "SELECT result FROM claims WHERE code = 'stuck'")]
    text = stuck["questions"][0]["q"]
    for part in ("The latest build attempts could not run", "It said: registry down.", "Reported by: claude (the reporter"):
        require(part in text, f"build-infra: {part!r} is not in {text!r}")
    require("switch" not in text, f"build-infra: a switch step in {text!r}")
    require(root.claims()[-1][3].endswith("; the claude session said: registry down"), f"build-infra: reason {root.claims()[-1]}")
    require(root.show().splitlines()[0] == "status: backlog" and f"question: {text}" in root.show(), f"build-infra: show printed {root.show()!r}")
    root.require_clean("build-infra")
    print("PASS the third build infra-block report in different words leaves the ask stuck (two do not) with a question that names the stage, the "
          "words and the provider")


def prove_newer_schema(scratch):
    """A deployed build's command can upgrade the database while a session runs: the worker that was already running still settles it,
    and a process started after refuses the newer schema."""
    world, root = case(scratch, "newer-schema", [{"commands": FIRST, "output": OPENED, "effort": "medium", "hold": True}])
    worker = subprocess.Popen(root.command("worker", "--repo", "lattice"), cwd=world.scratch, env=root.env(),
                              stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    guard = Timer(120, worker.kill)
    guard.start()
    try:
        require(worker.stdout.readline().strip() == f"advance {root.identifier} plan", "the scope did not run")
        while not (held := list(world.claude.parent.glob(f"{world.claude.name}.held-*"))):
            require(worker.poll() is None, "the build session never held")
            sleep(0.05)
        with closing(sqlite3.connect(root.path / "db/lattice.sqlite", autocommit=True)) as db:
            db.execute("ALTER TABLE issues ADD COLUMN next_release TEXT")
            db.execute(f"PRAGMA user_version = {len(MIGRATIONS) + 1}")
        held[0].with_name(held[0].name.replace(".held-", ".release-")).touch()
        require(worker.stdout.readline().strip() == f"advance {root.identifier} build", f"the finished build was lost: {root.claims()}")
    finally:
        guard.cancel()
        worker.kill()
        worker.wait()
        worker.stdout.close()
    listed = root.run("list")
    require(listed.returncode == 2 and str(len(MIGRATIONS) + 1) in listed.stderr, f"a new process read the newer schema: {listed}")
    print("PASS a worker already running settles its session after a newer build upgrades the database, and a new process refuses that schema")


def installed(scratch):
    require(Path(cli_worker.__file__).is_relative_to(sys.prefix), "not the installed wheel")
    prove_changed_files(scratch)
    for prove in (prove_built, prove_local_quota_fallback, prove_local_contradictory_answer, prove_stripped_cache_starts_fresh, prove_init_refusals, prove_blocked, prove_pm_carries_decisions, prove_decided, prove_undecided, prove_owner_only, prove_decision_sees_exclusions, prove_overridden_decision, prove_redirect_reopens_the_ask, prove_state_keeps_exclusions, prove_refusals_count_to_the_issue, prove_unusable_bundles, prove_build_infra_close, prove_newer_schema):
        prove(scratch)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--installed":
        installed(Path(sys.argv[2]))
    else:
        uv = shutil.which("uv")
        require(uv is not None, "uv is required to build the wheel proof")
        with TemporaryDirectory(prefix="lattice-build-") as directory:
            scratch = Path(directory).resolve()
            python = install_wheel(uv, scratch)
            env = {"PATH": os.defpath, "HOME": directory, "TMPDIR": directory}
            subprocess.run([python, "-B", SCRIPT, "--installed", scratch], cwd=scratch, env=env, check=True)
