"""Prove project notes through the installed worker: what a build learned is stored once its result is verified, and not before; the
next ask's scope and build start from it; a later build corrects it."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from http_oracle import require
import lattice.cli.worker as cli_worker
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
    require(PROJECT not in prompt(1) and LEARNED["text"] not in prompt(2), "the build's own checker was shown its note")
    ((note,),) = query(root, f"SELECT id FROM context_entries WHERE text LIKE '%{LEARNED['text']}'")
    sidecar = Path(f"{world.claude}.json")
    sidecar.write_text(sidecar.read_text().replace("@NOTE", note))
    next_ask(root, "Double it again.")
    require_exit(root.worker(), 0, "second")
    require(all(PROJECT in prompt(index) and LEARNED["text"] in prompt(index) for index in (4, 5, 6)), "the next ask did not start from the note")
    next_ask(root, "And again.")
    root.ticks(1)
    require(CORRECTED in prompt(8) and LEARNED["text"] not in prompt(8), "the corrected note is still shown")
    print("PASS a verified build's project note reaches the next ask's scope, build and verify, never its own checker; one holding a token or "
          "replacing an unknown note is not kept as written; a later build's correction takes its place")


def installed(scratch):
    require(Path(cli_worker.__file__).is_relative_to(sys.prefix), "not the installed wheel")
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
