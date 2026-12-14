"""Prove durable pre-verify CI waits, exact-head receipt validation, red CI rework handoff, and local-folder verify from an installed wheel."""

from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep, time

from http_oracle import require
from support.park import set_gh
from support.project_http import claim_cases, install_wheel, run_installed
from support.worker_world import git, project_file, require_exit
from worker_build import BRANCH, BUNDLE, branch_head, stage
from worker_merge import GATE, check, descend, drop_ci, rewrite
from worker_scope import query
from worker_verify import HONEST, TWO, built, case, completed

from lattice.cli import worker as cli_worker

SCRIPT = Path(__file__).resolve()
CI_GATE = "ci / gate"
REVIEW_CHECK = "ci / review"
ABSENT_GATE = {"merge_states": ["HAS_HOOKS"], "checks": [REVIEW_CHECK]}


def verify_wait(root, code="preverify-ci"):
    rows = query(root, f"SELECT id, result FROM claims WHERE stage = 'verify' AND state = 'released' AND code = '{code}' ORDER BY rowid")
    require(rows and stage(root) == "stage: verify", f"no durable {code} wait: {root.claims()}")
    claim, record = rows[-1]
    require(not query(root, "SELECT id FROM claims WHERE state = 'active'"), "a preverification wait kept an active claim")
    root.require_clean(code)
    return claim, json.loads(record) if record else None


def predecessor_case(scratch, name, *, branch=True):
    prs = [{"number": 1, "state": "OPEN", "head": BRANCH, "base": "main", "login": "controller-bot"}] if branch else None
    world, root = case(scratch, name, [built(2), HONEST], scoped=TWO, prs=prs)
    if branch:
        git(world.home, world.origin, "update-ref", f"refs/heads/{BRANCH}", world.head)
    set_gh(world, view_head=world.head)
    return world, root


def prove_head_convergence(scratch):
    world, root = predecessor_case(scratch, "head-convergence")
    started = monotonic()
    first = root.worker()
    require_exit(first, 0, "predecessor read")
    released = monotonic() - started
    wait, receipt = verify_wait(root, "preverify-head")
    ((build, assignment, issue, raw),) = query(root, "SELECT id, assignment_id, issue_id, result FROM claims WHERE stage = 'build'")
    result = json.loads(raw)
    push = result["push"]
    require((receipt["handoff"], receipt["assignment"], receipt["issue"], receipt["origin"], receipt["pr"], receipt["head"],
             receipt["observedHead"], receipt["push"]) == (build, assignment, issue, "example-owner/lattice", 1, branch_head(world), world.head, push)
            and receipt["head"] != world.head and push["predecessor"] == world.head and push["login"] == "controller-bot"
            and push["deadline"] - push["pushedAt"] == 120, f"unbound convergence wait: {receipt}")
    taken = Path(f"{world.claude}.taken")
    require(taken.read_text() == "2", "the predecessor launched a verifier")

    # A receipt for another origin or a differently typed deadline cannot replay this wait.
    set_gh(world, view_head=receipt["head"])
    with closing(sqlite3.connect(root.path / "db/lattice.sqlite")) as db:
        for damaged in ({**receipt, "origin": "other/repo"}, {**receipt, "push": {**push, "deadline": float(push["deadline"])}}):
            with db:
                db.execute("UPDATE claims SET result = ? WHERE id = ?", (json.dumps(damaged), wait))
            require_exit(root.worker(), 0, "wrong convergence receipt")
            require(taken.read_text() == "2" and verify_wait(root, "preverify-head")[0] == wait, "a damaged receipt released the wait")
        with db:
            db.execute("UPDATE claims SET result = ? WHERE id = ?", (json.dumps(receipt), wait))

    set_gh(world, view_head=receipt["head"])
    resumed = root.worker()
    require_exit(resumed, 0, "expected head after restart")
    require(resumed.stdout.count(f"requeued {root.identifier} verify") == 1 and taken.read_text() == "3",
            f"the expected head did not admit one independent verifier: {resumed.stdout}")
    (_, _, verified), = [run for run in completed(root) if run[:2] == ("verify", "merge")]
    (probe,) = [json.loads(path.read_text()) for path in root.path.glob("eval/evidence/parks/probe-*")]
    require((probe["waitClaim"], probe["observedHead"], verified["head"]) == (wait, receipt["head"], receipt["head"]),
            f"the verifier or probe named the wrong publication: {probe}")
    later = root.worker()
    require_exit(later, 0, "already verified expected head")
    require(later.stdout == "idle\n" and taken.read_text() == "3", "the expected head was verified again")
    print(f"PASS head convergence released in {released:.3f}s and admitted one verifier after restart. "
          f"Initial observation {receipt['observedHead']}, push {push}, expected {receipt['head']}, probe {probe['observedAt']}.")


def prove_unwitnessed_head(scratch):
    world, root = predecessor_case(scratch, "unwitnessed-head")
    sidecar = Path(f"{world.claude}.json")
    fixture = json.loads(sidecar.read_text())
    fixture["sessions"][1]["hold"] = True
    sidecar.write_text(json.dumps(fixture))
    held = Path(f"{world.claude}.held-1-0")
    release = Path(f"{world.claude}.release-1-0")
    hook = world.origin / "hooks/post-receive"
    hook.write_text('#!/bin/sh\n/bin/cat >>updates.log\n')
    hook.chmod(0o700)
    updates = world.origin / "updates.log"

    # A separate Git writer installs the identical bundle head before the controller tries its leased push.
    with subprocess.Popen(root.command("worker", "--repo", "lattice", "--until-idle"), cwd=world.scratch, env=root.env(),
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as worker:
        try:
            deadline = monotonic() + 12
            while not held.exists():
                require(monotonic() < deadline and worker.poll() is None, "builder did not leave its bundle")
                sleep(0.05)
            require(branch_head(world) == world.head and not updates.exists(), "the branch moved before the other writer pushed")
            (bundle,) = root.runs.rglob("change.bundle")
            work = world.scratch / "work"
            git(world.home, work, "fetch", str(bundle), "HEAD")
            expected = git(world.home, work, "rev-parse", "FETCH_HEAD")
            require(expected != world.head, "the bundle did not propose a new head")
            git(world.home, work, "push", "origin", f"{expected}:refs/heads/{BRANCH}")
            update = f"{world.head} {expected} refs/heads/{BRANCH}\n"
            require(updates.read_text() == update, "the other writer did not update the branch")
            release.touch()
            stdout, stderr = worker.communicate(timeout=30)
            require_exit(subprocess.CompletedProcess(worker.args, worker.returncode, stdout, stderr), 0, "already pushed head")
        finally:
            if worker.poll() is None:
                release.touch()
                worker.terminate()
                worker.wait(timeout=10)

    require(updates.read_text() == update and branch_head(world) == expected, "the controller updated the ref")
    (_, _, handoff), = [run for run in completed(root) if run[:2] == ("build", "verify")]
    require(handoff["head"] == expected and "push" not in handoff, f"a no-op push recorded a controller witness: {handoff}")
    claims = root.claims()
    taken = Path(f"{world.claude}.taken")
    require(claims[-1][:3] == ("released", "owner", "closed") and taken.read_text() == "2" and "older head" in root.show(),
            f"the unwitnessed predecessor kept automatic eligibility: {claims}")
    set_gh(world, view_head=expected)
    later = root.worker()
    require_exit(later, 0, "exact head after unwitnessed push")
    require(later.stdout == "idle\n" and root.claims() == claims and taken.read_text() == "2", "the closed ask was claimed again")
    root.require_clean("unwitnessed head")
    print(f"PASS the separate writer alone updated {update.strip()}. The no-op build advanced to verify without a push witness; GitHub still "
          "reporting the older head launched no verifier (2 sessions) and, retried twice, closed the ask, which then stayed idle at the exact head.")


def age_convergence(root, wait, receipt):
    # Age the durable history as a whole, preserving relative times.
    elapsed = receipt["push"]["deadline"] - int(time()) + 1
    with closing(sqlite3.connect(root.path / "db/lattice.sqlite")) as db, db:
        db.execute(
            """UPDATE claims SET result = json_replace(result,
                        '$.push.pushedAt', json_extract(result, '$.push.pushedAt') - ?,
                        '$.push.deadline', json_extract(result, '$.push.deadline') - ?)
               WHERE id IN (?, ?)""",
            (elapsed, elapsed, wait, receipt["handoff"]),
        )


def prove_convergence_retry(scratch):
    world, root = predecessor_case(scratch, "convergence-retry")
    sidecar = Path(f"{world.claude}.json")
    fixture = json.loads(sidecar.read_text())
    honest = fixture["sessions"][2]
    bad = {**honest, "hold": True, "output": {**honest["output"], "gate": {**honest["output"]["gate"], "exit": 1}}}
    fixture["sessions"][2:] = [bad, honest]
    sidecar.write_text(json.dumps(fixture))
    require_exit(root.worker(), 0, "first witnessed predecessor")
    wait, receipt = verify_wait(root, "preverify-head")
    set_gh(world, view_head=receipt["head"])

    held = Path(f"{world.claude}.held-2-0")
    release = Path(f"{world.claude}.release-2-0")
    taken = Path(f"{world.claude}.taken")
    with subprocess.Popen(root.command("worker", "--repo", "lattice", "--until-idle"), cwd=world.scratch, env=root.env(),
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as worker:
        try:
            until = monotonic() + 25
            while not held.exists():
                require(monotonic() < until and worker.poll() is None, "the first verifier did not start")
                sleep(0.05)
            age_convergence(root, wait, receipt)
            set_gh(world, checks=[REVIEW_CHECK])
            release.touch()
            stdout, stderr = worker.communicate(timeout=30)
            require_exit(subprocess.CompletedProcess(worker.args, worker.returncode, stdout, stderr), 0, "expired convergence retry")
        finally:
            if worker.poll() is None:
                release.touch()
                worker.terminate()
                worker.wait(timeout=10)

    require(any(claim[:2] == ("released", "retry") for claim in root.claims()), "the first verifier did not retry")
    verify_wait(root)
    require(taken.read_text() == "3", "a retry launched without the configured gate")
    set_gh(world, checks=[CI_GATE])
    require_exit(root.worker(), 0, "retry with the exact green gate")
    (_, _, verified), = [run for run in completed(root) if run[:2] == ("verify", "merge")]
    require(verified["head"] == receipt["head"] and taken.read_text() == "4", "the retry past the push window did not verify the exact head")
    root.require_clean("convergence retry")
    print("PASS a verifier retried past the push window, with the PR at the exact head, independently checks the exact gate and verifies it")


def prove_head_convergence_blocks(scratch):
    """Past the push window every head is judged by the one rule for a moved PR: the exact head verifies normally; GitHub still
    reporting an older head, or a head that is not a descendant, or a foreign PR, launches no verifier and closes the ask."""
    cases = ("persistent", "expired-exact", "foreign-pr", "changed-after-probe", "no-push-receipt")
    for name in cases:
        world, root = predecessor_case(scratch, name, branch=name != "no-push-receipt")
        first = root.worker()
        require_exit(first, 0, name)
        taken = Path(f"{world.claude}.taken")
        if name != "no-push-receipt":
            wait, receipt = verify_wait(root, "preverify-head")
            if name in ("persistent", "expired-exact"):
                age_convergence(root, wait, receipt)
                if name == "expired-exact":
                    set_gh(world, view_head=receipt["head"])
            elif name == "foreign-pr":
                path = Path(f"{world.gh}.json")
                state = json.loads(path.read_text())
                state["prs"][0]["fork"] = True
                path.write_text(json.dumps(state))
            else:
                other = git(world.home, world.origin, "commit-tree", f"{world.head}^{{tree}}", "-p", world.head, "-m", "unrelated")
                set_gh(world, view_head_once=receipt["head"], view_head=other)
            require_exit(root.worker(), 0, name)
        if name == "expired-exact":  # the window is over and the PR is at the exact head: verified like any other
            require([run[:2] for run in completed(root)][-2:] == [("build", "verify"), ("verify", "merge")] and taken.read_text() == "3"
                    and len(list(root.path.glob("eval/evidence/parks/probe-*"))) == 1, f"{name}: the exact head was not verified: {root.claims()}")
        else:
            require(root.claims()[-1][:3] == ("released", "owner", "closed") and taken.read_text() == "2" and "merges" not in json.loads(Path(f"{world.gh}.json").read_text()),
                    f"{name} launched verification or stayed open: {root.claims()}")
            set_gh(world, view_head=branch_head(world))
            later = root.worker()
            require_exit(later, 0, name)
            require(later.stdout == "idle\n" and root.claims()[-1][:3] == ("released", "owner", "closed"), f"{name}: a closed ask was claimed again")
        root.require_clean(name)
    print("PASS past the push window the exact head is verified normally, and an older head, a head that is not a descendant, a foreign PR "
          "and a predecessor without a push receipt launch no verifier and close the ask with no merge call")


def prove_ci_wait(scratch):
    world, root = case(scratch, "ci-wait", [built(2), HONEST], scoped=TWO, merge=ABSENT_GATE)
    started = monotonic()
    result = root.worker()
    released_after = monotonic() - started
    require_exit(result, 0, "absent gate")
    original, receipt = verify_wait(root)
    (build,) = query(root, "SELECT id, assignment_id, issue_id, result FROM claims WHERE stage = 'build' AND state = 'completed'")
    require((receipt["handoff"], receipt["assignment"], receipt["issue"], receipt["origin"], receipt["pr"], receipt["head"])
            == (*build[:3], "example-owner/lattice", 1, json.loads(build[3])["head"]), f"unbound CI wait: {receipt}")
    taken = Path(f"{world.claude}.taken")
    for names, fields in (
        ([CI_GATE], {"head_sha": world.head}),
        ([CI_GATE, CI_GATE], {}),
        ([CI_GATE], {"conclusion": None}),
        ([CI_GATE], {"conclusion": "neutral"}),
        ([CI_GATE], {"conclusion": "skipped"}),
        ([CI_GATE], {"conclusion": "unknown-future-conclusion"}),
        ([CI_GATE], {"status": "in_progress", "conclusion": None}),
    ):
        set_gh(world, checks=names, check_fields={CI_GATE: fields})
        require_exit(root.worker(), 0, "gate not green")
        require(verify_wait(root)[0] == original and taken.read_text() == "2", f"non-green check woke the park: {names} {fields}")

    # Missing, superseded, copied or mistyped receipts cannot wake a wait, even with a green gate.
    set_gh(world, checks=[CI_GATE], check_fields={})
    with closing(sqlite3.connect(root.path / "db/lattice.sqlite")) as db:
        def write_receipt(value):
            with db:
                db.execute("UPDATE claims SET result = ? WHERE id = ?", (json.dumps(value) if value else None, original))

        for label, broken in (
            ("missing", None),
            ("superseded handoff", {**receipt, "handoff": "superseded"}),
            ("other issue", {**receipt, "issue": "other-issue"}),
            ("other origin", {**receipt, "origin": "other/repo"}),
            ("boolean PR", {**receipt, "pr": True}),
            ("float PR", {**receipt, "pr": float(receipt["pr"])}),
            ("boolean assignment", {**receipt, "assignment": True}),
            ("float assignment", {**receipt, "assignment": float(receipt["assignment"])}),
        ):
            write_receipt(broken)
            require_exit(root.worker(), 0, "bad CI wait receipt")
            require(taken.read_text() == "2" and verify_wait(root)[0] == original, f"a bad CI wait receipt was requeued: {label}")
        write_receipt(receipt)

    # The probe sees green once. The newly claimed preflight must see the gate again to launch.
    set_gh(world, check_fields={CI_GATE: {"status": "queued", "conclusion": None}},
           check_overrides_once={CI_GATE: {"status": "completed", "conclusion": "success"}})
    started = monotonic()
    require_exit(root.worker(), 0, "gate changed before preflight")
    pending_released_after = monotonic() - started
    replacement, _ = verify_wait(root)
    require(replacement != original and taken.read_text() == "2" and pending_released_after < 60,
            "a stale probe observation authorised a verifier or held its slot through the old deadline")

    started = monotonic()
    set_gh(world, checks=[CI_GATE], check_fields={}, gate_pending_until=started + 60.1)
    log = world.scratch / "worker-clock.log"
    with log.open("w") as output:
        worker = subprocess.Popen(root.command("worker", "--repo", "lattice"), cwd=world.scratch, env=root.env(),
                                  stdout=output, stderr=subprocess.STDOUT)
    try:
        deadline = started + 85
        while f"advance {root.identifier} verify" not in log.read_text():
            require(monotonic() < deadline and worker.poll() is None, f"clock did not admit terminal CI: {log.read_text()}")
            sleep(0.2)
        elapsed = monotonic() - started
        require(elapsed > 60 and log.read_text().count(f"requeued {root.identifier} verify") == 1
                and taken.read_text() == "3", f"clock did not admit one verifier after the held gate: {log.read_text()}")
        (_, _, verified), = [run for run in completed(root) if run[:2] == ("verify", "merge")]
        require(verified["head"] == receipt["head"], "the verifier used a different published head")
    finally:
        worker.terminate()
        worker.wait(timeout=10)
    print(f"PASS absent gate released in {released_after:.3f}s, pending recheck released in {pending_released_after:.3f}s, "
          f"and the clock admitted one verifier after {elapsed:.3f}s")


def prove_ci_after_wait(scratch):
    for name in ("ci-replacement-head", "ci-confirmed-red"):
        world, root = case(scratch, name, [built(3), built(2), built(4)], scoped=TWO, merge=ABSENT_GATE)
        require_exit(root.worker(), 0, name)
        taken = Path(f"{world.claude}.taken")
        if name == "ci-replacement-head":
            verify_wait(root)
            git(world.home, world.origin, "update-ref", f"refs/heads/{BRANCH}", world.head)
            set_gh(world, checks=[CI_GATE])
            require_exit(root.worker(), 0, name)
            require(root.claims()[-1][:3] == ("released", "owner", "closed") and taken.read_text() == "2" and "older head" in root.show(),
                    "a replacement head launched verify or did not close the ask")
            continue
        url = "https://ci.example/runs/42/job/44"
        for count in range(1, 3):
            _, receipt = verify_wait(root)
            set_gh(world, checks=[CI_GATE], check_fields={CI_GATE: {"conclusion": "failure", "details_url": url, "head_sha": receipt["head"]}})
            require_exit(root.worker(), 0, name)
            reworks = [value for step, then, value in completed(root) if (step, then) == ("verify", "build")]
            require(len(reworks) == count and reworks[-1]["head"] == receipt["head"]
                    and reworks[-1]["output"]["findings"][0]["evidence"] == url, "red CI did not record the builder rework with the job URL")
            if count < 2:
                require(url in Path(f"{world.claude}.prompt-{count + 1}").read_text() and int(taken.read_text()) == count + 2,
                        "red CI should only launch the builder with the job URL")
        require(root.claims()[-1][:3] == ("released", "owner", "closed") and taken.read_text() == "3",
                "waiting for CI reset the same-reason cap")
    print("PASS an older replacement head closes the ask with no verifier, red CI sends the builder its job URL, and a second red for the same check after a wait closes the ask as failed before a second builder")


def prove_newest_gate(scratch):
    """The gate check's newest run is its result: an unfinished, skipped or other workflow's run beside a green one keeps verify waiting, and the
    wait ends when the newer run passes; a newer red run, or a skipped one after a red, goes back to build with no verifier."""
    gate = check(1, 10, name=GATE, workflow=1)
    world, root = case(scratch, "newest-gate", [built(2), HONEST], scoped=TWO, merge=ABSENT_GATE)
    require_exit(root.worker(), 0, "absent gate")
    original, _ = verify_wait(root)
    taken = Path(f"{world.claude}.taken")
    for label, newer in (("an unfinished run", check(2, 11, name=GATE, workflow=1, status="in_progress", conclusion=None)),
                         ("a skipped run", check(2, 11, "skipped", name=GATE, workflow=1)), ("another workflow's run", check(2, 11, name=GATE, workflow=2))):
        set_gh(world, runs=[gate, newer])
        require_exit(root.worker(), 0, label)
        require(verify_wait(root)[0] == original and taken.read_text() == "2", f"{label} beside a green gate run did not keep verify waiting")
    set_gh(world, runs=[gate, check(2, 11, name=GATE, workflow=1)])
    require_exit(root.worker(), 0, "newer green")
    require(taken.read_text() == "3" and [run[:2] for run in completed(root)].count(("verify", "merge")) == 1, f"a newer green gate run did not clear the wait: {root.claims()}")
    for name, runs in (("green-then-red", [gate, check(2, 11, "failure", name=GATE, workflow=1)]),
                       ("red-then-skipped", [check(1, 10, "failure", name=GATE, workflow=1), check(2, 11, "skipped", name=GATE, workflow=1)])):
        world, root = case(scratch, f"newest-gate-{name}", [built(2), HONEST, built(3)], scoped=TWO, merge=ABSENT_GATE)
        require_exit(root.worker(), 0, name)
        verify_wait(root)
        set_gh(world, runs=runs)
        require_exit(root.worker(), 0, name)
        reworks = [value for step, then, value in completed(root) if (step, then) == ("verify", "build")]
        require(reworks and GATE in reworks[0]["output"]["findings"][0]["claim"], f"{name}: the red gate run did not send the change back to build: {root.claims()}")
        require(("verify", "merge") not in [run[:2] for run in completed(root)], f"{name}: a verifier ran at the red gate")
    print("PASS the gate check's newest run decides verify: an unfinished, skipped or other workflow's run beside a green one keeps it waiting, a pass ends the wait, "
          "and a newer red run (or a skip after a red) sends the change back to build")


def merge_base_in(world):
    """The base branch gains a commit, the PR's branch merges it in, then the base moves on again: the new head and the base commit it holds."""
    def commit(tree, *parents):
        return git(world.home, world.origin, "commit-tree", f"{tree}^{{tree}}", *(arg for parent in parents for arg in ("-p", parent)), "-m", "later")
    base, head = git(world.home, world.origin, "rev-parse", "refs/heads/main"), branch_head(world)
    merged = commit(base, base)
    new = commit(head, head, merged)
    git(world.home, world.origin, "update-ref", f"refs/heads/{BRANCH}", new)
    git(world.home, world.origin, "update-ref", "refs/heads/main", commit(merged, merged))
    return new, merged


def prove_moved_head(scratch):
    """k12: at verify, a head ahead of the build's head (not the push predecessor) completes verify -> verify as `moved@<head>` whoever
    pushed it, and the `preverify-ci` wait accepts that handoff, so the new head waits for its own CI before a fresh verifier runs.
    The move merged the base branch in: the handoff's base is the base commit the head holds, not the branch's later tip. A second move closes the ask, and so does a rewrite during an existing wait."""
    name = "moved"
    world, root = case(scratch, name, [built(2), HONEST], scoped=TWO, merge=ABSENT_GATE)
    lat, taken = root.identifier, Path(f"{world.claude}.taken")
    require_exit(root.worker(), 0, name)
    verify_wait(root)
    new, merged_base = merge_base_in(world)
    result = root.worker()
    require_exit(result, 0, name)
    require(result.stdout == f"requeued {lat} verify\nadvance {lat} verify\npark {lat} verify\nidle\n", f"{name}: the worker printed {result.stdout!r}")
    ((_, _, built_head),) = [run for run in completed(root) if run[:2] == ("build", "verify")]
    (_, _, moved), = [run for run in completed(root) if run[:2] == ("verify", "verify")]
    require(moved == {"pr": 1, "head": new, "base": merged_base, "tree": []} and new != built_head["head"] and taken.read_text() == "2", f"{name}: the moved handoff was {moved}")
    wait, receipt = verify_wait(root)
    ((handoff,),) = query(root, "SELECT id FROM claims WHERE stage = 'verify' AND next_stage = 'verify'")
    require((receipt["handoff"], receipt["head"], receipt["base"]) == (handoff, new, merged_base), f"{name}: the wait is not for the moved head: {receipt}")
    set_gh(world, checks=[CI_GATE])
    require_exit(root.worker(), 0, name)
    (_, _, verified), = [run for run in completed(root) if run[:2] == ("verify", "merge")]
    require(verified["head"] == new and taken.read_text() == "3", f"{name}: the new head was not verified by its own session: {verified}")
    root.require_clean(name)

    for name, move, reply in (("moved-twice", descend, "moved a second time"), ("rewritten-wait", rewrite, "was rewritten")):
        world, root = case(scratch, name, [built(2), HONEST], scoped=TWO, merge=ABSENT_GATE)
        lat, taken = root.identifier, Path(f"{world.claude}.taken")
        require_exit(root.worker(), 0, name)
        if name == "moved-twice":
            descend(world)
            require_exit(root.worker(), 0, name)
            verify_wait(root)
        move(world)
        result = root.worker()
        require_exit(result, 0, name)
        require(result.stdout.splitlines()[-2:] == [f"closed {lat} verify", "idle"] and root.claims()[-1][:3] == ("released", "owner", "closed") and reply in root.show()
                and taken.read_text() == "2" and not [run for run in completed(root) if run[:2] == ("verify", "merge")], f"{name}: the worker printed {result.stdout!r}, claims {root.claims()}")
        root.require_clean(name)
    print("PASS a head ahead of the build's head completes verify -> verify as moved@<head>, the preverify-ci wait accepts that handoff and the new head is verified "
          "by its own session after its own CI; a second move and a rewrite during a wait close the ask with no further verifier")


def prove_no_ci(scratch):
    """A base that declares no CI has no gate check to wait for: verify starts at once. A base whose tree cannot be read is not that: the
    read is retried, no verifier starts, and no wait for a gate check is recorded; the wait stays when the base holds CI."""
    for knob in ("contents_fail", "ref_404"):  # a file read that fails, and a ref GitHub will not resolve (as for a repo it will not show): neither is a 404 of the file
        world, root = case(scratch, f"unreadable-{knob}", [built(2), HONEST], scoped=TWO, merge={"checks": [], knob: True})
        drop_ci(world)
        require_exit(root.worker(), 0, knob)
        require(Path(f"{world.claude}.taken").read_text() == "2" and not any(claim[2] == "preverify-ci" for claim in root.claims())
                and "GitHub call failed" in json.dumps(root.claims()), f"{knob}: an unreadable base tree counted as no CI or as a wait: {root.claims()}")
    world, root = case(scratch, "no-ci", [built(2), HONEST], scoped=TWO, merge={"checks": []})
    drop_ci(world)
    taken = Path(f"{world.claude}.taken")
    require(root.ticks(3)[-1] == f"advance {root.identifier} verify" and taken.read_text() == "3" and not any(claim[2] == "preverify-ci" for claim in root.claims()),
            f"verify waited for a gate check no CI will ever run: {root.claims()}")
    root.require_clean("no-ci")
    print("PASS a base that declares no CI starts verify with no gate check and no wait, and a base tree that cannot be read starts no verifier")


def local_case(scratch, name):
    """A local-folder change (no GitHub, so no leaf assignment is ever recorded) whose folder has main checked out, so a verified
    leaf's merge parks `blocked`."""
    world, root = case(scratch, name, [built(2), HONEST], scoped=TWO, filed=False)
    local = world.scratch / "local"
    (world.scratch / "work").rename(local)
    (root.path / "repos/lattice.json").write_text(json.dumps(project_file(
        {"local": str(local), "baseBranch": "main", "installCmd": "true", "gateCmd": "true", "pathPrepend": []})))
    sandbox = world.host / "sandbox-exec"
    sandbox.write_text('#!/bin/sh\nshift 2\nexec "$@"\n')
    sandbox.chmod(0o700)
    host = root.path / "host.json"
    host.write_text(json.dumps({**json.loads(host.read_text()), "sandboxExecBin": str(sandbox)}))
    root.identifier = root.run("change", "--repo", "lattice", "Double an integer and check the package imports").stdout.strip()
    return world, root


def prove_local_verify(scratch):
    world, root = local_case(scratch, "ci-local-folder")
    require(root.ticks(3)[-1] == f"advance {root.identifier} verify", f"local verify did not advance: {root.claims()}")
    (_, _, verified), = [run for run in completed(root) if run[:2] == ("verify", "merge")]
    require("pr" not in verified and Path(f"{world.claude}.taken").read_text() == "3", "local verification did not run on its own build")
    print("PASS local folder verifies its own build without a GitHub gate")


def prove_local_redirect(scratch):
    """A local leaf records no assignment, so the redirect boundary alone keeps a verification from before it from being reused:
    verified, parked `blocked` at merge, redirected, and rebuilt with no new commit, it is verified again by a session."""
    world, root = local_case(scratch, "ci-local-redirect")
    lat = root.identifier
    require(root.ticks(3)[-1] == f"advance {lat} verify", f"local verify did not advance: {root.claims()}")
    require(root.worker().stdout == f"park {lat} merge\nidle\n" and root.claims()[-1][2] == "blocked", f"claims {root.claims()}")
    sidecar = Path(f"{world.claude}.json")
    scope, build, verify = json.loads(sidecar.read_text())["sessions"]
    fresh = {**scope, "output": {**TWO, "goal": "Double numbers, as the owner redirected"}}
    sidecar.write_text(json.dumps({"sessions": [scope, build, verify, fresh, {**build, "commands": BUNDLE}, verify]}))  # the rebuild commits nothing
    require_exit(root.run("redirect", lat, "Double numbers instead."), 0, "redirect")
    require(root.ticks(3) == [f"advance {lat} plan", f"advance {lat} build", f"advance {lat} verify"],
            f"the redirected leaf did not replan, rebuild and verify: {root.claims()}")
    require(Path(f"{world.claude}.taken").read_text() == "6", "the verify reused the verification from before the redirect")
    root.require_clean("local-redirect")
    print("PASS a local leaf redirected after a verified merge park is verified again by a session at the unmoved head")


def installed(scratch):
    require(Path(cli_worker.__file__).is_relative_to(sys.prefix), "not the installed wheel")
    claim_cases((prove_unwitnessed_head, prove_head_convergence_blocks, prove_head_convergence, prove_convergence_retry,
                  prove_ci_wait, prove_ci_after_wait, prove_newest_gate, prove_moved_head, prove_no_ci, prove_local_verify, prove_local_redirect), scratch)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--installed":
        installed(Path(sys.argv[2]))
    else:
        uv = shutil.which("uv")
        require(uv is not None, "uv is required to build the wheel proof")
        with TemporaryDirectory(prefix="lattice-verify-ci-wait-") as directory:
            scratch = Path(directory).resolve()
            python = install_wheel(uv, scratch)
            env = {"PATH": os.defpath, "HOME": directory, "TMPDIR": directory}
            run_installed(python, SCRIPT, scratch, env, 2)
