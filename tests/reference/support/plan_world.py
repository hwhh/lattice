"""Plan fixtures for the worker proofs: plans and blocks as a planner session returns them, a synthetic vision file
that moves during a session, and a critic's findings."""

from pathlib import Path
import shlex

from http_oracle import require
from support.worker_world import amend_member, git

ASK = "Show the worker's recent runs on an insights page."
REPO = "lattice"
GOAL = "docs/charter.md"
NEIGHBOR = "docs/roadmap.md"


def nominate(root, path):
    amend_member(root, goalFile=path)


def goal_history(world, *, github=False):
    """Commit one synthetic vision to the shared project. The returned command advances its main during the first session: the folder's, or the origin's of a project on GitHub."""
    work = world.scratch / "work" if github else world.folder
    (work / "docs").mkdir()
    (work / GOAL).write_text("Keep a local history.\n")
    (work / NEIGHBOR).write_text("Track a different project.\n")
    (work / "docs/link.md").symlink_to("roadmap.md")
    git(world.home, work, "add", "docs")
    git(world.home, work, "commit", "-m", "enroll")
    if github:
        git(world.home, work, "push", "origin", "main")
    head = git(world.home, work, "rev-parse", "HEAD")
    git(world.home, work, "switch", "-c", "later")
    (work / GOAL).write_text("Replace the local history.\n")
    git(world.home, work, "commit", "-am", "amend vision")
    git(world.home, work, "switch", "main")
    if github:
        return head, shlex.join(["git", "-C", str(work), "push", "--quiet", str(world.origin), "later:main"])
    return head, shlex.join(["git", "-C", str(work), "merge", "--quiet", "--ff-only", "later"])


def observe_goal(world):
    output = shlex.quote(str(world.scratch / "observed-goals"))
    return f"{{ git rev-parse HEAD && cat {GOAL}; }} >> {output}"


def require_goal(world, head, count, *, github=False):
    lines = (world.scratch / "observed-goals").read_text().splitlines()
    require(lines == [head, "Keep a local history."] * count, "a session read another vision or checkout")
    require(git(world.home, world.origin if github else world.folder, "rev-parse", "main") != head, "main never advanced")
    for number in range(count):
        prompt = Path(f"{world.claude}.prompt-{number}").read_text()
        require(f"{GOAL}@{head} (available)" in prompt and NEIGHBOR not in prompt,
                f"session {number} did not receive the nominated reference")


def criterion(name):
    return {"id": name, "check": f"check {name}", "fails_at_base": f"{name} fails at base",
            "bad_input": f"bad input of {name}", "runtime": False}


def chunk(name, files, depends=()):
    return {"id": name, "title": f"Block {name}", "repo": REPO, "demo": f"demo of {name}", "depends": list(depends),
            "files": list(files), "est_loc": 150, "size": "S", "risk": [], "criteria": [name], "gate_cmd": "true"}


def plan(*chunks):
    return {
        "status": "candidate", "prose": "# Plan: insights", "questions": [],
        "plan": {
            "version": 1, "slug": "insights", "tier": "T2", "depth": 1, "goal": "Insights page.",
            "done_when": ["the page lists runs"], "out_of_scope": [], "repos": [REPO], "red_flags": [], "unknowns": [],
            "sources": [], "challenges": [], "challenges_checked": "nothing cheaper", "decisions": [],
            "criteria": [criterion(one["id"]) for one in chunks], "chunks": list(chunks), "critic": [],
        },
    }


CONTRACT = ["lattice/api/insights_model.py"]
PAGE = "the page lists runs from api's endpoint"


def defect(depends=()):
    """Three blocks whose `page` demo uses the endpoint `api` adds: only `depends` can say so, and plan-check passes
    either way."""
    page = {**chunk("page", ["src/app/insights/page.tsx"], depends), "demo": PAGE}
    return plan(chunk("contract", CONTRACT), chunk("api", ["lattice/api/insights.py"], ["contract"]), page)


def anchored(anchors):
    """A claim's anchors: each string a quote, each (path, line) a line."""
    return {"quotes": [one for one in anchors if isinstance(one, str)],
            "lines": [{"path": one[0], "line": one[1]} for one in anchors if not isinstance(one, str)]}


def review(verdict, *findings, challenges=()):
    """Findings are (sev, where, claim, fix, anchors), challenges (claim, recommendation, anchors)."""
    return {"verdict": verdict, "findings": [
        {"sev": sev, "where": where, "claim": claim, "evidence": "read it", "fix": fix, **anchored(anchors)}
        for sev, where, claim, fix, anchors in findings
    ], "challenges": [{"claim": claim, "evidence": "read it", "better_alternative": "cut it otherwise",
                       "recommendation": recommendation, **anchored(anchors)} for claim, recommendation, anchors in challenges]}


API = '"title": "Block api"'


def cuttable():
    """contract and api stand alone and page needs api: cutting api out leaves contract free to build and page waiting."""
    page = {**chunk("page", ["src/app/insights/page.tsx"], ["api"]), "demo": PAGE}
    return plan(chunk("contract", CONTRACT), chunk("api", ["lattice/api/insights.py"]), page)


def sub_plan(slug, *chunks, done_when):
    """A depth-2 plan of the split chunk of `insights` named by `slug`."""
    made = plan(*chunks)
    return {**made, "plan": {**made["plan"], "slug": slug, "depth": 2, "parent": "insights", "done_when": list(done_when)}}
