"""A leaf bound to member b is built, verified and delivered on b with b's profile, never a's: as the ask's branch in b's folder alone with no gh call
(a leaf rebound to the folder that lacks its commit is built again, one whose branch the owner holds in its folder parks naming it, and neither delivers; a removed or
repointed member is stuck naming its folder).
Through the real LocalQueue, dispatcher step, member router, BuildStage, VerifyStage and BranchMergeStage over a project of members a
and b whose plans bound the leaves, with the claude stand-in building and verifying (the worker and the CLI still refuse a project of several,
so the routers are built here as the worker will build them). Leaf alpha (a) is built in a alone; leaf beta (b) in b alone. A leaf whose bound folder was
removed from the project, whose member key now names another folder, or that has no member bound in a project of several or of one that cannot deliver,
closes the ask naming the problem before any gh call or session. Faked: the claude binary."""

import asyncio
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

from http_oracle import require
from member_plan import Trio, member_plan, settle
from support.agent_host import agent_in
from support.plan_world import review
from support.worker_world import git
from worker_build import BUNDLE, COMMIT, OPENED
from worker_scope import BUILD_MODEL
from worker_verify import DOUBLES, IMPORTS, PROOF, report

from lattice.gate.branch import BranchMergeStage
from lattice.runner.guarded import TOOLS
from lattice.runner.rundir import clone_path
from lattice.stages.build import BuildStage
from lattice.stages.members import MemberRouter
from lattice.stages.verify import VerifyStage
from lattice.team.autopilot import DEFAULT_ENVELOPE, Autopilot

HONEST = {"commands": [DOUBLES, IMPORTS], "output": report("verified", PROOF)}


class Routed(Trio):
    """Members a and b over the real plan flow: folders, so gh is never called."""

    def __init__(self, scratch):
        super().__init__(scratch)
        self.projects = 0

    def routers(self, members):
        """The member routers a worker of a project with these members (key to folder, or to a member's whole entry) would run."""
        self.projects += 1
        files = {key: self.member(origin) if isinstance(origin, str) else origin for key, origin in members.items()}
        members = self.project(f"routed{self.projects}", "ROU", files).members
        profiles = [member.profile for member in members.values()]
        keys = {member.profile.origin: key for key, member in members.items()}
        autopilot = Autopilot(self.root.path, DEFAULT_ENVELOPE)
        guarded = lambda profile: (self.root.path, self.controller, self.runner, profile, "protocol")  # noqa: E731
        stages = {"build": {profile.origin: BuildStage(*guarded(profile), autopilot=autopilot) for profile in profiles},
                  "verify": {profile.origin: VerifyStage(*guarded(profile), autopilot=autopilot, impeccable=str(self.world.impeccable)) for profile in profiles},
                  "merge": {profile.origin: BranchMergeStage(self.root.path, self.controller, profile) for profile in profiles}}
        return {name: MemberRouter(name, found, keys, len(members) > 1, "LAT", self.root.path, self.root.runs, agent_in(self.root.path)) for name, found in stages.items()}  # ty: ignore[invalid-argument-type]

    def without_b(self, act):
        """`act` on the routers and queue of the project once member b is removed from its file; the queue is restored after."""
        queue, self.queue = self.queue, self.queue_of({"a": self.primary})
        try:
            return act(self.routers({"a": self.primary}))
        finally:
            self.queue = queue

    def launched(self):
        taken = Path(f"{self.world.claude}.taken")
        return int(taken.read_text()) if taken.exists() else 0

    def build(self, identifier):
        """A build session that bundles the leaf's change, which the controller pushes to its member and opens as that member's PR."""
        return {"commands": [f"printf 'def double(x):\\n    return x * 2\\n# {identifier}\\n' > calc.py", "git add -- calc.py", COMMIT, *BUNDLE],
                "output": OPENED}

    def run(self, stage, session=None):
        """One tick of `stage` (with this session scripted, if any): the word, the gh calls it made and how many sessions it started."""
        before, started = len(self.calls()), self.launched()
        if session is not None:
            Path(f"{self.world.claude}.taken").unlink(missing_ok=True)
            Path(f"{self.world.claude}.json").write_text(json.dumps({"sessions": [{"model": BUILD_MODEL, "tools": list(TOOLS), **session}]}))
            started = 0
        word = asyncio.run(self.tick(stage))
        return word, self.calls()[before:], self.launched() - started

    def kept(self, folder):
        """The leaves the controller holds accepted work of from the builds of a folder member: where each bundle was fetched to."""
        clone = clone_path(self.root.path, folder)
        out = subprocess.run(["git", "--git-dir", str(clone), "for-each-ref", "--format=%(refname:strip=3)", "refs/lattice/work/"], capture_output=True, text=True, check=True)
        return [re.fullmatch(r"(lat-\d+)-[0-9a-f-]{36}", name)[1] for name in out.stdout.split()]

    def parked(self, identifier):
        """The park code of the leaf, None when it is not parked."""
        issue = next(issue for issue in self.queue.open_issues() if issue["identifier"] == identifier)
        return issue["park"]["code"] if issue.get("park") else None


def refused(fixture, identifier, reason, code="stuck"):
    """The leaf's last claim ended under `code`, a part of an ask as stuck, and what the owner is told holds `reason`."""
    state, kind, ended, _ = fixture.claims(identifier)[-1]
    result = fixture.sql("SELECT result FROM claims WHERE issue_id = ? ORDER BY claimed_at, rowid", fixture.queue.show(identifier)["id"])[-1][0]
    require((state, kind, ended) == ("released", "owner", code) and reason in result, f"{identifier}: ended as {state} {kind} {ended}: {result}")


def setup(fixture):
    """Four asks planned into leaves bound by chunk (alpha to a, beta and gamma to b; delta, epsilon and zeta, each in its own ask, to b), and one leaf
    with no member bound, filed directly. Returns each leaf's identifier by name."""
    asks = [[("alpha", "a"), ("beta", "b"), ("gamma", "b")], [("delta", "b")], [("epsilon", "b")], [("zeta", "b")]]
    for chunks in ([(name, repo, [f"lattice/{name}.py"]) for name, repo in ask] for ask in asks):
        identifier = fixture.ask()
        require(settle(fixture, member_plan(*chunks, repos=("a", "b")), review("pass")) == "advance",
                f"the plan of {chunks[0][0]} was not accepted: {fixture.claims(identifier)}")
    loose = fixture.queue.file("LAT", stage="build", title="Block loose", description="A leaf no plan bound")
    found = {issue["title"].removeprefix("Block "): issue["identifier"] for issue in fixture.queue.open_issues()}
    return {**found, "loose": loose}


def prove_build_folders(fixture, leaf, routers):
    """alpha is built in a's folder alone; beta and gamma in b's: each leaf's bundle is fetched into its own member's clone, none into
    the other's, and gh is never called."""
    for name, folder in (("alpha", fixture.primary), ("beta", fixture.other), ("gamma", fixture.other)):
        word, calls, started = fixture.run(routers["build"], fixture.build(leaf[name]))
        require(word == "advance" and started == 1 and not calls, f"{name} was not built in {folder}: {word} {started} {calls}")
    require(fixture.kept(fixture.primary) == ["lat-2"] and fixture.kept(fixture.other) == ["lat-3", "lat-4"],
            f"the kept branches were {fixture.kept(fixture.primary)} for a and {fixture.kept(fixture.other)} for b")
    print("PASS a leaf bound to b's folder is built in b's folder alone: its bundle is fetched into b's clone and none into a's, a's own leaf the reverse, and gh is never called")


def prove_build_refused(fixture, leaf, routers):
    """A leaf bound to an origin the project no longer has is stuck, and one bound to none in a project of several closes its ask, before any call.
    The others are built in b's folder and no gh call is made."""
    named = Path(fixture.other).name
    word, calls, started = fixture.without_b(lambda gone: fixture.run(gone["build"]))
    require(word == "park" and not calls and not started, f"delta, bound to a removed member: {word} {calls} {started}")
    refused(fixture, leaf["delta"], named)
    for name in ("epsilon", "zeta"):
        word, calls, started = fixture.run(routers["build"], fixture.build(leaf[name]))
        require(word == "advance" and not calls, f"{name} was not built on b: {word} {calls}")
    word, calls, started = fixture.run(routers["build"])
    require(word == "closed" and not calls and not started, f"loose, with no member bound: {word} {calls} {started}")
    refused(fixture, leaf["loose"], "no member repo bound", "closed")
    print("PASS a leaf bound to a removed member is stuck and names it, and a leaf bound to none in a project of several closes it saying so, each before any gh call or session")


def asked_in(fixture, folder):
    """The branches Lattice delivered to a folder: every branch but main, each with the names of its files."""
    heads = subprocess.run(["git", "-C", folder, "for-each-ref", "--format=%(refname:short)", "refs/heads/"], capture_output=True, text=True, check=True).stdout.split()
    return {head: set(git(fixture.world.home, Path(folder), "ls-tree", "-r", "--name-only", head).splitlines()) for head in heads if head != "main"}


def prove_verify_folders(fixture, leaf, routers):
    """Verify runs on the leaf's own folder (alpha a's, beta and gamma b's) with no gh call, and a member whose key now names another
    folder leaves the leaf stuck, naming the folder it was bound to, before any session."""
    for name in ("alpha", "beta", "gamma"):
        word, calls, started = fixture.run(routers["verify"], HONEST)
        require(word == "advance" and started == 1 and not calls, f"{name} was not verified: {word} {started} {calls}")
    moved = fixture.scratch / "moved"
    git(fixture.world.home, fixture.scratch, "clone", "-q", fixture.other, str(moved))
    word, calls, started = fixture.run(fixture.routers({"a": fixture.primary, "b": str(moved)})["verify"], HONEST)
    require(word == "park" and not calls and not started, f"epsilon, bound to a member whose key now names another folder: {word} {calls} {started}")
    refused(fixture, leaf["epsilon"], Path(fixture.other).name)
    print("PASS verify runs on the leaf's own folder with no gh call, and a member whose key now names another folder leaves the leaf stuck naming the folder it was bound to before any session")


def said(fixture, identifier):
    """What the leaf's last claim told the owner."""
    return fixture.sql("SELECT result FROM claims WHERE issue_id = ? ORDER BY claimed_at DESC, rowid DESC LIMIT 1", fixture.queue.show(identifier)["id"])[0][0]


def landed(fixture, folder):
    """The files of the one ask branch the folder holds, empty when it holds none."""
    return next(iter(asked_in(fixture, folder).values()), set())


def prove_merge_folders(fixture, leaf, routers):
    """alpha lands as the ask's branch in a's folder alone, and beta in b's; gamma, rebound to a, whose clone lacks its commit, goes back
    to build and a's branch stays at alpha's commit. zeta, whose ask branch the owner has made in b, parks naming b with b's branch
    untouched. A leaf whose member is removed after it was verified closes naming the folder, before any delivery."""
    word, calls, _ = fixture.run(routers["merge"])
    require(word == "done" and not calls and "only-a.txt" in landed(fixture, fixture.primary) and not landed(fixture, fixture.other), f"alpha was not delivered to a alone: {word} {calls}")
    word, calls, _ = fixture.run(routers["merge"])
    require(word == "done" and not calls and "extra.txt" in landed(fixture, fixture.other) and "only-a.txt" not in landed(fixture, fixture.other), f"beta was not delivered to b: {word} {calls}")
    fixture.sql("UPDATE leaf_assignments SET github = ? WHERE leaf = ?", fixture.primary, fixture.queue.show(leaf["gamma"])["id"])  # gamma's commit is in b's clone, not a's
    before = asked_in(fixture, fixture.primary)
    word, calls, _ = fixture.run(routers["merge"])
    require(word == "advance" and fixture.queue.show(leaf["gamma"])["stage"] == "build" and asked_in(fixture, fixture.primary) == before,
            f"gamma was delivered to the folder that lacks its commit, or not built again: {word} {said(fixture, leaf['gamma'])}")
    fixture.sql("UPDATE issues SET status = 'backlog' WHERE id = ?", fixture.queue.show(leaf["gamma"])["id"])  # not the next build to claim
    word, _, _ = fixture.run(routers["verify"], HONEST)
    require(word == "advance", f"zeta was not verified: {word}")
    ((branch,),) = fixture.sql("SELECT 'lattice/' || lower(p.key) || '-' || a.number || '-' || substr(a.id, 1, 4) FROM issues i JOIN issues a ON a.id = i.parent_id JOIN projects p ON p.id = a.project_id WHERE i.id = ?",
                               fixture.queue.show(leaf["zeta"])["id"])
    git(fixture.world.home, Path(fixture.other), "checkout", "-q", "-b", branch)
    others = asked_in(fixture, fixture.other)
    word, calls, _ = fixture.run(routers["merge"])
    require(word == "park" and not calls and fixture.parked(leaf["zeta"]) == "blocked" and f"{Path(fixture.other).name} already has a branch {branch}" in said(fixture, leaf["zeta"])
            and asked_in(fixture, fixture.other) == {**others, branch: asked_in(fixture, fixture.other)[branch]} and "calc.py" not in asked_in(fixture, fixture.other)[branch], f"zeta: {word} {said(fixture, leaf['zeta'])}")
    git(fixture.world.home, Path(fixture.other), "checkout", "-q", "main")
    print("PASS each leaf lands as the ask's branch in its own folder alone with no gh call; a leaf rebound to the folder that lacks its commit goes back to build, one whose branch the owner holds in its folder parks naming it, and neither delivers")


def prove_merge_folders_removed(fixture):
    """A leaf verified on b whose member is then removed is stuck and names b's folder before any delivery."""
    identifier = fixture.ask("Gone page")
    require(settle(fixture, member_plan(("theta", "b", ["lattice/theta.py"]), repos=("a", "b")), review("pass")) == "advance", f"the plan of theta was not accepted: {fixture.claims(identifier)}")
    (theta,) = [issue["identifier"] for issue in fixture.queue.open_issues() if issue["title"] == "Block theta"]
    routers = fixture.routers(fixture.members)
    for stage, session in (("build", fixture.build(theta)), ("verify", HONEST)):
        word, _, _ = fixture.run(routers[stage], session)
        require(word == "advance", f"theta {stage}: {word}")
    before = asked_in(fixture, fixture.other)
    word, calls, started = fixture.without_b(lambda gone: fixture.run(gone["merge"]))
    require(word == "park" and not calls and not started and asked_in(fixture, fixture.other) == before, f"theta, bound to a removed member: {word} {calls} {started}")
    refused(fixture, theta, Path(fixture.other).name)
    print("PASS a verified leaf whose member is then removed is stuck and names its folder, before any delivery")


def prove_no_member(fixture):
    """An unbound leaf of a project of one member that cannot deliver (so no member stage) parks before any gh call or session."""
    bare = fixture.queue.file("LAT", stage="build", title="Block bare", description="A leaf in a project nothing can deliver to")
    word, calls, started = fixture.run(MemberRouter("build", {}, {}, False, "LAT", fixture.root.path, fixture.root.runs, agent_in(fixture.root.path)))
    require(word == "closed" and not calls and not started, f"bare, in a project with no member to deliver: {word} {calls} {started}")
    refused(fixture, bare, "no member repo bound", "closed")
    print("PASS an unbound leaf of a project with no member that can deliver closes the ask before any gh call or session")


def main(scratch):
    fixture = Routed(scratch)
    leaf = setup(fixture)
    routers = fixture.routers(fixture.members)
    prove_build_folders(fixture, leaf, routers)
    prove_build_refused(fixture, leaf, routers)
    prove_verify_folders(fixture, leaf, routers)
    prove_merge_folders(fixture, leaf, routers)
    prove_merge_folders_removed(fixture)
    prove_no_member(fixture)
    print("repo routing proved")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-repo-routing-") as directory:
        main(Path(directory).resolve())
