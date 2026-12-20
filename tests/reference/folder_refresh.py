"""A split ask's branch advances before a child's check, then again while the checker asks for help."""

from pathlib import Path
from tempfile import TemporaryDirectory

from folder_delivery import AUTHOR, answer, controller_of, require_parked_last, require_words, results, split_case, tip
from folder_projects import commit, held, started
from http_oracle import require
from parent_verify import block
from support.published import PLAN, two
from support.worker_world import git
from worker_build import BASE, BUNDLE, OPENED, clone_of
from worker_scope import SCOPE_MODEL
from worker_verify import report

from lattice.runner.askbranch import deliver
from lattice.runner.rundir import in_history


def prove_refresh(scratch):
    first, check = block("contract.txt")
    rebuild = {"commands": [*AUTHOR, *BUNDLE], "output": OPENED}
    blocked = {"model": SCOPE_MODEL, "commands": ["test -f contract.txt"], "hold": True, "output": report("blocked")}
    lost = {"commands": [*AUTHOR, f"git checkout --detach {BASE}", "git commit --allow-empty -m replacement", *BUNDLE], "output": OPENED}
    resume = {"commands": ["git checkout work/lat-3", *BUNDLE], "output": OPENED}
    world, root, folder, branch = split_case(scratch, "refresh", two(PLAN), first, {**rebuild, "model": SCOPE_MODEL}, blocked, lost, resume, check)
    controller = controller_of(world, root)

    def advance(text):
        head = commit(world, folder, text).partition("@")[2]
        found = deliver(root.path, controller, str(folder), branch, head)
        require(found.tip == found.ours == head, f"delivery failed: {found}")
        return head

    require(root.ticks(1) == ["advance LAT-3 build"], f"not built: {root.claims()}")
    old = results(root, "LAT-3")[-1][2]["head"]
    one = advance("first delivery")
    require(root.ticks(1) == ["advance LAT-3 verify"] and results(root, "LAT-3")[-1][:2] == ("verify", "build"),
            f"checked a stale build: {root.claims()}")
    require(Path(f"{world.claude}.taken").read_text() == "1", "launched a session before integrating")

    git(world.home, clone_of(root), "update-ref", "-d", "refs/lattice/work/lat-3")
    worker = started(root, "--repo", "lattice", "--until-idle")
    try:
        held(worker, Path(f"{world.claude}.held-2-0"))
        two_head = advance("second delivery")
        Path(f"{world.claude}.release-2-0").touch()
        lines = [worker.stdout.readline().strip() for _ in range(2)]
        require(lines == ["advance LAT-3 build", "advance LAT-3 verify"], f"{lines}: {root.claims()}")
    finally:
        worker.terminate()
        worker.wait(timeout=10)
    # A deleted or owner-moved branch between the handoff and build cannot supply a new base.
    for change in (("branch", "-D", branch), ("branch", branch, "HEAD~1")):
        git(world.home, folder, *change)
        require_words(root.worker(), "park LAT-3 build", "idle")
        require_parked_last(root, "LAT-3", two_head)
        answer(root, "LAT-3")
    git(world.home, folder, "branch", "-f", branch, two_head)
    require(root.ticks(1) == ["retry LAT-3 build"] and root.claims()[-1][3].endswith("previousHead"), f"lost prior work: {root.claims()}")
    require(git(world.home, clone_of(root), "rev-parse", "refs/lattice/work/lat-3") == results(root, "LAT-3")[-1][2]["head"],
            "the refused bundle replaced the accepted work")
    require(root.ticks(3) == ["advance LAT-3 build", "advance LAT-3 verify", "done LAT-3 merge"], f"not delivered: {root.claims()}")
    runs = results(root, "LAT-3")
    require([row.get("base") for stage, _, row in runs if stage == "build"][1:] == [one, two_head], f"wrong bases: {runs}")
    final = tip(world, folder, branch)
    require([row["output"]["head"] for stage, then, row in runs if (stage, then) == ("verify", "merge")] == [final]
            and all(in_history(clone_of(root), controller, final, sha) for sha in (old, one, two_head)), "unverified or missing work")
    print("PASS stale child rebuilds before verification and again before consulting, refuses missing and foreign bases and delivers the freshly checked combined commit")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-refresh-") as scratch:
        prove_refresh(Path(scratch).resolve() / "proof")
