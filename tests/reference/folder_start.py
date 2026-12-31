"""Prove that a change asked for in a git folder with a GitHub remote starts from the remote's default branch, never from the side branch checked out there, and
that the thread says so: through the real worker with the stand-in model CLI, the remote a local bare repository behind an insteadOf. The folder's own
files, index and refs stay as they were; the start is pinned once per ask, so every part of a split ask and a worker killed after the pin read the same one."""

from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Thread

from folder_delivery import BUILD, CHECK, PM, SCOPED, as_left, branch_of, controller_of, require_done, require_words, results, sessions
from folder_projects import commit, held, repository, session_world, started
from http_oracle import require
from lattice.runner import rundir
from lattice.stages.readonly import MemberBase, ReadOnlyBase
from lattice.state.completion_inputs import MAX_START, completion_input
from lattice.state.result_json import MAX_RESULT_BYTES, result_size
from lattice.worker.oracle import ORACLE_TOOLS
from parent_verify import AUDIT, block
from project_files import FolderApi
from support.plan_world import CONTRACT, chunk, plan, review
from support.worker_world import GITHUB, Root, git, project_file, require_exit
from worker_plan import near_cap, planning, scope
from worker_scope import INFORMATION_CHECK, SCOPE, query
from worker_verify import report, row

BOTH = "test -s contract.txt && test -s api.txt"
LIVE = {**CHECK, "output": {**CHECK["output"], "summary": "**I checked it.**"}}


def pushed(world, name):
    """A commit on GitHub's main that no folder has fetched."""
    work = world.scratch / "work"
    (work / f"{name}.txt").write_text(f"{name}\n")
    git(world.home, work, "add", ".")
    git(world.home, work, "commit", "-q", "-m", name)
    git(world.home, work, "push", "-q", "origin", "main")
    return git(world.home, work, "rev-parse", "HEAD")


def asked(scratch, name, *entries):
    """A world whose project `lattice` is a clone of GitHub's main, named by its URL, with one change filed and its sessions."""
    world = session_world(scratch)
    root = Root(world, "root", kind=None)
    folder = world.scratch / name / "app"
    git(world.home, world.scratch, "clone", "-q", str(world.origin), str(folder))
    git(world.home, folder, "remote", "set-url", "origin", f"https://github.com/{GITHUB}.git")
    (root.path / "repos/lattice.json").write_text(json.dumps(project_file({"local": str(folder)})))
    root.identifier = root.run("change", "--repo", "lattice", "Add the change file").stdout.strip()
    sessions(world, *entries)
    return world, root, folder


def started_notes(root):
    """Every comment of the project that says where work started, by issue."""
    return query(root, "SELECT p.key || '-' || i.number, c.body FROM issue_comments c JOIN issues i ON i.id = c.issue_id JOIN projects p ON p.id = i.project_id "
                         "WHERE c.body LIKE 'Started from %'")


def base_of(root, identifier):
    return next(result["base"] for stage, following, result in results(root, identifier) if (stage, following) == ("build", "verify"))


def finish(world, root, folder):
    """The ask runs to its end: its words, and the branch at the verified head with nothing else in the folder moved."""
    lat, branch = root.identifier, branch_of(root, root.identifier)
    left = as_left(folder, branch)
    require_words(root.run("worker", "--repo", "lattice", "--until-idle"), f"advance {lat} plan", f"advance {lat} build", f"advance {lat} verify",
                  f"advance {lat} merge", f"done {lat} verify", "idle")
    require_done(world, root, folder, branch, left)
    return lat


def prove_local_only(scratch):
    world, root, folder = asked(scratch, "local", SCOPED, BUILD, CHECK, PM)
    path = root.path / "host.json"
    host = json.loads(path.read_text())
    for key in ("ghBin", "controllerGithubConfigDir", "impeccableBin"):
        del host[key]
    path.write_text(json.dumps(host))
    world.gh.unlink()
    world.impeccable.unlink()
    pushed(world, "remote")
    git(world.home, folder, "checkout", "-q", "-b", "side")
    git(world.home, folder, "commit", "--allow-empty", "-qm", "local")
    head = git(world.home, folder, "rev-parse", "HEAD")
    lat = finish(world, root, folder)
    require(base_of(root, lat) == head and "checked out" in started_notes(root)[0][1], "did not start from the local HEAD")
    print("PASS with no GitHub integration or Impeccable a folder with a GitHub origin reads and delivers from the checked-out commit")


def prove_behind_on_a_side_branch(scratch):
    """Three commits behind GitHub, a side branch checked out, a file staged and another dirty."""
    world, root, folder = asked(scratch, "side", SCOPED, BUILD, CHECK, LIVE, PM)
    tip = [pushed(world, name) for name in ("one", "two", "three")][-1]
    git(world.home, folder, "checkout", "-q", "-b", "ci/x")
    (folder / "ci.txt").write_text("a side branch's own work\n")
    git(world.home, folder, "add", ".")
    git(world.home, folder, "commit", "-q", "-m", "ci experiment")
    (folder / "src/server/db.ts").write_text("staged\n")
    git(world.home, folder, "add", "src/server/db.ts")
    (folder / "lattice/state/database.py").write_text("dirty\n")
    os.utime(folder / "ci.txt", (0, 0))  # its stat no longer matches the index, its content does: a status that may lock rewrites the index, which `finish` sees
    lat = finish(world, root, folder)
    require(base_of(root, lat) == tip, f"the change was built on {base_of(root, lat)}, not GitHub's main {tip}")
    ((_, said),) = started_notes(root)
    require(said == f"Started from main at {tip[:7]}, fetched from GitHub. Left out: your checked-out branch ci/x and uncommitted changes.",
            f"the thread says {said!r}")
    print("PASS a folder three commits behind GitHub with a side branch checked out and uncommitted work is built on GitHub's main tip; one comment, whole, names main, the commit and what "
          "was left out and claims no commit of the folder's missing from GitHub; the folder's files, index (a stat-dirty file included) and refs are as they were")


def prove_unreachable(scratch):
    """GitHub does not answer: the newer of the folder's main and the main it last fetched, and the thread says GitHub was not reached."""
    world, root, folder = asked(scratch, "away", SCOPED, BUILD, CHECK, LIVE, PM)
    fetched = pushed(world, "fetched")
    git(world.home, folder, "fetch", "-q", "origin")
    pushed(world, "unseen")
    world.origin.rename(world.origin.with_name("gone.git"))
    lat = finish(world, root, folder)
    require(base_of(root, lat) == fetched, f"the change was built on {base_of(root, lat)}, not the main the folder last fetched {fetched}")
    ((_, said),) = started_notes(root)
    require(f"Started from main at {fetched[:7]}" in said and "GitHub could not be reached" in said, f"the thread says {said!r}")
    print("PASS with GitHub unreachable the change starts from the newer of the folder's main and its last-fetched origin/main, the thread says GitHub could not be reached, and the ask finishes")


def prove_odd_default(scratch):
    """A default branch with a name git takes and Lattice would never give, a leading `-` included, is where the ask starts, with GitHub answering and without."""
    odd = "-dév+1.x#%41)"
    for name in ("odd", "odd-away"):
        scratch.mkdir(exist_ok=True)
        world, root, folder = asked(scratch / name, name, SCOPED)
        tip = pushed(world, "newest")
        for repo, start in ((world.origin, tip), (folder, git(world.home, folder, "rev-parse", "HEAD"))):
            git(world.home, repo, "update-ref", f"refs/heads/{odd}", start)
            git(world.home, repo, "symbolic-ref", "HEAD", f"refs/heads/{odd}")
            git(world.home, repo, "update-ref", "-d", "refs/heads/main")
        if name == "odd-away":
            tip = git(world.home, folder, "rev-parse", "HEAD")
            git(world.home, folder, "update-ref", f"refs/remotes/origin/{odd}", tip)
            git(world.home, folder, "symbolic-ref", "refs/remotes/origin/HEAD", f"refs/remotes/origin/{odd}")
            world.origin.rename(world.origin.with_name("gone.git"))
        require(root.ticks(1) == [f"advance {root.identifier} plan"], f"{name}: {root.claims()}")
        ((_, said),) = started_notes(root)
        require(f"Started from {odd} at {tip[:7]}" in said, f"{name}: the thread says {said!r}")
    print("PASS a default branch whose name Lattice would never give is where an ask starts, with GitHub answering and without")


def card_of(root):
    """The one repo of the Publish card the ask page gets from the trace of the finished ask."""
    api = FolderApi(root)
    with api.running():
        return api.send("GET", f"/api/issues/{root.identifier}/trace", 200)["publish"]["repos"][0]


def away(scratch, name, mine, forgotten=False):
    """GitHub does not answer, and the folder holds the commits `mine` that it never pushed; `forgotten` takes away what it last fetched. The ask runs to its end: its base, the thread's words and the card."""
    world, root, folder = asked(scratch, name, SCOPED, BUILD, CHECK, LIVE, PM)
    for subject in mine:
        (folder / f"{subject}.txt").write_text(f"{subject}\n")
        git(world.home, folder, "add", ".")
        git(world.home, folder, "commit", "-q", "-m", subject)
    if forgotten:
        git(world.home, folder, "update-ref", "-d", "refs/remotes/origin/main")
        git(world.home, folder, "remote", "set-head", "origin", "-d")
    world.origin.rename(world.origin.with_name("gone.git"))
    lat = finish(world, root, folder)
    require(base_of(root, lat) == git(world.home, folder, "rev-parse", "main"), f"the change was built on {base_of(root, lat)}, not the folder's main")
    ((_, said),) = started_notes(root)
    return said, card_of(root)


def prove_unreachable_ahead(scratch):
    """Three commits of the owner's past what the folder last fetched: the thread and the card name them, counted against that."""
    said, card = away(scratch, "ahead", ("one", "two", "three"))
    require("GitHub could not be reached" in said and "Included: 3 commits not pushed yet" in said, f"the thread says {said!r}")
    require(card["commits"] == ["three", "two", "one"] and card["moreCommits"] == 0 and card["commitsUnknown"] is False, f"the card says {card}")
    print("PASS with GitHub unreachable the three commits of the folder's past what it last fetched are told in the thread and listed on the card, newest first")


def prove_unreachable_unfetched(scratch):
    """GitHub does not answer and the folder never fetched from it: the number of commits is not known, and the thread and the card say so."""
    said, card = away(scratch, "unfetched", ("mine",), forgotten=True)
    require("GitHub could not be reached" in said and "May include commits of yours that are not pushed yet" in said and "Included:" not in said, f"the thread says {said!r}")
    require(card["commits"] == [] and card["moreCommits"] == 0 and card["commitsUnknown"] is True, f"the card says {card}")
    print("PASS with GitHub unreachable and nothing ever fetched the thread says the folder may include commits not pushed yet, and the card says they cannot be counted")


def prove_long_plan(scratch):
    """A plan whose display text fills the stored result's cap still publishes with the record of the owner's unpushed commits: the prose is cut to leave room for it."""
    two = plan(chunk("contract", CONTRACT), chunk("api", ["lattice/api/insights.py"], ["contract"]))
    world, root, folder = asked(scratch, "long", scope())
    for subject in ("one", "two"):
        (folder / f"{subject}.txt").write_text(f"{subject}\n")
        git(world.home, folder, "add", ".")
        git(world.home, folder, "commit", "-q", "-m", subject)
    sessions(world, scope(), planning(near_cap(two, 16)), planning(review("pass")))
    require(root.ticks(1) == [f"advance {root.identifier} plan"], f"a plan that fills the cap did not publish: {root.claims()}")
    ((stored,),) = query(root, "SELECT result FROM claims WHERE stage = 'plan' AND state = 'completed'")
    stored = json.loads(stored)
    require(stored["proseCut"] is True and result_size(stored) <= MAX_RESULT_BYTES, "the prose was not cut to fit")
    require(stored["start"] == [{"folder": "app", "commits": ["two", "one"], "unpushed": 2}], f"the plan records the start {stored.get('start')}")
    print("PASS a plan that fills the stored result's cap publishes with its prose cut, and the owner's two unpushed commits recorded beside it")


def diverged(scratch, ahead, plural):
    """The folder's main is `ahead` commits ahead of GitHub's and 2 behind it, and it has no origin/HEAD."""
    world, root, folder = asked(scratch, "diverged", SCOPED, BUILD, CHECK, LIVE, PM)
    for name in ("mine", "mine too")[:ahead]:
        (folder / f"{name}.txt").write_text("mine\n")
        git(world.home, folder, "add", ".")
        git(world.home, folder, "commit", "-q", "-m", name)
    git(world.home, folder, "remote", "set-head", "origin", "-d")
    pushed(world, "one")
    tip = pushed(world, "two")
    lat = finish(world, root, folder)
    require(base_of(root, lat) == tip, f"the change was built on {base_of(root, lat)}, not GitHub's main {tip}")
    ((_, said),) = started_notes(root)
    require(said == f"Started from main at {tip[:7]}, fetched from GitHub. Left out: {plural} on your main that GitHub does not have.", f"the thread says {said!r}")
    print(f"PASS a main {plural} ahead and two behind starts from GitHub's, naming the commit{'s' * (ahead > 1)} left out in the whole comment, in a folder with no origin/HEAD")


def prove_diverged_by_one(scratch):
    diverged(scratch, 1, "1 commit")


def prove_diverged_by_two(scratch):
    diverged(scratch, 2, "2 commits")


def prove_pinned(scratch):
    """A split ask whose scope is killed after the start is pinned, with GitHub gaining a commit before the next run: both parts, and the one comment, keep the pinned start."""
    two = plan(chunk("contract", CONTRACT), chunk("api", ["lattice/api/insights.py"], ["contract"]))
    (first, first_check), (second, second_check) = block("contract.txt"), block("api.txt")
    second["commands"].insert(0, "test -f contract.txt")
    whole = {"commands": [BOTH], "output": report("verified", [row("d1", BOTH), row("d2", BOTH)])}  # the ask as a whole
    parts = [first, first_check, second, second_check, whole, AUDIT, PM]
    world, root, folder = asked(scratch, "pinned", {**scope(), "hold": True})
    pinned = pushed(world, "before")
    worker = started(root, "--until-idle")
    try:
        held(worker, Path(f"{world.claude}.held-0-0"))
    finally:
        worker.kill()
        worker.wait()
        Path(f"{world.claude}.release-0-0").touch()
    later = pushed(world, "later")
    sessions(world, scope(), planning(two), planning(review("pass")), *parts)
    result = root.run("worker", "--repo", "lattice", "--until-idle")
    require_exit(result, 0, "the split ask")
    require("done LAT-1 verify" in result.stdout.splitlines(), f"the split ask did not finish: {result.stdout!r}")
    branch = branch_of(root, root.identifier)
    bases = {identifier: base_of(root, identifier) for identifier, in query(root, "SELECT p.key || '-' || i.number FROM issues i JOIN projects p ON p.id = i.project_id WHERE i.parent_id IS NOT NULL")
             if any(stage == "build" for stage, *_ in results(root, identifier))}
    require(pinned in bases.values() and later not in bases.values(), f"the parts were built on {bases}, not on {pinned}")
    ours = git(world.home, folder, "rev-list", branch)
    require(pinned in ours.split() and later not in ours.split(), "the ask's branch does not stand on the pinned start alone")
    notes = started_notes(root)
    require(len(notes) == 1 and notes[0][0] == root.identifier and pinned[:7] in notes[0][1], f"the thread says {notes}")
    print("PASS a worker killed after the start was pinned, and GitHub gaining a commit, leave both parts of a split ask on the pinned start and one comment on the ask")


def prove_no_remote(scratch):
    """A folder with no remote, a detached commit checked out: once the split ask is planned the owner commits to a side branch there, and gives the folder a remote once a part is built. Both parts keep the commit the ask started from."""
    first, second = block("contract.txt"), block("api.txt")
    whole = {"commands": [BOTH], "output": report("verified", [row("d1", BOTH), row("d2", BOTH)])}
    two = plan(chunk("contract", CONTRACT), chunk("api", ["lattice/api/insights.py"]))
    world, root, folder = asked(scratch, "local", scope(), planning(two), planning(review("pass")), *first, *second, whole, AUDIT, PM)
    git(world.home, folder, "remote", "remove", "origin")
    git(world.home, folder, "checkout", "-q", "--detach")
    pinned = git(world.home, folder, "rev-parse", "HEAD")
    require(root.ticks(1) == ["advance LAT-1 plan"], f"not planned: {root.claims()}")
    git(world.home, folder, "checkout", "-q", "-b", "experiment")
    private = commit(world, folder, "the owner's own experiment").rpartition("@")[2]
    require(root.ticks(1)[0].endswith(" build"), f"no part was built: {root.claims()}")
    git(world.home, folder, "remote", "add", "origin", f"https://github.com/{GITHUB}.git")
    later = pushed(world, "later")
    result = root.run("worker", "--repo", "lattice", "--until-idle")
    require("done LAT-1 verify" in result.stdout.splitlines(), f"the split ask did not finish: {result.stdout!r}")
    branch = branch_of(root, "LAT-1")
    held_there = git(world.home, folder, "rev-list", branch).split()
    require(pinned in held_there and not {private, later} & set(held_there), "the ask's branch does not stand on the commit it started from alone")
    require({"contract.txt", "api.txt"} <= set(git(world.home, folder, "ls-tree", "--name-only", branch).split()), "a part is not on the ask's branch")
    notes = started_notes(root)
    require(len(notes) == 1 and pinned[:7] in notes[0][1], f"the thread says {notes}")
    print("PASS a split ask in a folder with no remote keeps the detached commit it started from, though the owner commits on a side branch before the first build and adds a remote after it")


class Refusing(BaseHTTPRequestHandler):
    """A GitHub that asks every request for a login."""

    def do_GET(self):
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="github"')
        self.end_headers()

    def log_message(self, *_):
        pass


def prove_signed_out(scratch):
    """GitHub asks for a login Lattice has not got: the ask finishes as a branch, the thread says why, and the worker is not paused."""
    world, root, folder = asked(scratch, "signedout", SCOPED, BUILD, CHECK, LIVE, PM)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Refusing)
    Thread(target=server.serve_forever, daemon=True).start()
    try:
        (root.state / "controller-home/.gitconfig").write_text(f'[url "http://127.0.0.1:{server.server_port}/"]\n\tinsteadOf = https://github.com/\n')
        lat = finish(world, root, folder)
    finally:
        server.shutdown()
        server.server_close()
    ((_, said),) = started_notes(root)
    require("sign in to GitHub" in said and "could not be reached" not in said, f"the thread says {said!r}")
    require("auth git-credential" in world.gh_calls.read_text() and not root.journal().get("paused"), f"gh was asked {world.gh_calls.read_text()!r}; the journal is {root.journal()}")
    require(base_of(root, lat) == git(world.home, folder, "rev-parse", "main"), "the change did not start from the folder's main")
    print("PASS with no GitHub login the ask finishes as a branch from the folder's main, the thread says Lattice could not sign in, and the worker is not paused")


def prove_login_asked(scratch):
    """Only a call that goes to GitHub is given the login: the first clone of a GitHub repository and the fetch of its main each ask GitHub's git for credentials (gh is
    asked `auth git-credential`) when GitHub refuses them, though a folder's git asks for none."""
    world = session_world(scratch)
    root = Root(world, "root", kind=None)
    controller = controller_of(world, root)
    home = root.state / "controller-home/.gitconfig"
    server = ThreadingHTTPServer(("127.0.0.1", 0), Refusing)
    Thread(target=server.serve_forever, daemon=True).start()
    refusing = f'[url "http://127.0.0.1:{server.server_port}/"]\n\tinsteadOf = https://github.com/\n'

    def asked_for_login(call):
        world.gh_calls.write_text("")
        home.write_text(refusing)
        try:
            call()
        except rundir.RunDirError:
            pass
        finally:
            home.write_text(world.instead_of)
        return "auth git-credential" in world.gh_calls.read_text()

    try:
        folder = repository(world, "login")
        commit(world, folder, "login")
        require(asked_for_login(lambda: rundir.refresh_clone(root.path, controller, GITHUB)), "the first clone of a GitHub repository asked for no login")
        rundir.refresh_clone(root.path, controller, str(folder))
        require(asked_for_login(lambda: rundir.fetch_main(root.path, controller, str(folder), GITHUB, "main")), "the fetch of GitHub's main asked for no login")
        require(not asked_for_login(lambda: rundir.refresh_clone(root.path, controller, str(folder))), "the fetch of a folder asked for a login")
    finally:
        server.shutdown()
        server.server_close()
    print("PASS the first clone of a GitHub repository and the fetch of its main are given the login, and the fetch of a folder is not")


def prove_untracked(scratch):
    """A new file the owner has not added is work left out; one their .gitignore names is not. The ask is planned a second time, as a build that cannot finish
    sends it back to: the thread still holds one comment of where it started."""
    world, root, folder = asked(scratch, "untracked", SCOPED, SCOPED, BUILD, CHECK, LIVE, PM)
    (folder / "draft.txt").write_text("not added yet\n")
    require(root.ticks(1) == [f"advance {root.identifier} plan"], f"not planned: {root.claims()}")
    with closing(sqlite3.connect(root.path / "db/lattice.sqlite")) as db, db:
        db.execute("UPDATE issues SET stage = 'plan' WHERE number = 1")
    finish(world, root, folder)
    notes = started_notes(root)
    require(len(notes) == 1 and "Left out: uncommitted changes." in notes[0][1], f"the thread says {notes}")
    print("PASS an untracked file alone is reported as uncommitted changes left out, and an ask planned twice has one comment of where it started")


def prove_filters(scratch):
    """Everything in the folder's config that would run a command during `git status` stays off, though status must re-hash each tracked file. The filters are a
    plain one, a required process one, one named `a=b` (which `-c` splits at the `=`), one with dots and a space in its name, and ones that arrive through
    `include.path`, an `includeIf` and `config.worktree`; and a fsmonitor and a hook."""
    world, root, folder = asked(scratch, "filters", SCOPED, BUILD, CHECK, LIVE, PM)
    ran = world.scratch / "ran"
    ran.mkdir()
    filters = {"plain": "plain", "proc": "proc", "eq": "a=b", "dotted": "dotted.name with space", "included": "included", "conditional": "conditional",
               "worktree": "worktree"}  # tracked file to the filter its attributes name
    names = tuple(filters)
    for name in names:
        pushed(world, name)
    git(world.home, folder, "pull", "-q", "--ff-only", "origin", "main")

    def on(name):
        return f"touch {ran}/{name}; cat"

    git_dir = folder / ".git"
    (git_dir / "extra.config").write_text(f'[filter "included"]\n\tclean = {on("included")}\n')
    (git_dir / "config.worktree").write_text(f'[filter "worktree"]\n\tclean = {on("worktree")}\n')
    with (git_dir / "config").open("a") as config:
        config.write(f'[extensions]\n\tworktreeConfig = true\n[core]\n\tfsmonitor = touch {ran}/fsmonitor; exit 1\n[include]\n\tpath = extra.config\n')
        config.write(f'[includeIf "gitdir:{git_dir}"]\n\tpath = conditional.config\n')
        config.write(f'[filter "plain"]\n\tclean = {on("plain")}\n[filter "proc"]\n\tprocess = touch {ran}/proc; exit 1\n\trequired = true\n')
        config.write(f'[filter "a=b"]\n\tclean = {on("eq")}\n[filter "dotted.name with space"]\n\tclean = {on("dotted")}\n')
    (git_dir / "conditional.config").write_text(f'[filter "conditional"]\n\tclean = {on("conditional")}\n')
    hook = git_dir / "hooks/post-index-change"
    hook.write_text(f"#!/bin/sh\ntouch {ran}/hook\n")
    hook.chmod(0o755)
    (git_dir / "info").mkdir(exist_ok=True)
    (git_dir / "info/attributes").write_text("".join(f"{name}.txt filter={chosen}\n" for name, chosen in filters.items()))
    for name in names:
        os.utime(folder / f"{name}.txt", (0, 0))  # each is stat-dirty and unchanged, so status hashes it through its filter
    try:
        finish(world, root, folder)
    finally:  # what ran is the finding, whatever else the start did
        require(not os.listdir(ran), f"the folder's config ran {sorted(os.listdir(ran))} during the start")
    ((_, said),) = started_notes(root)
    require("uncommitted" not in said, f"the thread says {said!r}")
    print("PASS filters, a fsmonitor and a hook in the folder's config, named plainly, with `=`, dots and a space, or through include.path, includeIf and config.worktree, "
          "run nothing while status re-hashes every tracked file, and the unchanged files are not called uncommitted changes")


def prove_unchecked(scratch):
    """Status cannot read the folder's index: the thread says Lattice could not check, and the ask goes on."""
    world, root, folder = asked(scratch, "unchecked", SCOPED, BUILD, CHECK, LIVE, PM)
    (folder / ".git/index").write_bytes(b"not an index")
    lat = finish(world, root, folder)
    ((_, said),) = started_notes(root)
    require(said == f"Started from main at {base_of(root, lat)[:7]}, from your folder, which has all of GitHub's. Lattice could not check for uncommitted changes.",
            f"the thread says {said!r}")
    print("PASS a folder whose status fails is not told to be clean: the comment says Lattice could not check for uncommitted changes, and the ask finishes")


def prove_question(scratch):
    """A question's answer reads the commit its thread names, though GitHub moved after the scope session."""
    cited = {"verdict": "answered", "findings": [], "answers": [{"index": 0, "answer": "As cited.", "evidence": []}]}
    scoped = {**SCOPED, "output": {**SCOPE, "kind": "question", "done_when": []}}
    world, root, folder = asked(scratch, "question", scoped, INFORMATION_CHECK, {"model": SCOPED["model"], "tools": list(ORACLE_TOOLS), "output": cited})
    pinned = pushed(world, "before")
    cited["answers"][0]["evidence"].append(f"before.txt:1@{pinned}")
    sessions(world, scoped, INFORMATION_CHECK, {"model": SCOPED["model"], "tools": list(ORACLE_TOOLS), "output": cited})
    lat = root.identifier
    require(root.ticks(1) == [f"advance {lat} plan"], f"not scoped: {root.claims()}")
    later = pushed(world, "later")
    require_words(root.run("worker", "--repo", "lattice", "--until-idle"), f"done {lat} answer", "idle")
    ((_, said),) = started_notes(root)
    ((answered,),) = query(root, "SELECT result FROM claims WHERE stage = 'answer'")
    require(pinned[:7] in said and json.loads(answered)["head"] == pinned and later not in answered, f"the thread says {said!r}; the answer read {answered}")
    print("PASS a question is answered at the commit its thread names, though GitHub gained a commit after the scope session")


def prove_bounded(_):
    """A project of many folders says where each started, in one text the queue takes: whole, or cut, never refused."""
    members = tuple(MemberBase(None, Path("/"), "0" * 40, False, f"Started from main at {number:07}, " + "fetched from GitHub. " * 40) for number in range(5))
    said = ReadOnlyBase(members).said
    require(len(said) == MAX_START and said.startswith("Started from main at 0000000"), f"the text is {len(said)} characters")
    completion_input({"token": "t", "outcome": "advanced", "nextStage": "build", "reason": "r", "result": {}, "start": said})
    print("PASS the start of a project of many folders is one text no longer than the queue takes, and the queue takes it")


PROOFS = (prove_local_only, prove_behind_on_a_side_branch, prove_unreachable, prove_odd_default, prove_unreachable_ahead, prove_unreachable_unfetched, prove_long_plan, prove_diverged_by_one, prove_diverged_by_two, prove_pinned, prove_no_remote, prove_signed_out, prove_login_asked, prove_untracked, prove_filters, prove_unchecked, prove_bounded, prove_question)


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-folder-start-") as scratch:
        for number, prove in enumerate(PROOFS):
            prove(Path(scratch).resolve() / str(number))
