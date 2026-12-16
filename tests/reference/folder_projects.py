"""Prove that a local folder is opened and served by its path alone and that a lost folder harms only its own asks, through the real
worker and API with the stand-in model CLI. Every folder here is named `app`, so their clones are also told apart by path."""

from contextlib import closing, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from resource import RLIM_INFINITY, RLIMIT_NPROC, getrlimit, setrlimit
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep

from http_oracle import OracleFailure, require
from project_files import FolderApi, write
from support import stand_in_session
from support.agent_host import agent_in
from support.api_server import api_start, available_port, get, request, serve
from support.worker_world import Root, World, git, require_exit
from worker_scope import query
from worker_verify import completed, finding, report
from worker_verify_ci_wait import local_case

from lattice.cli.host import load_repo
from lattice.gate.local import LocalMergeStage
from lattice.runner.rundir import ControllerGitError
from lattice.runner.session import Controller
from lattice.state.database import open_db
from lattice.worker.journal import new_request_id, update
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
    sessions = [{"model": "claude-opus-5-5", "tools": list(ORACLE_TOOLS), "match": question, "output": {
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
    return f"note.txt:1@{git(world.home, folder, 'rev-parse', 'HEAD')}"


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
            cited = f"app/{cited}"  # with a base branch and no gate it delivers nothing, so it is read as one member among others
            (folder / ".git/refs/remotes/origin").mkdir(parents=True)
            (folder / ".git/refs/remotes/origin/gone").write_text(f"{'1' * 40}\n")
        if name == "moving":  # git cannot link its objects, as when one goes while it does, and can read them
            (folder / ".git/objects/gone").symlink_to("nowhere")
        yield name, folder, cited


def unreadable(world):
    """Each folder git cannot give a commit of, with what its park says."""
    broken, damaged = (repository(world, name) for name in ("broken", "damaged"))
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
    return (("partial", partial, "could not fetch"), ("broken", broken, "not a git repository"), ("damaged", damaged, "bad object"),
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


def faded_paths_project(world, root):
    """The ask of a folder project whose one clone is no longer of GitHub: its fault names a folder inside the project's own."""
    clones = world.scratch / "clones-of"
    git(world.home, world.scratch, "clone", "-q", str(world.origin), str(clones / "moved"))
    git(world.home, clones / "moved", "config", "remote.origin.url", "https://github.com/example-owner/moved.git")
    write(root, "faded", {"project": "FADED", "branchPrefix": "lattice", "paths": [str(clones)]})
    require_exit(root.run("init", "--repo", "faded"), 0, "init faded")
    _, issue = ask(root, "faded")
    git(world.home, clones / "moved", "config", "remote.origin.url", "https://gitlab.example/example-owner/moved.git")
    return issue


def require_parked(root, issue, *named):
    ((code, result),) = query(root, "SELECT c.code, c.result FROM claims c JOIN issues i ON i.id = c.issue_id JOIN projects p ON p.id = i.project_id "
                                    f"WHERE p.key || '-' || i.number = '{issue}' AND c.kind = 'owner'")
    asked = json.loads(result)["questions"][0]["q"]
    require(code == "blocked" and all(text in asked for text in named), f"{issue} parked {code}: {asked!r}, without {named}")


def require_no_paths(root, issues):
    """What a member and the owner's native session read of these asks holds no path of the proof's folders."""
    api = FolderApi(root)
    with api.running():
        member, native = {"cookies": api.member()["cookies"]}, {"extra": [api.native()]}
        browser_only = ("decisions", *(f"issues/{issue}" for issue in issues))
        shared = ("work", *(f"issues/{issue}/{part}" for issue in issues for part in ("comments", "runs", "trace")))
        for path, who, status in (*((path, member, 200) for path in (*browser_only, *shared)), *((path, native, 200) for path in shared),
                                  *((path, native, 401) for path in browser_only)):
            _, raw = request(api.port, "GET", f"/api/{path}", status, host=api.owner["host"], **who)
            require(str(root.world.scratch).encode() not in raw, f"/api/{path} tells {'a member' if who is member else 'a native session'} a path: {raw!r}")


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


def misplaced(world, broken):
    """Folders whose `.git` leads nowhere or to a private place, one with none beside a repository, and one opened by a link, with what each park says."""
    orphan = world.scratch / "orphan-tree/app"  # a linked work tree whose repository is gone: git names that one's path
    commit(world, repository(world, "orphan"), "orphan")
    git(world.home, world.scratch / "orphan/app", "worktree", "add", "-q", "-b", "side", str(orphan))
    shutil.rmtree(world.scratch / "orphan")
    bad = {}
    bad["orphan"] = orphan, "its .git names a place that cannot be read"
    sibling = repository(world, "sibling")  # with a base branch and no git, beside a repository that git would read instead
    commit(world, sibling, "sibling")
    (sibling / ".git").rename(f"{sibling}.git")
    bad["sibling"] = sibling, "it has no git repository"
    husk = repository(world, "husk")  # the same, its own .git there and empty
    commit(world, husk, "husk")
    (husk / ".git").rename(f"{husk}.git")
    (husk / ".git").mkdir()
    bad["husk"] = husk, "not a git repository"
    (world.scratch / "to-broken").symlink_to(broken.parent)  # opened by a link: git may name the folder either way
    bad["broken"] = world.scratch / "to-broken/app", "not a git repository"
    vault = repository(world, world.host / "controller-gh/vault")  # where no session may read, with a work tree outside it
    commit(world, vault, "vault")
    git(world.home, vault, "worktree", "add", "-q", "-b", "side", str(world.scratch / "vaulted/app"))
    bad["vaulted"] = world.scratch / "vaulted/app", "it is private to Lattice or holds credentials"
    git(world.home, vault, "pack-refs", "--all")
    (vault / ".git/shallow").touch()
    for name in ("objects", "refs", "packed-refs", "shallow"):  # git-new-workdir links the first three, and git quotes the last two: any one is enough
        linked = repository(world, f"by{name[:6]}")
        shutil.rmtree(linked / ".git" / name, ignore_errors=True)
        (linked / ".git" / name).symlink_to(vault / ".git" / name)
        bad[f"by{name[:6]}"] = linked, bad["vaulted"][1]
    nested = repository(world, "nested")  # healthy to git, which a clone of the folder would pass over for this one
    commit(world, nested, "nested")
    (nested / ".git/.git").write_text(f"gitdir: {vault}/.git\n")
    bad["nested"] = nested, "holds another .git"
    return bad


def prove_lost_folders(scratch):
    """One worker over every shape: it starts paused, so its probe must pass over the folders, and it is told to recover a lost project's run."""
    world = session_world(scratch)
    root = Root(world, "root", kind=None)
    lost, interrupted = interrupted_paths_project(world, root)
    shapes = list(readable(world))
    for name, folder, _ in shapes:
        based = name == "based"
        said = opened(root, name, folder, **({"baseBranch": "main"} if based else {}))
        require(said == f"app  {folder}  {'main' if based else 'HEAD'}  can deliver: {'no (missing installCmd, gateCmd, pathPrepend)' if based else 'yes'}\n", f"init said {said!r}")
    bad = {name: (folder, why) for name, folder, why in unreadable(world)}
    bad |= misplaced(world, bad["broken"][0])
    vanished = repository(world, "vanished")
    commit(world, vanished, "vanished")
    for name, folder in [*((name, folder) for name, (folder, _) in bad.items()), ("vanished", vanished)]:
        opened(root, name, folder, **({"baseBranch": "main"} if name in ("garbled", "sibling", "husk") else {}))
    # An earlier build's clone of another folder named app.
    foreign = repository(world, "elsewhere")
    commit(world, foreign, "elsewhere")
    old = root.path / "clones/local-app"
    git(world.home, world.scratch, "clone", "-q", "--bare", str(foreign), str(old))

    faded = faded_paths_project(world, root)
    alive, alive_issue = ask(root, "lattice")
    asked = {name: ask(root, name) for name, *_ in shapes}
    parked = [(ask(root, name)[1], folder, why) for name, (folder, why) in bad.items()]
    parked += [(ask(root, "vanished")[1], vanished, "No such file or directory") for _ in range(3)]
    # The first shape's session is held: by then every project is loaded, and no ask of the folder that goes meanwhile is claimed.
    script(world, *((asked[name][0], cited, {"hold": name == shapes[0][0]}) for name, _, cited in shapes), (alive, f"{ALIVE}@{world.head}", {}))
    update(root.state / "journal.json", paused=True, pauseReason="infra-streak", infraStreak=3)
    lines, err = worker_losing(root, vanished)
    require(lines[0] == f"recovered {interrupted} answer" and "resumed" in lines, f"no recovery, or the probe did not heal the pause: {lines}")
    done = {alive_issue, *(issue for _, issue in asked.values())}
    require({line for line in lines if line.startswith("done ")} == {f"done {issue} answer" for issue in done}, f"not every healthy ask was answered: {lines} {root.claims()}")
    require(not any(line.startswith("retry ") for line in lines) and not root.journal().get("paused") and not root.journal().get("infraStreak"),
            f"a folder struck the worker: {lines} {root.journal()}")
    for issue, folder, why in parked:
        require_parked(root, issue, "app: ", why)
        require(str(folder) in err, f"the worker's log does not say where {folder} is: {err!r}")
    require_parked(root, interrupted, "paths.0: no work tree at app")
    require(f"project lost: paths.0: no work tree at {lost}" in err, f"the lost folder was not said at the start: {err!r}")
    require_parked(root, faded, "clones-of/moved: remote.origin.url")
    require_no_paths(root, [interrupted, faded, *(issue for issue, *_ in parked)])
    require(git(world.home, old, "config", "--get", "remote.origin.url") == str(foreign), "another folder's old clone was taken")
    require(not (world.scratch / "lazy/ran").exists(), "reading a folder ran the command its config names")
    root.require_clean("lost folders")

    prove_after_loss(world, root, *next(shape for shape in shapes if shape[0] == "plain")[:2])  # a folder with a GitHub remote starts from its default branch (folder_start)
    print("PASS a folder given by its path alone is answered from its checked-out commit (no remote, a foreign one, no origin/HEAD, detached, "
          "linked, after a switch, with objects that cannot be linked); a deleted, broken or damaged one parks its own asks with the reason, with no strike or pause, "
          "while the rest are answered, a stale run is recovered, the pause probe heals and the API starts")


def api_ask(api, project, question):
    """File the question through the API, as the composer does with the Answer mode; its identifier."""
    return api.send("POST", "/api/issues", 201, {"projectId": project["id"], "title": question, "description": question, "stage": "answer"})["issue"]["identifier"]


def prove_opened_folders(scratch):
    """Each folder is opened and asked through the API and answered by a worker started cold, though five of them are named app."""
    world = session_world(scratch)
    root = Root(world, "root", kind=None)
    shapes = [shape for shape in readable(world) if shape[0] != "based"]  # that one is answered only by its base branch, which opening does not name
    for name, inner in (("clone", "app"), ("long", "x" * 255), ("blank", " "), ("nonascii", "\u00fcber \u5199")):
        folder = world.scratch / name / inner
        git(world.home, world.scratch, "clone", "-q", str(world.origin), str(folder))
        git(world.home, folder, "config", "remote.origin.url", "https://github.com/example-owner/lattice.git")
        shapes.append((name, folder, commit(world, folder, f"committed in {name}")))  # GitHub does not have this commit
    shut = repository(world, "shut")
    commit(world, shut, "shut")
    api = FolderApi(root)
    with api.running():
        asked = []
        for name, folder, cited in shapes:
            project = api.open(folder)
            question = f"What does {name} say?"
            asked.append((question, cited, api_ask(api, project, question)))
        parked = api_ask(api, api.open(shut), "What does shut say?")
    script(world, *((question, cited, {}) for question, cited, _ in asked))
    shut.chmod(0)  # after it was opened
    try:
        result = root.run("worker", "--until-idle")
    finally:
        shut.chmod(0o700)
    require_exit(result, 0, "a cold worker over the opened folders")
    done = {line for line in result.stdout.splitlines() if line.startswith("done ")}
    require(done == {f"done {issue} answer" for *_, issue in asked}, f"not every opened folder answered: {result.stdout!r} {result.stderr!r} {root.claims()}")
    require_parked(root, parked, "app: ", "Permission denied")
    require(str(shut) in result.stderr, f"the worker's log does not say where the folder is: {result.stderr!r}")
    require_no_paths(root, [parked])
    briefs = [file.read_text() for file in world.claude.parent.glob(f"{world.claude.name}.prompt-*")]
    told = [str(folder) for _, folder, _ in shapes if any(str(folder) in brief for brief in briefs)]
    require(len(briefs) == len(shapes) and not told, f"{len(briefs)} sessions were told where {told} are")
    # The next ask fetches into the clone the first one made, of a folder whose name git's output must keep whole.
    blank = next(folder for name, folder, _ in shapes if name == "blank")
    cited = commit(world, blank, "later")
    question, issue = ask(root, "folder")
    script(world, (question, cited, {}))
    result = root.run("worker", "--repo", "folder", "--until-idle")
    require(result.stdout == f"done {issue} answer\nidle\n", f"the blank-named folder's next ask: {result.stdout!r} {result.stderr!r}")
    print("PASS a GitHub clone, no remote, a foreign one, no origin/HEAD, a linked work tree, a detached HEAD, the longest, a blank and a non-ASCII name are each "
          "opened by path alone and answered from the commit checked out there; one made unreadable since parks its own ask")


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
    command, env, owner, session, _ = api_start(root, world.scratch, port)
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
    """A change built under an earlier build's clone name goes on through verify and merge; a folder lost before the merge parks only that merge.
    The repair of its failed live check, and the reply when that fails too, name the folder and give no path."""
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
    require_parked(root, lat, "local: local is not a git work tree")
    away.rename(folder)
    (folder / ".git").chmod(0)  # git cannot be started in there: still the folder's trouble, and the worker starts
    result = root.worker()
    (folder / ".git").chmod(0o700)
    require(result.stdout == "idle\n" and f"{folder} has no branch main" in result.stderr, f"{result.stdout!r} {result.stderr!r}")
    require_git_blamed(root)
    require_exit(root.run("answer", lat, "It is back."), 0, "answer")
    require(root.worker().stdout == f"park {lat} merge\nidle\n", f"a checked-out base did not park: {root.claims()}")
    git(world.home, folder, "checkout", "-q", "-b", "elsewhere")
    require_exit(root.run("answer", lat, "It is free."), 0, "answer")
    lock = folder / ".git/refs/heads/main.lock"  # the folder refuses the push, and git says where it is
    lock.touch()
    require(root.ticks(1) == [f"retry {lat} merge"], f"a locked base did not refuse: {root.claims()}")
    lock.unlink()
    require_no_paths(root, [lat])
    require(root.ticks(1) == [f"advance {lat} merge"], f"the merge did not go on: {root.claims()}")
    ((_, _, verified),) = [run for run in completed(root) if run[:2] == ("verify", "merge")]
    require(git(world.home, folder, "rev-parse", "main") == verified["head"], "the folder's base is not at the verified head")
    require(clone.is_dir() and not old.exists(), "the old-named clone was not renamed")
    sessions = json.loads(Path(f"{world.claude}.json").read_text())["sessions"]
    fails = {**sessions[-1], "commands": ["true"], "output": report("rework", findings=[finding("it doubles no zero", lines=[("calc.py", 1)])])}
    Path(f"{world.claude}.json").write_text(json.dumps({"sessions": [*sessions, fails, fails]}))
    require(root.ticks(1) == [f"repair {lat} verify"], f"the failed live check filed no repair: {root.claims()}")
    require_no_paths(root, [lat, "LAT-2"])
    ((repair,),) = query(root, "SELECT description FROM issues WHERE number = 2")
    with closing(open_db(root.path / "db/lattice.sqlite")) as db, db:
        db.execute("UPDATE issues SET status = 'done' WHERE number = 2")
    require(root.ticks(1) == [f"closed {lat} verify"], f"the second failed check did not close the ask: {root.claims()}")
    require_no_paths(root, [lat, "LAT-2"])
    require("(calc.py:1 in local)" in repair and " of local; to undo it" in root.run("show", lat).stdout, f"the folder is not named: {repair!r}")
    print("PASS a gated folder's change built in an old-named clone is verified and merged; with the folder gone the worker starts, says so and parks the merge; "
          "a repair and the reply of a failed live check name the folder and give no path")


def prove_moved_base(scratch):
    """The folder's base moves on after the verify: the change is sent back to build, and the reason gives no path."""
    world, root = local_case(scratch, "moved")
    lat, folder = root.identifier, world.scratch / "local"
    require(root.ticks(3)[-1] == f"advance {lat} verify", f"not verified: {root.claims()}")
    commit(world, folder, "moved on")
    require(root.ticks(1) == [f"advance {lat} merge"] and "main in local is at" in str(root.claims()[-1]), f"not sent back: {root.claims()}")
    require_no_paths(root, [lat])
    print("PASS a folder whose base moved sends the change back to build with a reason that names the folder and gives no path")


def prove_failed_gate(scratch):
    """The gate fails and prints where the folder and the run are, often enough that the kept window starts inside one: neither is stored. The copy a session
    has does not say where the folder is."""
    world, root = local_case(scratch, "failed-gate")
    lat, profile = root.identifier, root.path / "repos/lattice.json"
    require(root.ticks(3)[-1] == f"advance {lat} verify", f"not verified: {root.claims()}")
    gate = f'o={world.scratch}/local; for i in $(seq 99); do echo "$o/a $(pwd)/b $(pwd -P)/c"; done; echo "2 failed, see /etc/hosts and $(git config remote.origin.url)"; exit 1'
    data = json.loads(profile.read_text())
    data["members"]["lattice"]["gateCmd"] = gate
    profile.write_text(json.dumps(data))
    git(world.home, world.scratch / "local", "checkout", "-q", "-b", "elsewhere")
    require(root.ticks(1) == [f"advance {lat} merge"], f"the failed gate did not send the change back: {root.claims()}")
    said = json.loads(query(root, "SELECT result FROM claims ORDER BY claimed_at DESC, rowid DESC LIMIT 1")[0][0])["reasons"][0]
    start, end, kept = "the owner's gate exited 1: ", " 2 failed, see /etc/hosts and ./local", ("local/a", "/repo/b", "/repo/c")
    require(said.startswith(start) and said.endswith(end), f"the gate's output is {said!r}")
    words = said.removeprefix(start).removesuffix(end).split()
    # The cut may shorten the first word, but leaves no part of a path.
    require(len(words) > 9 and all(word in kept for word in words[1:]) and any(word.endswith(words[0]) for word in kept), f"the gate's output is {said!r}")
    require_no_paths(root, [lat])
    print("PASS a failed gate's output names the folder, says nothing of where the run was, and is otherwise kept")


@contextmanager
def receiver():
    """The URL of a push receiver and the bodies it got."""
    got = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            got.append(self.rfile.read(int(self.headers["Content-Length"])).decode())
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        yield f"http://127.0.0.1:{server.server_port}/", got
        server.shutdown()


def prove_removed_mid_run(scratch):
    """Two folders are removed after a worker of two slots was killed in a run of each: the next worker, which sends pushes, cleans both
    runs up and serves the rest, and the one after it has nothing to recover. So too for a worker killed before its claims were answered."""
    with receiver() as (url, pushed):
        root, journals = removed_mid_run(scratch, url, pushed)
        # A kill before the claim is answered leaves the request alone. Its replay would claim the ask that waits, in a queue it never asked.
        question, issue = ask(root, "lattice")
        script(root.world, (question, f"{ALIVE}@{root.world.head}", {}))
        for slot, journal in enumerate(journals):
            update(journal, run={"requestId": new_request_id(slot), "stage": "answer", "repo": "app"})
        result = root.run("worker", "--until-idle")
        require(result.returncode == 0 and set(result.stdout.splitlines()) == {f"done {issue} answer", "idle"}, f"{result.stdout!r} {result.stderr!r}")
        # Still refused: a request of another slot, and one for a repo that is there but not served.
        write(root, "other", {"project": "OTHER", "branchPrefix": "lattice", "members": {"other": {"local": str(root.world.scratch / "one/app")}}})
        for request_id, repo in ((new_request_id(0), "app"), (new_request_id(1), "other")):
            update(journals[1], run={"requestId": request_id, "stage": "answer", "repo": repo})
            result = root.run("worker", "--repo", "lattice", "--until-idle")
            require_exit(result, 2, f"slot 1 holding a request for {repo}")
            require(str(journals[1]) in result.stderr and "run" in json.loads(journals[1].read_text()), f"the request was forgotten: {result.stderr!r}")
    print("PASS folders removed while the killed worker's two slots had runs of them, claimed or not: the next worker, with pushes on, "
          "recovers and serves the rest, and the next start is clean")


def removed_mid_run(scratch, url, pushed):
    world = session_world(scratch)
    root = Root(world, "root", kind=None)
    host = root.path / "host.json"
    host.write_text(json.dumps({**json.loads(host.read_text()), "slots": 2, "pushUrl": url}))
    api = FolderApi(root)
    with api.running():
        for name in ("one", "two"):
            commit(world, folder := repository(world, name), name)
            api_ask(api, api.open(folder), f"What does {name} say?")
        script(world, *((f"What does {name} say?", "none", {"hold": True}) for name in ("one", "two")))
        worker = started(root, "--until-idle")
        try:
            for index in range(2):
                held(worker, Path(f"{world.claude}.held-{index}-0"))
        finally:
            worker.kill()
            worker.communicate()
        journals = [root.state / "journal.json", root.path / "state/slots/1/journal.json"]
        require(all("token" in json.loads(path.read_text())["run"] for path in journals), "the killed worker did not leave a claimed run in each slot")
        for key in ("APP", "APP2"):
            api.send("DELETE", f"/api/projects/{key}", 204)
    question, issue = ask(root, "lattice")
    script(world, (question, f"{ALIVE}@{world.head}", {}))
    result = root.run("worker", "--until-idle")
    require_exit(result, 0, "the worker after two folders were removed")
    lines = result.stdout.splitlines()
    require(sum(line.startswith("recovered ") for line in lines) == 2 and f"done {issue} answer" in lines, f"{result.stdout!r} {result.stderr!r}")
    require([body.splitlines()[0] for body in pushed] == [f"{issue} done answer"], f"the pushes were {pushed}")
    root.require_clean("removed mid-run")
    result = root.run("worker", "--until-idle")
    require(result.returncode == 0 and set(result.stdout.splitlines()) == {"idle"} and not result.stderr, f"the next start: {result.stdout!r} {result.stderr!r}")
    return root, journals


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
    # A folder that names a base and no gate delivers nothing, so it is read as a member, under its name.
    cited = {name: ("" if name == "bare" else "app/") + commit(world, folder, name) for name, folder in folders.items()}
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
        script(world, *((question, f"{'app/' if name == 'shallow' else ''}note.txt:1@{git(world.home, folder, 'rev-parse', 'HEAD')}", {"observe": observe} if name == "staged" else {})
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
        prove_opened_folders(scratch / "opened")
        prove_gated_folder(scratch)
        prove_moved_base(scratch)
        prove_failed_gate(scratch)
        prove_removed_mid_run(scratch / "removed")
        prove_login_outage(scratch / "outage")
        prove_full_disk(scratch / "full")
        prove_rollback(scratch / "rollback")
        prove_committed_only(scratch / "committed")


if __name__ == "__main__":
    main()
