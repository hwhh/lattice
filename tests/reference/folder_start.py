"""Prove that a change asked for in a git folder with a GitHub remote starts from the remote's default branch, never from the side branch checked out there, and
that the thread says so: through the real worker with the stand-in model CLI, the remote a local bare repository behind an insteadOf. The folder's own
files, index and refs stay as they were; the start is pinned once per ask, so every part of a split ask and a worker killed after the pin read the same one."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from folder_delivery import BUILD, CHECK, PM, SCOPED, as_left, branch_of, require_done, require_words, results, sessions
from folder_projects import held, session_world, started
from http_oracle import require
from lattice.worker.oracle import ORACLE_TOOLS
from parent_verify import block
from support.plan_world import CONTRACT, chunk, plan, review
from support.worker_world import GITHUB, Root, git, project_file, require_exit
from worker_plan import planning, scope
from worker_scope import SCOPE, query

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
    lat = finish(world, root, folder)
    require(base_of(root, lat) == tip, f"the change was built on {base_of(root, lat)}, not GitHub's main {tip}")
    ((_, said),) = started_notes(root)
    require(f"Started from main at {tip[:7]}" in said and "fetched from GitHub" in said and "your checked-out branch ci/x" in said
            and "uncommitted changes" in said, f"the thread says {said!r}")
    print("PASS a folder three commits behind GitHub with a side branch checked out and uncommitted work is built on GitHub's main tip; one comment names main, the commit and what "
          "was left out; the folder's files, index and refs are as they were")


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


def prove_diverged(scratch):
    """The folder's main is 1 ahead and 2 behind GitHub's, and it has no origin/HEAD."""
    world, root, folder = asked(scratch, "diverged", SCOPED, BUILD, CHECK, LIVE, PM)
    (folder / "mine.txt").write_text("mine\n")
    git(world.home, folder, "add", ".")
    git(world.home, folder, "commit", "-q", "-m", "mine")
    git(world.home, folder, "remote", "set-head", "origin", "-d")
    pushed(world, "one")
    tip = pushed(world, "two")
    lat = finish(world, root, folder)
    require(base_of(root, lat) == tip, f"the change was built on {base_of(root, lat)}, not GitHub's main {tip}")
    ((_, said),) = started_notes(root)
    require("1 commit on your main that GitHub does not have" in said, f"the thread says {said!r}")
    print("PASS a main one commit ahead and two behind starts from GitHub's, naming the commit left out, in a folder with no origin/HEAD")


def prove_pinned(scratch):
    """A split ask whose scope is killed after the start is pinned, with GitHub gaining a commit before the next run: both parts, and the one comment, keep the pinned start."""
    two = plan(chunk("contract", CONTRACT), chunk("api", ["lattice/api/insights.py"], ["contract"]))
    (first, first_check), (second, second_check) = block("contract.txt"), block("api.txt")
    second["commands"].insert(0, "test -f contract.txt")
    parts = [first, first_check, second, second_check, {**CHECK, "output": CHECK["output"]}, PM]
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


def prove_untracked(scratch):
    """A new file the owner has not added is work left out; one their .gitignore names is not."""
    world, root, folder = asked(scratch, "untracked", SCOPED, BUILD, CHECK, LIVE, PM)
    (folder / "draft.txt").write_text("not added yet\n")
    finish(world, root, folder)
    ((_, said),) = started_notes(root)
    require("Left out: uncommitted changes." in said, f"the thread says {said!r}")
    print("PASS an untracked file alone is reported as uncommitted changes left out")


def prove_question(scratch):
    """A question's answer reads the commit its thread names, though GitHub moved after the scope session."""
    cited = {"verdict": "answered", "findings": [], "answers": [{"index": 0, "answer": "As cited.", "evidence": []}]}
    scoped = {**SCOPED, "output": {**SCOPE, "kind": "question", "done_when": []}}
    world, root, folder = asked(scratch, "question", scoped, {"model": SCOPED["model"], "tools": list(ORACLE_TOOLS), "output": cited})
    pinned = pushed(world, "before")
    cited["answers"][0]["evidence"].append(f"before.txt:1@{pinned}")
    sessions(world, scoped, {"model": SCOPED["model"], "tools": list(ORACLE_TOOLS), "output": cited})
    lat = root.identifier
    require(root.ticks(1) == [f"advance {lat} plan"], f"not scoped: {root.claims()}")
    later = pushed(world, "later")
    require_words(root.run("worker", "--repo", "lattice", "--until-idle"), f"done {lat} answer", "idle")
    ((_, said),) = started_notes(root)
    ((answered,),) = query(root, "SELECT result FROM claims WHERE stage = 'answer'")
    require(pinned[:7] in said and json.loads(answered)["head"] == pinned and later not in answered, f"the thread says {said!r}; the answer read {answered}")
    print("PASS a question is answered at the commit its thread names, though GitHub gained a commit after the scope session")


PROOFS = (prove_behind_on_a_side_branch, prove_unreachable, prove_diverged, prove_pinned, prove_signed_out, prove_untracked, prove_question)


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-folder-start-") as scratch:
        for number, prove in enumerate(PROOFS):
            prove(Path(scratch).resolve() / str(number))
