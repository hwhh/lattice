"""Prove project notes through the installed worker: what a build learned is stored once its result is verified, and not before; the
next ask's scope and build start from it; a later build corrects it."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from http_oracle import require
import lattice.cli.worker as cli_worker
from lattice.stages.prompts import BODY_CHARS, build_prompt
from lattice.worker.difficulty import DEFAULT_BUILD
from lattice.worker.scope import Scope
from lattice.worker.scope import SCOPE_TOOLS
from support.project_http import install_wheel
from support.worker_world import require_exit
from worker_build import OPENED
from worker_scope import SCOPE_MODEL, query
from worker_verify import HONEST, TOKEN, TWO, built, case

SCRIPT = Path(__file__).resolve()
PROJECT = "Project notes from the agents that worked here before"
LEARNED = {"text": "calc is checked with python -c", "command": "python -c 'import calc'", "result": "exit 0"}
CORRECTED = "calc needs no checks of its own"


def noted(factor, *notes, note=""):
    return {**built(factor, note), "output": {**OPENED, "notes": list(notes)}}


def next_ask(root, text):
    filed = root.run("change", "--repo", "lattice", text)
    require_exit(filed, 0, text)
    return filed.stdout.strip()


def prove_notes(scratch):
    # Each ask's merge to the folder is followed by a check of the merged main: a second HONEST verifier session.
    scope = {"model": SCOPE_MODEL, "effort": "high", "tools": list(SCOPE_TOOLS), "output": TWO}
    unsafe = {**LEARNED, "text": f"log in with {TOKEN}"}
    correction = {**LEARNED, "text": CORRECTED, "replaces": "@NOTE"}
    world, root = case(scratch, "notes", [noted(2, LEARNED, {**LEARNED, "text": "wrong id", "replaces": "nobody"}, unsafe), HONEST, HONEST,
                                          scope, noted(2, correction, note="  # again"), HONEST, HONEST, scope], scoped=TWO)

    def prompt(index):
        return Path(f"{world.claude}.prompt-{index}").read_text()

    require_exit(root.worker(), 0, "first")
    stored = query(root, "SELECT text, issue_id FROM context_entries WHERE kind = 'gotcha'")
    require(len([text for text, issue in stored if issue is None]) == len(stored) >= 1 and (f"{root.identifier}: {LEARNED['text']}", None) in stored,
            f"the store holds {stored} after {root.claims()}")
    require(TOKEN not in repr(stored) and "wrong id" not in repr(stored), f"a note that replaces nothing, or a token, was stored: {stored}")
    require(PROJECT not in prompt(1) and LEARNED["text"] not in prompt(2) + prompt(3), "the build's own checker, or its live check, was shown its note")
    ((note,),) = query(root, f"SELECT id FROM context_entries WHERE text LIKE '%{LEARNED['text']}'")
    sidecar = Path(f"{world.claude}.json")
    sidecar.write_text(sidecar.read_text().replace("@NOTE", note))
    next_ask(root, "Double it again.")
    require_exit(root.worker(), 0, "second")
    require(all(PROJECT in prompt(index) and LEARNED["text"] in prompt(index) for index in (4, 5, 6)), "the next ask did not start from the note")
    require(LEARNED["text"] in prompt(6) and CORRECTED not in prompt(6), "the live check of the ask that corrected a note was not shown it as it stood before")
    next_ask(root, "And again.")
    root.ticks(1)
    require(CORRECTED in prompt(8) and LEARNED["text"] not in prompt(8), "the corrected note is still shown")
    print("PASS a verified build's project note reaches the next ask's scope, build and verify, never its own checker; one holding a token or "
          "replacing an unknown note is not kept as written; a later build's correction takes its place")


def prove_selection():
    def note(number, *, issue=None, result="ok"):
        return {"id": str(number), "claimId": f"claim-{number}", "issueId": issue, "kind": "gotcha", "text": "same fact",
                "evidence": [{"kind": "command", "command": "check calc.py", "result": result}]}

    def prompt(entries):
        scope = Scope("fix", ("checked",), "Fix calc.py.", (), False, DEFAULT_BUILD, DEFAULT_BUILD)
        return build_prompt(title="fix", description="", scope=scope, branch="b", base_head="a" * 40, install_cmd="", back=None, context=entries)

    duplicates = [note(i) for i in range(50)]
    rows = [note(50, issue="parent"), note(51, issue="dependency"), note(52, result="failed"), *duplicates]
    rendered = prompt(rows)
    require('"id":"49"' in rendered and '"id":"0"' not in rendered and rendered.count("same fact") == 4 and "failed" in rendered,
            "lost a scope, contradiction or newest correction ID, or repeated an identical note")
    # Neither older note should fit in the space left after the newer, unrelated notes.
    cited = {**note(53), "evidence": [{"kind": "file", "path": "calc.py", "line": 2, "observation": "x" * 700}]}
    other = [{**note(i), "text": f"LAT-{i}: " + "x" * 400, "evidence": [{"kind": "command", "command": f"check extra{i}.py", "result": "ok"}]}
             for i in range(54, 155)]
    huge = {**note(155, result="\u2603" * 5000), "text": "\u2603" * 2000}
    huge["evidence"] *= 4
    shown = next(line for line in prompt([cited, note(0, result="x" * 700), *other, huge]).splitlines() if line.startswith(PROJECT))
    body = json.loads(shown.split(": ", 1)[1])
    ids = {entry["id"] for entry in body["entries"]}
    require({"0", "53", "154"} <= ids and "155" not in ids and len(ids) + body["left_out"] == 104,
            "lost relevant file or command evidence, oversize row not skipped, or omitted count wrong")
    require(len(json.dumps(body["entries"], separators=(",", ":"))) <= BODY_CHARS, "context exceeded its allowance")
    print("PASS context keeps the newest duplicate, distinct sources, contrary evidence and older references in scope")


def installed(scratch):
    require(Path(cli_worker.__file__).is_relative_to(sys.prefix), "not the installed wheel")
    prove_selection()
    prove_notes(scratch)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--installed":
        installed(Path(sys.argv[2]))
    else:
        uv = shutil.which("uv")
        require(uv is not None, "uv is required to build the wheel proof")
        with TemporaryDirectory(prefix="lattice-notes-") as directory:
            scratch = Path(directory).resolve()
            python = install_wheel(uv, scratch)
            env = {"PATH": os.defpath, "HOME": directory, "TMPDIR": directory}
            subprocess.run([python, "-B", SCRIPT, "--installed", scratch], cwd=scratch, env=env, check=True)
