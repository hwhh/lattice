"""Prove that an eval ask runs on a local fixture folder with no GitHub, through the installed command and the real worker with only the model CLI
faked: the ask is run and scored, `eval reset` puts the folder back to its tag, the same ask runs again from the same start, and `eval compare` reads
the new record beside one of the old shape. A folder that is not marked, or holds anything Lattice did not make, is refused and not moved. `gh` fails
the proof if it is ever called, and GitHub itself is gone."""

import json
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory

from folder_delivery import BUILD, CHECK, SCOPED, as_left, results, sessions
from folder_projects import repository, session_world
from http_oracle import require
from support import stand_in_sandbox_exec
from support.worker_world import Root, git, project_file, require_exit

from lattice.eval.record import latest_record, read_record, write_record
from lattice.worker.control import locked_state

CHECKED = {**CHECK, "output": {**CHECK["output"], "summary": "**I checked it.**"}}
ASK = {"id": "add-change", "kind": "change", "repo": "lattice", "text": "Add the change file", "acceptance": "test -f change.txt"}


def refs(world, folder):
    return git(world.home, folder, "for-each-ref", "--format=%(refname) %(objectname)")


def fixture(scratch):
    """A world with no GitHub and a `gh` that fails on any call, whose project `lattice` is a marked fixture folder tagged `eval-base`, with one ask."""
    world = session_world(scratch)
    shutil.rmtree(world.scratch / "github")
    world.gh.write_text(f'#!/bin/sh\necho "$@" >> {world.gh_calls}\nexit 1\n')
    root = Root(world, "root", kind=None)
    folder = repository(world, "fixture")
    (folder / "README.txt").write_text("fixture\n")
    git(world.home, folder, "add", ".")
    git(world.home, folder, "commit", "-q", "-m", "start")
    git(world.home, folder, "tag", "eval-base")
    marked(root, folder)
    sandbox = world.host / "sandbox-exec"
    sandbox.write_text(f"#!{sys.executable}\n{Path(stand_in_sandbox_exec.__file__).read_text()}")
    sandbox.chmod(0o700)
    host = json.loads((root.path / "host.json").read_text())
    (root.path / "host.json").write_text(json.dumps({**host, "sandboxExecBin": str(sandbox)}))
    (root.path / "eval/asks").mkdir(parents=True)
    (root.path / "eval/asks/add-change.json").write_text(json.dumps(ASK))
    (root.path / "eval/asks/add-change.json").chmod(0o600)
    return world, root, folder


def marked(root, folder, **member):
    (root.path / "repos/lattice.json").write_text(json.dumps(project_file({"local": str(folder), "evalFixture": True, **member})))


def ran(world, root):
    """One `eval` run, whose newest record is returned with the commit its ask was built on."""
    sessions(world, SCOPED, BUILD, CHECKED)
    result = root.run("eval", timeout=300)
    require_exit(result, 0, "eval")
    require("add-change change LAT-" in result.stdout and ": pass" in result.stdout, f"eval printed {result.stdout!r}")
    path, record = latest_record(root.path)
    (row,) = record["asks"]
    base = next(result["base"] for stage, following, result in results(root, row["issue"]) if (stage, following) == ("build", "verify"))
    return path, record, row, base


def prove_unsafe_leftovers(world, root, folder):
    """Two delivered ask branches, one checked out in a work tree: the reset is refused naming it and deletes neither."""
    (clone,) = (root.path / "clones").glob("local-*")
    (first,) = git(world.home, folder, "branch", "--list", "lattice/*", "--format=%(refname:short)").split()
    head = git(world.home, folder, "rev-parse", first)
    git(world.home, folder, "branch", "lattice/a", head)
    git(world.home, world.scratch, f"--git-dir={clone}", "update-ref", "refs/lattice-delivered/lattice/a", head)
    git(world.home, folder, "tag", "keep", head)
    git(world.home, folder, "symbolic-ref", "refs/heads/lattice/a", "refs/tags/keep")
    require_exit(root.run("eval", "reset", "--repo", "lattice"), 2, "symbolic ask branch")
    require(git(world.home, folder, "rev-parse", "refs/tags/keep") == head, "reset followed a symbolic ref")
    git(world.home, folder, "update-ref", "--no-deref", "refs/heads/lattice/a", head)
    git(world.home, folder, "tag", "-d", "keep")
    work = world.scratch / "work-tree"
    git(world.home, folder, "worktree", "add", "-q", str(work), first)
    before = refs(world, folder), as_left(folder, "none")
    result = root.run("eval", "reset", "--repo", "lattice")
    require(result.returncode == 2 and "checked out" in result.stderr and (refs(world, folder), as_left(folder, "none")) == before,
            f"a work tree's branch: reset gave {result.returncode} {result.stderr!r}, or moved something")
    git(world.home, folder, "worktree", "remove", "--force", str(work))


def prove_runs(scratch):
    world, root, folder = fixture(scratch)
    start, tag = refs(world, folder), git(world.home, folder, "rev-parse", "eval-base")
    first_path, first, row, base = ran(world, root)
    require(row["fixtureCommit"] == base == tag and row["delivered"] is True and "contract" not in row, f"the first run recorded {row}, built on {base}")
    require(git(world.home, folder, "rev-parse", "eval-base") == tag and git(world.home, folder, "tag", "--list") == "eval-base", "the tag moved")
    gate = root.run("gate", "any-repo")
    require(gate.returncode == 3 and "1 of 2 distinct repos qualify (lattice)" in gate.stdout, f"the any-repo gate said {gate.returncode} {gate.stdout!r}")
    left = git(world.home, folder, "branch", "--list", "lattice/*")
    require(left and refs(world, folder) != start, f"the ask left no branch: {left!r}")
    stuck = root.run("eval", "check", "--repo", "lattice")
    require_exit(stuck, 2, "check beside an ask branch")
    require("is left over" in stuck.stderr, f"check said {stuck.stderr!r}")
    prove_unsafe_leftovers(world, root, folder)
    ran_hook = world.scratch / "hook-ran"  # a hook the folder's own config names runs on a ref change, whatever core.hooksPath says
    for key, value in (("event", "reference-transaction"), ("command", f"touch {ran_hook}")):
        git(world.home, folder, "config", f"hook.mine.{key}", value)
    reset = root.run("eval", "reset", "--repo", "lattice")
    git(world.home, folder, "config", "--remove-section", "hook.mine")
    require_exit(reset, 0, "reset")
    require(not ran_hook.exists(), "a hook named in the fixture's config ran")
    require(reset.stdout == "lattice is at the tag\n" and refs(world, folder) == start and not git(world.home, folder, "status", "--porcelain"),
            f"reset left {reset.stdout!r} {refs(world, folder)!r}")
    require_exit(root.run("eval", "check", "--repo", "lattice"), 0, "check after reset")
    _, second, row2, base2 = ran(world, root)
    require(base2 == base and row2["fixtureCommit"] == tag and row2["verdict"] == "pass", f"the second run started from {base2}: {row2}")
    old = {**json.loads(json.dumps(first)), "started": "20260101T000000.000000Z"}  # as an eval run before the folders recorded it
    (old_row,) = old["asks"]
    old_row.update(contract={"github": "owner/fixture", "baseBranch": "main", "gateCheck": "ci", "reviewerCheck": "review"}, merged=True)
    del old_row["delivered"]
    write_record(root.path, old)
    compared = root.run("eval", "compare", old["started"], second["started"])
    require_exit(compared, 0, "compare an old record beside a new one")
    require("passed: 1/1 -> 1/1" in compared.stdout and "add-change: pass -> pass" in compared.stdout, f"compare said {compared.stdout!r}")
    for key, other in (("kind", "question"), ("planted", True), ("repo", "other")):  # an unlike ask is not the same measure
        kept, old_row[key] = old_row[key], other
        write_record(root.path, old)
        unlike = root.run("eval", "compare", old["started"], second["started"])
        require(unlike.returncode == 2 and "ask context differs" in unlike.stderr, f"compare of another {key} said {unlike.returncode} {unlike.stderr!r}")
        old_row[key] = kept
    old_row["fixtureCommit"] = "d" * 40  # the old fixture was another commit: the two are not the same measure
    write_record(root.path, old)
    unlike = root.run("eval", "compare", old["started"], second["started"])
    require_exit(unlike, 2, "compare of unlike fixtures")
    require("fixture commits differ" in unlike.stderr and not unlike.stdout, f"compare said {unlike.stdout!r} {unlike.stderr!r}")
    require(read_record(first_path) == first, "a comparison changed a record")
    prove_undelivered(world, root, folder, second)
    return world, root, folder


def prove_undelivered(world, root, folder, second):
    """A change ask whose branch cannot be made is `no evidence` and its acceptance never runs; the Any repo gate counts a branch delivered,
    not a pass, so a second repo's pass that was not delivered leaves it short."""
    git_dir = folder / ".git"
    drop = f"for b in $(git --git-dir={git_dir} for-each-ref --format='%(refname)' refs/heads/lattice/); do git --git-dir={git_dir} update-ref -d $b; done"
    sessions(world, SCOPED, BUILD, {**CHECKED, "commands": [*CHECKED["commands"], drop, f"git --git-dir={git_dir} update-ref refs/heads/lattice eval-base"]})
    result = root.run("eval", timeout=300)
    require_exit(result, 0, "eval of an ask whose branch cannot be made")
    git(world.home, folder, "update-ref", "-d", "refs/heads/lattice")
    path, record = latest_record(root.path)
    (row,) = record["asks"]
    require("no evidence (parked " in result.stdout and row["delivered"] is False, f"eval printed {result.stdout!r}, recorded {row}")
    other = world.scratch / "other"
    other.mkdir()
    (root.path / "repos/other.json").write_text(json.dumps(project_file({"local": str(other)}, key="OTH", name="other")))
    (root.path / "repos/other.json").chmod(0o600)
    rows = [second["asks"][0], {**second["asks"][0], "id": "b", "repo": "other", "delivered": False}]
    rows.append({**rows[0], "id": "alias", "repo": "other"})
    write_record(root.path, {**second, "started": "20990101T000000.000000Z", "asks": rows})
    gate = root.run("gate", "any-repo")
    require(gate.returncode == 3 and "1 of 2 distinct repos qualify (lattice)" in gate.stdout, f"the any-repo gate said {gate.returncode} {gate.stdout!r}")


def prove_refusals(world, root, folder):
    """Each folder Lattice may not move is refused by name, and its refs, HEAD, index and files are as they were."""
    plain = world.scratch / "plain"
    plain.mkdir()
    git(world.home, folder, "config", "status.showUntrackedFiles", "no")
    cases = (
        ("unmarked", lambda: marked(root, folder, evalFixture=False), "not marked evalFixture", None),
        ("dirty", lambda: (folder / "README.txt").write_text("changed\n"), "uncommitted or untracked", lambda: git(world.home, folder, "checkout", "README.txt")),
        ("untracked", lambda: (folder / "new.txt").write_text("new\n"), "uncommitted or untracked", lambda: (folder / "new.txt").unlink()),
        ("branch", lambda: git(world.home, folder, "branch", "mine"), "branch mine was not made by Lattice", lambda: git(world.home, folder, "branch", "-D", "mine")),
        ("lookalike", lambda: git(world.home, folder, "branch", "lattice/mine"), "branch lattice/mine was not made",
         lambda: git(world.home, folder, "branch", "-D", "lattice/mine")),
        ("commit", lambda: git(world.home, folder, "commit", "-q", "--allow-empty", "-m", "mine"), "not at the tag", lambda: git(world.home, folder, "reset", "-q", "--hard", "eval-base")),
        ("no tag", lambda: git(world.home, folder, "tag", "-d", "eval-base"), "no tag eval-base", lambda: git(world.home, folder, "tag", "eval-base")),
        ("remote", lambda: git(world.home, folder, "remote", "add", "origin", "https://github.com/example-owner/x.git"), "has the remote origin",
         lambda: git(world.home, folder, "remote", "remove", "origin")),
        ("detached", lambda: git(world.home, folder, "checkout", "-q", "--detach"), "has no branch checked out", lambda: git(world.home, folder, "checkout", "-q", "main")),
        ("not git", lambda: marked(root, plain), "is not a git folder", None),
    )
    for name, make, named, undo in cases:
        make()
        before = refs(world, folder), as_left(folder, "none")
        result = root.run("eval", "reset", "--repo", "lattice")
        require(result.returncode == 2 and named in result.stderr and not result.stdout, f"{name}: reset gave {result.returncode} {result.stdout!r} {result.stderr!r}")
        require((refs(world, folder), as_left(folder, "none")) == before, f"{name}: the folder moved")
        marked(root, folder)
        undo and undo()
    with locked_state(root.path, 0):  # a worker or an eval is running
        busy = root.run("eval", "reset", "--repo", "lattice")
    require(busy.returncode == 2 and "Traceback" not in busy.stderr, f"reset beside a held slot gave {busy.returncode} {busy.stderr!r}")
    require_exit(root.run("eval", "reset", "--repo", "lattice"), 0, "reset of the restored fixture")
    require(not world.gh_calls.exists(), "gh was called")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-eval-fixture-") as scratch:
        prove_refusals(*prove_runs(Path(scratch).resolve() / "a"))
    print("PASS an eval ask runs on a fixture folder with no GitHub and no gh call, is scored, the folder is reset to its tag and the ask runs again from the same start; "
          "compare reads the new record beside an old one and refuses unlike fixtures; unmarked, dirty, foreign-branch, moved, untagged, remote and non-git folders are refused unmoved")
