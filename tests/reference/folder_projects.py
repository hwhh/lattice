"""Prove that a local folder is served by its path alone and that a lost folder harms only its own asks, through the real worker and API
with the stand-in model CLI. Every folder here is named `app`, so their clones are also told apart by path."""

import json
from pathlib import Path
from resource import RLIM_INFINITY, RLIMIT_NPROC, getrlimit, setrlimit
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from http_oracle import OracleFailure, require
from project_files import write
from support import stand_in_session
from support.agent_host import agent_in
from support.api_server import api_start, available_port, get, serve
from support.worker_world import Root, World, git, require_exit
from worker_scope import query
from worker_verify import completed
from worker_verify_ci_wait import local_case

from lattice.cli.host import load_repo
from lattice.gate.local import LocalMergeStage
from lattice.runner.rundir import ControllerGitError
from lattice.runner.session import Controller
from lattice.worker.journal import update
from lattice.worker.oracle import ORACLE_TOOLS
from lattice.worker.project import load_projects

ALIVE = "lattice/state/database.py:15"


def session_world(scratch):
    scratch.mkdir()
    world = World(scratch)
    world.claude.write_text(f"#!{sys.executable}\n{Path(stand_in_session.__file__).read_text()}")
    return world


def script(world, *entries):
    """The sessions to come, each `(question, evidence, more)`: taken by its question, and answered with that citation, which the worker
    checks against the commit it gave the session."""
    sessions = [{"model": "claude-sonnet-5-5", "tools": list(ORACLE_TOOLS), "match": question, "output": {
        "verdict": "answered", "answers": [{"index": 0, "answer": "As cited.", "evidence": [evidence]}], "findings": []}, **more}
        for question, evidence, more in entries]
    for taken in world.host.glob("claude.taken-*"):
        taken.unlink()
    Path(f"{world.claude}.json").write_text(json.dumps({"sessions": sessions}))


def commit(world, folder, text):
    """Commit `text` as note.txt; the citation of it."""
    (folder / "note.txt").write_text(f"{text}\n")
    git(world.home, folder, "add", ".")
    git(world.home, folder, "commit", "-q", "-m", text)
    return f"app/note.txt:1@{git(world.home, folder, 'rev-parse', 'HEAD')}"


def repository(world, name):
    folder = world.scratch / name / "app"
    folder.mkdir(parents=True)
    git(world.home, folder, "init", "-q", "-b", "main")
    return folder


def opened(root, name, folder, **fields):
    """A project of one local member, initialised."""
    write(root, name, {"project": name.upper(), "branchPrefix": "lattice", "members": {"app": {"local": str(folder), **fields}}})
    result = root.run("init", "--repo", name)
    require_exit(result, 0, f"init {name}")
    return result.stdout


def ask(root, name):
    question = f"What does {name} say?"
    result = root.run("question", "--repo", name, question)
    require_exit(result, 0, f"question to {name}")
    return question, result.stdout.strip()


def held(worker, path):
    until = monotonic() + 60
    while not path.exists():
        require(worker.poll() is None and monotonic() < until, f"no session reached {path.name}: exit {worker.poll()}")
        sleep(0.05)


def started(root, *argv):
    return subprocess.Popen(root.command("worker", *argv), cwd=root.world.scratch, env=root.env(), stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def readable(world):
    """Each shape of folder whose checked-out commit an ask reads: its name, the folder and the citation of that commit."""
    for name in ("nohead", "plain", "foreign", "detached", "linked", "moving", "based"):
        folder = repository(world, name)
        cited = commit(world, folder, name)
        if name in ("foreign", "nohead"):
            host = "gitlab.example" if name == "foreign" else "github.com"
            git(world.home, folder, "remote", "add", "origin", f"https://{host}/example-owner/{name}.git")
        if name == "detached":  # on a commit no branch holds
            git(world.home, folder, "checkout", "-q", "--detach")
            cited = commit(world, folder, "detached on")
        if name == "linked":
            tree = world.scratch / "linked-tree/app"
            git(world.home, folder, "worktree", "add", "-q", "-b", "side", str(tree))
            folder, cited = tree, commit(world, tree, "linked side")
        if name == "based":  # a ref the work does not need names nothing
            (folder / ".git/refs/remotes/origin").mkdir(parents=True)
            (folder / ".git/refs/remotes/origin/gone").write_text(f"{'1' * 40}\n")
        if name == "moving":  # git cannot link its objects, as when one goes while it does, and can read them
            (folder / ".git/objects/gone").symlink_to("nowhere")
        yield name, folder, cited


def unreadable(world):
    """Each folder git cannot give a commit of, with what its park says."""
    broken, damaged, empty = (repository(world, name) for name in ("broken", "damaged", "empty"))
    commit(world, broken, "broken")
    broken = broken.parent.rename(world.scratch / "No space left on device") / "app"  # its name is not git's reason
    (broken / ".git/HEAD").write_text("junk\n")
    commit(world, damaged, "damaged")
    (damaged / ".git/refs/heads/main").write_text("junk\n")  # a fetch takes this one for a repository with no commit
    aged = repository(world, "aged")  # git 2.56 refuses it at the fetch; an older one takes it whole, and the history in the brief reads that commit
    commit(world, aged, "first")
    first = git(world.home, aged, "rev-parse", "HEAD")
    for text in ("second", "third", "fourth"):
        commit(world, aged, text)
    hollow = repository(world, "hollow")
    commit(world, hollow, "hollow")
    for folder, name in ((aged, first), (hollow, git(world.home, hollow, "rev-parse", "HEAD^{tree}"))):
        blank = folder / ".git/objects" / name[:2] / name[2:]
        blank.chmod(0o600)
        blank.write_bytes(b"")
    lazy = repository(world, "lazy")  # its config names a command as the remote its missing commit would come from
    commit(world, lazy, "lazy")
    script = world.scratch / "lazy/fetch.sh"
    script.write_text(f"#!/bin/sh\ntouch '{world.scratch / 'lazy/ran'}'\n")
    script.chmod(0o755)
    for name, value in (("core.repositoryFormatVersion", "1"), ("extensions.partialClone", "origin"), ("remote.origin.promisor", "true"),
                        ("remote.origin.url", f"ext::{script}"), ("protocol.ext.allow", "always")):
        git(world.home, lazy, "config", name, value)
    (lazy / ".git/refs/heads/gone").write_text(f"{'1' * 40}\n")
    garbled = repository(world, "garbled")
    commit(world, garbled, "garbled")
    (garbled / ".git/refs/heads/other").write_text("junk\n")
    whole = repository(world, "whole")
    for text in ("first", "second"):
        commit(world, whole, text)
    git(world.home, whole, "config", "uploadpack.allowFilter", "true")
    partial = world.scratch / "partial/app"  # left its old files behind
    git(world.home, world.scratch, "clone", "-q", "--filter=blob:none", f"file://{whole}", str(partial))
    return (("partial", partial, "could not fetch"), ("broken", broken, "not a git repository"), ("damaged", damaged, "bad object"), ("empty", empty, "nothing is committed there yet"),
            ("lazy", lazy, "bad object"), ("garbled", garbled, "not our ref"), ("hollow", hollow, "is empty"), ("aged", aged, "error: object file"))


def interrupted_paths_project(world, root):
    """A project whose `paths` clone is deleted after its worker was killed in a session: the folder and the run's issue."""
    folder = world.scratch / "lost/app"
    git(world.home, world.scratch, "clone", "--bare", str(world.origin), str(world.scratch / "github/example-owner/lost.git"))
    git(world.home, world.scratch, "clone", "-q", str(world.origin), str(folder))
    git(world.home, folder, "config", "remote.origin.url", "https://github.com/example-owner/lost.git")
    write(root, "lost", {"project": "LOST", "branchPrefix": "lattice", "paths": [str(folder)]})
    require_exit(root.run("init", "--repo", "lost"), 0, "init lost")
    question, issue = ask(root, "lost")
    script(world, (question, "none", {"hold": True}))
    worker = started(root, "--repo", "lost", "--until-idle")
    try:
        held(worker, Path(f"{world.claude}.held-0-0"))
    finally:
        worker.kill()
        worker.communicate()
    Path(f"{world.claude}.held-0-0").unlink()
    require("token" in root.journal()["run"], "the killed worker left no claimed run")
    shutil.rmtree(folder)
    return folder, issue


def require_parked(root, issue, *named):
    ((code, result),) = query(root, "SELECT c.code, c.result FROM claims c JOIN issues i ON i.id = c.issue_id JOIN projects p ON p.id = i.project_id "
                                    f"WHERE p.key || '-' || i.number = '{issue}' AND c.kind = 'owner'")
    asked = json.loads(result)["questions"][0]["q"]
    require(code == "blocked" and all(text in asked for text in named), f"{issue} parked {code}: {asked!r}, without {named}")


def worker_losing(root, folder):
    """What a worker over every project said, with `folder` deleted while it held its first session."""
    worker = started(root, "--until-idle")
    try:
        held(worker, Path(f"{root.world.claude}.held-0-0"))
        shutil.rmtree(folder)
        Path(f"{root.world.claude}.release-0-0").touch()
        out, err = worker.communicate(timeout=120)
    finally:
        worker.kill()
        worker.wait()
    require(worker.returncode == 0 and "Traceback" not in err, f"the worker exited {worker.returncode}: {out} {err}")
    return out.splitlines(), err


def prove_lost_folders(scratch):
    """One worker over every shape: it starts paused, so its probe must pass over the folders, and it is told to recover a lost project's run."""
    world = session_world(scratch)
    root = Root(world, "root", kind=None)
    lost, interrupted = interrupted_paths_project(world, root)
    shapes = list(readable(world))
    for name, folder, _ in shapes:
        based = name == "based"
        said = opened(root, name, folder, **({"baseBranch": "main"} if based else {}))
        require(said == f"app  {folder}  {'main' if based else 'HEAD'}  can deliver: no (missing {'' if based else 'baseBranch, '}installCmd, gateCmd, pathPrepend)\n", f"init said {said!r}")
    bad = {name: (folder, why) for name, folder, why in unreadable(world)}
    vanished = repository(world, "vanished")
    commit(world, vanished, "vanished")
    for name, folder in [*((name, folder) for name, (folder, _) in bad.items()), ("vanished", vanished)]:
        opened(root, name, folder, **({"baseBranch": "main"} if name == "garbled" else {}))  # with one, the clone is the first to read the folder
    # An earlier build's clone of another folder named app.
    foreign = repository(world, "elsewhere")
    commit(world, foreign, "elsewhere")
    old = root.path / "clones/local-app"
    git(world.home, world.scratch, "clone", "-q", "--bare", str(foreign), str(old))

    alive, alive_issue = ask(root, "lattice")
    asked = {name: ask(root, name) for name, *_ in shapes}
    parked = [(ask(root, name)[1], str(folder), why) for name, (folder, why) in bad.items()]
    parked += [(ask(root, "vanished")[1], str(vanished), "not a git repository") for _ in range(3)]
    # The first shape's session is held: by then every project is loaded, and no ask of the folder that goes meanwhile is claimed.
    script(world, *((asked[name][0], cited, {"hold": name == shapes[0][0]}) for name, _, cited in shapes), (alive, f"{ALIVE}@{world.head}", {}))
    update(root.state / "journal.json", paused=True, pauseReason="infra-streak", infraStreak=3)
    lines, err = worker_losing(root, vanished)
    require(lines[0] == f"recovered {interrupted} answer" and "resumed" in lines, f"no recovery, or the probe did not heal the pause: {lines}")
    done = {alive_issue, *(issue for _, issue in asked.values())}
    require({line for line in lines if line.startswith("done ")} == {f"done {issue} answer" for issue in done}, f"not every healthy ask was answered: {lines} {root.claims()}")
    require(not any(line.startswith("retry ") for line in lines) and not root.journal().get("paused") and not root.journal().get("infraStreak"),
            f"a folder struck the worker: {lines} {root.journal()}")
    for issue, *named in parked:
        require_parked(root, issue, *named)
    require_parked(root, interrupted, "paths.0: no work tree", str(lost))
    require("project lost: paths.0" in err, f"the lost folder was not said at the start: {err!r}")
    require(git(world.home, old, "config", "--get", "remote.origin.url") == str(foreign), "another folder's old clone was taken")
    require(not (world.scratch / "lazy/ran").exists(), "reading a folder ran the command its config names")
    root.require_clean("lost folders")

    prove_after_loss(world, root, *shapes[0][:2])
    print("PASS a folder given by its path alone is answered from its checked-out commit (no remote, a foreign one, no origin/HEAD, detached, "
          "linked, after a switch, with objects that cannot be linked); a deleted, broken, damaged or empty one parks its own asks with the reason, with no strike or pause, "
          "while the rest are answered, a stale run is recovered, the pause probe heals and the API starts")


def prove_after_loss(world, root, name, folder):
    """The owner switches branch: the next ask reads the new commit. The lost project is refused by name, and the API starts."""
    git(world.home, folder, "checkout", "-q", "-b", "next")
    cited = commit(world, folder, "switched")
    question, issue = ask(root, name)
    script(world, (question, cited, {}))
    result = root.run("worker", "--repo", name, "--until-idle")
    require(result.stdout == f"done {issue} answer\nidle\n", f"after the switch: {result.stdout!r} {result.stderr!r}")
    result = root.run("init", "--repo", "lost")
    require_exit(result, 2, "init of the lost project")
    require("lost.json" in result.stderr and "paths.0" in result.stderr, f"init said {result.stderr!r}")
    port = available_port()
    command, env, owner, session = api_start(root, world.scratch, port)
    with serve(command, world.scratch, env, port, [session]):
        repos = {project["repo"] for project in get(port, owner, "/api/projects")["projects"]}
    require({"lost", "vanished", "plain"} <= repos, f"the API named {repos}")


def require_git_blamed(root):
    """With no process left to start, the check before a merge says git could not run, and nothing of the folder."""
    controller = Controller(root.state / "controller-home", root.world.gh, root.world.host / "controller-gh", root.runs, agent_in(root.world.host))
    stage = LocalMergeStage(root.path, controller, load_repo(root.path, "lattice"), "", ())
    soft, hard = getrlimit(RLIMIT_NPROC)
    setrlimit(RLIMIT_NPROC, (0, hard))
    try:
        stage.check()
    except ControllerGitError as error:
        require("could not run: helper spawn failed" in str(error), str(error))
    else:
        raise OracleFailure("the check passed with no process to start")
    finally:
        _, hard = getrlimit(RLIMIT_NPROC)  # macOS lowers it to its own most as one is set
        setrlimit(RLIMIT_NPROC, (min(soft, hard), hard) if hard != RLIM_INFINITY else (soft, hard))


def prove_gated_folder(scratch):
    """A change built under an earlier build's clone name goes on through verify and merge; a folder lost before the merge parks only that merge."""
    world, root = local_case(scratch, "gated")
    lat, folder = root.identifier, world.scratch / "local"
    require(root.ticks(2) == [f"advance {lat} plan", f"advance {lat} build"], f"not built: {root.claims()}")
    (clone,) = (root.path / "clones").iterdir()
    old = clone.with_name("local-local")
    clone.rename(old)
    require(root.ticks(1) == [f"advance {lat} verify"], f"the built change did not verify: {root.claims()}")
    away = folder.with_name("away")
    folder.rename(away)
    result = root.worker()
    require_exit(result, 0, "the worker with a gated folder gone")
    require(result.stdout == f"park {lat} merge\nidle\n" and f"{folder} is not a git work tree" in result.stderr, f"{result.stdout!r} {result.stderr!r}")
    require_parked(root, lat, f"{folder} is not a git work tree")
    away.rename(folder)
    (folder / ".git").chmod(0)  # git cannot be started in there: still the folder's trouble, and the worker starts
    result = root.worker()
    (folder / ".git").chmod(0o700)
    require(result.stdout == "idle\n" and f"{folder} has no branch main" in result.stderr, f"{result.stdout!r} {result.stderr!r}")
    require_git_blamed(root)
    git(world.home, folder, "checkout", "-q", "-b", "elsewhere")
    require_exit(root.run("answer", lat, "It is back."), 0, "answer")
    require(root.ticks(1) == [f"advance {lat} merge"], f"the merge did not go on: {root.claims()}")
    ((_, _, verified),) = [run for run in completed(root) if run[:2] == ("verify", "merge")]
    require(git(world.home, folder, "rev-parse", "main") == verified["head"], "the folder's base is not at the verified head")
    require(clone.is_dir() and not old.exists(), "the old-named clone was not renamed")
    print("PASS a gated folder's change built in an old-named clone is verified and merged; with the folder gone the worker starts, says so and parks the merge")


def prove_login_outage(scratch):
    """GitHub's App endpoint going down is the worker's trouble even while it reads a folder: it strikes and pauses, and no ask is parked
    for it. At the start check of a folder delivered to, it is named as the login, not as that folder's."""
    world = session_world(scratch)
    root = Root(world, "root", kind=None)
    folder = repository(world, "outage")
    commit(world, folder, "outage")
    opened(root, "outage", folder)
    ask(root, "outage")
    app = root.enable_app(expires_in=(600,), fail_after=1)
    try:
        result = root.run("worker", "--repo", "outage", "--until-idle")
        require(result.returncode == 3 and "HTTP 502" in result.stdout and "probe failed" in result.stdout and "park " not in result.stdout
                and root.journal().get("pauseReason") == "infra-streak", f"{result.returncode} {result.stdout!r} {result.stderr!r} {root.journal()}")
        world, gated = local_case(world.scratch, "gated-outage")
        down = gated.enable_app(expires_in=(600,), fail_after=1)
        try:
            result = gated.worker()
        finally:
            down.close()
        require(result.returncode == 2 and "githubApp" in result.stderr and "HTTP 502" in result.stderr and "no branch" not in result.stderr,
                f"{result.returncode} {result.stdout!r} {result.stderr!r}")
    finally:
        app.close()
    print("PASS an App login that cannot be renewed while a folder is read strikes and pauses the worker, and is not said to be the folder's")


def prove_full_disk(scratch):
    """Where the controller's own place takes no files, a readable folder is not blamed: its ask is tried again, and answered once it does."""
    world = session_world(scratch)
    root = Root(world, "root", kind=None)
    folder = repository(world, "full")
    folder = folder.rename(folder.with_name("f" * 239 + " "))  # its clone's name, which adds to it, must still fit the disk, and the space is its own
    cited = commit(world, folder, "full")
    opened(root, "full", folder)
    question, issue = ask(root, "full")
    script(world, (question, cited, {}))
    clones = root.path / "clones"
    clones.mkdir(mode=0o700, exist_ok=True)
    clones.chmod(0o500)
    try:
        result = root.run("worker", "--repo", "full", "--until-idle")
    finally:
        clones.chmod(0o700)
    require(result.returncode == 3 and f"retry {issue} answer" in result.stdout and "takes no files" in result.stdout
            and not any(word in result.stdout for word in ("park ", "closed ", "resumed")) and root.journal().get("pauseReason") == "infra-streak",
            f"{result.returncode} {result.stdout!r} {result.stderr!r}")
    result = root.run("worker", "--repo", "full", "--until-idle")
    require("resumed\n" in result.stdout and f"done {issue} answer" in result.stdout, f"{result.returncode} {result.stdout!r} {result.stderr!r}")
    question, issue = ask(root, "full")  # read through the clone there is now
    cited = commit(world, folder, "more")
    script(world, (question, cited, {}))
    config = root.state / "controller-home/.gitconfig"
    as_it_was = config.read_text()
    hook = world.scratch / "full.sh"  # run by the git that writes: it finds the disk full part way, and by the time it has failed there is space again
    once = world.scratch / "full.once"  # git has two ways to say it
    hook.write_text(f"#!/bin/sh\n[ \"$1\" = prepared ] || exit 0\necho 'error: cannot write' >&2\nif mkdir '{once}' 2>/dev/null; then echo 'fatal: write error. Out of diskspace' >&2; else echo 'fatal: write error: No space left on device' >&2; fi\nexit 1\n")
    hook.chmod(0o755)
    config.write_text(f'{as_it_was}[hook "full"]\n\tevent = reference-transaction\n\tcommand = {hook}\n')
    result = root.run("worker", "--repo", "full", "--until-idle")
    require(f"retry {issue} answer" in result.stdout and "park " not in result.stdout, f"{result.returncode} {result.stdout!r} {result.stderr!r}")
    require("failed: No space left on device" in json.dumps(query(root, "SELECT result FROM claims")), "the ask that closed does not say why")
    config.write_text(as_it_was)
    question, issue = ask(root, "full")
    script(world, (question, cited, {}))
    result = root.run("worker", "--repo", "full", "--until-idle")
    require(result.stdout == f"done {issue} answer\nidle\n", f"{result.returncode} {result.stdout!r} {result.stderr!r}")
    print("PASS a place of the controller's that takes no files pauses the worker until it does, and parks no ask of a folder; nor does one that filled up while git wrote, which the ask is told")


def prove_rollback(scratch):
    """The operator page's way back to a build that names a clone by its folder's name alone, with two such folders, and forward again."""
    world = session_world(scratch)
    root = Root(world, "root", kind=None)
    folders = {name: repository(world, name) for name in ("one", "two", "bare")}
    cited = {name: commit(world, folder, name) for name, folder in folders.items()}
    for name, folder in folders.items():
        opened(root, name, folder, **({} if name == "bare" else {"baseBranch": "main"}))

    def answered():
        asked = {name: ask(root, name) for name in folders}
        script(world, *((question, cited[name], {}) for name, (question, _) in asked.items()))
        result = root.run("worker", "--until-idle")
        require(sorted(result.stdout.splitlines()) == sorted([*(f"done {issue} answer" for _, issue in asked.values()), "idle"]), f"{result.stdout!r} {result.stderr!r}")

    answered()
    clones = {git(world.home, clone, "config", "--get", "remote.origin.url"): clone for clone in (root.path / "clones").glob("local-*")}
    require(set(clones) == set(map(str, folders.values())), f"the clones are {clones}")
    kept = clones[str(folders["one"])]
    git(world.home, kept, "update-ref", "refs/lattice/work/one-1", "refs/heads/main")  # what a build leaves
    for name in ("two", "bare"):
        (root.path / "repos" / f"{name}.json").rename(root.path / f"{name}.json")
    old = kept.with_name("local-app")
    kept.rename(old)
    left = [member for project in load_projects(root.path / "repos") for member in project.members.values() if member.local]
    require([(member.origin, member.base_branch) for member in left] == [(str(folders["one"]), "main")], f"the earlier build would load {left}")
    for name in ("two", "bare"):
        (root.path / f"{name}.json").rename(root.path / "repos" / f"{name}.json")
    answered()
    require(not old.exists() and git(world.home, kept, "for-each-ref", "refs/lattice/work"), "going forward again lost the clone's refs")
    print("PASS two folders of one name are rolled back to one clone by its old name and forward again, with its refs")


def prove_committed_only(scratch):
    """A session's copy of a folder holds what is committed and not what is staged or stashed, though the controller's own clone, of an earlier build, does. A folder
    of one commit, cut again at a newer one, is answered from the newer one."""
    world = session_world(scratch)
    root = Root(world, "root", kind=None)
    staged, deep = (repository(world, name) for name in ("staged", "deep"))
    commit(world, staged, "staged")
    secrets = []
    for text in ("stashed", "left staged"):
        (staged / "note.txt").write_text(f"{text}\n")
        git(world.home, staged, "add", ".")
        secrets.append(git(world.home, staged, "rev-parse", ":note.txt"))
        if text == "stashed":
            git(world.home, staged, "stash", "-q")
    commit(world, deep, "deep")
    shallow = world.scratch / "shallow/app"
    git(world.home, world.scratch, "clone", "-q", "--depth", "1", f"file://{deep}", str(shallow))
    (root.path / "clones").mkdir(mode=0o700, exist_ok=True)
    git(world.home, world.scratch, "clone", "-q", "--bare", str(staged), str(root.path / "clones/local-app"))
    opened(root, "staged", staged)
    opened(root, "shallow", shallow, baseBranch="main")

    def answered(observe):
        asked = {name: ask(root, name) for name in ("staged", "shallow")}
        script(world, *((question, f"app/note.txt:1@{git(world.home, folder, 'rev-parse', 'HEAD')}", {"observe": observe} if name == "staged" else {})
                        for (name, (question, _)), folder in zip(asked.items(), (staged, shallow), strict=True)))
        result = root.run("worker", "--until-idle")
        require(sorted(result.stdout.splitlines()) == sorted([*(f"done {issue} answer" for _, issue in asked.values()), "idle"]), f"{result.stdout!r} {result.stderr!r}")

    held_by = world.scratch / "objects"
    answered(f"git -C \"$(dirname \"$(find . -name .git | head -1)\")\" cat-file --batch-all-objects --batch-check > '{held_by}'")
    (clone,) = (clone for clone in (root.path / "clones").iterdir() if git(world.home, clone, "config", "--get", "remote.origin.url") == str(staged))
    copied = held_by.read_text()
    require(git(world.home, staged, "rev-parse", "HEAD") in copied, f"the session's copy was not read: {copied!r}")
    require(not any(secret in copied for secret in secrets), "the session's copy holds what was never committed")
    require(all(git(world.home, clone, "cat-file", "-t", secret) == "blob" for secret in secrets), "the controller's clone has none of it, so this proves nothing")
    commit(world, deep, "deeper")
    git(world.home, shallow, "fetch", "-q", "--depth", "1")
    git(world.home, shallow, "reset", "-q", "--hard", "origin/main")
    answered("true")
    print("PASS a session is given no staged or stashed content of a folder, and a shallow folder cut at a newer commit is answered from it")


def main():
    with TemporaryDirectory() as raw:
        scratch = Path(raw).resolve()
        prove_lost_folders(scratch / "lost-folders")
        prove_gated_folder(scratch)
        prove_login_outage(scratch / "outage")
        prove_full_disk(scratch / "full")
        prove_rollback(scratch / "rollback")
        prove_committed_only(scratch / "committed")


if __name__ == "__main__":
    main()
