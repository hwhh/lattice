"""A split ask's branch advances before a child's check, then again, with a conflict, while the checker asks for help: the controller merges the first
itself and a builder resolves the second."""

from pathlib import Path
from tempfile import TemporaryDirectory

from folder_delivery import AUTHOR, answer, controller_of, require_parked_last, results, split_case, tip
from folder_projects import commit, held, started
from http_oracle import require
from parent_verify import block, edit
from support.published import PLAN, two
from support.worker_world import git, require_exit
from worker_build import BASE, BUNDLE, OPENED, clone_of
from worker_verify import report

from lattice.runner.askbranch import deliver
from lattice.runner.rundir import in_history


def delivered(world, root, folder, branch, text, name="note.txt"):
    """A sibling's commit delivered to the ask's branch."""
    (folder / name).write_text(f"{text}\n")
    head = commit(world, folder, text).partition("@")[2]
    found = deliver(root.path, controller_of(world, root), str(folder), branch, head)
    require(found.tip == found.ours == head, f"delivery failed: {found}")
    return head


def require_retried(world, root, clone, delivery):
    """Git cannot merge a delivery it cannot read. That is no conflict, so the check is retried and no builder is started."""
    tree = git(world.home, clone, "rev-parse", f"{delivery}^{{tree}}")
    stored, kept = clone / "objects" / tree[:2] / tree[2:], world.scratch / "tree"
    stored.rename(kept)
    require(root.ticks(1) == ["retry LAT-3 verify"] and "controller git failed" in root.claims()[-1][3], f"a failure of git was taken for a conflict: {root.claims()}")
    kept.rename(stored)


def prove_refresh(scratch):
    first, check = block("contract.txt")
    # The conflict is on contract.txt: the builder keeps its own side.
    keep_ours = f"git merge -q --no-edit -X ours {BASE}"
    blocked = {"commands": ["test -f contract.txt"], "hold": True, "output": report("blocked")}
    lost = {"commands": [*AUTHOR, f"git checkout --detach {BASE}", "git commit --allow-empty -m replacement", *BUNDLE], "output": OPENED}
    resume = {"commands": ["git checkout work/lat-3", *AUTHOR, keep_ours, *BUNDLE], "output": OPENED}
    world, root, folder, branch = split_case(scratch, "refresh", two(PLAN), first, blocked, lost, resume, check)
    controller = controller_of(world, root)

    # The folder's own git names a command as a merge driver, for every file: the controller's merge must not run it.
    ran = world.scratch / "driver-ran"
    git(world.home, folder, "config", "merge.trap.driver", f"touch {ran}")
    (folder / ".git/info/attributes").write_text("* merge=trap\n")

    def advance(text, name="note.txt"):
        return delivered(world, root, folder, branch, text, name)

    require(root.ticks(1) == ["advance LAT-3 build"], f"not built: {root.claims()}")
    old = results(root, "LAT-3")[-1][2]["head"]
    one = advance("first delivery")
    clone, accepted = clone_of(root), git(world.home, clone_of(root), "for-each-ref", "--format=%(refname)", "refs/lattice/work/lat-3-*")
    require_retried(world, root, clone, one)
    require(root.ticks(1) == ["advance LAT-3 verify"] and results(root, "LAT-3")[-1][:2] == ("verify", "verify"),
            f"checked a stale build: {root.claims()}")
    merged = results(root, "LAT-3")[-1][2]
    require(merged["base"] == one and git(world.home, clone, "rev-parse", f"{merged['head']}^1", f"{merged['head']}^2").split() == [old, one],
            f"not the build and the delivery together: {merged}")
    require(Path(f"{world.claude}.taken").read_text() == "1" and not ran.exists(), "a session or the folder's own command made the merge")

    worker = started(root, "--repo", "lattice", "--until-idle")
    try:
        held(worker, Path(f"{world.claude}.held-1-0"))
        two_head = advance("second delivery", "contract.txt")
        # The worker claims its next run at once: it must not hold the build when it is stopped, only the request for one.
        edit(root, "CREATE TRIGGER no_build BEFORE INSERT ON claims WHEN new.stage = 'build' BEGIN SELECT RAISE(ABORT, 'no build yet'); END")
        Path(f"{world.claude}.release-1-0").touch()
        said = worker.stdout.readline().strip()
        require(said == "advance LAT-3 verify", f"{said}: {root.claims()}")
    finally:
        worker.terminate()
        worker.wait(timeout=10)
    edit(root, "DROP TRIGGER no_build")
    # A deleted or owner-moved branch between the handoff and build cannot supply a new base.
    for change, words in ((("branch", "-D", branch), ["recovered"]), (("branch", branch, "HEAD~1"), [])):
        git(world.home, folder, *change)
        said = root.worker()
        require_exit(said, 0, "a foreign base")
        require(said.stdout.splitlines() in (["park LAT-3 build", "idle"], [*words, "park LAT-3 build", "idle"]), f"built on a foreign base: {said.stdout!r} {said.stderr!r}")
        require_parked_last(root, "LAT-3", two_head)
        answer(root, "LAT-3")
    git(world.home, folder, "branch", "-f", branch, two_head)
    require(root.ticks(1) == ["retry LAT-3 build"] and root.claims()[-1][3].endswith("previousHead"), f"lost prior work: {root.claims()}")
    require(git(world.home, clone, "rev-parse", accepted) == merged["head"],
            "the refused bundle replaced the accepted work")
    git(world.home, clone, "update-ref", "-d", accepted)  # the accepted commit is pinned by the record, not by the ref
    require(root.ticks(3) == ["advance LAT-3 build", "advance LAT-3 verify", "done LAT-3 merge"], f"not delivered: {root.claims()}")
    runs = results(root, "LAT-3")
    require([row.get("base") for stage, _, row in runs if stage == "build"][1:] == [two_head], f"wrong bases: {runs}")
    final = tip(world, folder, branch)
    require([row["output"]["head"] for stage, then, row in runs if (stage, then) == ("verify", "merge")] == [final]
            and all(in_history(clone, controller, final, sha) for sha in (old, merged["head"], two_head)), "unverified or missing work")
    require(git(world.home, folder, "show", f"{branch}:contract.txt") == "one" and not ran.exists(), "the builder's resolution was lost")
    print("PASS a stale child is merged with a sibling's delivery by the controller, with no session and no command of the folder's, a failure of git is retried as one, and a conflict that lands during its check goes "
          "to the builder, who is refused missing and foreign bases; the freshly checked combined commit is delivered")


def prove_moved(scratch):
    """A sibling delivered after a part passed its check and before its merge: the part goes back to verify, and what lands is the checked merge of both."""
    first, check = block("contract.txt")
    world, root, folder, branch = split_case(scratch, "moved", two(PLAN), first, check, check)
    require(root.ticks(2) == ["advance LAT-3 build", "advance LAT-3 verify"], f"not checked: {root.claims()}")
    sibling = delivered(world, root, folder, branch, "a sibling")
    require(root.ticks(4) == ["advance LAT-3 merge", "advance LAT-3 verify", "advance LAT-3 verify", "done LAT-3 merge"], f"not delivered: {root.claims()}")
    runs = results(root, "LAT-3")
    require([(stage, then) for stage, then, _ in runs if stage != "plan"] == [("build", "verify"), ("verify", "merge"), ("merge", "verify"), ("verify", "verify"),
                                                                               ("verify", "merge"), ("merge", None)], f"wrong route: {runs}")
    final = tip(world, folder, branch)
    require(runs[-2][2]["output"]["head"] == final and in_history(clone_of(root), controller_of(world, root), final, sibling), "what landed was not checked, or lost the sibling")
    require(Path(f"{world.claude}.taken").read_text() == "3", "a builder ran")
    print("PASS a part whose branch moved between its check and its merge is merged and checked again, with no builder")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-refresh-") as scratch:
        prove_refresh(Path(scratch).resolve() / "proof")
        prove_moved(Path(scratch).resolve() / "moved")
