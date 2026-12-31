"""Prove the controller's design check of a verify, from an installed wheel: `change`, then `worker`, with a stand-in Impeccable
engine (it flags every line holding a marker) named by host.json's `impeccableBin`. A change that adds or edits web UI files
gets the findings it introduces in its verify prompt as a `design` criterion, which a `verified` result must answer with an
evidence row, and which a rework may cite; a finding already at the merge-base (a moved line, a renamed file) is not new and a
second copy is; a symlink or a file that is not UTF-8 is never given to the engine, only counted; a config or inline ignore the
change commits does not switch the check off; a non-UI change never starts the engine; an engine that fails, or answers wrongly,
retries the verify before any session starts; a configured engine must match the pin."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from http_oracle import require
from support.project_http import install_wheel
from support.worker_world import git, require_exit
from worker_build import BUNDLE, COMMIT, OPENED, case as build_case
from worker_scope import SCOPE, query
from worker_verify import case, completed, evidence_keys, finding, report, require_ticks, row

from lattice.cli import worker as cli_worker
from lattice.worker.ladder import criteria_signature

SCRIPT = Path(__file__).resolve()
SETTLED = {"engine": "0.1.32"}
OK = [row("d1", "true")]
WAIVED = [*OK, row("design", "true")]


def built(*commands):
    """A build session whose change is made by these shell commands, staged by directory."""
    return {"commands": [*commands, "git add -A", COMMIT, *BUNDLE], "output": OPENED}


def verified(evidence):
    return {"commands": ["true"], "output": report("verified", evidence)}


def reworked(path):
    return {"commands": ["true"], "output": report("rework", findings=[finding("a side tab", lines=[(path, 1)], criterion="design")])}


def reworked_both(path):
    """A rework failing a criterion of the scope and the design criterion at once."""
    return {"commands": ["true"], "output": report("rework", findings=[
        finding("a side tab", lines=[(path, 1)], criterion="design"), finding("calc is wrong", lines=[(path, 1)], criterion="d1")])}


def with_base(world, files):
    """The folder's main also holds these files (path: text), as the base the change is judged against."""
    work = world.folder
    for name, text in files.items():
        path = work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    git(world.home, work, "add", ".")
    git(world.home, work, "commit", "-m", "base files")
    world.head = git(world.home, work, "rev-parse", "HEAD")


def engine(world, **setting):
    Path(f"{world.impeccable}.json").write_text(json.dumps(setting))


def calls(world):
    """The engine's logged calls, oldest first."""
    log = Path(f"{world.impeccable}.log")
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def scans(world):
    return [call for call in calls(world) if call["argv"][1:2] == ["detect"]]


def verify_prompt(world, number=2):
    return Path(f"{world.claude}.prompt-{number}").read_text()


def prove_flagged(scratch):
    """A change adding a flagged CSS file, with a config and an inline ignore of its own: its verify prompt lists the finding, a
    `verified` answer without a design row is retried, and one with the row reaches merge, the result recording the design check."""
    css = "printf '/* impeccable-disable-next-line side-tab -- ok */\\na { FLAGME }\\n' > src/promo.css"
    config = "mkdir -p .impeccable && printf '{\"detector\": {\"ignoreRules\": [\"side-tab\"]}}\\n' > .impeccable/config.json && git add -f .impeccable"
    world, root = case(scratch, "flagged", [built("mkdir -p src", css, config), verified(OK), verified(WAIVED)],
                      scoped={**SCOPE, "goal": "Add the promo style the ask requires: a side tab, which the design checker flags."})
    require_ticks(root, "flagged", "advance plan", "advance build", "retry verify", "advance verify", "advance merge")
    retries = [claim for claim in root.claims() if claim[:2] == ("released", "retry")]
    require(len(retries) == 1 and "verify result not proven: evidence criteria" == retries[0][3], f"flagged: claims {root.claims()}")
    prompt = verify_prompt(world)
    require("id `design`" in prompt and '"file": "src/promo.css"' in prompt and '"rule": "side-tab"' in prompt and '"line": 2' in prompt,
            "flagged: the verify prompt lacks the design finding")
    require(json.dumps([{"id": "d1", "text": SCOPE["done_when"][0]}]) in prompt, "flagged: the criteria changed")
    expected = {("d1", "ordinary", None), ("d1", "adverse", None), ("design", "supplemental", None), ("before", "supplemental", None)}
    require(evidence_keys(prompt) == evidence_keys(verify_prompt(world, 3)) == expected, "flagged: wrong evidence requested on verify or retry")
    # k7: a finding the ask requires is answered in the `design` row citing the ask; the verifier is never told to ask the owner.
    require("your `design` evidence row cites the ask's words that require it" in prompt and "report `needs-input`" not in prompt,
            "flagged: the verify prompt still sends a required style to the owner")
    *_, last = completed(root)
    require(last[2]["design"] == {**SETTLED, "scanned": 1, "skipped": 0, "new": 1}, f"flagged: the result holds {last[2]}")
    require([item["criterion"] for item in last[2]["output"]["evidence"]] == ["d1", "d1", "design", "before"], "flagged: the evidence lacks the design row")
    require(len(scans(world)) == 2, "flagged: the engine did not run once per verify attempt")
    scan = scans(world)[-1]
    paths = scan["argv"][5:]
    require(scan["argv"][:5] == [str(world.impeccable), "detect", "--json", "--no-config", "--no-advisory"] and len(paths) == 1
            and paths[0].startswith(scan["cwd"] + "/") and scan["cwd"] == os.path.realpath(scan["cwd"]) and scan["home"] == scan["cwd"]
            and scan["configs"] == [] and {"IMPECCABLE_NO_TELEMETRY", "IMPECCABLE_NO_UPDATE_CHECK", "IMPECCABLE_NO_TASTE", "DO_NOT_TRACK"} <= set(scan["env"]),
            f"flagged: the engine was run as {scan}")
    require({call["argv"][0] for call in calls(world)} == {str(world.impeccable)}, "flagged: another program was run as the engine")
    root.require_clean("flagged")


def prove_many(scratch):
    """Sixty flagged files: the prompt lists fifty findings and the count of the rest; a rework citing `design` reaches build."""
    many = "mkdir -p src/many && for n in $(seq 1 59); do printf 'a { FLAGME }\\n' > src/many/f$n.css; done"
    world, root = case(scratch, "many", [built(many, "printf 'a { FLAGME }\\n' > src/promo.css"), reworked_both("src/promo.css")], scoped=SCOPE)
    require_ticks(root, "many", "advance plan", "advance build", "advance verify")
    prompt = verify_prompt(world)
    require(prompt.count('"rule": "side-tab"') == 50 and " and 10 more" in prompt, "many: the prompt does not list fifty and the rest's count")
    *_, last = completed(root)
    require(last[:2] == ("verify", "build") and last[2]["design"] == {**SETTLED, "scanned": 60, "skipped": 0, "new": 60}
            and last[2]["output"]["findings"][0]["criterion"] == "design", f"many: the run holds {last}")
    # The design criterion is part of a send-back's identity: failing it as well as d1 is not the signature of failing d1 alone.
    require(last[2]["signature"] == criteria_signature([SCOPE["done_when"][0], "design"]), f"many: the send-back recorded {last[2].get('signature')}")


def prove_wide(scratch):
    """A change of 1,600 stylesheets whose names alone pass 1 MB is reserved as the whole repository, and its verify scans the first 200 and names the rest."""
    folders = "/".join(letter * 220 for letter in "abc")
    wide = f"mkdir -p {folders} && for n in $(seq 1 1600); do printf 'a {{ }}\\n' > {folders}/f$n.css; done"
    world, root = case(scratch, "wide", [built(wide), verified(OK)], scoped=SCOPE)
    require_ticks(root, "wide", "advance plan", "advance build", "advance verify", "advance merge")
    (*_, build), (*_, last) = completed(root)[-2:]
    require(build["changedFiles"] == ["."] and last["design"] == {**SETTLED, "scanned": 200, "skipped": 1400, "new": 0}, f"wide: {build.get('changedFiles')}, {last['design']}")
    require("1400 changed web UI file(s) were not scanned" in verify_prompt(world), "wide: the prompt does not count the files left out")


def prove_nothing_new(scratch):
    """A non-UI change never starts the engine and records a design check of no files; a verify prompt without findings or skips is
    unchanged."""
    world, root = case(scratch, "non-ui", [built("mkdir -p docs", "printf 'note\\n' > docs/note.md"), verified(OK)], scoped=SCOPE)
    require_ticks(root, "non-ui", "advance plan", "advance build", "advance verify", "advance merge")
    *_, last = completed(root)
    require(last[2]["design"] == {**SETTLED, "scanned": 0, "skipped": 0, "new": 0} and not scans(world), f"non-ui: {last[2]}, scans {scans(world)}")
    require("id `design`" not in verify_prompt(world) and "Design check" not in verify_prompt(world), "non-ui: the prompt mentions the design check")


def prove_introduced(scratch):
    """Only what the change introduces counts: a flagged line that moved, and a flagged file that was renamed, are not new, and
    a second copy of a flagged line is."""
    world, root = case(scratch, "introduced", [built(
        "printf 'zero\\n' | cat - src/old.tsx > src/new && mv src/new src/old.tsx", "git mv src/flag.css src/moved.css",
        "printf 'FLAGME one\\n' >> src/dup.tsx"), reworked("src/dup.tsx")], scoped=SCOPE)
    with_base(world, {"src/old.tsx": "one\nFLAGME style\n", "src/flag.css": "a { FLAGME }\n", "src/dup.tsx": "FLAGME one\n"})
    require_ticks(root, "introduced", "advance plan", "advance build", "advance verify")
    prompt = verify_prompt(world)
    require('"file": "src/dup.tsx"' in prompt and prompt.count('"rule": "side-tab"') == 1, "introduced: the prompt lacks exactly the second copy")
    *_, last = completed(root)
    require(last[2]["design"] == {**SETTLED, "scanned": 2, "skipped": 0, "new": 1}, f"introduced: the result holds {last[2]}")
    require(not any(path.endswith(("moved.css", "flag.css")) for scan in scans(world) for path in scan["argv"][5:]), "introduced: a pure rename was scanned")
    base = [scan for scan in scans(world) if "/base/" in scan["argv"][5]]
    require(len(base) == 1 and len(base[0]["argv"][5:]) == 2, f"introduced: the base scan was {base}")


def prove_unscannable(scratch):
    """A symlink to a file outside the repository, a file that is not UTF-8, and a file whose merge-base version is over the size
    limit (its flagged line is still there, so nothing new) are never given to the engine: they are counted as skipped and named in
    the prompt, and a clean file is scanned and passes."""
    world, root = case(scratch, "unscannable", [built(
        "mkdir -p src", "ln -s /etc/passwd src/x.css", "printf '\\377\\376 FLAGME\\n' > src/bin.css", "printf 'a { }\\n' > src/ok.css",
        "printf 'a { FLAGME }\\n' > src/shrunk.css"), verified(OK)], scoped=SCOPE)
    with_base(world, {"src/shrunk.css": "a { FLAGME }\n" + "/* pad */\n" * 30000})
    require_ticks(root, "unscannable", "advance plan", "advance build", "advance verify", "advance merge")
    *_, last = completed(root)
    require(last[2]["design"] == {**SETTLED, "scanned": 1, "skipped": 3, "new": 0}, f"unscannable: the result holds {last[2]}")
    (scan,) = scans(world)
    require([path.rsplit("/", 1)[1] for path in scan["argv"][5:]] == ["ok.css"], f"unscannable: the engine was given {scan['argv'][5:]}")
    prompt = verify_prompt(world)
    require("3 changed web UI file(s) were not scanned" in prompt and "src/x.css" in prompt and "src/bin.css" in prompt
            and "src/shrunk.css" in prompt
            and "id `design`" not in prompt, "unscannable: the prompt does not name the skipped files")


def prove_broken_engine(scratch):
    """An engine that exits 1, prints no JSON, or names a file it was not given retries the verify before any session starts."""
    for mode in ("exit1", "garbage", "foreign"):
        world, root = case(scratch, f"engine-{mode}", [built("mkdir -p src", "printf 'a { FLAGME }\\n' > src/promo.css")], scoped=SCOPE)
        engine(world, mode=mode)
        require_ticks(root, mode, "advance plan", "advance build", "retry verify")
        reasons = [claim[3] for claim in root.claims() if claim[:2] == ("released", "retry")]
        require(len(reasons) == 1 and reasons[0].startswith("design check failed: "), f"{mode}: the retry reason was {reasons}")
        require(Path(f"{world.claude}.taken").read_text() == "2", f"{mode}: a verify session was started")
        require(query(root, "SELECT count(*) FROM claims WHERE stage = 'merge'") == [(0,)], f"{mode}: a merge claim exists")


def prove_enabled_after_verify(scratch):
    world, root = case(scratch, "enabled", [built("echo FLAGME > style.css"), verified(OK), verified(OK)])
    path = root.path / "host.json"
    host = json.loads(path.read_text())
    path.write_text(json.dumps({k: v for k, v in host.items() if k != "impeccableBin"}))
    require_ticks(root, "unconfigured", "advance plan", "advance build", "advance verify")
    require(not calls(world) and completed(root)[-1][2]["design"] == {"status": "unconfigured"}, "missing engine recorded as passed")
    path.write_text(json.dumps(host))
    require_ticks(root, "enabled", "advance merge", "retry verify")
    require(scans(world) and not query(root, "SELECT 1 FROM claims WHERE stage = 'merge' AND next_stage != 'verify'"), "skipped proof reused")


def prove_start_refused(scratch):
    """`worker` refuses to start, naming impeccableBin, with a `~` path, or with an engine of another version."""
    for name, change in (("home", "~/impeccable"), ("version", "")):
        world, root = build_case(scratch, f"start-{name}", [], filed=False)
        host = json.loads((root.path / "host.json").read_text())
        if name == "version":
            engine(world, version="0.1.31+engine")
        else:
            host["impeccableBin"] = change
            (root.path / "host.json").write_text(json.dumps(host))
        result = root.worker()
        require_exit(result, 2, f"start-{name}")
        require("impeccableBin" in result.stderr and not Path(f"{world.claude}.taken").exists(), f"start-{name}: the worker said {result.stderr!r}")


def installed(scratch):
    require(Path(cli_worker.__file__).is_relative_to(sys.prefix), "not the installed wheel")
    for prove in (prove_flagged, prove_many, prove_wide, prove_nothing_new, prove_introduced, prove_unscannable, prove_broken_engine, prove_enabled_after_verify, prove_start_refused):
        prove(scratch)
    print("PASS the design check: a change's new findings in web UI files are a `design` criterion of its verify prompt (fifty listed, "
          "the rest counted), a verified result needs a design row and a rework may cite it; a moved line and a renamed file are not new "
          "and a second copy is; a symlink and a non-UTF-8 file are skipped and named; a committed config or inline ignore does not "
          "hide a finding; a non-UI change never starts the engine; a failing or lying engine retries the verify before any session; "
          "enabling the pinned engine invalidates an earlier unchecked proof")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--installed":
        installed(Path(sys.argv[2]))
    else:
        uv = shutil.which("uv")
        require(uv is not None, "uv is required to build the wheel proof")
        with TemporaryDirectory(prefix="lattice-design-") as directory:
            scratch = Path(directory).resolve()
            python = install_wheel(uv, scratch)
            env = {"PATH": os.defpath, "HOME": directory, "TMPDIR": directory}
            subprocess.run([python, "-B", SCRIPT, "--installed", scratch], cwd=scratch, env=env, check=True)
