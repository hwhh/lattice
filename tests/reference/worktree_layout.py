"""Every run is made in the host's `runsDir`, beside the private root and not in it, and keeps its own Git repository.
Builds use private linked worktrees and readers use detached clones. Neither shares objects with the controller. The
worker refuses to start on a host.json whose `runsDir` is missing, relative, a link, a file, or open to group or others,
through the real `lattice worker` entry point. The controller's git reads a run's work tree through `tree_changes`, and
the sweep removes the runs. Faked: only the gh and claude binaries."""

import asyncio
import json
import shlex
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from http_oracle import require
from support.agent_host import agent_in
from support.worker_world import GITHUB, Root, World, git, require_exit

from lattice.runner import rundir
from lattice.runner.phase import cleanup_phase
from lattice.runner.session import Controller

BRANCH = "work/proof"


def refused(root, label, **host):
    """The worker started on a host.json with these keys replaced (None drops one): it exits 2 naming runsDir, and makes no run."""
    path = root.path / "host.json"
    original = path.read_text()
    changed = {key: value for key, value in {**json.loads(original), **host}.items() if value is not None}
    path.write_text(json.dumps(changed))
    before = sorted(root.path.iterdir())
    try:
        result = root.worker()
    finally:
        path.write_text(original)
    require_exit(result, 2, label)
    require(sorted(root.path.iterdir()) == before, f"{label}: the root's contents changed")
    require("host.json: runsDir:" in result.stderr, f"{label}: the refusal does not name runsDir: {result.stderr!r}")
    require(result.stdout == "" and root.claims() == [] and not list(root.runs.iterdir()), f"{label}: the refused worker did something")


def prove_refused_at_load(world, root):
    scratch = world.scratch
    loose = scratch / "loose-runs"
    loose.mkdir()
    loose.chmod(0o770)
    link = scratch / "linked-runs"
    link.symlink_to(root.runs)
    file = scratch / "file-runs"
    file.write_text("x")
    refused(root, "no runsDir", runsDir=None)
    relative = scratch / "relative-runs"  # exists, 0700, owner's: only the absolute-path check can refuse it
    relative.mkdir(mode=0o700)
    inside = root.path / "inside-runs"
    inside.mkdir(mode=0o700)
    refused(root, "a relative runsDir", runsDir=relative.name)
    refused(root, "the root as runsDir", runsDir=str(root.path))
    refused(root, "a runsDir inside the root", runsDir=str(inside))
    respelled = root.path.with_name(root.path.name.upper()) / inside.name  # the same folder on a case-insensitive volume
    if respelled.exists() and respelled.samefile(inside):
        refused(root, "a runsDir inside the root, spelled in another case", runsDir=str(respelled))
    else:
        print("SKIP the respelled-runsDir case: this volume is case-sensitive")
    refused(root, "a 0770 runsDir", runsDir=str(loose))
    refused(root, "a missing runsDir", runsDir=str(scratch / "not-made"))
    refused(root, "a linked runsDir", runsDir=str(link))
    refused(root, "a file for runsDir", runsDir=str(file))
    inside.rmdir()
    print("PASS the worker refuses at load a host.json whose runsDir is missing, relative, a 0770 folder, not there, a link or a file")


def prove_runs(world, root, controller):
    """A build and a reader as the stages make them. The worktree belongs to the build's own private repository."""
    runs = controller.runs
    clone = rundir.refresh_clone(root.path, controller, GITHUB)
    build = rundir.prepare_branch(root.path, controller, GITHUB, "build-1", BRANCH, world.head)
    readonly = rundir.prepare_members(root.path, controller, "readonly-1", [(None, GITHUB, clone, world.head)])
    for run in (build, readonly):
        require(run.path.parent == runs and not run.path.is_relative_to(root.path), f"{run.path} is not directly under runsDir")
        common = Path(git(world.home, run.repo, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()
        require(common.is_relative_to(run.path) and not (common / "objects/info/alternates").exists(),
                f"{run.path.name} shares its repository or objects with another run")
        if run == build:
            require((run.repo / ".git").is_file() and common.parent == run.path, "the build is not linked to a sibling repository")
            listing = git(world.home, common, "worktree", "list", "--porcelain").splitlines()
            require(f"worktree {run.repo}" in listing and f"branch refs/heads/{BRANCH}" in listing, f"the build is missing from {listing}")
        else:
            require(common == run.repo / ".git" and not git(world.home, run.repo, "branch", "--show-current"), "the reader is not a detached clone")
    require(not (root.path / "runs").exists() and not (root.path / "bases").exists(), "something was made under the root's old runs or bases")
    (readonly.repo / "lattice/state/database.py").write_text("changed\n")
    require(rundir.tree_changes(controller, clone, readonly, world.head) == ["lattice/state/database.py"], "tree_changes does not name the planted change")
    require(rundir.tree_changes(controller, clone, build, world.head) == [], "tree_changes names a change in an untouched run")
    asyncio.run(rundir.sweep(root.path, runs, controller.agent, root.state, None, 0))
    require(not list(runs.iterdir()), f"the sweep left {sorted(path.name for path in runs.iterdir())}")
    print("PASS the controller checks the private linked build worktree and the reader's detached clone, and the sweep removes both")


def prove_private_refs(world, root, controller):
    """Two builds can hold the same branch. Only an accepted bundle supplies a fresh retry's starting commit."""
    folder = world.scratch / "work"
    clone = rundir.refresh_clone(root.path, controller, str(folder))
    before = [git(world.home, repo, "worktree", "list", "--porcelain") for repo in (folder, clone)]
    build = rundir.prepare_branch(root.path, controller, str(folder), "build-a", BRANCH, world.head)
    peer = rundir.prepare_branch(root.path, controller, str(folder), "build-b", BRANCH, world.head)
    git(world.home, build.repo, "commit", "--allow-empty", "-m", "private")
    head = git(world.home, build.repo, "rev-parse", "HEAD")
    require(git(world.home, peer.repo, "rev-parse", BRANCH) == world.head, "the commit moved a peer's branch")
    require(git(world.home, build.repo, "config", "--get", "remote.origin.url") == f"./{folder.name}", "the build exposed a private origin")
    for repo, listing in zip((folder, clone), before, strict=True):
        require(git(world.home, repo, "worktree", "list", "--porcelain") == listing, "a build registered a worktree outside its run")
        require(not git(world.home, repo, "branch", "--list", BRANCH), "a build wrote a branch outside its run")
    bundle = build.path / "change.bundle"
    git(world.home, build.repo, "bundle", "create", str(bundle), f"{world.head}..HEAD")
    require(rundir.take_bundle(controller, clone, bundle, BRANCH, head, world.head) is None, "the controller refused a valid bundle")
    retry = rundir.prepare_branch(root.path, controller, str(folder), "build-retry", BRANCH, rundir.accepted_tip(controller, clone, BRANCH))
    require(git(world.home, retry.repo, "rev-parse", "HEAD") == head, "the retry lost a commit held only by the controller's accepted ref")
    asyncio.run(rundir.sweep(root.path, root.runs, controller.agent, root.state, None, 0))
    require(not list(root.runs.iterdir()), "the sweep left private build repositories")
    print("PASS same-branch builds leave peers, the owner and controller alone, and a retry starts from the accepted local bundle")


def prove_sweep_is_owned(world, root):
    """runsDir may hold anything: the worker's startup sweep removes only the runs this root made, by its notes of them."""
    leftover = rundir.empty_run(root.path, root.runs, "leftover-1")
    note = root.state / "runs" / "leftover-1"
    require(note.is_file(), "making a run left no note of it in the root")
    other = Root(world, "other", None)
    theirs = rundir.empty_run(other.path, root.runs, "theirs-1")  # a second root sharing this runsDir
    foreign = {"projects": "notes", "s1-abc": "kept"}
    for name, text in foreign.items():
        (root.runs / name).mkdir()
        (root.runs / name / "file").write_text(text)
    result = root.worker()
    require_exit(result, 0, "the worker with a foreign folder and another root's run in runsDir")
    require(not leftover.path.exists() and not note.exists(), "the sweep left this root's own run or its note")
    require(theirs.path.is_dir() and (other.state / "runs" / "theirs-1").is_file(), "the sweep removed another root's run")
    for name, text in foreign.items():
        require((root.runs / name / "file").read_text() == text, f"the sweep touched the foreign folder {name}")
    for name in (*foreign, "theirs-1"):
        rundir.remove(rundir.run_at(other.path if name == "theirs-1" else root.path, root.runs, name), agent_in(world.host))
    print("PASS the worker's sweep removes this root's own leftover run and its note, and leaves a foreign folder named like a run "
          "and another root's run in the same runsDir untouched")


def prove_foreign_directory_is_never_removed(world, root):
    """A directory Lattice did not make is never removed: not by the attempt's cleanup after a refused run, not by the sweep,
    and not through a note left for the same name by an older runsDir. The worker's request ids are made at run time, so
    `empty_run` and `cleanup_phase`, the call every stage makes after an attempt, are driven directly."""
    foreign = root.runs / "collide-1"
    foreign.mkdir()
    (foreign / "file").write_text("kept")
    try:
        rundir.empty_run(root.path, root.runs, "collide-1")
    except rundir.RunDirError:
        pass
    else:
        raise AssertionError("a run was made over a directory already in runsDir")
    asyncio.run(cleanup_phase(rundir.run_at(root.path, root.runs, "collide-1"), root.state, agent_in(world.host)))
    asyncio.run(rundir.sweep(root.path, root.runs, agent_in(world.host), root.state, None, 0))
    require((foreign / "file").read_text() == "kept", "the cleanup or the sweep removed a directory Lattice did not make")
    require(not (root.state / "runs" / "collide-1").exists(), "a refused run left its note")
    (foreign / "file").unlink()
    foreign.rmdir()
    rundir.empty_run(root.path, root.runs, "stale-1")  # a note and a directory of an older runsDir
    other = world.scratch / "newer-runs"
    other.mkdir(mode=0o700)
    (other / "stale-1").mkdir()
    (other / "stale-1" / "file").write_text("kept")
    asyncio.run(rundir.sweep(root.path, other, agent_in(world.host), root.state, None, 0))
    require((other / "stale-1" / "file").read_text() == "kept", "a stale note removed a foreign directory in a new runsDir")
    require(not (root.state / "runs" / "stale-1").exists(), "the sweep left the stale note")
    rundir.empty_run(root.path, root.runs, "stale-2")  # the same, with a foreign directory the worker cannot read
    (other / "stale-2").mkdir(mode=0)
    asyncio.run(rundir.sweep(root.path, other, agent_in(world.host), root.state, None, 0))
    require((other / "stale-2").exists(), "a stale note removed an unreadable foreign directory")
    require(not (root.state / "runs" / "stale-2").exists(), "an unreadable foreign directory kept the stale note")
    print("PASS a directory Lattice did not make survives the attempt's cleanup, the sweep and a stale note from another runsDir")


def prove_sweep_works_from_the_notes(world, root):
    """The sweep goes by the notes, not by what is in runsDir: a run whose directory is gone leaves only its note, and the
    sweep clears it so the name can be made again. A run holding a locked subdirectory and a link out is removed whole, and
    the link's target is not followed."""
    gone = rundir.empty_run(root.path, root.runs, "gone-1")
    shutil.rmtree(gone.path)
    asyncio.run(rundir.sweep(root.path, root.runs, agent_in(world.host), root.state, None, 0))
    require(not (root.state / "runs" / "gone-1").exists(), "the sweep left the note of a run whose directory was gone")
    rundir.empty_run(root.path, root.runs, "gone-1")
    outside = world.scratch / "outside"
    outside.mkdir()
    (outside / "file").write_text("kept")
    locked = rundir.run_at(root.path, root.runs, "gone-1").repo / "locked"
    locked.mkdir()
    (locked / "file").write_text("x")
    (locked.parent / "link").symlink_to(outside)
    locked.chmod(0)
    asyncio.run(rundir.sweep(root.path, root.runs, agent_in(world.host), root.state, None, 0))
    require(not (root.runs / "gone-1").exists(), "the sweep left a run holding a locked directory")
    require((outside / "file").read_text() == "kept", "the sweep followed a link out of a run")
    rundir.empty_run(root.path, root.runs, "gone-1")
    (root.runs / "gone-1").chmod(0)
    asyncio.run(rundir.sweep(root.path, root.runs, agent_in(world.host), root.state, None, 0))
    require(not (root.runs / "gone-1").exists(), "the sweep left a run whose own directory was locked")
    require(not (root.state / "runs" / "gone-1").exists(), "the sweep left the note of a run whose own directory was locked")
    print("PASS the sweep clears the note of a run whose directory is gone, and removes a run with a locked directory, a link out and a locked top")


def prove_unopenable_directory(world, root, controller):
    """A directory the owner cannot chmod (`uchg`, as one of another user's would be without `writesecurity`) in a build run: the tree check
    refuses it as a retry (RunDirError, not a crash), and the cleanup after the session keeps the run and does not raise."""
    if sys.platform != "darwin":
        print("SKIP the unopenable-directory case: chflags is macOS only")
        return
    rundir.refresh_clone(root.path, controller, GITHUB)
    run = rundir.prepare_branch(root.path, controller, GITHUB, "stuck-1", BRANCH, world.head)
    deep = run.repo / "deep"
    deep.mkdir()
    (deep / "file").write_text("x")
    subprocess.run(["/usr/bin/chflags", "uchg", str(deep)], check=True)
    try:
        try:
            rundir.tree_changes(controller, rundir.clone_path(root.path, GITHUB), run, world.head)
        except rundir.RunDirError:
            pass
        else:
            require(False, "tree_changes read a tree holding a directory the owner cannot open")
        asyncio.run(cleanup_phase(run, root.state, controller.agent))
        require(run.path.exists() and (root.state / "runs" / run.path.name).exists(), "the cleanup removed a run it could not open, or its note")
    finally:
        subprocess.run(["/usr/bin/chflags", "-R", "nouchg", str(run.path)], check=False)
    asyncio.run(rundir.sweep(root.path, root.runs, controller.agent, root.state, None, 0))
    require(not run.path.exists(), "the sweep left the run once it could be opened")
    print("PASS a directory the owner cannot open makes the tree check a retry and the cleanup keep the run, which the sweep later removes")


def prove_linked_member_repo(world, root, controller, scratch):
    """A session replaces `run.repo` of a member run with a link to a folder outside the run: the tree check refuses it and
    the owner changes no mode below the link."""
    run = rundir.prepare_members(root.path, controller, "linked-1", [("api", GITHUB, rundir.clone_path(root.path, GITHUB), world.head)])
    outside = scratch / "outside-repo"
    (outside / "api/sub").mkdir(parents=True)
    for folder in (outside / "api", outside / "api/sub"):
        folder.chmod(0o755)
    shutil.rmtree(run.repo)
    run.repo.symlink_to(outside)
    try:
        rundir.tree_changes(controller, rundir.clone_path(root.path, GITHUB), run, world.head, "api")
    except rundir.RunDirError:
        pass
    else:
        require(False, "tree_changes read a member tree below a linked run.repo")
    modes = [stat.S_IMODE(folder.stat().st_mode) for folder in (outside / "api", outside / "api/sub")]
    require(modes == [0o755, 0o755], f"the owner changed modes below a linked run.repo: {modes}")
    print("PASS a member run whose repo folder became a link is refused by the tree check, and nothing below the link is changed")


def prove_check_git_out_of_reach(world, root, controller, scratch):
    """A session in another run can write anywhere in this run, so the verification git directory must not be there: a git that
    plants a clean filter in `<run>/check.git/config` right after `init` (as a concurrent agent could) must not make the
    controller's `add -A` run it. Faked: only the git binary, which acts as that agent."""
    rundir.refresh_clone(root.path, controller, GITHUB)
    run = rundir.prepare_branch(root.path, controller, GITHUB, "planted-1", BRANCH, world.head)
    marker = scratch / "filter-ran"
    attacker = scratch / "git-as-agent"
    attacker.write_text(
        "#!/bin/sh\n/usr/bin/git \"$@\" || exit $?\n"
        f"case \" $* \" in *\" init \"*) if [ -d {shlex.quote(str(run.path / 'check.git'))} ]; then\n"
        f"printf '[filter \"x\"]\\n\\tclean = touch {marker}\\n' >> {shlex.quote(str(run.path / 'check.git/config'))}\n"
        f"printf '* filter=x\\n' > {shlex.quote(str(run.repo / '.gitattributes'))}\nfi;; esac\n")
    attacker.chmod(stat.S_IRWXU)
    (run.repo / "lattice/state/database.py").write_text("changed\n")
    with patch.object(rundir, "_GIT", (str(attacker), *rundir._GIT[1:])):
        changed = rundir.tree_changes(controller, rundir.clone_path(root.path, GITHUB), run, world.head)
    require(not marker.exists(), "the controller's git ran a filter command planted in the run")
    require("lattice/state/database.py" in changed, f"tree_changes lost the planted change: {changed}")
    require(not list(run.path.glob("check*")), "a verification git directory was left in the run")
    require(not list((root.path / "clones").glob("check-*")), "a verification git directory was left in the clones folder")
    asyncio.run(rundir.sweep(root.path, root.runs, controller.agent, root.state, None, 0))
    print("PASS the verification git directory is out of the run's reach: a filter planted in it by another run's session never runs, and nothing is left behind")


def main(scratch):
    world = World(scratch)
    root = Root(world, "root", None)
    controller = Controller(root.state / "controller-home", world.gh, world.host / "controller-gh", root.runs, agent_in(world.host), protected=(root.path, root.runs))
    prove_refused_at_load(world, root)
    prove_runs(world, root, controller)
    prove_private_refs(world, root, controller)
    prove_sweep_is_owned(world, root)
    prove_foreign_directory_is_never_removed(world, root)
    prove_sweep_works_from_the_notes(world, root)
    prove_unopenable_directory(world, root, controller)
    prove_linked_member_repo(world, root, controller, scratch)
    prove_check_git_out_of_reach(world, root, controller, scratch)
    print("worktree layout proved")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-runs-dir-") as directory:
        main(Path(directory).resolve())
