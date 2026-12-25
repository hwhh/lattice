"""Prove that a local folder is opened and served by its path alone and that a lost folder harms only its own asks, through the real
worker and API with the stand-in model CLI. Every folder here is named `app`, so their clones are also told apart by path."""

from contextlib import contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep

from http_oracle import require
from project_files import FolderApi, write
from support import stand_in_session
from support.api_server import api_start, available_port, get, request, serve
from support.agent_host import agent_in
from support.worker_world import Root, World, git, require_exit
from worker_scope import query

from lattice.runner import rundir
from lattice.runner.session import Controller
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
    """The ask of a folder project whose one clone no longer has a readable HEAD: its fault names a folder inside the project's own."""
    clones = world.scratch / "clones-of"
    git(world.home, world.scratch, "clone", "-q", str(world.origin), str(clones / "moved"))
    git(world.home, clones / "moved", "config", "remote.origin.url", "https://github.com/example-owner/moved.git")
    write(root, "faded", {"project": "FADED", "branchPrefix": "lattice", "paths": [str(clones)]})
    require_exit(root.run("init", "--repo", "faded"), 0, "init faded")
    _, issue = ask(root, "faded")
    (clones / "moved/.git/HEAD").write_text("junk\n")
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
        require(said == f"app  {folder}  {'main' if based else 'HEAD'}  can deliver: {'no (missing installCmd, pathPrepend)' if based else 'yes'}\n", f"init said {said!r}")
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
    require_parked(root, faded, "clones-of/moved: .git/HEAD names neither a branch nor a commit")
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
    shapes = [shape for shape in readable(world) if shape[0] not in ("based", "linked")]  # based is answered only by its base branch, which opening does not name; a linked work tree is not opened alone (project_files)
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
    """GitHub's App endpoint being down is no trouble of a folder: reading and fetching one needs no token, so with the endpoint refusing every request
    the worker starts, answers the folder's ask and is not paused, and the endpoint is never asked."""
    world = session_world(scratch)
    root = Root(world, "root", kind=None)
    folder = repository(world, "outage")
    cited = commit(world, folder, "outage")
    opened(root, "outage", folder)
    question, issue = ask(root, "outage")
    script(world, (question, cited, {}))
    app = root.enable_app(expires_in=(600,), fail_after=0)
    try:
        result = root.run("worker", "--repo", "outage", "--until-idle")
        require_exit(result, 0, "the worker over a folder with the App endpoint down")
        require(f"done {issue} answer" in result.stdout.splitlines() and "paused" not in result.stdout and not root.journal().get("paused"), f"{result.stdout!r} {result.stderr!r} {root.journal()}")
        require(app.requests == [], f"a folder asked GitHub for a token: {app.requests}")
    finally:
        app.close()
    print("PASS with GitHub's App endpoint refusing every token request, a folder is read, fetched and answered, the worker is not paused and no token is asked for")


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
    require(f"retry {issue} answer" in result.stdout and f"park {issue} answer" in result.stdout, f"{result.returncode} {result.stdout!r} {result.stderr!r}")
    require("failed: No space left on device" in str(query(root, "SELECT result FROM claims WHERE code = 'stuck'")), "the ask that stopped does not say why")
    config.write_text(as_it_was)
    question, issue = ask(root, "full")
    script(world, (question, cited, {}))
    result = root.run("worker", "--repo", "full", "--until-idle")
    require(result.stdout == f"done {issue} answer\nidle\n", f"{result.returncode} {result.stdout!r} {result.stderr!r}")
    print("PASS a place of the controller's that takes no files pauses the worker until it does, and parks no ask of a folder; one that filled up while git wrote stops the ask in the end, which says why")


def prove_cut_fetch(scratch):
    """A worker killed while its git moves a branch of the controller's clone: the next one leaves that git's lock while it lives and serves the
    other folders, and once it is killed too, as by a power cut, clears the lock and answers. A lock in the folder is the owner's, and stays."""
    world = session_world(scratch)
    root = Root(world, "root", kind=None)
    folder = repository(world, "cut")
    commit(world, folder, "first")
    opened(root, "cut", folder)
    refresh = (root.path, Controller(root.state / "controller-home", world.gh, world.host / "controller-gh", root.runs, agent_in(world.host), protected=()), str(folder))
    lock = rundir.refresh_clone(*refresh) / "refs/heads/main.lock"
    cited = commit(world, folder, "second")
    owners = folder / ".git/refs/heads/theirs.lock"
    owners.touch()
    well = repository(world, "well")
    healthy = commit(world, well, "well")
    opened(root, "well", well)
    question, issue = ask(root, "cut")
    script(world, (question, cited, {}))
    config, mark = root.state / "controller-home/.gitconfig", world.scratch / "moving"
    as_it_was = config.read_text() if config.exists() else ""
    hook = world.scratch / "hold.sh"  # git runs it once it holds the lock
    hook.write_text(f"#!/bin/sh\n[ \"$1\" = prepared ] || exit 0\necho $PPID > '{mark}.new'\nmv '{mark}.new' '{mark}'\nexec sleep 120\n")
    hook.chmod(0o755)
    config.write_text(f'{as_it_was}[hook "hold"]\n\tevent = reference-transaction\n\tcommand = {hook}\n')
    worker = started(root, "--repo", "cut", "--until-idle")
    try:
        held(worker, mark)
        worker.kill()
        worker.communicate()
        config.write_text(as_it_was)
        require(lock.exists(), "git moved the branch without its lock, so this proves nothing")
        asked, other = ask(root, "well")
        script(world, (asked, healthy, {}))
        worker = started(root, "--until-idle")
        out, err = worker.communicate(timeout=60)
        require(worker.returncode == 0 and f"done {other} answer" in out, f"the other folder was not served beside a git that hangs: {worker.returncode} {out!r} {err!r}")
        require(lock.exists(), "the lock of a git that lives was taken from it")
        os.killpg(os.getpgid(int(mark.read_text())), signal.SIGKILL)
        require_exit(root.run("answer", issue, "Go on."), 0, "answer")
        script(world, (question, cited, {}))
        worker = started(root, "--until-idle")
        out, err = worker.communicate(timeout=60)
    finally:
        worker.kill()
        worker.wait()
        if mark.exists():
            with suppress(ProcessLookupError):
                os.killpg(os.getpgid(int(mark.read_text())), signal.SIGKILL)
    require(worker.returncode == 0 and f"done {issue} answer" in out and "park" not in out, f"{worker.returncode} {out!r} {err!r}")
    require(not lock.exists() and owners.exists(), "the clone's lock was left, or the owner's own was deleted")
    print("PASS the lock of a git killed with its worker is left while that git lives, with the other folders served, and then cleared and the ask answered; a lock in the folder is left alone")


def prove_leftovers(scratch):
    """What a killed process was writing a day ago is deleted at the next start, and one that cannot be deleted stops nothing."""
    world = session_world(scratch)
    root = Root(world, "root", kind=None)
    folder = repository(world, "left")
    commit(world, folder, "left")
    opened(root, "left", folder)
    unfinished = [root.path / name for name in ("clones/check-old", "clones/tmpold.bundle", "state/journal.json.old.tmp")]
    kept = [root.path / name for name in ("clones/check-new", "clones/check-org@repo", "eval/evidence/fixed/a.json.old.tmp")]  # one still being written, a clone, and one that cannot go
    for path in (*unfinished, *kept):
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.mkdir() if "check" in path.name else path.touch()
        if path != kept[0]:
            os.utime(path, (0, 0))
    kept[2].parent.chmod(0o500)
    try:
        result = root.run("worker", "--until-idle")
    finally:
        kept[2].parent.chmod(0o700)
    require(result.returncode == 0 and result.stdout == "idle\n", f"{result.returncode} {result.stdout!r} {result.stderr!r}")
    require([path.exists() for path in (*unfinished, *kept)] == [False] * 3 + [True] * 3, "the start did not delete just what a killed process left")
    print("PASS what a killed process was writing a day ago is deleted at the start, and one that cannot be deleted stops nothing")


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
    left = [member for project in load_projects(root.path / "repos") for member in project.members.values() if member.origin != str(world.folder)]  # not the shared project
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


def prove_old_clone(scratch):
    """Clones were once named by the folder's name alone: the controller's clone of this very folder under that name is renamed, so a change already built goes on
    (the clone of another folder of that name is left alone, in prove_lost_folders)."""
    world = session_world(scratch)
    root = Root(world, "root", kind=None)
    folder = repository(world, "mine")
    commit(world, folder, "one")
    controller = Controller(root.state / "controller-home", world.gh, world.host / "controller-gh", root.runs, agent_in(world.host), protected=())
    clone = rundir.clone_path(root.path, str(folder))
    old = clone.with_name("local-app")
    git(world.home, world.scratch, "clone", "-q", "--bare", str(folder), str(old))
    require(rundir.refresh_clone(root.path, controller, str(folder)) == clone, "the clone is not where the folder's path puts it")
    require(clone.is_dir() and not old.exists(), "the old-named clone was not renamed")
    print("PASS the controller's clone of a folder under its old name is renamed, not cloned again")


def main():
    with TemporaryDirectory() as raw:
        scratch = Path(raw).resolve()
        prove_lost_folders(scratch / "lost-folders")
        prove_opened_folders(scratch / "opened")
        prove_old_clone(scratch / "old-clone")
        prove_removed_mid_run(scratch / "removed")
        prove_login_outage(scratch / "outage")
        prove_full_disk(scratch / "full")
        prove_cut_fetch(scratch / "cut")
        prove_leftovers(scratch / "leftovers")
        prove_rollback(scratch / "rollback")
        prove_committed_only(scratch / "committed")


if __name__ == "__main__":
    main()
