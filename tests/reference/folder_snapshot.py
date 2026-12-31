"""Prove that a folder with no git is opened and asked about through the real API and worker with the stand-in model CLI: each ask reads
the files as they are, nothing is written there, what may be private reaches no clone, and a folder that cannot be copied parks its ask."""

from functools import partial
import json
import os
from pathlib import Path
import resource
import shutil
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import sleep, time

from folder_projects import ask, commit, opened, require_parked, script, session_world
from http_oracle import require
from project_files import FolderApi, profiles
from support.worker_world import GITHUB, Root, git, require_exit
from worker_scope import SCOPE, SCOPE_MODEL, query

from lattice.cli.host import hidden_paths, load_host
from lattice.runner import rundir
from lattice.runner.session import Controller
from lattice.stages.readonly import ReadOnlySession, member_targets
from lattice.worker.oracle import ORACLE_TOOLS
from lattice.worker.project import project_named
from lattice.worker.scope import SCOPE_TOOLS

DAY = 24 * 60 * 60
OBJECTS = "git cat-file --batch-all-objects --batch"


def plain(world, name):
    folder = world.scratch / name / "app"
    folder.mkdir(parents=True)
    return folder


def put(folder, name, text):
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def as_it_is(folder):
    """Every entry of the folder with its content, mode and times: what a write there would change."""
    def seen(path):
        info = path.lstat()
        content = path.read_bytes() if stat.S_ISREG(info.st_mode) else None
        return info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns, content
    return {path: seen(path) for path in (folder, *folder.rglob("*"))}


def captures(root):
    return sorted((root.path / "clones/captured").glob("[!s]*/*"))


def answered(root, name, line, **more):
    """Ask about the folder; its answer cites `line` of note.txt in the checkout the session got. What the session's clone holds."""
    world = root.world
    held, told = world.scratch / "held", world.scratch / "told"
    question, issue = ask(root, name)
    script(world, (question, f"note.txt:{line}@@HEAD", {"observe": f"({OBJECTS}; git ls-files) > '{held}'; grep -rl '{root.path}' .git > '{told}' || true", **more}))
    result = root.run("worker", "--repo", name, "--until-idle")
    require(result.stdout == f"done {issue} answer\nidle\n", f"{result.stdout!r} {result.stderr!r} {root.claims()}")
    require(not told.read_text(), f"the session's copy says where Lattice keeps its own: {told.read_text()}")
    return held.read_bytes()


def with_secrets(world, root, folder):
    """Files an ask may read, KEPT in each, and what it may not, SECRET in each."""
    put(folder, "note.txt", "KEPT\n")
    put(folder, "sub/page.md", "KEPT\n")
    for name in ("Head", "Objects", "Refs"):  # a project's own folders, not git's
        put(folder, f"models/{name}/a.txt", "KEPT\n")
    put(folder, "gone.txt", "EARLIER\n")
    put(folder, "later.txt", "EARLIER\n")
    put(folder, ".gitignore", "!.env\n!*.pem\nignored.txt\n")
    for name in ("two\nlines.env", ".env", "sub/.ENV", "sub/server.PEM", "sub/server.key.bak", ".credentials.json", ".config/x/token", "secret.txt", "token.json", ".netrc.old", ".ssh/config", "node_modules/x.js", "ignored.txt", "login/hosts.yml"):
        put(folder, name, "SECRET\n")
    put(world.home, ".netrc", "SECRET\n")
    git(world.home, folder, "init", "-q", "--bare", "kept.git")
    git(world.home, folder / "kept.git", "config", "remote.origin.url", "https://SECRET@example.invalid/x.git")
    put(world.scratch, "elsewhere/x.txt", "SECRET\n")
    (folder / "link.txt").symlink_to(world.home / ".netrc")
    (folder / "links").symlink_to(world.scratch / "elsewhere")
    os.link(world.home / ".netrc", folder / "twin.txt")
    os.mkfifo(folder / "pipe")
    host = root.path / "host.json"  # a credential folder with an ordinary name, inside the folder that is opened
    host.write_text(json.dumps({**json.loads(host.read_text()), "controllerGithubConfigDir": str(folder / "login")}))


def prove_retired_folders(scratch):
    world = session_world(scratch)
    root = Root(world, "root", kind=None)
    folder = plain(world, "upgrade")
    profile, runs = folder / "profile", folder / "history"
    path = root.path / "host.json"
    data = json.loads(path.read_text())
    data.update(agentUser="retired", agentHome="/retired", sudoBin="/retired/sudo", claudeConfigDir=str(profile), runsDir=str(runs))
    path.write_text(json.dumps(data))
    hidden = hidden_paths(root.path, load_host(root.path))
    require({profile, runs} <= set(hidden.dirs), "eval lacks retired account exclusions")
    put(profile, "settings.json", "SECRET\n")
    put(runs, "notes.txt", "SECRET\n")
    put(folder, "note.txt", "KEPT\n")
    api = FolderApi(root)
    with api.running():
        api.open(profile, 422)
        api.open(runs, 422)
        api.open(folder)
    held = answered(root, "app", 1)
    require(b"SECRET" not in held and b"KEPT" in held, "the upgraded worker did not isolate retired account files")
    print("PASS an upgrade excludes the old profile and runs from eval, folder opening and snapshots")


def twins_aged(root):
    """Every capture is two days old, and so is one of the same name, of another folder that held the same files."""
    for capture in captures(root):
        twin = root.path / "clones/captured/twin" / capture.name
        shutil.copytree(capture, twin)
        for old in (capture, twin):
            os.utime(old, (time() - 2 * DAY,) * 2)


def prove_plain_folder(scratch):
    world = session_world(scratch)
    root = Root(world, "root", kind=None)
    folder = plain(world, "notes")
    with_secrets(world, root, folder)
    before = as_it_is(folder)
    api = FolderApi(root)
    with api.running():
        project = api.open(folder)
        change = api.send("POST", "/api/issues", 201, {"projectId": project["id"], "title": "Rename it", "description": "Rename it", "stage": "plan"})
    files = profiles(root)
    scope = {"model": SCOPE_MODEL, "tools": list(SCOPE_TOOLS), "output": {**SCOPE, "kind": "change"}}
    Path(f"{world.claude}.json").write_text(json.dumps({"sessions": [scope]}))
    result = root.run("worker", "--repo", "app", "--until-idle")
    require_exit(result, 0, "a change asked of a folder with no git")
    require_parked(root, change["issue"]["identifier"], "`git init` and commit", "In app run")
    require(str(folder) not in json.dumps(query(root, "SELECT result FROM claims")), "a change's park tells a path")

    held = answered(root, "app", 1)
    require(b"SECRET" not in held and b"KEPT" in held and b"EARLIER" in held, f"the session held {held!r}")
    require(held.endswith(b".gitignore\ngone.txt\nlater.txt\nmodels/Head/a.txt\nmodels/Objects/a.txt\nmodels/Refs/a.txt\nnote.txt\nsub/page.md\n"), f"the session was given {held!r}")
    require(as_it_is(folder) == before, "the folder was changed")
    prompt = Path(f"{world.claude}.prompt-0").read_text()
    require(all(f"'{name}'" in prompt for name in (".env", "kept.git", "node_modules", "sub/.ENV", r"two\\nlines.env")) and "'login'" not in prompt and "twin.txt" not in prompt
            and "what .gitignore names" in prompt, f"the brief does not say what was left out, or says what is private: {prompt[-2500:]}")
    (first,) = captures(root)
    answered(root, "app", 1)
    require(captures(root) == [first], "the same files were captured twice")

    put(folder, "note.txt", "KEPT\nedited\n")
    (folder / "gone.txt").unlink()
    put(folder, ".gitignore", "!.env\nignored.txt\nlater.txt\n")
    before = as_it_is(folder)
    held = answered(root, "app", 2)
    require(b"edited" in held and b"EARLIER" not in held and b"SECRET" not in held, f"after an edit the session held {held!r}")
    git(world.home, folder, "init", "-q", "-b", "main")
    answered(root, "app", 2)
    require(len(captures(root)) == 2, f"a repository with no commit was not read as the same files: {captures(root)}")
    require({path: seen for path, seen in as_it_is(folder).items() if ".git" not in path.parts and path != folder}
            == {path: seen for path, seen in before.items() if path != folder}, "the folder was changed")
    for capture in captures(root):
        require(b"SECRET" not in subprocess.run(["git", f"--git-dir={capture}", *OBJECTS.split()[1:]], capture_output=True, check=True).stdout, "a capture holds a secret")

    put(folder, "note.txt", "KEPT\nedited\ncommitted\n")
    git(world.home, folder, "add", "note.txt")
    git(world.home, folder, "commit", "-q", "-m", "first")
    put(folder, "note.txt", "not committed\n")
    held = answered(root, "app", 3)
    require(git(world.home, folder, "rev-parse", "HEAD").encode() in held, f"after a commit the session did not read it: {held!r}")
    require(b"EARLIER" not in held and b"sub/page.md" not in held and len(captures(root)) == 2, f"the first git session held {held!r}")
    twins_aged(root)
    answered(root, "app", 3)
    require(not captures(root), "the copies of a folder that has a commit by now were kept for good")
    require(profiles(root) == files, "the folder was opened again")
    root.require_clean("a plain folder")
    print("PASS a folder with no git is opened and answered from its files, after an edit from the edited ones, after git init still, and after a commit from that "
          "commit; nothing is written there; no secret name, protected path, link, FIFO, ignored or deleted file is in a clone; a change parks saying to run git init")


def many(folder, count, make):
    parent = os.open(folder, os.O_RDONLY)
    try:
        for number in range(count):
            make(str(number), dir_fd=parent)
    finally:
        os.close(parent)


def touch(name, dir_fd):
    os.close(os.open(name, os.O_CREAT | os.O_WRONLY, dir_fd=dir_fd))


def sparse(path, size):
    path.touch()
    os.truncate(path, size)


def growing(root, path, stop):
    """Grow the file once the worker is copying it."""
    while not any((root.path / "clones/captured").glob(f"staging*/files/{path.name}")) and not stop.is_set():
        sleep(0.001)
    os.truncate(path, 400_000_000)


def uncopied(world):
    """Each folder that is not read, by name, with what its park says."""
    names = ("files", "bytes", "entries", "grows", "shut", "damaged", "branches", "pointed", "shared", "bare", "endless", "nul", "long", "device", "lost", "sha256")
    found = {name: plain(world, name) for name in names}
    many(found["files"], 20_001, touch)
    many(found["entries"], 100_001, os.mkdir)
    sparse(found["bytes"] / "big.bin", 201_000_000)
    sparse(found["grows"] / "log.bin", 190_000_000)
    put(found["shut"], "inner/x.txt", "x\n")
    for name in ("damaged", "branches"):
        put(found[name], "x.txt", "x\n")
        git(world.home, found[name], "init", "-q", "-b", "main")
    (found["damaged"] / ".git/HEAD").write_text("junk\n")
    commit(world, found["branches"], "committed")
    git(world.home, found["sha256"], "init", "-q", "-b", "main", "--object-format=sha256")
    commit(world, found["sha256"], "committed")
    secret = world.home / ".ssh"
    put(secret, "plain/app/x.txt", "x\n")
    found["private"] = secret / "plain/app"
    git(world.home, secret, "init", "-q", "-b", "main", "app")
    commit(world, secret / "app", "secret")
    put(found["pointed"], ".git", f"gitdir: {secret / 'app/.git'}\n")
    put(found["shared"], ".git/HEAD", "ref: refs/heads/main\n")
    put(found["shared"], ".git/commondir", f"{secret / 'app/.git'}\n")
    git(world.home, found["bare"], "init", "-q", "--bare")
    git(world.home, found["bare"], "config", "remote.origin.url", "https://SECRET@example.invalid/x.git")
    (found["bare"] / "refs/heads").rmdir()
    (found["bare"] / "refs/tags").rmdir()
    (found["bare"] / "refs").rmdir()  # as a copy that keeps no empty folder leaves it
    sparse(found["endless"] / ".git", 1 << 40)
    (found["nul"] / ".git").write_bytes(f"gitdir: {secret / 'app/.git'}".encode() + b"\0x\n")
    put(found["long"], ".git/HEAD", "ref: refs/heads/main\n")
    put(found["long"], ".git/commondir", f"{secret / 'app/.git'}{'/objects/..' * 200}\n")  # longer than a path may be opened whole, and git follows it
    put(found["device"], ".git/HEAD", "ref: refs/heads/main\n")
    (found["device"] / ".git/commondir").symlink_to("/dev/zero")
    put(found["lost"], ".git", "gitdir: /nowhere/.git\n")
    found["swapped"] = world.scratch / "swapped/app"
    found["swapped"].parent.mkdir()
    found["swapped"].symlink_to(secret / "app")
    return found, {"files": "20,000 files", "bytes": "200 MB", "entries": "100,000 files and folders", "grows": "200 MB", "shut": "'inner' cannot be copied: Permission denied",
                   "damaged": "not a git repository", "branches": "HEAD", "bare": "a bare git repository", "endless": "its .git is too long", "nul": "its .git holds a NUL", "device": "its commondir is not a regular file", "lost": "its .git names a place that cannot be read", "sha256": "names objects by SHA-256", **dict.fromkeys(("private", "pointed", "shared", "long", "swapped"), "private to Lattice")}


def prove_refused_folders(scratch):
    """Each parks its own ask with the reason and leaves no copy; none strikes the worker, and the healthy folder beside them is answered."""
    world = session_world(scratch)
    root = Root(world, "root", kind=None)
    found, why = uncopied(world)
    well = plain(world, "well")
    put(well, "note.txt", "well\n")
    for name, folder in (*found.items(), ("well", well)):
        opened(root, name, folder)
    parked = {name: ask(root, name)[1] for name in found}
    question, issue = ask(root, "well")
    script(world, (question, "note.txt:1@@HEAD", {}))
    shut = [found["shut"] / "inner", found["branches"] / ".git/refs/heads"]
    stop = Event()
    grower = Thread(target=growing, args=(root, found["grows"] / "log.bin", stop))
    grower.start()
    for path in shut:
        path.chmod(0)
    try:
        result = root.run("worker", "--until-idle")
    finally:
        stop.set()
        grower.join()
        for path in shut:
            path.chmod(0o700)
    require_exit(result, 0, "a worker over folders that cannot be copied")
    lines = result.stdout.splitlines()
    require(f"done {issue} answer" in lines and not any(line.startswith("retry ") for line in lines) and not root.journal().get("infraStreak"), f"{lines} {result.stderr!r}")
    for name, reason in why.items():
        require_parked(root, parked[name], reason)
    require(len(captures(root)) == 1, f"a refused folder left {captures(root)}")
    print("PASS 20,001 files, 201 MB, 100,001 empty folders, a file that grows while it is copied, an unreadable folder inside, a damaged .git, one whose branches "
          "cannot be read, a bare repository, a .git file of a terabyte, with a NUL or naming no place, a commondir that is a device, one that names objects by SHA-256, and a folder in a credential folder or whose link, .git file or shared git directory leads into one each park their own ask with the reason and publish nothing")


def prove_deep_folder(scratch):
    """With the 256 open files a macOS service may have, a folder nested 280 deep parks its ask and the next folder is answered, though a copy
    an earlier worker left is too deep for this one to delete."""
    world = session_world(scratch)
    root = Root(world, "root", kind=None)
    deep, well = plain(world, "deep"), plain(world, "well")
    left = root.path / "clones/captured/staging/files"
    left.mkdir(parents=True)
    for folder in (deep, left):
        nested(folder, 280)
    put(well, "note.txt", "well\n")
    for name, folder in (("deep", deep), ("well", well)):
        opened(root, name, folder)
    parked = ask(root, "deep")[1]
    question, issue = ask(root, "well")
    script(world, (question, "note.txt:1@@HEAD", {}))
    limit = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (256, limit[1]))  # the worker inherits it
    try:
        result = root.run("worker", "--until-idle")
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, limit)
    require(result.returncode == 0 and f"done {issue} answer" in result.stdout.splitlines(), f"{result.stdout!r} {result.stderr[-900:]!r}")
    require_parked(root, parked, "nested too deep")
    require(not list((root.path / "clones/captured").glob("staging?*")), "a copy was left")
    subprocess.run(["rm", "-rf", str(deep), str(left)], check=True)
    print("PASS a folder nested too deep for a worker with 256 open files parks its ask, and neither it nor an old copy as deep stops the next folder")


def nested(folder, depth):
    here = os.open(folder, os.O_RDONLY)
    for _ in range(depth):
        os.mkdir("d", dir_fd=here)
        touch("t", here)
        inner = os.open("d", os.O_RDONLY, dir_fd=here)
        os.close(here)
        here = inner
    os.close(here)


AT_OPEN = {}  # what to do, once, as this process opens a path of that name: a change made between a look at a folder and its opening


def at_open(event, args):
    if event == "open" and isinstance(args[0], (str, Path)) and (act := AT_OPEN.pop(str(args[0]), None)):
        act()


def prove_changed_between(scratch):
    """The folder around it becomes a link into a credential folder after the check: nothing is read. A subfolder goes after it is listed: it is skipped."""
    world = session_world(scratch)
    root = Root(world, "captured", kind=None)  # a name that is also a folder's under `clones`
    folder = plain(world, "notes")
    put(folder, "note.txt", "KEPT\n")
    put(folder, "passing/x.txt", "x\n")
    secret = world.home / ".ssh"
    put(secret, "plain/app/inner.txt", "SECRET\n")
    controller = Controller(root.state / "controller-home", world.gh, world.host / "controller-gh", root.runs, protected=(secret,))
    read = partial(rundir.refresh_clone, root.path, controller, str(folder), checked_out=True)

    def swap():
        folder.parent.rename(folder.parent.with_name("away"))
        folder.parent.symlink_to(secret / "plain")

    sys.addaudithook(at_open)
    AT_OPEN[str(folder)] = swap
    try:
        found = read()
    except rundir.FolderError as error:
        require("private to Lattice" in str(error), f"refused for {error}")
    else:
        raise AssertionError(f"a credential folder was copied to {found}")
    require(not AT_OPEN and not captures(root), "the folder was not swapped, or something was published")
    folder.parent.unlink()
    folder.parent.with_name("away").rename(folder.parent)
    AT_OPEN["passing"] = partial(shutil.rmtree, folder / "passing")
    found = read()
    require(not AT_OPEN and git(world.home, found, "ls-tree", "-r", "--name-only", "refs/lattice/HEAD") == "note.txt", "a subfolder that went was not passed over")
    hub = rundir.refresh_clone(root.path, controller, GITHUB)
    require(rundir.is_capture(found) and not rundir.is_capture(hub), "a clone in a root named captured is taken for a capture")
    print("PASS a folder whose parent becomes a link into a credential folder as it is opened is not read; a subfolder gone since it was listed is passed over")


def prove_capture_chosen(scratch):
    """An ask keeps the capture it chose, though the folder is captured again before its checkout and that capture was first made days ago."""
    world = session_world(scratch)
    root = Root(world, "root", kind=None)
    folder = plain(world, "notes")
    put(folder, "note.txt", "one\n")
    opened(root, "notes", folder)
    targets, read_only = member_targets(project_named("notes", root.path / "repos"))
    controller = partial(Controller, root.state / "controller-home", world.gh, world.host / "controller-gh", root.runs)
    session = partial(ReadOnlySession, root.path, runner=None, targets=targets, read_only=read_only, role="oracle", difficulty="low", tools=ORACLE_TOOLS, schema={})
    asking = session(controller=controller(protected=()))

    def aged(base):
        (member,) = base.members
        os.utime(member.clone, (time() - 2 * DAY,) * 2)
        return member.clone

    old = aged(asking.capture_base())
    chosen = asking.capture_base()
    require(chosen.members[0].clone == old, "the same files were captured twice")
    put(folder, "note.txt", "one\ntwo\n")
    later = asking.capture_base()
    run = rundir.prepare_members(root.path, asking.controller, "chosen-1", chosen.checkouts())
    require((run.repo / "app/note.txt").read_text() == "one\n" and git(world.home, run.repo / "app", "rev-parse", "HEAD") == chosen.members[0].head, "the ask was given another capture's tree")
    require([asking.line_counts(base)("app/note.txt") for base in (chosen, later)] == [1, 2], "a citation is not checked against the capture its ask chose")
    rundir.remove(run)
    aged(chosen)
    put(folder, "note.txt", "one\ntwo\nthree\n")
    newest = asking.capture_base()
    require(set(captures(root)) == {later.members[0].clone, newest.members[0].clone}, f"the captures kept are {captures(root)}")
    for number in range(21):
        put(folder, f"{number}.env", "x\n")
    (fuller,) = asking.capture_base().members
    said = git(world.home, fuller.clone, "log", "-1", "--format=%s", fuller.head)
    require("'0.env'" in said and " and 1 more." in said, f"the same files with others left out are said to be {said!r}")
    try:
        session(controller=controller()).capture_base()
    except rundir.FolderError:
        pass
    else:
        raise AssertionError("a controller that was not told what is private read a folder")
    shutil.rmtree(folder)
    print("PASS an ask's checkout and citations read the capture it chose though the folder was captured again since; one not returned for a day is deleted, "
          "a later one kept; a controller not told what is private reads nothing")


def prove_copy_kept_nowhere(scratch):
    """Where the copy cannot be kept, the folder is not blamed: the worker pauses until it can, and the ask is answered then."""
    world = session_world(scratch)
    root = Root(world, "root", kind=None)
    folder, clones = plain(world, "kept"), root.path / "clones"
    put(folder, "note.txt", "kept\n")
    opened(root, "kept", folder)
    question, issue = ask(root, "kept")
    script(world, (question, "note.txt:1@@HEAD", {}))
    clones.mkdir(mode=0o700, exist_ok=True)
    clones.chmod(0o500)
    try:
        result = root.run("worker", "--repo", "kept", "--until-idle")
    finally:
        clones.chmod(0o700)
    require(result.returncode == 3 and f"retry {issue} answer" in result.stdout and "park " not in result.stdout and root.journal().get("pauseReason") == "infra-streak",
            f"{result.returncode} {result.stdout!r} {result.stderr!r} {root.journal()}")
    require(str(root.path) not in json.dumps(query(root, "SELECT end_reason, result FROM claims")), f"a reason tells where the root is: {root.claims()}")
    result = root.run("worker", "--repo", "kept", "--until-idle")
    require("resumed\n" in result.stdout and f"done {issue} answer" in result.stdout, f"{result.returncode} {result.stdout!r} {result.stderr!r}")
    print("PASS a copy that cannot be kept pauses the worker until it can, and parks no ask")


def main():
    with TemporaryDirectory() as raw:
        scratch = Path(raw).resolve()
        prove_plain_folder(scratch / "plain")
        prove_retired_folders(scratch / "upgrade")
        prove_refused_folders(scratch / "refused")
        prove_deep_folder(scratch / "deep")
        prove_changed_between(scratch / "changed")
        prove_capture_chosen(scratch / "chosen")
        prove_copy_kept_nowhere(scratch / "kept")


if __name__ == "__main__":
    main()
