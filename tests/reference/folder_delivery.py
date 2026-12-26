"""Prove that a change asked for in an opened git folder with no delivery settings ends as one verified branch there and that nothing else in the folder
moves, through the real API and worker with the stand-in model CLI: unsplit, split, and against an owner who makes, moves, replaces or checks out that branch."""

import asyncio
from contextlib import closing, contextmanager
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep

from folder_projects import commit, held, repository, require_no_paths, require_parked, session_world, started
from http_oracle import require
from parent_verify import AUDIT, api_block, block
from project_files import FolderApi, write
from support.agent_host import agent_in
from support.published import PLAN, publish, two
from support.worker_world import GITHUB, Root, git, project_file, require_exit
from worker_build import AGAIN, OPENED
from worker_scope import BUILD_MODEL, SCOPE, SCOPE_MODEL, query
from worker_verify import finding, report, row

from lattice.runner import rundir
from lattice.runner.askbranch import accept, deliver, receiving
from lattice.runner.guarded import TOOLS
from lattice.runner.session import Controller
from lattice.worker.scope import SCOPE_TOOLS

HOOKS = ("pre-receive", "update", "reference-transaction", "post-receive", "post-update", "push-to-checkout")
SCOPED = {"model": SCOPE_MODEL, "tools": list(SCOPE_TOOLS), "output": SCOPE}
PM = {"model": SCOPE_MODEL, "tools": [], "output": {"proposals": []}}


def sessions(world, *entries):
    """The sessions to come, in order, or each by its `match`."""
    for taken in world.host.glob("claude.taken*"):
        taken.unlink()
    Path(f"{world.claude}.json").write_text(json.dumps({"sessions": [{"model": BUILD_MODEL, "tools": list(TOOLS), **entry} for entry in entries]}))


def verified(*names):
    """A verify session of the one criterion of `SCOPE`, or of a parent."""
    checks = [f"test -f {name}" for name in names]
    return {"commands": checks, "output": report("verified", [row("d1", checks[0])])}


BUILD, CHECK = block("change.txt")[0], verified("change.txt")
AUTHOR = ("git config user.name agent", "git config user.email agent@example.test")  # a rebuild's merge is a commit, and Linux guesses no author


def asked(scratch, name, *entries):
    """A world whose project `lattice` is a folder given by its path alone, with uncommitted work, one change filed and its sessions."""
    world = session_world(scratch)
    root = Root(world, "root", kind=None)
    folder = worked_in(world, name)
    (root.path / "repos/lattice.json").write_text(json.dumps(project_file({"local": str(folder)})))
    root.identifier = root.run("change", "--repo", "lattice", "Add the change file").stdout.strip()
    sessions(world, *entries)
    return world, root, folder


def worked_in(world, name):
    """A folder mid-work: a staged file, a dirty one, an untracked one, another branch and a tag."""
    folder = repository(world, name)
    commit(world, folder, "committed")
    git(world.home, folder, "branch", "other")
    git(world.home, folder, "tag", "v1")
    (folder / "staged.txt").write_text("staged\n")
    git(world.home, folder, "add", "staged.txt")
    (folder / "note.txt").write_text("dirty\n")
    (folder / "untracked.txt").write_text("untracked\n")
    return folder


def hooked(folder, ran):
    """Give the folder every command its git could run as it takes a push, each saying in `ran` that it ran: hook files, hooks of its config and of one
    that includes, whose names a shell must never read, and the command that lists the refs of an alternate."""
    for hook in HOOKS:
        path = folder / ".git/hooks" / hook
        path.write_text(f"#!/bin/sh\necho {hook} >> '{ran}'\n")
        path.chmod(0o755)
    included = folder / ".git/included"
    for config, name in ((folder / ".git/config", f"a \"b\" 'c'; echo name >> '{ran}'; $(touch '{ran}') = .d"), (included, "Included")):
        for hook in HOOKS:
            subprocess.run(["git", "config", "--file", config, "--add", f"hook.{name}.event", hook], check=True)
        subprocess.run(["git", "config", "--file", config, f"hook.{name}.command", f"echo config >> '{ran}'; true"], check=True)
    for key, value in ((f"includeIf.gitdir:{folder}/.path", "included"), ("core.alternateRefsCommand", f"echo alternate >> '{ran}'; true"), ("core.excludesFile", "~/.ignored")):
        subprocess.run(["git", "config", "--file", folder / ".git/config", key, value], check=True)
    other = folder.with_name("alternate.git")
    subprocess.run(["git", "clone", "-q", "--bare", folder, other], check=True)
    (folder / ".git/objects/info/alternates").write_text(f"{other}/objects\n")


def as_left(folder, branch):
    """Every file of the folder and its git directory, but for the objects and the one branch Lattice may write."""
    apart = (".git/objects/", f".git/refs/heads/{branch}", f".git/logs/refs/heads/{branch}")
    return {str(path.relative_to(folder)): (path.lstat().st_mode, path.read_bytes()) for path in folder.rglob("*")
            if path.is_file() and not str(path.relative_to(folder)).startswith(apart)}


def branch_of(root, identifier):
    """`lattice/<ask>-<4 of its id>`, from the database."""
    ((name,),) = query(root, f"SELECT 'lattice/' || lower(p.key) || '-' || i.number || '-' || substr(i.id, 1, 4) FROM issues i JOIN projects p ON p.id = i.project_id "
                             f"WHERE p.key || '-' || i.number = '{identifier}'")
    return name


def tip(world, folder, branch):
    return git(world.home, folder, "for-each-ref", "--format=%(objectname)", f"refs/heads/{branch}")


def names_at(world, folder, branch):
    return set(git(world.home, folder, "ls-tree", "-r", "--name-only", branch).splitlines())


def results(root, identifier):
    """(stage, next stage, result) of each completed run of the issue, oldest first."""
    return [(stage, following, json.loads(result)) for stage, following, result in query(
        root, "SELECT c.stage, c.next_stage, c.result FROM claims c JOIN issues i ON i.id = c.issue_id JOIN projects p ON p.id = i.project_id "
              f"WHERE c.state = 'completed' AND p.key || '-' || i.number = '{identifier}' ORDER BY c.rowid")]


def answer(root, identifier, *argv):
    require_exit(root.run("answer", identifier, "Go on.", *argv), 0, "answer")


def require_words(result, *words):
    require(result.returncode == 0 and "Traceback" not in result.stderr and result.stdout == "".join(f"{word}\n" for word in words),
            f"the worker printed {result.stdout!r} {result.stderr!r}, not {words}")


def require_done(world, root, folder, branch, left):
    """The ask is done with its branch at the verified head, which the result names with no gate run, and nothing else moved."""
    lat = root.identifier
    runs = results(root, lat)
    head = next(result["head"] for stage, following, result in reversed(runs) if (stage, following) == ("verify", "merge"))
    stage, following, last = runs[-1]
    require((stage, following, last["head"], last["branch"], last["gate"]) == ("verify", None, head, branch, "none ran"), f"the ask ended {runs[-1]}")
    said = last["output"]["summary"]
    require(f"on the branch {branch} in app. No gate ran" in said, f"the owner is told {said!r}")
    require(tip(world, folder, branch) == head and as_left(folder, branch) == left, "the branch is not at the verified head, or something else moved")
    root.require_clean("delivered")


def prove_unsplit(scratch):
    """Opened and asked through the API, delivered by a cold worker."""
    world = session_world(scratch)
    root = Root(world, "root", kind=None)
    folder, ran = worked_in(world, "unsplit"), world.scratch / "hooks-ran"
    hooked(folder, ran)
    api = FolderApi(root)
    with api.running():
        project = api.open(folder)
        filed = api.send("POST", "/api/issues", 201, {"projectId": project["id"], "title": "Add it", "description": "Add it", "stage": "plan"})
    root.identifier = lat = filed["issue"]["identifier"]
    noted = {**CHECK["output"], "verdict": "rework", "findings": [finding("the list is in another order", severity="P2", lines=[("change.txt", 1)], criterion="before")],
             "summary": f"**I checked it.**\n**What:** {'x' * 540}"}
    sessions(world, SCOPED, BUILD, {**CHECK, "output": noted}, PM)  # no second check of the commit that landed, though a note was left on it
    branch = branch_of(root, lat)
    left = as_left(folder, branch)
    require_words(root.run("worker", "--repo", project["repo"], "--until-idle"), f"advance {lat} plan", f"advance {lat} build", f"advance {lat} verify", f"advance {lat} merge",
                  f"done {lat} verify", "idle")
    require(not ran.exists(), f"the folder's hooks ran: {ran.exists() and ran.read_text()}")
    require_done(world, root, folder, branch, left)
    require(names_at(world, folder, branch) == {"note.txt", "change.txt"}, "the branch holds uncommitted work")
    require("**I checked it.**" in results(root, lat)[-1][2]["output"]["summary"], "the agent's own summary was lost")
    shown = root.run("show", lat).stdout
    require(f"\nbranch: {branch}\ngate: none ran\n" in shown, f"show said {shown!r}")
    for number in (1, 2):
        prompt = Path(f"{world.claude}.prompt-{number}").read_text()
        require("no install command, toolchain or gate is named here" in prompt and "run the checks it has" in prompt and "owner's own gate" not in prompt and "\nInstall: \n" not in prompt,
                f"session {number} was not told plainly that the folder has no settings")
    require_no_paths(root, [lat])
    require_words(root.run("worker", "--repo", project["repo"], "--until-idle"), "idle")
    print("PASS a change in an opened git folder ends done with one branch lattice/<ask> at the verified head, named with no gate run; HEAD, index, "
          "dirty and untracked files, config and every other ref are byte-identical, no hook ran, and the sessions are told there are no settings")


def prove_owner_made_branch(scratch):
    """A branch `lattice`, beside which git makes no other below that name, stops the ask before it is built. Then the ask's branch is there before Lattice has delivered
    anything: at a commit of another history, then at one the change stands on."""
    world, root, folder = asked(scratch, "made", SCOPED, SCOPED, BUILD, CHECK, CHECK)
    lat, branch = root.identifier, branch_of(root, root.identifier)
    git(world.home, folder, "branch", "lattice")
    require_words(root.worker(), f"park {lat} plan", "idle")
    require_parked_last(root, lat, "git branch -m lattice")
    git(world.home, folder, "branch", "-m", "lattice", "tools")
    answer(root, lat)
    require(root.ticks(3)[-1] == f"advance {lat} verify", f"not verified: {root.claims()}")
    tree = git(world.home, folder, "rev-parse", "HEAD^{tree}")
    for at in (git(world.home, folder, "commit-tree", "-m", "unrelated", tree), git(world.home, folder, "rev-parse", "HEAD")):
        git(world.home, folder, "branch", "-f", branch, at)
        left = as_left(folder, "none")
        require_words(root.worker(), f"park {lat} merge", "idle")
        require_parked_last(root, lat, f"app already has a branch {branch}", f"git branch -m {branch}")
        require(as_left(folder, "none") == left, "a branch the owner made was touched")
        answer(root, lat)
    git(world.home, folder, "branch", "-m", branch, "mine")
    left = as_left(folder, branch)
    require_words(root.worker(), f"advance {lat} merge", f"done {lat} verify", "idle")
    require_done(world, root, folder, branch, left)
    print("PASS a branch the owner made under that name, at an unrelated or a compatible commit, parks the merge and is left as it is; renamed, the answer delivers")


def require_parked_last(root, issue, *named, pull=None):
    """The issue's latest run parked `blocked` with a question that holds each of `named`, and records pull request `pull` of GitHub's repository where one is given
    (it is what the ask page links)."""
    (code, result), *_ = query(root, "SELECT c.code, c.result FROM claims c JOIN issues i ON i.id = c.issue_id JOIN projects p ON p.id = i.project_id "
                                     f"WHERE p.key || '-' || i.number = '{issue}' ORDER BY c.rowid DESC LIMIT 1")
    record = json.loads(result)
    said = record["questions"][0]["q"]
    require(code == "blocked" and all(text in said for text in named), f"{issue} parked {code}: {said!r}, without {named}")
    require(pull is None or record.get("pull") == {"github": GITHUB, "number": pull}, f"{issue} parked linking {record.get('pull')}, not pull request {pull}")


def held_up(world, root, folder):
    """Deliver the ask and stop it before its last check, so that check has a session: only a change that lands with nothing in between is not checked again."""
    lat, branch = root.identifier, branch_of(root, root.identifier)
    while (tick := root.ticks(1)[-1]) != f"advance {lat} merge":
        require(tick.startswith("advance"), f"not delivered: {root.claims()}")
    head = tip(world, folder, branch)
    git(world.home, folder, "branch", "-D", branch)
    require_words(root.worker(), f"park {lat} verify", "idle")
    git(world.home, folder, "branch", branch, head)
    answer(root, lat)


def prove_replaced_before_live(scratch):
    world, root, folder = asked(scratch, "replaced", SCOPED, BUILD, CHECK, CHECK)
    lat, branch = root.identifier, branch_of(root, root.identifier)
    left = as_left(folder, branch)
    require(root.ticks(4)[-1] == f"advance {lat} merge", f"not delivered: {root.claims()}")
    head = tip(world, folder, branch)
    for change in (("branch", "-f", branch, "HEAD"), ("branch", "-D", branch)):
        git(world.home, folder, *change)
        replaced = tip(world, folder, branch)
        require_words(root.worker(), f"park {lat} verify", "idle")
        require_parked_last(root, lat, f"Lattice left it at {head}", f"git branch -f {branch} {head}")
        require(tip(world, folder, branch) == replaced and as_left(folder, branch) == left, "the owner's branch was touched")
        answer(root, lat)
    require(Path(f"{world.claude}.taken").read_text() == "3", "a session checked a branch that does not hold the change")
    (clone,) = (root.path / "clones").glob("local-*")
    shutil.rmtree(clone)  # what the merges recorded is enough to know the branch by
    require_words(root.worker(), f"park {lat} verify", "idle")
    require_parked_last(root, lat, f"Lattice left it at {head}")
    git(world.home, folder, "branch", "-f", branch, head)
    answer(root, lat)
    require_words(root.worker(), f"done {lat} verify", "idle")
    require_done(world, root, folder, branch, left)
    print("PASS a branch replaced or deleted between delivery and the live check parks with no session, untouched; put back, the answer finishes the ask, though the controller's clone was deleted")


def prove_deleted_during_live(scratch):
    """The owner deletes the ask's branch while its last check runs, and git drops its commits: the ask is not done, an answer that says no leaves
    the branch deleted, and the option puts it back and finishes the ask."""
    world, root, folder = asked(scratch, "deleted", SCOPED, BUILD, CHECK, CHECK)
    lat, branch = root.identifier, branch_of(root, root.identifier)
    delete = [f"git -C {folder} update-ref -d refs/heads/{branch}", f"git -C {folder} prune --expire=now"]
    sessions(world, SCOPED, BUILD, CHECK, {**CHECK, "commands": [*CHECK["commands"], *delete]}, CHECK, PM)
    left = as_left(folder, branch)
    held_up(world, root, folder)
    require(root.ticks(1)[-1] == f"park {lat} verify", f"done without its branch: {root.claims()}")
    head = next(result["merge"] for stage, following, result in results(root, lat) if stage == "merge")
    require_parked_last(root, lat, f"Lattice left it at {head}")
    require_exit(root.run("answer", lat, "No. Leave it deleted."), 0, "answer")
    require_words(root.worker(), f"park {lat} verify", "idle")
    require_parked_last(root, lat, f"Lattice left it at {head}")
    require(not git(world.home, folder, "for-each-ref", "--format=%(refname)", "refs/heads/lattice"), "the branch is back though the owner said no")
    require_exit(root.run("answer", lat, "put it back."), 0, "answer")
    require_words(root.worker(), f"done {lat} verify", "idle")
    require_done(world, root, folder, branch, left)
    print("PASS an ask whose branch the owner deletes while its last check runs parks, a no leaves it deleted, and the option puts it back though the folder's git dropped its commits")


def prove_rework_and_failed_check(scratch):
    """The owner switches to a branch of another history while a verify sends the change back: it is neither compared with that nor rebuilt on it. A live check that finds
    a defect files one repair, which the owner is not asked for."""
    found = {"commands": ["true"], "output": report("rework", findings=[finding("it says one line", lines=[("change.txt", 1)])])}
    world, root, folder = asked(scratch, "rework", SCOPED, BUILD, found, {"commands": AGAIN, "output": OPENED}, CHECK, found)
    lat, branch = root.identifier, branch_of(root, root.identifier)
    require(root.ticks(2)[-1] == f"advance {lat} build", f"not built: {root.claims()}")
    git(world.home, folder, "stash", "-q")
    git(world.home, folder, "checkout", "-q", "--orphan", "elsewhere")
    (folder / "elsewhere.txt").write_text("x\n")
    commit(world, folder, "elsewhere")
    left = as_left(folder, branch)
    ticks = root.ticks(3)
    require(ticks == [f"advance {lat} verify", f"advance {lat} build", f"advance {lat} verify"], f"{ticks}: {root.claims()}")
    held_up(world, root, folder)
    require(root.ticks(1)[-1] == f"repair {lat} verify", f"{root.claims()}")
    require(names_at(world, folder, branch) == {"note.txt", "change.txt"}, "the rebuilt change took in the branch the owner switched to")
    ((title, description),) = query(root, "SELECT title, description FROM issues WHERE number = 2")
    require(title.startswith("Fix forward") and "it says one line" in description and "(change.txt:1 in " in description, f"the repair is {title!r}: {description!r}")
    require(len(query(root, "SELECT 1 FROM claims WHERE kind = 'owner'")) == 1 and as_left(folder, branch) == left, "the owner was asked about the defect, or something else moved")
    require_no_paths(root, [lat, "LAT-2"])
    print("PASS a change sent back after the owner switched branch stays on the commit it started from; a failed live check files one repair, naming the folder and no path, with no question to the owner")


def prove_redirect(scratch):
    """The owner switches to a branch with a commit of its own, then redirects a change that is built and not delivered. What the clone keeps for the ask
    is gone, or behind, as after another version of Lattice ran for a while: the ask's runs say what it built."""
    for case in ("gone", "behind"):
        redirected(scratch.with_name(f"{scratch.name}-{case}"), case)
    print("PASS a built change redirected after the owner switched branch stays on the commit it started from, and on what the ask had built")


def redirected(scratch, case):
    world, root, folder = asked(scratch, "redirect", SCOPED, BUILD, SCOPED, {"commands": AGAIN, "output": OPENED}, CHECK, CHECK)
    lat, branch = root.identifier, branch_of(root, root.identifier)
    require(root.ticks(2)[-1] == f"advance {lat} build", f"not built: {root.claims()}")
    clone, = (root.path / "clones").glob("local-*")
    accepted = git(world.home, clone, "for-each-ref", "--format=%(refname)", "refs/lattice/work/lat-1-*")
    git(world.home, clone, "update-ref", *(["-d", accepted] if case == "gone" else [accepted, f"{accepted}~1"]))
    git(world.home, folder, "checkout", "-q", "-b", "feature")
    commit(world, folder, "the owner's own work")
    git(world.home, clone, "update-ref", "-d", f"refs/lattice/start/{branch}")  # nor did an older Lattice pin where the ask starts
    left = as_left(folder, branch)
    require_exit(root.run("redirect", lat, "Say it twice."), 0, "redirect")
    require_words(root.worker(), f"advance {lat} plan", f"advance {lat} build", f"advance {lat} verify", f"advance {lat} merge", f"done {lat} verify", "idle")
    require_done(world, root, folder, branch, left)
    require(names_at(world, folder, branch) == {"note.txt", "change.txt"}, "the redirected change took in the branch the owner switched to")
    require(git(world.home, folder, "show", f"{branch}:change.txt") == "one\ntwo", f"{case}: the redirected change lost what the ask had built")


def prove_opened_again(scratch):
    """A folder's project is removed and the folder opened again, so an ask has the number of a deleted one. Redirected as it builds, it starts from the
    folder, not from the change of the deleted ask, whose branch the owner threw away."""
    world = session_world(scratch)
    root = Root(world, "root", kind=None)
    folder = worked_in(world, "again")
    api = FolderApi(root)

    def filed():
        project = api.open(folder)
        issue = api.send("POST", "/api/issues", 201, {"projectId": project["id"], "title": "Add it", "description": "Add it", "stage": "plan"})["issue"]
        return project, issue["identifier"], ("worker", "--repo", project["repo"], "--until-idle")

    def built(name):
        return [block(name)[0], verified(name), verified(name), PM]

    with api.running():
        project, old, worker = filed()
        sessions(world, SCOPED, *built("old.txt"))
        require_exit(root.run(*worker), 0, "the first ask")
        thrown = branch_of(root, old)
        require("old.txt" in names_at(world, folder, thrown), f"the first ask was not delivered: {root.claims()}")
        api.send("DELETE", f"/api/projects/{project['key']}", 204)
        git(world.home, folder, "branch", "-D", thrown)
        _, new, worker = filed()
    require(new == old, f"{new} has another number than {old}: this proves nothing")
    sessions(world, SCOPED, {**BUILD, "usage_limit": True}, SCOPED, *built("new.txt"))
    require(f"usage {new} build" in root.run(*worker).stdout, f"the build was not stopped: {root.claims()}")
    require_exit(root.run("redirect", new, "Keep it small."), 0, "redirect")
    require_exit(root.run(*worker), 0, "the second ask")
    require(names_at(world, folder, branch_of(root, new)) == {"note.txt", "new.txt"}, "the new ask was built on another's change")
    print("PASS an ask with the number of one deleted with its project is built from the folder and delivers its own change alone")


def split_case(scratch, name, plan, *entries, linked=False):
    world, root, folder = asked(scratch, name, *entries)
    if linked:
        tree = world.scratch / "tree/app"
        git(world.home, folder, "worktree", "add", "-q", "-b", "side", str(tree))
        (root.path / "repos/lattice.json").write_text(json.dumps(project_file({"local": str(tree)})))
    require(asyncio.run(publish(root, plan)) == "advance", f"{name}: the plan was not published")
    return world, root, folder, branch_of(root, "LAT-1")


def prove_split(scratch):
    """Two dependent leaves in a linked work tree; before the second lands the owner checks the branch out, then adds a commit to it."""
    (first, first_check), (second, second_check) = block("contract.txt"), api_block()
    second["commands"].insert(0, "test -f contract.txt")
    world, root, folder, branch = split_case(scratch, "split", two(PLAN), first, first_check, second, second_check, verified("contract.txt", "api.txt"), {**AUDIT, "observe": f"git rev-parse HEAD > {scratch}/audit-head"}, PM, linked=True)
    left = as_left(folder, branch)
    require(root.ticks(5) == ["advance LAT-3 build", "advance LAT-3 verify", "done LAT-3 merge", "advance LAT-2 build", "advance LAT-2 verify"], f"{root.claims()}")
    ours = tip(world, folder, branch)
    owners = world.scratch / "owners"
    git(world.home, folder, "worktree", "add", "-q", str(owners), branch)
    require_words(root.worker(), "park LAT-2 merge", "idle")
    require_parked_last(root, "LAT-2", f"app has {branch} checked out")
    require(tip(world, folder, branch) == ours and not git(world.home, owners, "status", "--porcelain"), "a checked-out branch was moved")
    added = commit(world, owners, "the owner's").rpartition("@")[2]
    git(world.home, folder, "worktree", "remove", "--force", str(owners))
    answer(root, "LAT-2")
    require_words(root.worker(), "park LAT-2 merge", "idle")
    require_parked_last(root, "LAT-2", f"is at {added}; Lattice left it at {ours}")
    require(tip(world, folder, branch) == added, "the owner's commit was touched")
    git(world.home, folder, "branch", "-f", branch, ours)
    answer(root, "LAT-2")
    result = root.worker()
    require_exit(result, 0, "the second leaf")
    require(result.stdout.startswith("done LAT-2 merge\ndone LAT-1 verify\naudit LAT-1 no findings\n"), f"{result.stdout!r} {result.stderr!r}")
    root.identifier = "LAT-2"
    head = next(result["head"] for stage, _, result in results(root, "LAT-2") if stage == "verify")
    last = results(root, "LAT-1")[-1][2]
    require(tip(world, folder, branch) == head == last["head"] and last["branch"] == branch and "No gate ran" in last["output"]["summary"], f"the parent ended {last}")
    require({"contract.txt", "api.txt"} <= names_at(world, folder, branch), "a leaf's change is not on the branch")
    require((scratch / "audit-head").read_text().strip() == head, "the audit did not read the ask's branch")
    require(as_left(folder, branch) == left, "something else moved")
    require(git(world.home, folder, "for-each-ref", "--format=%(refname)", "refs/heads/lattice") == f"refs/heads/{branch}", "there is more than one branch")
    require_no_paths(root, ["LAT-1", "LAT-2", "LAT-3"])
    print("PASS two dependent leaves stack on one branch of a linked work tree's repository and the parent is verified there; with the branch checked out, or with a "
          "commit the owner added to it, the second leaf's merge parks and the branch is left as it is")


def prove_none_delivered(scratch):
    """The owner marks both parts done by hand: there is no branch to check, so the parent parks saying how to name one."""
    world, root, folder, branch = split_case(scratch, "none", two(PLAN), verified("note.txt"), AUDIT, PM)
    api = FolderApi(root)
    with api.running():
        for (part,) in query(root, "SELECT id FROM issues WHERE parent_id IS NOT NULL"):
            api.send("PATCH", f"/api/issues/{part}", 200, {"status": "done"})
    require_words(root.worker(), "park LAT-1 verify", "idle")
    require_parked_last(root, "LAT-1", f"app has no branch {branch}", f"git branch {branch} <commit>")
    git(world.home, folder, "branch", branch, "HEAD")
    answer(root, "LAT-1")
    result = root.worker()
    require(result.stdout.startswith("done LAT-1 verify\n"), f"{result.stdout!r} {result.stderr!r}")
    print("PASS a split ask whose parts the owner finished by hand parks naming the branch to make, and is checked there at the answer")


def killed_after_push(root, folder, world, branch):
    """Kill a worker that has pushed and not settled: the proof holds the queue's write lock from the intent, recorded before the push, until the branch is there."""
    worker = started(root, "--repo", "lattice", "--until-idle")
    until = monotonic() + 60
    merging = "SELECT 1 FROM claims WHERE stage = 'merge' AND state = 'active'"
    try:
        with closing(sqlite3.connect(root.path / "db/lattice.sqlite", timeout=10, isolation_level=None)) as db:
            for index in (0, 1):
                held(worker, Path(f"{world.claude}.held-{index}-0"))
            for index in (0, 1):  # both leaves are built from one commit, and neither is delivered
                Path(f"{world.claude}.release-{index}-0").touch()
            for index in (2, 3):
                held(worker, Path(f"{world.claude}.held-{index}-0"))
            Path(f"{world.claude}.release-2-0").touch()
            while not list((root.path / "clones").glob(f"local-*/refs/lattice-intended/{branch}")):
                require(worker.poll() is None and monotonic() < until, "no merge recorded its intent")
                sleep(0.001)
            db.execute("BEGIN IMMEDIATE")
            require(db.execute(merging).fetchone() is not None, "the merge settled before it could be held")
            while not tip(world, folder, branch):
                require(worker.poll() is None and monotonic() < until, "nothing was pushed")
                sleep(0.01)
            worker.send_signal(signal.SIGKILL)
            worker.communicate()
            db.execute("ROLLBACK")
    finally:
        worker.kill()
        worker.wait()


def prove_killed(scratch):
    plan = two(PLAN)
    plan = {**plan, "chunks": [{**chunk, "depends": []} for chunk in plan["chunks"]]}
    world, root, folder, branch = split_case(scratch, "killed", plan)
    host = root.path / "host.json"
    host.write_text(json.dumps({**json.loads(host.read_text()), "slots": 2}))
    builds, checks = [], []
    for leaf, name, chunk in (("lat-2", "api.txt", "api"), ("lat-3", "contract.txt", "contract")):
        build, check = block(name)
        title = next(one["title"] for one in plan["chunks"] if one["id"] == chunk)
        builds.append({**build, "match": f"Branch: work/{leaf} "})
        checks.append({**check, "match": f'"title": "{title}", "description":'})
    # A launch takes the first entry left whose match its prompt holds, and a build's prompt holds its check's match too, so builds come first.
    # The interrupted second check can restart before the first delivery recovers its marker. Only that check uses the original base.
    original = git(world.home, folder, "rev-parse", "HEAD")
    sessions(world, *({**build, "hold": True} for build in builds), *({**check, "hold": True} for check in checks),
             {**checks[1], "match": f"git diff {original} "}, *checks, {**verified("contract.txt", "api.txt"), "match": "live check of work that is merged"},
             {**AUDIT, "match": ""}, {**PM, "match": ""})
    left = as_left(folder, branch)
    killed_after_push(root, folder, world, branch)
    pushed = tip(world, folder, branch)
    (clone,) = (root.path / "clones").glob("local-*")
    # What a kill between the push and its record leaves.
    git(world.home, clone, "update-ref", "-d", f"refs/lattice-delivered/{branch}")
    result = root.worker()
    require_exit(result, 0, "the worker after the kill")
    said = result.stdout.splitlines()
    require(sum(line == "done LAT-1 verify" for line in said) == 1 and not any(line.startswith(("park", "retry", "closed")) for line in said), f"{result.stdout!r} {result.stderr!r} {root.claims()}")
    first, second = ([(stage, following) for stage, following, _ in results(root, leaf)] for leaf in ("LAT-2", "LAT-3"))
    once = [("build", "verify"), ("verify", "merge"), ("merge", None)]
    require([run for run in first if run[0] != "plan"] == once, f"the interrupted leaf ran {first}")
    # The second leaf's check restarts on either side of the first one's recovered record; only after it does that check see the delivery.
    early = [("verify", "merge"), ("merge", "verify")] if ("merge", "verify") in second else []
    require([run for run in second if run[0] != "plan"] == [once[0], *early, ("verify", "verify"), *once[1:]], f"the second leaf ran {second}")
    require([row["output"]["head"] for stage, following, row in results(root, "LAT-3") if (stage, following) == ("verify", "merge")][-1] == tip(world, folder, branch),
            "the branch holds a commit that was not checked")
    require({"contract.txt", "api.txt"} <= names_at(world, folder, branch) and rundir.in_history(clone, controller_of(world, root), tip(world, folder, branch), pushed),
            "a leaf's change was lost")
    require(tip(world, folder, branch) == results(root, "LAT-1")[-1][2]["head"] and as_left(folder, branch) == left, "the parent did not check the branch as it is")
    root.require_clean("killed")
    print("PASS a worker killed after its push and before its record finishes that leaf once; the controller merges the branch into the second "
          "leaf, built from the same commit, and the parent verifies both changes on it")


def kept_work(world, clone):
    return git(world.home, clone, "for-each-ref", "--format=%(objectname) %(refname)", "refs/lattice/")


def built_on(world, clone, ref, data, *, left=None):
    """A commit that only the clone holds, on its main: one file of `data`, whose object is cut to the share `left` of it."""
    file = clone.with_name("built")
    file.write_bytes(data)
    blob = git(world.home, clone, "hash-object", "-w", str(file))
    file.unlink()
    index = {"GIT_INDEX_FILE": str(clone.with_name("built-index"))}
    for argv in (("read-tree", "--empty"), ("update-index", "--add", "--cacheinfo", f"100644,{blob},built.bin")):
        subprocess.run(["git", "-C", str(clone), *argv], check=True, env={**os.environ, **index})
    tree = subprocess.run(["git", "-C", str(clone), "write-tree"], check=True, env={**os.environ, **index}, capture_output=True, text=True).stdout.strip()
    Path(index["GIT_INDEX_FILE"]).unlink()
    git(world.home, clone, "update-ref", ref, git(world.home, clone, "commit-tree", "-p", "main", "-m", ref, tree))
    if left is not None:
        held = clone / "objects" / blob[:2] / blob[2:]
        held.chmod(0o600)
        os.truncate(held, int(held.stat().st_size * left))


def prove_kept_or_untouched(scratch):
    """A clone that must be made again loses nothing it can read: not where the disk fills part way, and not where a shallow folder was cut at a newer commit."""
    world, root, folder = asked(scratch, "kept", SCOPED, BUILD, CHECK, CHECK, PM)
    lat, branch, clones = root.identifier, branch_of(root, root.identifier), root.path / "clones"
    left = as_left(folder, branch)
    with small_disk(clones, 64) as disk:
        require(root.ticks(2)[-1] == f"advance {lat} build", f"not built: {root.claims()}")
        (clone,) = clones.glob("local-*")
        built_on(world, clone, "refs/lattice/earlier", os.urandom(14 * 2**20))
        work = kept_work(world, clone)
        (clone / "refs/heads/main").write_text("")
        filler = fill(disk, 10)
        require(root.ticks(1) == [f"retry {lat} verify"] and kept_work(world, clone) == work, f"with no room to make the clone again: {root.claims()} {kept_work(world, clone)}, not {work}")
        filler.unlink()
        require_words(root.worker(), f"advance {lat} verify", f"advance {lat} merge", f"done {lat} verify", "idle")
        require(kept_work(world, clone) == work, "a built commit was lost")
        require_done(world, root, folder, branch, left)
    clones.mkdir(mode=0o700, exist_ok=True)
    cut = world.scratch / "cut"
    git(world.home, world.scratch, "clone", "-q", "--depth", "1", f"file://{folder}", str(cut))
    refresh = root.path, controller_of(world, root), str(cut)
    clone = rundir.refresh_clone(*refresh)
    built_on(world, clone, "refs/lattice/work", b"work")
    work = kept_work(world, clone)
    git(world.home, folder, "commit", "-q", "--allow-empty", "-m", "newer")
    git(world.home, cut, "fetch", "-q", "--depth", "1", "origin", "main")
    git(world.home, cut, "reset", "-q", "--hard", "FETCH_HEAD")
    git(world.home, cut, "reflog", "expire", "--expire=now", "--all")
    git(world.home, cut, "gc", "-q", "--prune=now")
    (clone / "refs/heads/main").write_text("")
    rundir.refresh_clone(*refresh)
    require(kept_work(world, clone) == work, "work built on a shallow folder's older commit was lost")
    print("PASS a clone that must be made again stays as it was while the disk has no room for it, and work on a shallow folder's older commit is kept")


def prove_lost_clone(scratch):
    """The controller's own clone of a healthy folder is damaged or deleted at each stage of a change: it is made again, with what can still be read of it,
    and a commit that only it held is built again, never delivered or called done without one."""
    world, root, folder = asked(scratch, "lost", SCOPED, BUILD, BUILD, CHECK, BUILD, CHECK, CHECK, PM)
    lat, branch = root.identifier, branch_of(root, root.identifier)
    left = as_left(folder, branch)
    require(root.ticks(2)[-1] == f"advance {lat} build", f"not built: {root.claims()}")
    (clone,) = (root.path / "clones").glob("local-*")
    work = kept_work(world, clone)
    built_on(world, clone, "refs/lattice/torn", b"torn", left=0)
    built_on(world, clone, "refs/lattice/cut", os.urandom(5000), left=0.5)  # git crashes on this one
    (clone / "refs/heads/main").write_text("")  # as a power cut leaves a file whose data was not written yet
    rundir.refresh_clone(root.path, controller_of(world, root), str(folder))
    require(work and kept_work(world, clone) == work, "a built commit that could be read was dropped, or a torn one kept")
    for name in ("HEAD", "config"):
        (clone / name).write_text("")
    rundir.refresh_clone(root.path, controller_of(world, root), str(folder))
    require(kept_work(world, clone) == work, "damage to HEAD and config alone lost a built commit")
    shutil.rmtree(clone)
    require(root.ticks(3) == [f"advance {lat} verify", f"advance {lat} build", f"advance {lat} verify"], f"{root.claims()}")
    shutil.rmtree(clone)
    require_words(root.worker(), f"advance {lat} merge", f"advance {lat} build", f"advance {lat} verify", f"advance {lat} merge", f"done {lat} verify", "idle")
    require_done(world, root, folder, branch, left)
    require([path.name for path in (root.path / "clones").iterdir()] == [clone.name], "making the clone again left something behind")
    print("PASS a clone of Lattice's that is damaged or gone is made again with the refs that can be read, and a verified commit lost with it is built and verified again")


@contextmanager
def small_disk(at, megabytes):
    """A disk of its own, mounted at `at`."""
    at.mkdir(mode=0o700, exist_ok=True)
    if sys.platform == "darwin":
        image = at.with_suffix(".dmg")
        make = [["hdiutil", "create", "-size", f"{megabytes}m", "-fs", "HFS+", "-volname", at.name, str(image)],
                ["hdiutil", "attach", "-nobrowse", "-owners", "on", "-mountpoint", str(at), str(image)]]
        drop = ["hdiutil", "detach", "-force", str(at)]
    else:
        make = [["sudo", "-n", "mount", "-t", "tmpfs", "-o", f"size={megabytes}m,mode=700,uid={os.getuid()},gid={os.getgid()}", "lattice", str(at)]]
        drop = ["sudo", "-n", "umount", "-l", str(at)]
    for command in make:
        subprocess.run(command, check=True, capture_output=True)
    try:
        at.chmod(0o700)
        yield at
    finally:
        subprocess.run(drop, check=True, capture_output=True)


def fill(disk, megabytes):
    """A file that leaves this much of the disk free."""
    filler = disk / "filler"
    with filler.open("wb") as file:
        for _ in range((shutil.disk_usage(disk).free >> 20) - megabytes):
            file.write(bytes(2**20))
    return filler


def prove_full_folder(scratch):
    """The disk of the folder has no room for the change as the change is delivered: the ask waits, no question to the owner, and is delivered once there is space."""
    scratch.mkdir()
    with small_disk(scratch / "disk", 250) as disk:
        world, root, folder = asked(scratch / "world", "full", SCOPED, {**BUILD, "commands": ["head -c 20000000 /dev/urandom > big.bin", "git add big.bin", *BUILD["commands"]]}, CHECK, CHECK, PM)
        folder = Path(shutil.move(folder, disk / "app"))
        (root.path / "repos/lattice.json").write_text(json.dumps(project_file({"local": str(folder)})))
        lat, branch = root.identifier, branch_of(root, root.identifier)
        left = as_left(folder, branch)
        require(root.ticks(3)[-1] == f"advance {lat} verify", f"not verified: {root.claims()}")
        filler = fill(disk, 18)
        result = root.worker()
        require(result.returncode == 0 and set(result.stdout.splitlines()) == {f"park {lat} merge", "idle"}, f"{result.stdout!r} {result.stderr!r}")
        require(not tip(world, folder, branch) and "(cause-clears)" in root.run("list", "--parked").stdout, f"the wait is not one: {root.run('list', '--parked').stdout!r}")
        filler.unlink()
        require_words(root.worker(), f"requeued {lat} merge", f"advance {lat} merge", f"done {lat} verify", "idle")
        require_done(world, root, folder, branch, left)
    print("PASS a change whose folder's disk is full waits, tells the owner, and is delivered by itself once there is space")


def controller_of(world, root):
    return Controller(root.state / "controller-home", world.gh, world.host / "controller-gh", root.runs, agent_in(world.host), protected=())


def prove_no_git(scratch):
    """Asked in a folder with no git: parked, and after `git init` and a commit the answer delivers. A project whose other folder has no git parks with what to do."""
    world, root, folder = asked(scratch, "plain", SCOPED, SCOPED, BUILD, CHECK, CHECK)
    lat = root.identifier
    (folder / ".git").rename(world.scratch / "away")
    require_words(root.worker(), f"park {lat} plan", "idle")
    require_parked(root, lat, "In app run `git init` and commit the files")
    git(world.home, folder, "init", "-q", "-b", "main")
    commit(world, folder, "first")
    branch = branch_of(root, lat)
    left = as_left(folder, branch)
    answer(root, lat)
    require(root.ticks(1) == [f"advance {lat} plan"], f"{root.claims()}")
    (folder / ".git").rename(world.scratch / "later")
    require_words(root.worker(), f"park {lat} build", "idle")
    require_parked_last(root, lat, "run `git init` there and commit the files")
    (world.scratch / "later").rename(folder / ".git")
    answer(root, lat)
    require_words(root.worker(), f"advance {lat} build", f"advance {lat} verify", f"advance {lat} merge", f"done {lat} verify", "idle")
    require_done(world, root, folder, branch, left)

    bare = world.scratch / "bare"
    bare.mkdir()
    write(root, "mixed", {"project": "MIX", "branchPrefix": "lattice", "members": {"code": {"local": str(repository(world, "code"))}, "notes": {"local": str(bare)}}})
    require_exit(root.run("init", "--repo", "mixed"), 0, "init mixed")
    both = root.run("change", "--repo", "mixed", "Add it").stdout.strip()
    sessions(world, SCOPED)
    require_words(root.run("worker", "--repo", "mixed", "--until-idle"), f"park {both} plan", "idle")
    require_parked(root, both, "none of the several repositories here", "open that repository's own folder")
    print("PASS a change in a folder with no git parks naming git init, and is delivered once there is a commit and an answer")


def prove_push(scratch):
    """What the push itself refuses, whatever was read before it: a branch that moved since, a commit dropped, a branch checked out."""
    world = session_world(scratch)
    root = Root(world, "root", kind=None)
    folder = worked_in(world, "pushed")
    base = git(world.home, folder, "rev-parse", "HEAD")
    tree = git(world.home, folder, "rev-parse", "HEAD^{tree}")
    head, beside = (git(world.home, folder, "commit-tree", "-p", base, "-m", text, tree) for text in ("head", "beside"))
    for commit_id, name in ((head, "a"), (beside, "b")):
        git(world.home, folder, "branch", name, commit_id)
    controller = controller_of(world, root)
    clone = rundir.refresh_clone(root.path, controller, str(folder))

    command, env = receiving(controller, clone, str(folder))
    seen = world.scratch / "environment"

    def pushed(commit_id, expected, branch="lattice/x"):
        try:
            return rundir.push_branch(controller, clone, branch, commit_id, expected, receive=(f"env > '{seen}'; {command}", env))
        except rundir.PushRefused as error:
            return str(error)

    git(world.home, folder, "branch", "lattice/x", base)
    require(pushed(head, "") is rundir.PushResult.STALE and tip(world, folder, "lattice/x") == base, "a branch made since the read was moved")
    require(pushed(head, base) is rundir.PushResult.UPDATED and tip(world, folder, "lattice/x") == head, "the push did not go forward")
    require("GIT_NO_LAZY_FETCH=1" in seen.read_text() and str(world.host) not in seen.read_text() and str(controller.home) not in seen.read_text(),
            f"the folder's git was given {seen.read_text()}")
    require("non-fast-forward" in str(pushed(beside, head)) and tip(world, folder, "lattice/x") == head, "a commit was dropped")
    git(world.home, folder, "symbolic-ref", "HEAD", "refs/heads/lattice/y")
    git(world.home, folder, "config", "receive.denyCurrentBranch", "ignore")
    git(world.home, folder, "branch", "lattice/y", base)
    refused = pushed(head, base, "lattice/y")
    require("currently checked out" in str(refused) and tip(world, folder, "lattice/y") == base, f"a checked-out branch was moved: {refused}")

    delivering = Thread(target=deliver, args=(root.path, controller, str(folder), "lattice/z", head))
    with rundir._clones_locked(clone.parent):
        delivering.start()
        delivering.join(2)
        require(delivering.is_alive() and not tip(world, folder, "lattice/z"), "a delivery did not wait for the lock")
    delivering.join()
    require(tip(world, folder, "lattice/z") == head, "the delivery that waited was lost")
    landed, built = (git(world.home, clone, "commit-tree", "-p", head, "-m", text, tree) for text in ("landed", "built"))
    git(world.home, clone, "update-ref", "refs/lattice/built", built)
    deliver(root.path, controller, str(folder), "lattice/z", landed)  # while the live check of `head` runs, which ends now
    accept(root.path, controller, str(folder), "lattice/z", head)
    require(deliver(root.path, controller, str(folder), "lattice/z", built).state == "behind", "a live check that ended set the record back over a part that landed while it ran")
    try:
        deliver(root.path, replace(controller, protected=(folder,)), str(folder), "lattice/private", head)
    except rundir.FolderError as error:
        refused = str(error)
    require("private to Lattice" in refused and not tip(world, folder, "lattice/private"), f"a private folder was written: {refused}")
    print("PASS the push refuses a branch that moved since it was read, a commit it would drop and a checked-out branch, and its git is given nothing of the controller's; "
          "a delivery waits for another's lock, is not undone by the live check of an earlier one, and writes to no folder that has become private")


def prove_shallow(scratch):
    """A folder cloned without its history, which its owner completes between verify and delivery."""
    world, root, folder = asked(scratch, "shallow", SCOPED, BUILD, CHECK, CHECK)
    lat, whole = root.identifier, world.scratch / "whole"
    commit(world, folder, "second")
    folder.rename(whole)
    git(world.home, world.scratch, "clone", "-q", "--depth", "1", f"file://{whole}", str(folder))
    require(root.ticks(3)[-1] == f"advance {lat} verify", f"not verified: {root.claims()}")
    git(world.home, folder, "fetch", "-q", "--unshallow")
    branch = branch_of(root, lat)
    left = as_left(folder, branch)
    require_words(root.worker(), f"advance {lat} merge", f"done {lat} verify", "idle")
    require_done(world, root, folder, branch, left)
    print("PASS a change in a shallow folder is built, verified and delivered, also once its history is fetched")


def prove_prerequisite(scratch):
    """The second leaf finds something missing: the issue filed for it starts from the ask's branch and lands there, so the leaf goes on with it."""
    (first, first_check), (second, second_check) = block("contract.txt"), api_block()
    missing = {"kind": "blocker", "title": "The change file is missing", "done_when": "change.txt exists",
               "evidence": [{"kind": "command", "command": "test -f change.txt", "result": "exit 1"}]}
    blocked = {"commands": ["test -f contract.txt"], "output": {"status": "blocked", "pr": None, "head": None, "questions": [], "discovered": [missing]}}
    second["commands"].insert(0, "test -f contract.txt && test -f change.txt")
    world, root, folder, branch = split_case(scratch, "prerequisite", two(PLAN), first, first_check, blocked, {**SCOPED, "observe": "test -f contract.txt"}, BUILD, CHECK,
                                             second, second_check, verified("contract.txt", "api.txt", "change.txt"), AUDIT, PM)
    left = as_left(folder, branch)
    result = root.worker()
    require_exit(result, 0, "the ask with a prerequisite")
    said = result.stdout.splitlines()
    require([line for line in said if line.startswith("done")] == ["done LAT-3 merge", "done LAT-4 verify", "done LAT-2 merge", "done LAT-1 verify"]
            and not any(line.startswith(("park", "retry", "closed")) for line in said), f"{result.stdout!r} {result.stderr!r} {root.claims()}")
    require({"contract.txt", "api.txt", "change.txt"} <= names_at(world, folder, branch) and as_left(folder, branch) == left, "a part is missing, or something else moved")
    print("PASS a prerequisite a part of a split ask found missing is scoped and built on the ask's own branch, and the part goes on with it")


def prove_chain(scratch):
    """A prerequisite of a prerequisite and both that wait for it land on the one branch of the asking ask."""
    def built(name, *needs):
        session = block(name)[0]
        return {**session, "commands": [*(f"test -f {need}" for need in needs), *session["commands"]]}

    def missing(name):
        return {"commands": ["true"], "output": {"status": "blocked", "pr": None, "head": None, "questions": [], "discovered": [
            {"kind": "blocker", "title": f"{name} is missing", "done_when": f"{name} exists", "evidence": [{"kind": "command", "command": f"test -f {name}", "result": "exit 1"}]}]}}

    one, two_, change = (verified(name) for name in ("one.txt", "two.txt", "change.txt"))
    world, root, folder = asked(scratch, "chain", SCOPED, missing("one.txt"), SCOPED, missing("two.txt"), SCOPED, built("two.txt"), two_, two_,
                                built("one.txt", "two.txt"), one, one, built("change.txt", "one.txt"), change, change)
    branch = branch_of(root, root.identifier)
    said = root.worker().stdout.splitlines()
    require([line for line in said if line.startswith("done") and line.endswith("verify")] == [f"done LAT-{number} verify" for number in (3, 2, 1)] and not any(line.startswith("park") for line in said),
            f"{said} {query(root, 'SELECT result FROM claims')[-1]}")
    require({"one.txt", "two.txt", "change.txt"} <= names_at(world, folder, branch), "a part is missing")
    require(git(world.home, folder, "for-each-ref", "--format=%(refname:short)", "refs/heads/lattice") == branch, "there is another branch")
    print("PASS a prerequisite of a prerequisite and both that wait for it land on the asking ask's branch")


def prove_odd_hook(scratch):
    """A hook of the folder's config whose name is not UTF-8 cannot be turned off, so nothing is pushed beside it."""
    world, root, folder = asked(scratch, "odd", SCOPED, BUILD, CHECK, CHECK)
    lat, branch, ran = root.identifier, branch_of(root, root.identifier), world.scratch / "ran"
    config = folder / ".git/config"
    as_it_was = config.read_bytes()
    config.write_bytes(as_it_was + f'[hook "caf\xe9"]\n\tevent = post-receive\n\tcommand = touch {ran}\n'.encode("latin-1"))
    require(root.worker().stdout.splitlines()[-2:] == [f"park {lat} merge", "idle"], f"not parked: {root.claims()}")
    require_parked_last(root, lat, "not UTF-8")
    require(not tip(world, folder, branch) and not ran.exists(), "it was delivered, or the hook ran")
    config.write_bytes(as_it_was)
    answer(root, lat)
    require_words(root.worker(), f"advance {lat} merge", f"done {lat} verify", "idle")
    print("PASS a hook whose name is not UTF-8 parks the merge with nothing pushed, and once it is gone the answer delivers")


REPLY = {"match": "You answer one message from the owner", "model": "claude-opus-5-5", "tools": list(SCOPE_TOOLS), "output": {"reply": "Glad it helps."},
         "hold": True}


def held_delivery(world, root, moved, *argv):
    """Run the worker with a message owed on the ask and its reply held: the delivery has not moved its target 5 seconds into the merge
    claim, then the reply, which asks for nothing, is let go. The worker's stdout, once `delivered()` or the worker ends."""
    require_exit(root.run("comment", root.identifier, "Thanks."), 0, "comment")
    worker = subprocess.Popen(root.command("worker", "--repo", "lattice", *argv), cwd=world.scratch, env=root.env(), stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        until = monotonic() + 120
        while query(root, "SELECT stage, state FROM claims ORDER BY rowid DESC LIMIT 1") != [("merge", "active")]:
            require(worker.poll() is None and monotonic() < until, f"the change never reached its delivery: {root.claims()}")
            sleep(0.1)
        sleep(5)  # a delivery not held moves its target at once
        require(not moved() and root.claims()[-1][:3] == ("active", None, None), f"the delivery moved while a reply was owed: {root.claims()}")
        Path(f"{world.claude}.release-0-0").touch()
        until = monotonic() + 120
        while query(root, "SELECT stage, state FROM claims WHERE stage = 'merge' ORDER BY rowid DESC LIMIT 1") != [("merge", "completed")]:
            require(worker.poll() is None or "--until-idle" in argv, f"the worker ended: {root.claims()}")
            require(monotonic() < until, f"the change was not delivered after the reply: {root.claims()}")
            sleep(0.1)
        if "--until-idle" in argv:
            out, err = worker.communicate(timeout=120)
            require("Traceback" not in err, err)
            return out
        return ""
    finally:
        if worker.poll() is None:
            worker.kill()
            worker.wait()


def prove_held(scratch):
    """A message sent before the change is delivered holds the delivery while its reply is owed, on the ask's own branch; a reply that asks for nothing lets it go on."""
    world, root, folder = asked(scratch, "held", REPLY, *({**entry, "match": ""} for entry in (SCOPED, BUILD, CHECK, CHECK)))
    lat, branch = root.identifier, branch_of(root, root.identifier)
    left = as_left(folder, branch)
    out = held_delivery(world, root, lambda: tip(world, folder, branch), "--until-idle")
    words = [f"advance {lat} plan", f"advance {lat} build", f"advance {lat} verify", f"reply {lat} answered", f"advance {lat} merge", f"done {lat} verify"]
    require([line for line in out.splitlines() if line != "idle"] == words, f"the worker printed {out!r}")
    require_done(world, root, folder, branch, left)
    print("PASS a message sent before delivery held the move of the ask's branch until its reply, which asked for nothing, and the change was then delivered")


PROOFS = (prove_held, prove_push, prove_unsplit, prove_shallow, prove_prerequisite, prove_chain, prove_odd_hook, prove_owner_made_branch, prove_replaced_before_live, prove_deleted_during_live, prove_rework_and_failed_check, prove_redirect, prove_opened_again, prove_none_delivered, prove_split, prove_killed, prove_lost_clone, prove_kept_or_untouched, prove_full_folder, prove_no_git)

if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-folder-delivery-") as scratch:
        for number, prove in enumerate(PROOFS):
            prove(Path(scratch).resolve() / str(number))
