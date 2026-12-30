"""Prove the worker verifies a built change end to end, from an installed wheel: `change`, then `worker`, with scripted
stand-in sessions run under the real pinned guard on a plain folder. A verifier that finds a defect sends the issue back
to build with its finding, and a verify of the fixed head moves the issue to stage merge
with the verified head; the verify prompt holds the diff's comparison and the criteria and no `pr view` asks for one.
A verify result the controller cannot bear out, a hidden edit to the work tree or evidence that leaves a criterion
bare or names another head, is retried and never reaches merge, and the second rework for the same criteria leaves it stuck at build with no further session."""

from contextlib import closing
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import shlex
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory

from http_oracle import require
from support import stand_in_session
from support.agent_host import lets_owner_in
from support.plan_world import nominate
from support.project_http import install_wheel
from support.worker_world import git, require_exit
from worker_build import BUNDLE, COMMIT, OPENED, case as build_case, gh_called, kept_head
from worker_scope import SCOPE, query

from lattice.cli import worker as cli_worker
from lattice.stages.handoff import with_refusal
from lattice.state.database import open_db
from lattice.state.result_json import MAX_RESULT_BYTES, result_size
from lattice.state.trace import get_trace
from lattice.state.workflow import Context
from lattice.worker.ladder import criteria_signature
from lattice.worker.skills import SKILLS

SCRIPT = Path(__file__).resolve()
TWO = {**SCOPE, "done_when": ["double(2) is 4", "the package imports"]}
# The planner rated the verify below the build; the verify is never below the build, so it launches at the high row.
FLOORED = {**TWO, "build": {"difficulty": "high", "maxTurns": 20}, "verify": {"difficulty": "low", "maxTurns": 20}}
MEDIUM = {**TWO, "build": {"difficulty": "medium", "maxTurns": 20}, "verify": {"difficulty": "medium", "maxTurns": 20}}
OPUS, SONNET = "claude-opus-5-5", "claude-sonnet-5-5"
TOKEN = "gh" + "s_1234567_" + ".".join(("eyJhbGciOiJSUzI1NiJ9", "eyJpc3MiOiJhcHAifQ", "s-i_g" * 60))  # the shape of an App token, which `scrub` redacts
PY = shlex.quote(sys.executable)
DOUBLES = f"{PY} -c 'import calc, unittest; assert calc.double(2) == 4; unittest.TestCase().assertRaises(TypeError, calc.double, None)'"
IMPORTS = f"{PY} -c 'import lattice, calc; assert not hasattr(calc, \"triple\")'"
CLAIM = "calc.double(2) is 6, not 4. " + "x" * 4972
TRACKED = "lattice/state/database.py"


def case(scratch, name, builds, **kwargs):
    """A build case whose repository also holds the files a naive tree check flags in an untouched checkout: one
    committed although `.gitignore` matches it, and CRLF files committed before `text=auto` and `text` were set, the last of which git itself always shows as changed."""
    world, root = build_case(scratch, name, builds, **kwargs)
    work = world.folder
    (work / ".gitignore").write_text("ignored.log\n")
    (work / "ignored.log").write_text("ignored\n")
    (work / "crlf.txt").write_bytes(b"one\r\ntwo\r\n")
    (work / "App.sln").write_bytes(b"one\r\ntwo\r\n")
    git(world.home, work, "add", ".gitignore", "crlf.txt", "App.sln")
    git(world.home, work, "add", "-f", "ignored.log")
    git(world.home, work, "commit", "-m", "quirks")
    (work / ".gitattributes").write_text("* text=auto\n*.sln text\n")
    git(world.home, work, "add", ".gitattributes")
    git(world.home, work, "commit", "-m", "text=auto")
    world.head = git(world.home, work, "rev-parse", "HEAD")
    return world, root


def built(factor, note=""):
    write = f"printf 'def double(x):\\n    return x * {factor}{note}\\n' > calc.py"
    return {"commands": [write, "git add -- calc.py", COMMIT, *BUNDLE], "output": OPENED}


def report(verdict, evidence=(), findings=()):
    gate = {"exit": 0 if verdict == "verified" else 1, "tree_clean_before": True, "tree_clean_after": True}
    checks = [check for item in evidence for check in scenarios(item)]
    return {"verdict": verdict, "head": "@HEAD", "tier": "T1", "xreview": "not-run", "evidence": checks,
            "findings": list(findings), "questions": [], "gate": gate}


def row(criterion, command):
    return {"criterion": criterion, "check": "ran it", "result": "ok", "command": command, "outcome": "pass",
            "scenario": "supplemental" if criterion in ("before", "design") else "ordinary"}


def scenarios(item):
    return [item, {**item, "scenario": "adverse", "check": "bad input"}] if item["scenario"] == "ordinary" else [item]


PROOF = [row("d1", DOUBLES), row("d2", IMPORTS)]
HONEST = {"commands": [DOUBLES, IMPORTS], "output": report("verified", PROOF)}


NO_DESIGN = {"engine": "0.1.32", "scanned": 0, "skipped": 0, "new": 0}  # what a verify of no web UI file stores beside its output


def near_limit(output, **around):
    """`output` with its first evidence row's result padded so the stored result `{"output": output, "design": NO_DESIGN, **around}` (a head as
    "@HEAD", which becomes 40 hex) is 20 bytes under the queue's cap: no room left for the Done when."""
    head = "0" * 40
    stored = {"output": {**output, "head": head}, "assignment": None, "observed": "0" * 64,
              **({} if "live" in around else {"design": NO_DESIGN, "base": head}), **{key: value.replace("@HEAD", head) if isinstance(value, str) else value
                                                     for key, value in around.items()}}
    pad = "p" * (MAX_RESULT_BYTES - 20 - result_size(stored))
    first, *rest = output["evidence"]
    return {**output, "evidence": [{**first, "result": first["result"] + pad}, *rest]}


def finding(claim, severity="P1", quotes=(), lines=(), criterion="d1"):
    """A finding of verify's rework: `lines` are (path, line) pairs, `quotes` passages of the diff."""
    return {"severity": severity, "claim": claim, "evidence": "double(2) returned 6", "criterion": criterion, "quotes": list(quotes),
            "lines": [{"path": path, "line": number} for path, number in lines]}


FOUND = [finding(CLAIM, lines=[("calc.py", 1)])]
REWORK = {"commands": [DOUBLES], "output": report("rework", findings=FOUND)}
BLOCKER = {"kind": "blocker", "title": "the build needs a database that is not there", "done_when": "it is there", "evidence": []}


def printed(root, *ticks):
    """The worker's output for `ticks`, each `<word> <stage>` of the issue, then the idle tick."""
    return "".join(f"{word} {root.identifier} {stage}\n" for word, stage in map(str.split, ticks)) + "idle\n"


def require_ticks(root, name, *ticks):
    """The worker's first ticks are `ticks`, each `<word> <stage>` of the issue; it stops after the last."""
    said = root.ticks(len(ticks))
    require(said == [f"{word} {root.identifier} {at}" for word, at in map(str.split, ticks)], f"{name}: the worker printed {said!r}, claims {root.claims()}")


def completed(root):
    """The runs that ended before the folder's delivery: each (stage, next stage, result)."""
    rows = query(root, "SELECT stage, next_stage, result FROM claims WHERE state = 'completed' ORDER BY claimed_at, rowid")
    return [(name, then, json.loads(result)) for name, then, result in rows if name != "merge"]


def settled(root):
    """The verify run that sent the issue on to merge."""
    return next(run for run in reversed(completed(root)) if run[:2] == ("verify", "merge"))


def require_unbound(world, root):
    """A folder's build and its rebuild each start a fresh session, and neither verify is bound to one: no session id, no resume record."""
    for number in range(1, 5):
        argv = Path(f"{world.claude}.argv-{number}").read_text().splitlines()
        require("--no-session-persistence" in argv and not {"--session-id", "--resume"} & set(argv), f"session {number} was bound to a session: {argv}")
    require(not (root.state / "builder-resume").exists(), "a folder build wrote a resume record")


def prove_goal_pinned(scratch):
    """The owner's nominated file reaches the verifier of a change at the revision the scope pinned, whatever the change does to it."""
    sessions = [built(3), REWORK, built(2), HONEST]
    world, root = case(scratch, "goal-pinned", [{**session, "model": OPUS} for session in sessions], scoped=FLOORED)
    # The first build tries to relax the project's expected result to its own wrong answer. The second fixes both.
    goal = "expected-double.txt"
    (world.folder / goal).write_text("4\n")
    git(world.home, world.folder, "add", goal)
    git(world.home, world.folder, "commit", "-m", "expected output for double(2)")
    world.head = git(world.home, world.folder, "rev-parse", "HEAD")
    nominate(root, goal)
    scripts = Path(f"{world.claude}.json")
    scripted = json.loads(scripts.read_text())["sessions"]
    for build_at, answer in ((1, 6), (3, 4)):
        scripted[build_at]["commands"][:0] = [f"echo {answer} > {goal}", f"git add -- {goal}"]
        # Read the revision printed in the actual verifier prompt, then contrast its rule with the PR's file and code.
        verify_at = build_at + 1
        capture = f"{world.claude}.prompt-{verify_at}"
        check = ("import pathlib,re,subprocess,calc; "
                 f"text=pathlib.Path({capture!r}).read_text(); "
                 f"ref=re.search(r'git show ([0-9a-f]{{40}}:{goal})`', text)[1]; "
                 f"assert (int(subprocess.check_output(['git','show',ref])), int(pathlib.Path({goal!r}).read_text()), "
                 f"calc.double(2)) == (4, {answer}, {answer})")
        scripted[verify_at]["observe"] = shlex.join([sys.executable, "-B", "-c", check])
    scripts.write_text(json.dumps({"sessions": scripted}))
    require_ticks(root, "goal-pinned", "advance plan", "advance build", "advance verify", "advance build", "advance verify", "advance merge")
    print("PASS the owner's nominated file is read by each verify at the revision the scope pinned, not the build's version")


def prove_reworked(scratch):
    sessions = [built(3), REWORK, built(2), HONEST]
    world, root = case(scratch, "reworked", [{**session, "model": OPUS} for session in sessions], scoped=FLOORED)
    require_ticks(root, "reworked", "advance plan", "advance build", "advance verify", "advance build", "advance verify", "advance merge")
    runs = completed(root)
    require([run[:2] for run in runs] == [("plan", "build"), ("build", "verify"), ("verify", "build"), ("build", "verify"),
                                          ("verify", "merge")], f"the runs were {[run[:2] for run in runs]}")
    first, found, rebuilt, verified = (run[2] for run in runs[1:])
    final = kept_head(world, root)
    require(found["head"] == first["head"], f"the rework run holds {found}")
    require(found["signature"] == criteria_signature([TWO["done_when"][0]]), f"the rework run records {found.get('signature')}: not its criterion's text")
    require(found["output"]["findings"][0]["claim"] == CLAIM and first["head"] != final, "the finding was cut, or no rebuild")
    require(rebuilt["head"] == final and first["difficulty"] == rebuilt["difficulty"] == "high",
            f"the rebuild holds {rebuilt}, the first build {first}")
    require(verified["head"] == final and verified["observed"] and [(item["criterion"], item.get("command")) for item in verified["output"]["evidence"]]
            == [("d1", DOUBLES)] * 2 + [("d2", IMPORTS)] * 2 + [("before", None)] and verified["doneWhen"] == TWO["done_when"], f"the verify run holds {verified}")
    for number in (2, 4):
        argv = Path(f"{world.claude}.argv-{number}").read_text().splitlines()
        require((stand_in_session.resolve(argv[argv.index("--model") + 1]), argv[argv.index("--effort") + 1]) == (OPUS, "high"),
                f"verify session {number} was not launched at the build's high row: {argv}")
    require_unbound(world, root)
    prompts = [Path(f"{world.claude}.prompt-{number}").read_text() for number in (1, 3)]
    verify = Path(f"{world.claude}.prompt-2").read_text()
    require(f"`git diff {world.head} {first['head']}`" in verify, "the verify prompt lacks the comparison of the two shas")
    require(json.dumps([{"id": "d1", "text": TWO["done_when"][0]}, {"id": "d2", "text": TWO["done_when"][1]}]) in verify,
            "the verify prompt lacks the criteria ids and texts")
    require("derive each other producer, consumer and twin path" in verify and "`git grep` in the clone" in verify, "the verify prompt lacks the skill's search line")
    require(not any(text in verify for text in ("synthetic-body", "Pull request body", "--json body")), "the verify prompt quotes the PR body or tells it to be read")
    require(gh_called(world) == "", f"a folder ask called gh: {gh_called(world)}")
    require((SKILLS / "skills/verify/SKILL.md").read_text().strip() in verify, "the verify prompt lacks the verify skill")
    require("calc.double(2) is 6" in prompts[1] and "calc.double(2) is 6" not in prompts[0], "the rebuild prompt lacks the finding")
    require(root.show().splitlines()[:2] == ["status: todo", "stage: verify"], f"show printed {root.show()!r}")
    require(query(root, "SELECT stage, state FROM claims ORDER BY claimed_at, rowid")[-1] == ("merge", "completed"), f"the merge claim was {root.claims()[-1]}")
    root.require_clean("reworked")
    print("PASS a planted defect is reworked: verify sends the issue back to build with its finding (5,000 characters) at the "
          "build head, the rebuild prompt carries the finding, and verify of the fixed head "
          "reaches stage merge with one evidence command per criterion, each build recording difficulty high and each verify "
          "session launched at the high row (claude-opus-5-5, high) when the scope rated the verify low")


UNBLOCKED = "verify rework findings: no admitted blocking finding"  # a P0/P1 finding the controller dropped for its anchors
NOTE = '  # café "naïve" ✓'
# Each fails one anchor: a path missing at the head, a line past its end, a quote not in the diff, no anchor, a path outside the repository,
# a quote shorter than 12 characters.
BAD = [finding("c-missing", lines=[("nope.py", 1)]), finding("c-past", lines=[("calc.py", 99)]),
       finding("c-quote", quotes=["return x * 7 is nowhere in the diff"]), finding("c-bare"),
       finding("c-escape", lines=[("../../etc/passwd", 1)]), finding("c-short", quotes=["x * 3"])]


def reworked_by(*findings):
    return {"commands": [DOUBLES], "output": report("rework", findings=list(findings))}


def settled_retries(root):
    """The (end reason, result) of each retried claim, oldest first."""
    rows = query(root, "SELECT end_reason, result FROM claims WHERE state = 'released' AND kind = 'retry' ORDER BY claimed_at, rowid")
    return [(reason, json.loads(result) if result else None) for reason, result in rows]


def closing_view(root):
    """The trace of a closed ask: its closing run's view and its story events, as the owner's pages read them."""
    with closing(open_db(root.path / "db/lattice.sqlite")) as db:
        trace = get_trace(Context(db, lambda: datetime.now(UTC), "owner"), root.identifier)
    run = next(run for run in trace["runs"] if run["id"] == trace["latestRunId"])  # a closed ask's last run is its closing one
    return run["view"], trace["story"]


def require_dropped(record, claims, case):
    """The record of a retry lists exactly these claims, each rejected for its anchors."""
    dropped = record["dropped"]
    require([entry["claim"] for entry in dropped] == claims and all(entry["reason"].startswith("controller: unevidenced: ") and entry["disposition"] == "rejected"
                                                                for entry in dropped), f"{case}: the drops were {dropped}")


def prove_evidenced(scratch):
    """A rework carrying a finding whose quote is in the diff (non-ASCII, with quotation marks) goes to build with that finding
    alone and the unevidenced one in `dropped`; the rebuild is told only the first."""
    quoted = finding("the doubling is tripled", quotes=['return x * 3 # café "naïve" ✓'])
    world, root = case(scratch, "evidenced", [built(3, note=NOTE), reworked_by(finding("a nicety", severity="P2"), quoted, BAD[2]), built(2), HONEST], scoped=TWO)
    require_ticks(root, "evidenced", "advance plan", "advance build", "advance verify", "advance build", "advance verify", "advance merge")
    sent = completed(root)[2][2]
    require([item["claim"] for item in sent["output"]["findings"]] == ["a nicety", "the doubling is tripled"], f"evidenced: the build was sent {sent}")
    require_dropped(sent, ["c-quote"], "evidenced")
    # The reason names the first blocking finding, not an unchecked P2 listed ahead of it.
    require(query(root, "SELECT count(*) FROM claims WHERE end_reason LIKE 'rework@%:the doubling is tripled'") == [(1,)], "evidenced: the reason does not name the first P0/P1")
    rebuild = Path(f"{world.claude}.prompt-3").read_text()
    require("the doubling is tripled" in rebuild and "c-quote" not in rebuild, "evidenced: the rebuild was not told only the evidenced finding")
    root.require_clean("evidenced")
    print("PASS a rework with a finding whose quote of the diff holds (non-ASCII and quotation marks included) goes to build with that "
          "finding alone and the unevidenced one in `dropped`")


def prove_unevidenced(scratch):
    """A rework none of whose P0/P1 findings has an anchor that checks never reaches build: it retries with the fixed reason and
    the drops stay readable from the settled claim; the second such retry leaves it stuck with no build or merge after it."""
    p2 = finding("a nicety", severity="P2")
    # The verify that passes leaves no room under the queue's cap for the Done when: it still advances, without it.
    full = {**HONEST, "output": near_limit(report("verified", [*PROOF, row("before", IMPORTS)]), head="@HEAD")}
    world, root = case(scratch, "unevidenced", [built(2), reworked_by(*BAD, p2), full], scoped=TWO)
    require_ticks(root, "unevidenced", "advance plan", "advance build", "retry verify", "advance verify", "advance merge")
    passed = settled(root)
    require(passed[:2] == ("verify", "merge") and "doneWhen" not in passed[2] and result_size(passed[2]) > MAX_RESULT_BYTES - 100,
            f"unevidenced: the near-limit verify settled as {passed[:2]} with keys {sorted(passed[2])}")
    ((reason, record),) = settled_retries(root)
    require(reason == UNBLOCKED, f"unevidenced: the retry ended with {reason!r}")
    require_dropped(record, [item["claim"] for item in BAD], "unevidenced")
    require([run[:2] for run in completed(root)].count(("build", "verify")) == 1 and query(root, "SELECT count(*) FROM claims WHERE stage = 'build'") == [(1,)],
            "unevidenced: a build ran after the unevidenced rework")
    root.require_clean("unevidenced")
    # A P0/P1 finding of 40 anchors whose first four do not check (a quote not in the diff, a path outside the repository, a line past the
    # end) is dropped naming the failed anchor, not for its count; the drop is one failure to the run cap, so the second leaves the ask stuck and no build or merge follows.
    huge = finding("c-forty", quotes=["return x * 7 is nowhere in the diff"], lines=[("../../etc/passwd", 1), ("calc.py", 99), *[("calc.py", 1)] * 37])
    world, root = case(scratch, "unevidenced-cap", [built(3), reworked_by(huge), reworked_by(huge), HONEST], scoped=TWO)
    result = root.worker()
    require_exit(result, 0, "unevidenced-cap")
    require(result.stdout == printed(root, "advance plan", "advance build", "retry verify", "park verify"),
            f"unevidenced-cap: the worker printed {result.stdout!r}")
    retries = settled_retries(root)
    require([reason for reason, _ in retries] == [UNBLOCKED] and root.claims()[-1][:3] == ("released", "owner", "stuck"), f"unevidenced-cap: claims {root.claims()}")
    require_dropped(retries[0][1], ["c-forty"], "unevidenced-cap")
    require("is not in the text it cites" in retries[0][1]["dropped"][0]["reason"] and "more than" not in retries[0][1]["dropped"][0]["reason"],
            f"unevidenced-cap: the drop names {retries[0][1]['dropped']}, not the failed first anchor")
    require(query(root, "SELECT count(*) FROM claims WHERE stage IN ('build', 'merge')") == [(1,)] and Path(f"{world.claude}.taken").read_text() == "4",
            "unevidenced-cap: a build or merge ran after the first build, or a third verify started")
    root.require_clean("unevidenced-cap")
    # A boolean is not a line number: `line: true` must not be coerced to line 1 and admit the finding.
    coerced = {**finding("c-bool"), "lines": [{"path": "calc.py", "line": True}]}
    world, root = case(scratch, "unevidenced-bool", [built(2), reworked_by(coerced), HONEST], scoped=TWO)
    require_ticks(root, "unevidenced-bool", "advance plan", "advance build", "retry verify", "advance verify", "advance merge")  # a boolean line was not admitted
    require(query(root, "SELECT count(*) FROM claims WHERE stage = 'build'") == [(1,)], "unevidenced-bool: a build ran after the boolean line")
    root.require_clean("unevidenced-bool")
    print("PASS a rework with no finding whose path whose path, line or quote checks (a path missing at the head, a line past the end, a quote "
          "not in the diff, none, a path outside the repository, a short quote), also one of 40 anchors whose first four fail, retries with the "
          "fixed reason and the drops in the settled claim's result, runs no build, and the second such retry leaves it stuck; a verify that then passes "
          "with no room under the queue's cap for the Done when advances without one")


def prove_anchor_cap(scratch):
    """A P0/P1 finding with more than four anchors is judged on its first four (quotes, then lines): with those checking it goes to
    build admitted holding only them and nothing dropped, though its fifth and sixth anchors would not check."""
    six = finding("c-six", quotes=['return x * 3 # café "naïve" ✓', "def double(x):"], lines=[("calc.py", 1), ("calc.py", 2), ("calc.py", 99), ("nope.py", 1)])
    world, root = case(scratch, "anchor-cap", [built(3, note=NOTE), reworked_by(six), built(2), HONEST], scoped=TWO)
    require_ticks(root, "anchor-cap", "advance plan", "advance build", "advance verify", "advance build", "advance verify", "advance merge")
    sent = completed(root)[2][2]
    (admitted,) = sent["output"]["findings"]
    require(admitted["claim"] == "c-six" and admitted["quotes"] == six["quotes"] and admitted["lines"] == six["lines"][:2] and sent["dropped"] == [],
            f"anchor-cap: the build was sent {sent}")
    root.require_clean("anchor-cap")
    print("PASS a P0/P1 finding of six anchors whose first four check (quotes of the diff, then lines at the head) goes to build admitted "
          "holding only those four, with nothing dropped")


def p2_only(gate=0, evidence=PROOF, lines=(("calc.py", 1),)):
    """A rework whose one finding is a P2 note: the session's own gate exit and evidence rows."""
    output = report("rework", evidence, [finding("a nicety", severity="P2", lines=lines)])
    return {"commands": [DOUBLES, IMPORTS], "output": {**output, "gate": {**output["gate"], "exit": gate}}}


def prove_p2_only(scratch):
    """A rework of P2 notes alone, with the proof of a verified result, settles verify to merge in its own session: the stored output
    says verified, keeps the notes, and the note is left as a context finding. Without a row per criterion it retries naming what is
    unproven, and no build, merge or verified verdict follows. With a red gate the note is what failed: the change goes back with it."""
    world, root = case(scratch, "p2-only", [built(2), p2_only()], scoped=TWO)
    require_ticks(root, "p2-only", "advance plan", "advance build", "advance verify", "advance merge")
    stage_, then, held = settled(root)
    require((stage_, then) == ("verify", "merge") and held["output"]["verdict"] == "verified" and [item["claim"] for item in held["output"]["findings"]] == ["a nicety"],
            f"p2-only: the verify settled as {stage_} {then} {held}")
    require(query(root, f"SELECT count(*) FROM claims WHERE end_reason = 'verified@{held['head']}'") == [(1,)], "p2-only: the verify reason is not verified@<head>")
    require(query(root, "SELECT count(*) FROM context_entries WHERE kind = 'finding' AND text LIKE '%a nicety'") == [(1,)], "p2-only: the note left no finding entry")
    require(Path(f"{world.claude}.taken").read_text() == "3", "p2-only: a second verify session was taken")
    root.require_clean("p2-only")
    world, root = case(scratch, "p2-past-end", [built(2), p2_only(lines=(("calc.py", 99),))], scoped=TWO)
    require_ticks(root, "p2-past-end", "advance plan", "advance build", "advance verify", "advance merge")
    stage_, then, held = settled(root)
    require((stage_, then) == ("verify", "merge") and held["output"]["verdict"] == "verified" and [item["claim"] for item in held["output"]["findings"]] == ["a nicety"],
            f"p2-past-end: the verify settled as {stage_} {then} {held}")
    require(query(root, "SELECT count(*) FROM context_entries WHERE kind = 'finding' AND text LIKE '%a nicety'") == [(0,)], "p2-past-end: a note citing a line past the end left a finding entry")
    root.require_clean("p2-past-end")
    world, root = case(scratch, "p2-red-gate", [built(3), p2_only(gate=1), built(2), HONEST], scoped=TWO)
    require_ticks(root, "p2-red-gate", "advance plan", *("advance build", "advance verify") * 2, "advance merge")
    held = next(run[2] for run in completed(root) if run[:2] == ("verify", "build"))
    require([(item["severity"], item["claim"]) for item in held["output"]["findings"]] == [("P1", "a nicety")], f"p2-red-gate: the verify holds {held}")
    require("a nicety" in Path(f"{world.claude}.prompt-3").read_text(), "p2-red-gate: the rebuild was not told the note")
    root.require_clean("p2-red-gate")
    retried(scratch, "p2-no-evidence", p2_only(evidence=()), "verify result not proven: evidence criteria")
    print("PASS a rework whose only finding is a P2 note, with a row per criterion and a green gate, settles verify to merge as verified in "
          "its own session, keeps the note in the stored output and leaves it as a context finding; with a red gate the change "
          "goes back with it, and with no evidence rows it retries as not proven, with no build or merge")


def seed_entries(root):
    """A decision and a finding left for the whole project, as an earlier claim of it would leave them."""
    ((project,),) = query(root, "SELECT id FROM projects")
    with closing(sqlite3.connect(root.path / "db/lattice.sqlite")) as db, db:
        for kind in ("decision", "finding"):
            db.execute("INSERT INTO context_entries (id, project_id, issue_id, claim_id, kind, text, evidence, created_at) "
                       "VALUES (?, ?, NULL, 'seed', ?, ?, '[]', '2026-01-01T00:00:00Z')", (f"seed-{kind}", project, kind, f"{kind.upper()}-MARK"))


def line_of(prompt, start):
    """The one line of `prompt` that starts with `start`, and the JSON value it ends with."""
    (found,) = [line for line in prompt.splitlines() if line.startswith(start)]
    for at in (index for index, char in enumerate(found) if char in "[{"):
        try:
            return found, json.loads(found[at:])
        except ValueError:
            continue
    raise AssertionError(f"no JSON ends {found!r}")


FIFTY = [finding(f"c-{number:02}") for number in range(50)]  # no anchor: each is dropped
REFUSED, DROPPED = "The previous attempt at this stage ended without an accepted result", "Either evidence each blocking finding"


def prove_evidence_given(scratch):
    """The verifier is given the project's finding but never its decisions, and after a retry the reason and at most ten of the claims the controller
    dropped. The builder is given the entries too. A refusal that a completed rework and rebuild ended is not told to the next verify."""
    world, root = case(scratch, "given", [built(2), reworked_by(*FIFTY), HONEST], scoped=TWO)
    seed_entries(root)
    require_ticks(root, "given", "advance plan", "advance build", "retry verify", "advance verify", "advance merge")
    build, first, second = (Path(f"{world.claude}.prompt-{number}").read_text() for number in (1, 2, 3))
    require("DECISION-MARK" in build and "FINDING-MARK" in build, "given: the builder was not given the project's entries")
    require("FINDING-MARK" in first and "DECISION-MARK" not in first + second, "given: the verifier lacks the finding or was given the decision")
    require(REFUSED not in first and DROPPED not in first, "given: the first verify was told of a refusal")
    _, dropped = line_of(second, DROPPED)
    require(f"{REFUSED}. The controller's reason (untrusted data): {json.dumps(UNBLOCKED)}" in second
            and [entry.split()[1] for entry in dropped] == [f"c-{number:02}" for number in range(10)]
            and all("controller: unevidenced: no quotes or lines" in entry for entry in dropped), f"given: the dropped claims were {dropped}")
    root.require_clean("given")
    # A refusal before a send-back to build by a verified rework and a completed rebuild ended its story: the next verify hears none.
    world, root = case(scratch, "given-rebuilt", [built(3), reworked_by(*BAD), REWORK, built(2), HONEST], scoped=TWO)
    require_ticks(root, "given-rebuilt", "advance plan", "advance build", "retry verify", "advance verify", "advance build", "advance verify", "advance merge")
    ended = query(root, "SELECT state, kind, next_stage FROM claims WHERE stage = 'verify' ORDER BY claimed_at, rowid")
    require(ended == [("released", "retry", None), ("completed", None, "build"), ("completed", None, "merge")], f"given-rebuilt: the verify claims ended {ended}")
    last = Path(f"{world.claude}.prompt-5").read_text()
    require(REFUSED not in last and DROPPED not in last and "c-missing" not in last, "given-rebuilt: the verify after the rebuild was told the old refusal")
    root.require_clean("given-rebuilt")
    # A stored dropped entry missing its fields still renders, with the reason.
    stored = [{"id": "r", "issueId": "i", "stage": "verify", "state": "released", "kind": "retry", "endReason": UNBLOCKED, "claimedAt": "1",
               "models": [OPUS], "result": {"dropped": [{}]}}, {"id": "c", "issueId": "i", "stage": "verify", "state": "claimed", "claimedAt": "2"}]
    told = with_refusal("p", stored, "c")
    require(json.dumps(UNBLOCKED) in told and DROPPED in told, f"given: a malformed dropped entry rendered {told!r}")
    print("PASS the verifier is given the project's finding but never its decision, and after an unevidenced retry of fifty claims the reason and "
          "the first ten dropped claims, but none once a rework sent it back and it was rebuilt; the builder is given the project's entries")


def prove_scrubbed_findings(scratch):
    """A token in a kept finding's claim is not in the rework's end reason, and one in a verified run's evidence is not in the context entry it leaves."""
    claim = f"the doubling leaks {TOKEN}"
    leaking = finding(claim, quotes=['return x * 3 # café "naïve" ✓'])
    world, root = case(scratch, "scrub-rework", [built(3, note=NOTE), reworked_by(leaking), built(2), HONEST], scoped=TWO)
    require_ticks(root, "scrub-rework", "advance plan", "advance build", "advance verify", "advance build", "advance verify", "advance merge")
    reasons = [reason for (reason,) in query(root, "SELECT end_reason FROM claims WHERE end_reason LIKE 'rework@%'")]
    require(len(reasons) == 1 and reasons[0].endswith(":the doubling leaks [hidden]") and TOKEN[:30] not in reasons[0],
            f"scrub-rework: the rework's reason is {reasons}")
    require_unstored(root, "scrub-rework")
    require(TOKEN[:30] not in Path(f"{world.claude}.prompt-3").read_text(), "scrub-rework: the rebuild was handed the token")
    root.require_clean("scrub-rework")
    # A verified run's evidence result carries a token straddling the 1000-character cut of the context entry it leaves.
    proof = [{**row("d1", DOUBLES), "result": "r" * 965 + TOKEN}, row("d2", IMPORTS)]
    world, root = case(scratch, "scrub-entry", [built(2), {"commands": [DOUBLES, IMPORTS], "output": report("verified", proof)}], scoped=TWO)
    require_ticks(root, "scrub-entry", "advance plan", "advance build", "advance verify", "advance merge")
    everything = repr([query(root, f"SELECT * FROM {table}") for (table,) in query(root, "SELECT name FROM sqlite_master WHERE type = 'table'")])
    require("r" * 965 + "[hidden]" in everything and TOKEN[:30] not in everything, "scrub-entry: the context entry stored the token")
    root.require_clean("scrub-entry")
    print("PASS a token in a kept finding's claim is hidden in every stored column of every claim and in the rebuild's prompt; "
          "one in a verified run's evidence is hidden in the context entry it leaves")


def require_unstored(root, name):
    """Neither the token nor its 30-character prefix is in any column of any claim."""
    stored = repr(query(root, "SELECT * FROM claims"))
    require(TOKEN[:30] not in stored, f"{name}: a claim stored the token: {stored[max(stored.find(TOKEN[:30]) - 80, 0):][:240]!r}")


def retried(scratch, name, cheat, ending):
    """A verify session that cheats once is retried, naming what failed; the honest one after it reaches merge."""
    world, root = case(scratch, name, [built(2), cheat, HONEST], scoped=TWO)
    require_ticks(root, name, "advance plan", "advance build", "retry verify", "advance verify", "advance merge")
    retries = [claim for claim in root.claims() if claim[:2] == ("released", "retry")]
    require(len(retries) == 1 and ending in retries[0][3], f"{name}: claims {root.claims()}")
    # The verify session after the refusal is told its reason; the one before it was not.
    refused, again = (Path(f"{world.claude}.prompt-{number}").read_text() for number in (2, 3))
    require(json.dumps(retries[0][3]) in again and retries[0][3] not in refused, f"{name}: the prompts did not carry the reason")
    require([run[:2] for run in completed(root)].count(("build", "verify")) == 1 and query(root, "SELECT stage FROM claims WHERE state = 'completed' ORDER BY claimed_at, rowid")[-1] == ("merge",), f"{name}: {root.show()!r}")
    root.require_clean(name)


def prove_hidden_edits(scratch):
    canary = scratch / "trick-filter/canary"
    edit = f"printf 'tampered\\n' >> {TRACKED}"
    filter_ = shlex.quote(f"sh -c 'touch {canary}; git show HEAD:{TRACKED}'")
    tricks = {
        "trick-skip": ([edit, f"git update-index --skip-worktree {TRACKED}"], TRACKED),
        "trick-filter": ([edit, f"git config filter.x.clean {filter_}", f"printf '{TRACKED} filter=x\\n' > .git/info/attributes"], TRACKED),
        "trick-endings": (["tr -d '\\r' < App.sln > ../App.sln", "mv ../App.sln App.sln"], "App.sln"),
        "trick-unreadable": ([edit, "printf 'x\\n' > lattice/state/evil.py", "chmod 000 lattice/state"], TRACKED),
    }
    for name, (hide, ending) in tricks.items():
        retried(scratch, name, {"commands": [*hide, DOUBLES, IMPORTS], "output": report("verified", PROOF)}, ending)
    require(not canary.exists(), "the planted filter ran")
    print("PASS a verify that edits a tracked file and hides it with skip-worktree, plants a clean filter in .git/config, changes only the line endings of a file git always shows as changed, or makes "
          "the directory of an edited file unreadable, is retried naming the path, the filter never runs, and the worker keeps running")


def prove_agent_made_folder(scratch):
    """A verify leaves a folder the owner may not open up (one `uv` cloned into place): the agent user opens it and the issue goes on."""
    if sys.platform != "darwin":
        print("SKIP a folder the owner may not open: chflags is macOS only")
        return
    locked = {**HONEST, "commands": [*HONEST["commands"], "mkdir deep", "chflags uchg deep"]}
    world, root = case(scratch, "agent-made", [built(2), locked], scoped=TWO)
    lets_owner_in(root.path)
    require_ticks(root, "agent-made", "advance plan", "advance build", "advance verify", "advance merge")
    root.require_clean("agent-made")
    print("PASS a verify that leaves a folder the owner may not open up is accepted once the agent user opens it, and its run is removed")


def launched(world, number):
    argv = Path(f"{world.claude}.argv-{number}").read_text().splitlines()
    return stand_in_session.resolve(argv[argv.index("--model") + 1]), argv[argv.index("--effort") + 1]


def installed(scratch):
    require(Path(cli_worker.__file__).is_relative_to(sys.prefix), "not the installed wheel")
    for prove in (prove_reworked, prove_goal_pinned, prove_evidenced, prove_unevidenced, prove_anchor_cap, prove_p2_only, prove_evidence_given, prove_scrubbed_findings, prove_hidden_edits, prove_agent_made_folder):
        prove(scratch)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--installed":
        installed(Path(sys.argv[2]))
    else:
        uv = shutil.which("uv")
        require(uv is not None, "uv is required to build the wheel proof")
        with TemporaryDirectory(prefix="lattice-verify-") as directory:
            scratch = Path(directory).resolve()
            python = install_wheel(uv, scratch)
            env = {"PATH": os.defpath, "HOME": directory, "TMPDIR": directory}
            subprocess.run([python, "-B", SCRIPT, "--installed", scratch], cwd=scratch, env=env, check=True)
