"""Prove an agent's summary reaches the stored result only when it is clean, and never changes what a run does, from an
installed wheel: scripted stand-in sessions run through the real stream, controller and database. A scope, build, verify,
planner and answer session each add a `summary`; a multi-line one is stored with its line breaks, its spacing inside each
line collapsed and blank lines dropped (a GitHub token in it as [hidden]) at `result.summary` (scope, plan, answer) or
`result.output.summary` (build, verify). Bad input: a summary of 601 characters, empty, blank, a number, an object, a bell, a
lone carriage return among line breaks or a lone surrogate, or one that would push the stored result near its cap, is dropped and the run advances or completes exactly as with no summary. The prompts of the
scope, build, verify, plan and answer sessions ask for one, the critic's does not, and the transport schemas declare it
with no type or bound."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from http_oracle import require
from support import stand_in_session
from support.plan_world import defect, review
from support.project_http import install_wheel
from support.published import rows
from support.worker_world import World
from worker_build import FIRST, OPENED, blocked, case as build_case
from worker_plan import planning, prompt, scope as plan_scope, scripted, world_and_root
from worker_scope import INFORMATION_CHECK, SCOPE, asked, change, query, sized
from worker_verify import FOUND, HONEST, REWORK, TWO, built, case as verify_case

from lattice.cli import worker as cli_worker
from lattice.domain.summary import SUMMARY_RULE
from lattice.state.result_json import MAX_RESULT_BYTES
from lattice.worker.oracle import ORACLE_TOOLS, InvalidOracleOutput, _parse
from lattice.worker.scope import parse_scope_output

SCRIPT = Path(__file__).resolve()
SAID = "  **I   renamed\r\nthe helper.**  \n\n \n**Proof:** \t I checked it.\n"
CLEAN = "**I renamed\nthe helper.**\n**Proof:** I checked it."
TOKEN = "ghp_" + "a" * 36
LONG = "**I did it.**\n" + "\n".join(f"**{tag}:** " + "w" * 125 for tag in ("What", "How", "Why", "Proof"))
BAD = {
    "601 characters": "x" * 601, "empty": "", "blank": " \n\t ", "number": 7, "object": {"said": "I did it."},
    "control character": "I did it.\x07", "lone surrogate": "I did it \ud800",
    "lone carriage return": "**I did it.**\n**What:** a\rb\n**Proof:** ok",
}


def require_rule(prompt_text, name, asked=True):
    require((SUMMARY_RULE in prompt_text) == asked, f"the {name} prompt {'lacks' if asked else 'holds'} the summary rule")


def prove_prompts_and_schemas(world):
    """Every model role but the critic is told what a summary is; the build schema declares it as a bare optional property."""
    for number, name in ((0, "scope"), (1, "build"), (2, "verify")):
        require_rule(Path(f"{world.claude}.prompt-{number}").read_text(), name)
    argv = Path(f"{world.claude}.argv-1").read_text().splitlines()
    build = json.loads(argv[argv.index("--json-schema") + 1])["properties"]["output"]
    blocked = next(branch for branch in build["oneOf"] if branch["properties"]["status"]["const"] == "blocked")
    for schema in (build, blocked):
        require(schema["properties"]["summary"] == {"description": SUMMARY_RULE} and "summary" not in schema["required"],
                f"the build schema declares {schema['properties'].get('summary')}")
    print("PASS the scope, build and verify prompts hold the summary rule; the build schema (top level and its blocked "
          "branch) declares summary as a bare optional property")


def stored(root, stage):
    (found,) = query(root, f"SELECT result FROM claims WHERE stage = '{stage}' AND state = 'completed' ORDER BY claimed_at")[-1:]
    return json.loads(found[0])


def prove_chain(scratch):
    """Build and verify through a real DB: each one's summary is stored cleaned beside its output, and the issue reaches verify."""
    builds = [{**built(2), "output": {**OPENED, "summary": SAID}, "effort": "medium"},
              {**HONEST, "output": {**HONEST["output"], "summary": f"**I checked it.**\n**Proof:** {TOKEN}"}, "effort": "medium"}]
    world, root = verify_case(scratch, "chain", builds, scoped={**TWO, "summary": SAID})
    lat = root.identifier
    require(root.ticks(3) == [f"advance {lat} plan", f"advance {lat} build", f"advance {lat} verify"], "the chain did not reach verify")
    require(stored(root, "plan")["summary"] == CLEAN, "the scope claim lost its summary")
    require(stored(root, "build")["output"]["summary"] == CLEAN, "the build claim lost its summary")
    require(stored(root, "verify")["output"]["summary"] == "**I checked it.**\n**Proof:** [hidden]", "the verify claim's token was not hidden")
    root.require_clean("chain")
    print("PASS scope, build and verify summaries are stored cleaned: line breaks kept, spacing inside lines collapsed, a GitHub token hidden, at result.summary "
          "(scope) and result.output.summary (build, verify), and the issue still reaches verify")
    return world


def slug(name):
    return name.replace(" ", "-")


def prove_build_bad(scratch):
    """A bad or oversized summary is dropped and the build still advances to verify, with the rest of its output."""
    cases = {name: {**OPENED, "summary": value} for name, value in BAD.items()} | {"absent": OPENED}
    # An output so near the cap that even a short summary would leave the stored result too little room.
    cases["near the cap"] = {**OPENED, "discovered": [{"kind": "follow-up", "title": "x" * (MAX_RESULT_BYTES - 1_100)}], "summary": "I did it."}
    for name, output in cases.items():
        world, root = build_case(scratch, f"build-{slug(name)}", [{"commands": FIRST, "output": output, "effort": "medium"}])
        lat = root.identifier
        require(root.ticks(2) == [f"advance {lat} plan", f"advance {lat} build"], f"{name}: the build did not advance")
        run = stored(root, "build")
        kept = run["output"]
        require("\ud800" not in json.dumps(kept) and kept.get("summary") in (None, "I did it ?"), f"{name}: the build stored {kept.get('summary')!r}")
        require(kept["status"] == "pr-opened" and len(run["head"]) == 40 and "pr" not in run and ("discovered" in kept) == (name == "near the cap"),
                f"{name}: the build run holds {kept}")
        root.require_clean(name)
    print("PASS a build whose summary is 601 characters, empty, blank, a number, an object, holds a control character, a lone carriage return or "
          "a lone surrogate (through the real stream), or would push its result near the cap, still advances with no summary")


def prove_scope_table(world):
    """The scope claim of a change that goes straight to build, with each kind of summary."""
    # Format characters (Cf) are stripped, not refused: a right-to-left override and a zero-width space go, a joiner in an emoji too.
    hidden = {"format characters": "I\u202e   did\u200b it \U0001f469\u200d\U0001f4bb.",
              "token split by a format character": f"I {TOKEN[:10]}\u200b{TOKEN[10:]} ok"}
    for name, value in {**BAD, **hidden, "token": f"I {TOKEN} ok", "long": LONG, "absent": None}.items():
        output = SCOPE if value is None else {**SCOPE, "summary": value}
        root = change(world, f"scope-{name.replace(' ', '-')}", output, {"status": "infra-block", "questions": []})
        lat = root.identifier
        require(root.ticks(2) == [f"advance {lat} plan", f"retry {lat} build"], f"{name}: the scope did not reach build")
        result = stored(root, "plan")
        want = {"token": "I [hidden] ok", "format characters": "I did it \U0001f469\U0001f4bb.",
                                                                 "token split by a format character": "I [hidden] ok", "long": LONG}.get(name)
        got = result.get("summary")
        require(got == want or (name == "lone surrogate" and got == "I did it ?"), f"{name}: the scope claim stored {got!r}")
        require(result["scope"]["done_when"] == SCOPE["done_when"], f"{name}: the scope changed")
    print("PASS a 556-character multi-line scope summary is kept whole; a scope summary of 601 characters, empty, blank, a number, an object, with a control character, a lone carriage return or with a lone "
          "surrogate is dropped or cleaned and the change still goes to build; a token in one is stored as [hidden]")


def prove_big_outputs():
    """A valid result near the byte cap still parses with a 10,000-character summary: the cap holds what is left."""
    long = "I did it. " * 1000
    scope, said = parse_scope_output(json.dumps({**sized(MAX_RESULT_BYTES - 200), "summary": long}).encode())
    require(scope.goal == SCOPE["goal"] and said is None, "a near-cap scope with a long summary did not parse")
    scope, said = parse_scope_output(json.dumps({**SCOPE, "summary": "I did it."}).encode())
    require(said == "I did it.", "a short scope summary was not returned")
    answer = {"verdict": "unknown", "answers": [], "findings": ["x" * (MAX_RESULT_BYTES - 200)], "summary": long}
    require(_parse(json.dumps(answer).encode()).summary is None, "a near-cap answer with a long summary did not parse")
    try:
        _parse(json.dumps({**answer, "findings": ["x" * MAX_RESULT_BYTES]}).encode())
    except InvalidOracleOutput:
        pass
    else:
        raise AssertionError("an oversized answer parsed")
    print("PASS a scope or answer output near the byte cap parses with a 10,000-character summary, and an output over the cap "
          "is still refused")


def prove_planned(scratch):
    """The planner's summary lands on the published plan claim; an object one is dropped and the plan still publishes."""
    for name, value in (("good", SAID), ("object", {"said": "I planned it."}), ("long", "x" * 5000)):
        world, root = world_and_root(scratch, f"planned-{name}")
        scripted(world, plan_scope(), planning({**defect(), "summary": value}), planning(review("pass")))
        require(root.ticks(1) == ["advance LAT-1 plan"], f"{name}: the plan did not publish")
        result = stored(root, "plan")
        require(result.get("summary") == (CLEAN if name == "good" else None), f"{name}: the plan claim holds {result.get('summary')!r}")
        require(len(rows(root, "SELECT id FROM issues WHERE parent_id IS NOT NULL")) == 3, f"{name}: the blocks were not published")
        if name == "good":
            require_rule(prompt(world, 1), "plan")
            require_rule(prompt(world, 2), "critic", asked=False)
    print("PASS a planner's summary is stored on the published plan claim cleaned and the plan prompt asks for one but the critic's "
          "does not; an object or 5,000-character one is dropped and the three blocks are still published")


def prove_answer(world):
    """An answer's summary lands on the answer claim; a 5,000-character one is dropped and the answer still settles."""
    cite = f"lattice/state/database.py:15@{world.head}"
    for name, value in (("good", SAID), ("long", "x" * 5000), ("object", {"said": "I answered."})):
        cited = {"verdict": "answered", "findings": [], "summary": value,
                 "answers": [{"index": 0, "answer": "Line 15 of the module.", "evidence": [cite]}]}
        session = {"model": "claude-opus-5-5", "effort": "high", "tools": list(ORACLE_TOOLS), "output": cited}
        root = asked(world, f"answer-{name}", {**SCOPE, "kind": "question", "done_when": []}, "What does the database module check?", INFORMATION_CHECK, session)
        lat = root.identifier
        require(root.worker().stdout == f"advance {lat} plan\ndone {lat} answer\nidle\n", f"{name}: the answer did not settle")
        result = stored(root, "answer")
        require(result.get("summary") == (CLEAN if name == "good" else None) and result["answers"][0]["evidence"] == [cite],
                f"{name}: the answer claim holds {result}")
        if name == "good":
            require_rule(Path(f"{world.claude}.prompt-2").read_text(), "answer")
    print("PASS an answer's summary is stored cleaned at result.summary; a 5,000-character or object one is dropped and the "
          "cited answer still settles")


def prove_mixed_near_cap(world):
    """A mixed scope adds its change and ask digest after the scope is written, so the summary must fit the whole record: with
    a summary or without, a record near the cap advances to answer, and the summary is stored only when it fits."""
    # tight leaves room for the routing record ({skill, skillForced} and scope.skill) but not the summary
    for name, total, want in (("tight", MAX_RESULT_BYTES - 1_306, None), ("roomy", 30_000, CLEAN)):
        output = {**sized(total), "kind": "mixed", "done_when": [], "change": "Then rename it. " * 70, "summary": SAID}
        root = asked(world, f"mixed-{name}", output)
        ticks = root.ticks(1)
        require(ticks == [f"advance {root.identifier} plan"], f"{name}: the mixed scope did not advance: {ticks} {ticks}")
        result = stored(root, "plan")
        require(result["change"] and "askDigest" in result and result.get("summary") == want, f"{name}: the mixed scope holds {sorted(result)}")
        root.require_clean(f"mixed-{name}")
    print("PASS a mixed scope near the cap advances to answer with a summary or without; the summary is stored only when the whole "
          "record, change and ask digest included, leaves room")


def prove_rework_summary(scratch):
    """A leaf verify rework is stored, so it keeps its summary; the claim still goes back to build."""
    rework = {**REWORK, "output": {**REWORK["output"], "summary": SAID}, "effort": "medium"}
    world, root = verify_case(scratch, "rework", [{**built(2), "effort": "medium"}, rework], scoped=TWO)
    lat = root.identifier
    require(root.ticks(3) == [f"advance {lat} plan", f"advance {lat} build", f"advance {lat} verify"], "the rework did not settle")
    ((then, result),) = [(row[0], json.loads(row[1])) for row in query(root, "SELECT next_stage, result FROM claims WHERE stage = 'verify' AND state = 'completed'")]
    require(then == "build" and result["output"]["findings"][0]["claim"] == FOUND[0]["claim"], f"the rework went to {then}: {result}")
    require(result["output"].get("summary") == CLEAN, f"the rework stored {result['output'].get('summary')!r}")
    root.require_clean("rework")
    print("PASS a leaf verify rework stores its cleaned summary at result.output.summary and still goes back to build")


def prove_blocked_summary(scratch):
    """An evidenced build blocker keeps its summary, and the issue stays blocked at build."""
    output = {**blocked(1), "summary": SAID}
    output["discovered"] = [{"kind": "blocker", "title": "no network", "done_when": "the network works", "evidence": [{"kind": "file", "path": "src/a.py", "line": 1, "observation": "no network"}]}]
    world, root = build_case(scratch, "blocked-summary", [{"commands": [], "output": output, "effort": "medium"}])
    lat = root.identifier
    ticks = root.ticks(2)
    require(ticks == [f"advance {lat} plan", f"blocked {lat} build"], f"the blocked build ticks were {ticks}")
    seen = query(root, "SELECT result FROM claims WHERE stage = 'build' AND result IS NOT NULL")
    require(any(json.loads(row[0]).get("blocked", {}).get("output", {}).get("summary") == CLEAN for row in seen), f"no blocked claim holds the summary: {seen}")
    root.require_clean("blocked-summary")
    print("PASS an evidenced build blocker stores its cleaned summary at result.blocked.output.summary and stays blocked at build")


def installed(scratch):
    require(Path(cli_worker.__file__).is_relative_to(sys.prefix), "not the installed wheel")
    prove_prompts_and_schemas(prove_chain(scratch))
    prove_planned(scratch)
    prove_build_bad(scratch)
    prove_rework_summary(scratch)
    prove_blocked_summary(scratch)
    prove_big_outputs()
    (scratch / "shared").mkdir()
    shared = World(scratch / "shared")
    shared.claude.write_text(f"#!{sys.executable}\n{Path(stand_in_session.__file__).read_text()}")
    prove_scope_table(shared)
    prove_mixed_near_cap(shared)
    prove_answer(shared)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--installed":
        installed(Path(sys.argv[2]))
    else:
        uv = shutil.which("uv")
        require(uv is not None, "uv is required to build the wheel proof")
        with TemporaryDirectory(prefix="lattice-summary-") as directory:
            scratch = Path(directory).resolve()
            python = install_wheel(uv, scratch)
            env = {"PATH": os.defpath, "HOME": directory, "TMPDIR": directory}
            subprocess.run([python, "-B", SCRIPT, "--installed", scratch], cwd=scratch, env=env, check=True)
