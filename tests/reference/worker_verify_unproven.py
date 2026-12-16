"""Prove unproven verify results are retried, a PR merged or closed before verify closes the ask, and run-capped ones close, cleanly, from an installed wheel."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from http_oracle import require
from support.project_http import install_wheel
from support.worker_world import require_exit
from worker_build import deciding, stage
from worker_verify import BLOCKER, DOUBLES, FOUND, HONEST, IMPORTS, PROOF, REWORK, SONNET, TWO, built, case, completed, finding, launched, printed, report, retried, row

from lattice.cli import worker as cli_worker
from lattice.cli.host import load_host
from lattice.stages.consult import OWNER_ONLY
from lattice.team.autopilot import Envelope
from lattice.worker.ladder import criteria_signature

SCRIPT = Path(__file__).resolve()


def prove_unproven(scratch):
    lied = {**report("verified", PROOF), "head": "a" * 40}
    unproven = {
        "missing-criterion": ([DOUBLES], report("verified", [row("d1", DOUBLES), row("d1", DOUBLES)]), "evidence criteria"),
        "lied-head": ([DOUBLES, IMPORTS], lied, "head"),
    }
    # The schema's conditional rules for `verified`: the strict copy Codex answers to cannot state them, so the controller does.
    honest = report("verified", PROOF)
    bad = {
        "gate-failed": ({"gate": {**honest["gate"], "exit": 1}}, "gate"),
        "gate-unrun": ({"gate": {**honest["gate"], "exit": None}}, "gate"),
        "xreview-failed": ({"tier": "T2", "xreview": "failed"}, "cross-review"),
        "t2-not-run": ({"tier": "T2", "xreview": "not-run"}, "cross-review"),
        "findings": ({"findings": FOUND}, "findings"),
        "blocker-discovered": ({"discovered": [BLOCKER]}, "discoveries"),
        "test-passed-without-fix": ({"tests": [{"failed_without_fix": False}]}, "tests"),
        "blocking-question": ({"questions": [{"q": "ship it?", "options": ["yes", "no"], "recommendation": "no", "blocking": True}]}, "blocking question"),
    }
    for name, (change, ending) in bad.items():
        unproven[name] = ([DOUBLES, IMPORTS], {**honest, **change}, ending)
    for name, (commands, output, ending) in unproven.items():
        retried(scratch, name, {"commands": commands, "output": output}, ending)
    # The PR is merged between the controller's read before the session and its read after: the ask closes.
    world, root = case(scratch, "merged-after", [built(2), HONEST], scoped=TWO, merged_at_view=2)
    result = root.worker()
    require_exit(result, 0, "merged-after")
    ticks = ("advance plan", "advance build", "closed verify")
    require(result.stdout == printed(root, *ticks), f"merged-after: the worker printed {result.stdout!r}")
    claims = root.claims()
    require(claims[-1][:3] == ("released", "owner", "closed") and "merged" in root.show() and "without Lattice's check" in root.show()
            and Path(f"{world.claude}.taken").read_text() == "3", f"merged-after: claims {claims}")
    root.require_clean("merged-after")
    # A push while the session ran: its rework or its question is about the old head, so the new head is verified, nothing is rebuilt and nothing asked.
    asks = {"commands": [DOUBLES], "output": {**report("needs-input"), "questions": [
        {"q": "is this right?", "options": ["yes", "no"], "recommendation": "no", "blocking": True}]}}
    for name, stale, view in (("moved-rework", [REWORK], 2), ("moved-question", [asks], 2), ("moved-deciding", [asks, deciding(OWNER_ONLY)], 3)):
        world, root = case(scratch, name, [built(2), *stale, HONEST], scoped=TWO, moved_at_view=view)
        result = root.worker()
        require_exit(result, 0, name)
        ticks = ("advance plan", "advance build", "advance verify", "advance verify", "closed merge")
        require(result.stdout == printed(root, *ticks), f"{name}: the worker printed {result.stdout!r}")
        (_, _, moved), (_, _, verified) = completed(root)[2:]
        require([run[:2] for run in completed(root)[2:]] == [("verify", "verify"), ("verify", "merge")] and moved["head"] == verified["head"] != completed(root)[1][2]["head"],
                f"{name}: the runs were {completed(root)[1:]}")
        root.require_clean(name)
    # A rework that reports a blocker is retried too: the blocker is not dropped on the way back to build.
    again = built(2)
    world, root = case(scratch, "rework-blocker", [built(3), {**REWORK, "output": {**REWORK["output"], "discovered": [BLOCKER]}}, REWORK, again, HONEST],
                       scoped=TWO)
    result = root.worker()
    require_exit(result, 0, "rework-blocker")
    ticks = ("advance plan", "advance build", "retry verify", "advance verify", "advance build", "advance verify", "closed merge")
    require(result.stdout == printed(root, *ticks), f"rework-blocker: the worker printed {result.stdout!r}")
    retries = [claim for claim in root.claims() if claim[:2] == ("released", "retry")]
    require(len(retries) == 1 and "discoveries" in retries[0][3], f"rework-blocker: claims {root.claims()}")
    root.require_clean("rework-blocker")
    print("PASS a verified result that leaves a criterion without a row, whose head is not the build head, whose gate, cross-review, findings, "
          "tests or questions do not bear it out, or that reports a blocker, is retried and never reaches merge; a rework that reports a "
          "blocker is retried too; a PR merged while the session ran closes the ask, and one pushed to meanwhile has its new head verified, the old head's rework never reaching build nor its question the owner")


def prove_parks(scratch):
    world, root = case(scratch, "merged", [built(2)], scoped=TWO, merged_at_view=1)
    result = root.worker()
    require_exit(result, 0, "merged")
    require(result.stdout == printed(root, "advance plan", "advance build", "closed verify"), f"merged: the worker printed {result.stdout!r}")
    require(root.claims()[-1][:3] == ("released", "owner", "closed"), f"merged: claims {root.claims()}")
    require(stage(root) == "stage: verify" and "was merged" in root.show() and "PR 1" in root.show() and "follow up" in root.show(), f"merged: show printed {root.show()!r}")
    require(Path(f"{world.claude}.taken").read_text() == "2", "a verify session started for a merged PR")
    root.require_clean("merged")
    again = built(2)
    # The scope rated low; with no `autopilot` in host.json its default envelope (high, 400) raises each rebuild one difficulty tier, to medium.
    world, root = case(scratch, "capped", [built(3), REWORK, again, REWORK, again, HONEST], scoped=TWO)
    root.one_block()
    os.environ["HOME"] = str(world.home)  # the owner's home, which the agent's must be outside of
    require(load_host(root.path).autopilot == Envelope(maxDifficulty="high", maxTurns=400), "capped: the autopilot's default is not high, 400")
    result = root.worker()
    require_exit(result, 0, "capped")
    ticks = ("advance plan", *("advance build", "advance verify") * 2, "closed build")
    require(result.stdout == printed(root, *ticks), f"capped: the worker printed {result.stdout!r}")
    require(root.claims()[-1][:3] == ("released", "owner", "closed"), f"capped: claims {root.claims()}")
    require(stage(root) == "stage: build" and root.show().count("closed: Closed as failed: the build was sent back") == 1 and FOUND[0]["claim"][:40] in root.show(),
            f"capped: show printed {root.show()!r}")
    require(Path(f"{world.claude}.taken").read_text() == "5", "a third build session started")
    require([launched(world, number) for number in (1, 3)] == [(SONNET, "medium"), (SONNET, "high")],
            f"capped: the build and its rebuild were launched as {[launched(world, number) for number in (1, 3)]}, not low then medium")
    # A closed ask is not parked: there is nothing to answer, and the worker finds nothing to run.
    require(root.run("answer", root.identifier, "go on, the criterion is right").returncode != 0, "capped: a closed ask took an answer")
    require(root.worker().stdout == "idle\n", "capped: the worker ran a closed ask")
    root.require_clean("capped")
    # Other criterion texts are progress: a rework of d1 then one of d2 builds a third time, and each verify recorded its criterion's text.
    other = {"commands": [DOUBLES], "output": report("rework", findings=[finding("the package does not import", lines=[("calc.py", 1)], criterion="d2")])}
    world, root = case(scratch, "progress", [built(3), REWORK, again, other, again, HONEST], scoped=TWO)
    result = root.worker()
    require_exit(result, 0, "progress")
    ticks = ("advance plan", *("advance build", "advance verify") * 3, "closed merge")
    require(result.stdout == printed(root, *ticks), f"progress: the worker printed {result.stdout!r}")
    sent = [run[2]["signature"] for run in completed(root) if run[:2] == ("verify", "build")]
    require(sent == [criteria_signature([TWO["done_when"][0]]), criteria_signature([TWO["done_when"][1]])], f"progress: recorded {sent}")
    root.require_clean("progress")
    print("PASS a PR merged before verify closes the ask naming its state and the way out with no verify session; a verify that returns rework for the same "
          "criterion text twice closes the ask as failed at its next build claim, before any build session, with a reply quoting the "
          "finding, and nothing waits for an answer; a rework of another criterion text builds again; each rework records its "
          "criteria-text signature")


def prove_alternating(scratch):
    """Send-backs that alternate between two criteria never repeat the same one, so the backstop alone stops them: the issue closes
    as failed at the build claim after the sixth, before a seventh build session, quoting the latest blocking finding, not a P2 before it."""
    sent = [{"commands": [DOUBLES], "output": report("rework", findings=[finding(f"failure {n}", lines=[("calc.py", 1)], criterion=f"d{n % 2 + 1}")])}
            for n in range(6)]
    nit = finding("a nit that is no blocker", severity="P2", lines=[("calc.py", 1)])
    sent[-1] = {"commands": [DOUBLES], "output": report("rework", findings=[nit, finding("failure 5", lines=[("calc.py", 1)], criterion="d2")])}
    sessions = [built(3)]
    for n, verdict in enumerate(sent):
        sessions += [verdict, built(2, f"  # {n}")]
    world, root = case(scratch, "alternating", [*sessions, HONEST], scoped=TWO)
    root.one_block()
    result = root.worker()
    require_exit(result, 0, "alternating")
    ticks = ("advance plan", *("advance build", "advance verify") * 6, "closed build")
    require(result.stdout == printed(root, *ticks), f"alternating: the worker printed {result.stdout!r}")
    last = root.claims()[-1]
    require(last[:3] == ("released", "owner", "closed") and last[3].startswith("closed:build "), f"alternating: claims {root.claims()}")
    shown = root.show()
    require(shown.count("closed: Closed as failed: the build reached the failure limit (6 failures)") == 1 and "failure 5" in shown and "a nit that is no blocker" not in shown, f"alternating: show printed {shown!r}")
    require(Path(f"{world.claude}.taken").read_text() == "13", "alternating: a seventh build session started")
    root.require_clean("alternating")
    print("PASS send-backs that alternate between two criteria close the ask as failed after the sixth, before a seventh build session, quoting the "
          "latest blocking finding")


def prove_unnamed(scratch):
    """"none" is no criterion, so blockers filed under it name nothing: two unrelated ones in a row are no repeat, and the rebuild
    that fixed the first builds a third time."""
    sent = [{"commands": [DOUBLES], "output": report("rework", findings=[finding(claim, lines=[("calc.py", 1)], criterion="none")])}
            for claim in ("the cut-over leaves the old route", "the parser drops a trailing newline")]
    world, root = case(scratch, "unnamed", [built(3), sent[0], built(2, "  # 1"), sent[1], built(2, "  # 2"), HONEST], scoped=TWO)
    result = root.worker()
    require_exit(result, 0, "unnamed")
    ticks = ("advance plan", *("advance build", "advance verify") * 3, "closed merge")
    require(result.stdout == printed(root, *ticks), f"unnamed: the worker printed {result.stdout!r}")
    texts = [[claim] for claim in ("the cut-over leaves the old route", "the parser drops a trailing newline")]
    recorded = [run[2].get("signature") for run in completed(root) if run[:2] == ("verify", "build")]
    require(recorded == [criteria_signature(text) for text in texts], f"unnamed: recorded {recorded}: not the claims' signatures")
    root.require_clean("unnamed")
    # Two blockers, then the rebuild fixes one: the set shrank, so the failure is not the same and the issue builds a third time.
    first, second = ("the cut-over leaves the old route", "the parser drops a trailing newline")
    both = {"commands": [DOUBLES], "output": report("rework", findings=[finding(claim, lines=[("calc.py", 1)], criterion="none") for claim in (first, second)])}
    one = {"commands": [DOUBLES], "output": report("rework", findings=[finding(first, lines=[("calc.py", 1)], criterion="none")])}
    world, root = case(scratch, "unnamed-set", [built(3), both, built(2, "  # 1"), one, built(2, "  # 2"), HONEST], scoped=TWO)
    result = root.worker()
    require_exit(result, 0, "unnamed-set")
    require(result.stdout == printed(root, "advance plan", *("advance build", "advance verify") * 3, "closed merge"),
            f"unnamed-set: the worker printed {result.stdout!r}")
    root.require_clean("unnamed-set")
    # The same wording twice is the same failure, whitespace aside (a double space in the second).
    spaced = {"commands": [DOUBLES], "output": report("rework", findings=[finding(first.replace(" ", "  "), lines=[("calc.py", 1)], criterion="none")])}
    world, root = case(scratch, "unnamed-same", [built(3), one, built(2, "  # 1"), spaced, built(2, "  # 2"), HONEST], scoped=TWO)
    root.one_block()
    result = root.worker()
    require_exit(result, 0, "unnamed-same")
    require(root.claims()[-1][:3] == ("released", "owner", "closed"), f"unnamed-same: claims {root.claims()}")
    root.require_clean("unnamed-same")
    print("PASS send-backs of blockers filed under criterion none record their claims' signature: unrelated ones, or a set that shrank, "
          "build again; identical wording twice closes the ask as failed")


def installed(scratch):
    require(Path(cli_worker.__file__).is_relative_to(sys.prefix), "not the installed wheel")
    for prove in (prove_unproven, prove_parks, prove_alternating, prove_unnamed):
        prove(scratch)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--installed":
        installed(Path(sys.argv[2]))
    else:
        uv = shutil.which("uv")
        require(uv is not None, "uv is required to build the wheel proof")
        with TemporaryDirectory(prefix="lattice-verify-unproven-") as directory:
            scratch = Path(directory).resolve()
            python = install_wheel(uv, scratch)
            env = {"PATH": os.defpath, "HOME": directory, "TMPDIR": directory}
            subprocess.run([python, "-B", SCRIPT, "--installed", scratch], cwd=scratch, env=env, check=True)
