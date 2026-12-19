"""A leaf bound to member b is built, verified and delivered on b with b's profile, never a's: on folders as the ask's branch in b's folder alone with no gh call
(a leaf rebound to the folder that lacks its commit, or whose branch the owner holds in its folder, parks naming that folder and delivers nothing; a removed or
repointed member closes the ask naming its folder), and on GitHub, as below (c5e deletes that pass with the route).
A leaf bound to member b's origin is built, verified and merged on b's origin with b's profile, never a's.
Through the real LocalQueue, dispatcher step, member router, BuildStage, VerifyStage and MergeStage over a project of members a
and b whose plans bound the leaves, with the claude stand-in building and verifying and a fake gh serving both origins (the worker
and the CLI still refuse a project of several, so the routers are built here as the worker will build them). The gh calls the fake
records name the repo each was meant for and the one that answered. Leaf alpha (a) is built on a alone; leaf beta (b) gets its branch,
PR, check reads, verify and squash merge on b alone. A merge parked prerequisites on b is requeued by the park probe once b's
main is green, not while only a's is. A hosted-review handoff for a b-bound leaf signs b's goal at b's commit; a plan result that
pins b's goal at a's commit is refused. A leaf whose bound origin was removed from the project, whose member key now names another
repo, or that has no member bound in a project of several or of one that cannot deliver, parks naming the problem before any gh call or session. Faked: the
claude and gh binaries."""

import asyncio
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from http_oracle import require
from member_checkout import GOAL, OTHER
from member_plan import Trio, member_plan, settle
from support.agent_host import agent_in
from support import fake_gh
from support.plan_world import review
from support.worker_world import GITHUB, PROFILE, git
from worker_build import BUNDLE, COMMIT, OPENED
from worker_scope import BUILD_MODEL
from worker_verify import DOUBLES, IMPORTS, PROOF, report

from lattice.cli.worker import _requeue_cleared
from lattice.dispatch.worker import Worker
from lattice.eval.evidence import read_evidence
from lattice.gate.branch import BranchMergeStage
from lattice.gate.merge import MergeStage
from lattice.runner.guarded import TOOLS
from lattice.runner.rundir import clone_path
from lattice.stages.build import BuildStage
from lattice.stages.members import MemberRouter
from lattice.stages.verify import VerifyStage
from lattice.team.autopilot import DEFAULT_ENVELOPE, Autopilot

GREEN = [PROFILE["gateCheck"], PROFILE["reviewerCheck"]]
HOSTED_ID = 414  # b's hosted-review repository id; a's is not enrolled
MOVED = "example-owner/moved"  # what member key b names after its PR opened, in the proof of a repointed key
BOTH = {"a": GITHUB, "b": OTHER}
MAIN = {"id": 2, "head_sha": "@main", "head_branch": "main", "event": "push", "status": "completed", "conclusion": "success",
        "jobs": [{"name": "main", "conclusion": "success"}]}
RED = {**MAIN, "conclusion": "failure", "jobs": [{"name": "main", "conclusion": "failure"}]}
HONEST = {"commands": [DOUBLES, IMPORTS], "output": report("verified", PROOF)}


class Routed(Trio):
    """Members a and b over the real plan flow. On GitHub the fake gh serves a at the world's origin and b at its own (PRs, checks,
    hosted review and merges per origin: c5e deletes those with the route); otherwise they are folders and gh is never called."""

    def __init__(self, scratch, github=True):
        super().__init__(scratch, github=github)
        world = self.world
        if github:
            other = {"origin": scratch / f"github/{OTHER}.git", "merge": {"checks": GREEN}, "hosted_repo": {"id": HOSTED_ID}}
            fake_gh.seed(world.gh, world.origin, "worker-bot", [], merge={"checks": GREEN}, others={OTHER: other})
        subprocess.run(["/usr/bin/ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", self.root.path / "repos/.review-signing-key"], check=True)
        self.projects = 0

    def routers(self, members, *, hosted=False):
        """The member routers a worker of a project with these members (key to origin, or to a member's whole entry) would run;
        b is enrolled in hosted review when asked."""
        self.projects += 1
        files = {key: {**(self.member(origin) if isinstance(origin, str) else origin), **({"hostedReviewRepoId": HOSTED_ID} if hosted and key == "b" else {})}
                 for key, origin in members.items()}
        members = self.project(f"routed{self.projects}", "ROU", files).members
        profiles = [member.profile for member in members.values()]
        keys = {member.profile.origin: key for key, member in members.items()}
        autopilot = Autopilot(self.root.path, DEFAULT_ENVELOPE)
        guarded = lambda profile: (self.root.path, self.controller, self.runner, profile, "protocol")  # noqa: E731
        stages = {"build": {profile.origin: BuildStage(*guarded(profile), autopilot=autopilot) for profile in profiles},
                  "verify": {profile.origin: VerifyStage(*guarded(profile), autopilot=autopilot, impeccable=str(self.world.impeccable)) for profile in profiles},
                  "merge": {profile.origin: BranchMergeStage(self.root.path, self.controller, profile) if profile.by_branch else MergeStage(self.controller, profile)
                            for profile in profiles}}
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

    def gh_state(self, origin):
        state = json.loads(Path(f"{self.world.gh}.json").read_text())
        return state if origin == GITHUB else state["others"][origin]

    def edit_gh(self, origin, **merge):
        path = Path(f"{self.world.gh}.json")
        state = json.loads(path.read_text())
        (state if origin == GITHUB else state["others"][origin])["merge"].update(merge)
        path.write_text(json.dumps(state))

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

    def probe_parks(self, routers):
        worker = Worker(self.root.state / "journal.json", self.root.path, self.root.runs, self.controller.agent)
        return asyncio.run(_requeue_cleared(self.root.path, worker, self.queue, list(routers.values())))

    def commit_to_a(self):
        """A commit on a's origin that b's clone, made from a's earlier head, does not hold."""
        world = self.world
        work = world.scratch / "work-a"
        git(world.home, world.scratch, "clone", str(world.origin), str(work))
        (work / "only-a.txt").write_text("a\n")
        git(world.home, work, "add", ".")
        git(world.home, work, "commit", "-m", "only on a")
        git(world.home, work, "push", "origin", "main")
        return git(world.home, work, "rev-parse", "HEAD")

    def kept(self, folder):
        """The leaf branches the controller holds from the builds of a folder member: where each bundle was fetched to."""
        clone = clone_path(self.root.path, folder)
        out = subprocess.run(["git", "--git-dir", str(clone), "for-each-ref", "--format=%(refname:strip=3)", "refs/lattice/work/"], capture_output=True, text=True, check=True)
        return out.stdout.split()

    def branches(self, origin):
        out = subprocess.run(["git", "--git-dir", self.gh_state(origin)["origin"], "branch", "--list", "work/*"], capture_output=True, text=True, check=True)
        return out.stdout.split()

    def parked(self, identifier):
        """The park code of the leaf, None when it is not parked."""
        issue = next(issue for issue in self.queue.open_issues() if issue["identifier"] == identifier)
        return issue["park"]["code"] if issue.get("park") else None


def reached(calls, origin):
    """There was a call, each was answered by `origin`'s repo, and none named another (the session's own `gh` names none, as in a clone).
    The controller's read of its own login (`api graphql` for the viewer) names no repository and belongs to none."""
    calls = [call for call in calls if call[:2] != ("api", None)]
    return bool(calls) and {served for _, _, served in calls} == {origin} and {named for _, named, _ in calls} <= {origin, None}


def refused(fixture, identifier, reason):
    """The leaf's last claim closed the ask, whose stored reply holds `reason`."""
    state, kind, code, _ = fixture.claims(identifier)[-1]
    result = fixture.sql("SELECT result FROM claims WHERE issue_id = ? ORDER BY claimed_at, rowid", fixture.queue.show(identifier)["id"])[-1][0]
    require((state, kind, code) == ("released", "owner", "closed") and reason in result, f"{identifier}: ended as {state} {kind} {code}: {result}")


def setup(fixture):
    """Four asks planned into leaves bound by chunk (alpha to a, beta and gamma to b; delta, epsilon and zeta, each in its own ask, to b), and one leaf
    with no member bound, filed directly. Returns each leaf's identifier by name."""
    # Each ask that a later case closes is its own, since closing an ask cancels all its leaves.
    asks = [[("alpha", "a"), ("beta", "b"), ("gamma", "b")], [("delta", "b")], [("epsilon", "b")], [("zeta", "b")]]
    for chunks in ([(name, repo, [f"lattice/{name}.py"]) for name, repo in ask] for ask in asks):
        identifier = fixture.ask()
        require(settle(fixture, member_plan(*chunks, repos=("a", "b")), review("pass")) == "advance",
                f"the plan of {chunks[0][0]} was not accepted: {fixture.claims(identifier)}")
    loose = fixture.queue.file("LAT", stage="build", title="Block loose", description="A leaf no plan bound")
    found = {issue["title"].removeprefix("Block "): issue["identifier"] for issue in fixture.queue.open_issues()}
    return {**found, "loose": loose}


def prove_build(fixture, leaf, routers):
    """alpha is built on a alone; beta and gamma on b alone, each with its own branch and PR there."""
    for name, origin in (("alpha", GITHUB), ("beta", OTHER), ("gamma", OTHER)):
        word, calls, started = fixture.run(routers["build"], fixture.build(leaf[name]))
        require(word == "advance" and started == 1 and reached(calls, origin), f"{name} was not built on {origin}: {word} {started} {calls}")
    require(fixture.branches(GITHUB) == ["work/lat-2"] and fixture.branches(OTHER) == ["work/lat-3", "work/lat-4"],
            f"the branches were {fixture.branches(GITHUB)} on a and {fixture.branches(OTHER)} on b")
    require([len(fixture.gh_state(origin)["prs"]) for origin in (GITHUB, OTHER)] == [1, 2], "a PR was opened on the wrong repo")
    print("PASS a leaf bound to b is built on b alone: its branch pushed and its PR opened there, none on a, and a's own leaf the reverse")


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
    """A leaf bound to an origin the project no longer has, or bound to none in a project of several, closes the ask before any call.
    On folders the others are built in b's folder and no gh call is made."""
    named = OTHER if fixture.github else Path(fixture.other).name
    word, calls, started = fixture.without_b(lambda gone: fixture.run(gone["build"]))
    require(word == "closed" and not calls and not started, f"delta, bound to a removed member: {word} {calls} {started}")
    refused(fixture, leaf["delta"], named)
    for name in ("epsilon", "zeta"):
        word, calls, started = fixture.run(routers["build"], fixture.build(leaf[name]))
        require(word == "advance" and (reached(calls, OTHER) if fixture.github else not calls), f"{name} was not built on b: {word} {calls}")
    word, calls, started = fixture.run(routers["build"])
    require(word == "closed" and not calls and not started, f"loose, with no member bound: {word} {calls} {started}")
    refused(fixture, leaf["loose"], "no member repo bound")
    print("PASS a leaf bound to a removed member closes the ask naming it, and a leaf bound to none in a project of several closes it saying so, each before any gh call or session")


def reviews(fixture, number):
    """The packets signed into the reviews posted on b's pull request `number`."""
    (pr,) = [pr for pr in fixture.gh_state(OTHER)["prs"] if pr["number"] == number]
    return [json.loads(review["body"].splitlines()[1]) for review in pr.get("reviews", [])]


def prove_verify(fixture, leaf, routers):
    """Verify reads and checks the leaf's own member; a b-bound leaf's hosted-review packet names b's goal at b's commit; a
    removed member parks, and a plan result pinning b's goal at a's commit is refused for the b-bound leaf."""
    for name, origin in (("alpha", GITHUB), ("beta", OTHER)):
        word, calls, started = fixture.run(routers["verify"], HONEST)
        require(word == "advance" and started == 1 and reached(calls, origin), f"{name} was not verified on {origin}: {word} {started} {calls}")
    hosted = fixture.routers(BOTH, hosted=True)
    word, calls, started = fixture.run(hosted["verify"], HONEST)
    require(word == "advance" and started == 1 and reached(calls, OTHER), f"gamma was not verified on b with its hosted review: {word} {started} {calls}")
    goal = {"path": GOAL, "commit": fixture.second, "available": True}
    require([packet["north_star"] for packet in reviews(fixture, 2)] == [goal], f"the review packet was {reviews(fixture, 2)}")
    require(not fixture.gh_state(GITHUB)["prs"][0].get("reviews"), "a review was posted on a's pull request")
    moved = fixture.routers({"a": GITHUB, "b": MOVED})
    word, calls, started = fixture.run(moved["verify"], HONEST)
    require(word == "closed" and not calls and not started, f"epsilon, bound to a member whose key now names another repo: {word} {calls} {started}")
    refused(fixture, leaf["epsilon"], OTHER)
    ((plan_claim,),) = fixture.sql("SELECT plan_claim FROM assignment_sources WHERE leaf = ?", fixture.queue.show(leaf["zeta"])["id"])
    ((result,),) = fixture.sql("SELECT result FROM claims WHERE id = ?", plan_claim)
    result = json.loads(result)
    result["projectGoal"][OTHER]["commit"] = fixture.commit_to_a()  # a's commit, which b's clone does not hold
    fixture.sql("UPDATE claims SET result = ? WHERE id = ?", json.dumps(result), plan_claim)
    word, calls, started = fixture.run(hosted["verify"], HONEST)
    require(word == "retry" and not started and not reviews(fixture, 4), f"zeta, whose goal is pinned at a's commit: {word} {started} {reviews(fixture, 4)}")
    print("PASS verify runs on the leaf's own member, the hosted-review handoff of a b-bound leaf signs b's goal at b's commit and one pinned at a's is refused, and a member whose key now names another repo closes the ask before any call")


def asked_in(fixture, folder):
    """The branches Lattice delivered to a folder: every branch but main, each with the names of its files."""
    heads = subprocess.run(["git", "-C", folder, "for-each-ref", "--format=%(refname:short)", "refs/heads/"], capture_output=True, text=True, check=True).stdout.split()
    return {head: set(git(fixture.world.home, Path(folder), "ls-tree", "-r", "--name-only", head).splitlines()) for head in heads if head != "main"}


def prove_verify_folders(fixture, leaf, routers):
    """Verify runs on the leaf's own folder (alpha a's, beta and gamma b's) with no gh call, and a member whose key now names another
    folder closes the ask naming the folder it was bound to, before any session."""
    for name in ("alpha", "beta", "gamma"):
        word, calls, started = fixture.run(routers["verify"], HONEST)
        require(word == "advance" and started == 1 and not calls, f"{name} was not verified: {word} {started} {calls}")
    moved = fixture.scratch / "moved"
    git(fixture.world.home, fixture.scratch, "clone", "-q", fixture.other, str(moved))
    word, calls, started = fixture.run(fixture.routers({"a": fixture.primary, "b": str(moved)})["verify"], HONEST)
    require(word == "closed" and not calls and not started, f"epsilon, bound to a member whose key now names another folder: {word} {calls} {started}")
    refused(fixture, leaf["epsilon"], Path(fixture.other).name)
    print("PASS verify runs on the leaf's own folder with no gh call, and a member whose key now names another folder closes the ask naming the folder it was bound to before any session")


def said(fixture, identifier):
    """What the leaf's last claim told the owner."""
    return fixture.sql("SELECT result FROM claims WHERE issue_id = ? ORDER BY claimed_at DESC, rowid DESC LIMIT 1", fixture.queue.show(identifier)["id"])[0][0]


def landed(fixture, folder):
    """The files of the one ask branch the folder holds, empty when it holds none."""
    return next(iter(asked_in(fixture, folder).values()), set())


def prove_merge_folders(fixture, leaf, routers):
    """alpha lands as the ask's branch in a's folder alone, and beta in b's; gamma, rebound to a, whose clone lacks its commit, parks naming
    that folder and a's branch stays at alpha's commit. zeta, whose ask branch the owner has made in b, parks naming b with b's branch
    untouched. A leaf whose member is removed after it was verified closes naming the folder, before any delivery."""
    word, calls, _ = fixture.run(routers["merge"])
    require(word == "done" and not calls and "only-a.txt" in landed(fixture, fixture.primary) and not landed(fixture, fixture.other), f"alpha was not delivered to a alone: {word} {calls}")
    word, calls, _ = fixture.run(routers["merge"])
    require(word == "done" and not calls and "extra.txt" in landed(fixture, fixture.other) and "only-a.txt" not in landed(fixture, fixture.other), f"beta was not delivered to b: {word} {calls}")
    fixture.sql("UPDATE leaf_assignments SET github = ? WHERE leaf = ?", fixture.primary, fixture.queue.show(leaf["gamma"])["id"])  # gamma's commit is in b's clone, not a's
    before = asked_in(fixture, fixture.primary)
    word, calls, _ = fixture.run(routers["merge"])
    require(word == "park" and fixture.parked(leaf["gamma"]) == "blocked" and Path(fixture.primary).name in said(fixture, leaf["gamma"]) and asked_in(fixture, fixture.primary) == before,
            f"gamma was delivered to the folder that lacks its commit, or not parked naming it: {word} {said(fixture, leaf['gamma'])}")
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
    print("PASS each leaf lands as the ask's branch in its own folder alone with no gh call; a leaf rebound to the folder that lacks its commit, and one whose branch the owner holds in its folder, park naming the folder and deliver nothing")


def prove_merge_folders_removed(fixture):
    """A leaf verified on b whose member is then removed closes the ask naming b's folder before any delivery."""
    identifier = fixture.ask("Gone page")
    require(settle(fixture, member_plan(("theta", "b", ["lattice/theta.py"]), repos=("a", "b")), review("pass")) == "advance", f"the plan of theta was not accepted: {fixture.claims(identifier)}")
    (theta,) = [issue["identifier"] for issue in fixture.queue.open_issues() if issue["title"] == "Block theta"]
    routers = fixture.routers(fixture.members)
    for stage, session in (("build", fixture.build(theta)), ("verify", HONEST)):
        word, _, _ = fixture.run(routers[stage], session)
        require(word == "advance", f"theta {stage}: {word}")
    before = asked_in(fixture, fixture.other)
    word, calls, started = fixture.without_b(lambda gone: fixture.run(gone["merge"]))
    require(word == "closed" and not calls and not started and asked_in(fixture, fixture.other) == before, f"theta, bound to a removed member: {word} {calls} {started}")
    refused(fixture, theta, Path(fixture.other).name)
    print("PASS a verified leaf whose member is then removed closes the ask naming its folder, before any delivery")


def probes(fixture):
    """The probe records of the parks evidence, read as the Parks gate reads them."""
    return [(path, record) for path, record in read_evidence(fixture.root.path, "parks") if path.name.startswith("probe-")]


def prove_merge(fixture, leaf, routers):
    """A merge parked prerequisites on b is requeued by the probe once b's main is green, not while only a's is; then it merges on b alone."""
    fixture.sql("UPDATE issues SET status = 'canceled' WHERE id = ?", fixture.queue.show(leaf["alpha"])["id"])  # a, whose main stays green
    fixture.edit_gh(OTHER, main_runs=[RED])
    word, calls, _ = fixture.run(routers["merge"])
    require(word == "park" and fixture.parked(leaf["beta"]) == "prerequisites" and reached(calls, OTHER), f"beta's merge: {word} {calls}")
    fixture.probe_parks(routers)
    require(fixture.parked(leaf["beta"]) == "prerequisites", "the park was requeued while only a's main was green")
    fixture.edit_gh(OTHER, main_runs=[MAIN])
    fixture.probe_parks(routers)
    require(fixture.parked(leaf["beta"]) is None, "the park was not requeued once b's main was green")
    require(any(record["issue"] == leaf["beta"] for _, record in probes(fixture)), "no probe record for the park cleared by b's green main")
    word, calls, _ = fixture.run(routers["merge"])
    require(word == "done" and ("pr merge", OTHER, OTHER) in calls  # the viewer login read names no repo and is served a's default, so only calls naming one are held to b
            and {named for _, named, _ in calls if named} == {OTHER} and {served for _, named, served in calls if named} == {OTHER}, f"beta was not merged on b alone: {word} {calls}")
    print("PASS a leaf parked prerequisites on b is requeued when b's main turns green and not when only a's is, and merges on b")


def prove_merge_removed(fixture, leaf, routers):
    """A merge parked prerequisites on b whose member is then removed: one probe pass requeues it, and its next merge parks
    naming b's origin before any gh call. zeta, whose goal pin only hosted review reads, is verified on b first."""
    word, calls, _ = fixture.run(routers["verify"], HONEST)
    require(word == "advance" and reached(calls, OTHER), f"zeta was not verified on b: {word} {calls}")
    fixture.sql("UPDATE issues SET status = 'canceled' WHERE id = ?", fixture.queue.show(leaf["gamma"])["id"])  # verified for b's hosted review
    fixture.edit_gh(OTHER, main_runs=[RED])
    word, calls, _ = fixture.run(routers["merge"])
    require(word == "park" and fixture.parked(leaf["zeta"]) == "prerequisites" and reached(calls, OTHER), f"zeta's merge: {word} {calls}")
    fixture.without_b(fixture.probe_parks)
    require(fixture.parked(leaf["zeta"]) is None, "the park of a leaf whose member was removed was not requeued")
    require(not any(record["issue"] == leaf["zeta"] for _, record in probes(fixture)), "a removed member's requeue wrote a probe record, which the Parks gate counts as a cleared cause")
    word, calls, started = fixture.without_b(lambda gone: fixture.run(gone["merge"]))
    require(word == "closed" and not calls and not started, f"zeta, bound to a removed member: {word} {calls} {started}")
    refused(fixture, leaf["zeta"], OTHER)
    print("PASS a leaf parked prerequisites whose member is then removed is requeued by the probe and closes the ask naming its origin before any gh call")


def prove_local(fixture):
    """A leaf bound to a's origin, when the project's only member is now a local folder, parks naming that origin before any session."""
    identifier = fixture.ask("Local page")
    require(settle(fixture, member_plan(("eta", "a", ["lattice/eta.py"]), repos=("a",)), review("pass")) == "advance",
            f"the plan of eta was not accepted: {fixture.claims(identifier)}")
    (eta,) = [issue["identifier"] for issue in fixture.queue.open_issues() if issue["title"] == "Block eta"]
    (fixture.scratch / "app").mkdir()
    folder = {"local": str(fixture.scratch / "app"), "baseBranch": "main", "installCmd": "true", "pathPrepend": []}
    fixture.queue = fixture.queue_of(None)  # the queue a worker of a local folder runs: it serves no GitHub origin
    word, calls, started = fixture.run(fixture.routers({"app": folder})["build"])
    require(word == "closed" and not calls and not started, f"eta, bound to a's origin in a local project: {word} {calls} {started}")
    refused(fixture, eta, GITHUB)
    print("PASS a leaf bound to a GitHub origin closes the ask naming it, with no session, once the project's only member is a local folder")


def prove_no_member(fixture):
    """An unbound leaf of a project of one member that cannot deliver (so no member stage) parks before any gh call or session."""
    bare = fixture.queue.file("LAT", stage="build", title="Block bare", description="A leaf in a project nothing can deliver to")
    word, calls, started = fixture.run(MemberRouter("build", {}, {}, False, "LAT", fixture.root.path, fixture.root.runs, agent_in(fixture.root.path)))
    require(word == "closed" and not calls and not started, f"bare, in a project with no member to deliver: {word} {calls} {started}")
    refused(fixture, bare, "no member repo bound")
    print("PASS an unbound leaf of a project with no member that can deliver closes the ask before any gh call or session")


def main_folders(scratch):
    scratch.mkdir()
    fixture = Routed(scratch, github=False)
    leaf = setup(fixture)
    routers = fixture.routers(fixture.members)
    prove_build_folders(fixture, leaf, routers)
    prove_build_refused(fixture, leaf, routers)
    prove_verify_folders(fixture, leaf, routers)
    prove_merge_folders(fixture, leaf, routers)
    prove_merge_folders_removed(fixture)
    prove_no_member(fixture)  # holds for GitHub too: it never reaches a member
    print("repo routing on folders proved")


def main(scratch):
    main_folders(scratch / "folders")
    scratch = scratch / "github"
    scratch.mkdir()
    fixture = Routed(scratch)
    leaf = setup(fixture)
    routers = fixture.routers(BOTH)
    prove_build(fixture, leaf, routers)
    prove_build_refused(fixture, leaf, routers)
    prove_verify(fixture, leaf, routers)
    prove_merge(fixture, leaf, routers)
    prove_merge_removed(fixture, leaf, routers)
    prove_local(fixture)
    print("repo routing proved")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-repo-routing-") as directory:
        main(Path(directory).resolve())
