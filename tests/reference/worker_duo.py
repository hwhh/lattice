"""A worker with no --repo serves a project of two members through the real CLI, with the claude stand-in and a fake gh serving both
origins. `question --repo duo` is answered with member-qualified citations at each member's head, and a citation of the wrong member
or head is retried, then parked. `change --repo duo` is scoped and planned over a checkout of each member; each leaf is built on the
member it is bound to, in a session whose PATH holds the union of the members' pathPrepend. A project of two members where one cannot
deliver is served on the other, reads the one that cannot, and refuses a plan that names it; the milestone audit runs for a project with one
member that delivers and is a named skip for several. A project none of whose members can deliver is served for questions and parks a
change for the owner once; its own askTokenBudget applies; a GitHub pause heals by asking only the members that deliver, and a member whose
origin is gone keeps the worker paused. Faked: the claude and gh binaries."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory

from http_oracle import require
from member_checkout import DOCS, OTHER
from member_citations import EFFORT, MODEL
from cross_repo_parent import SEEN, ask_branch_of, both_green, main_of, prove_closed, session
from member_plan import member_plan
from repo_routing import HONEST, Routed
from support.plan_world import review
from support.worker_world import GITHUB, QUESTION, git, require_exit
from worker_scope import BUILD_MODEL, SCOPE, SCOPE_MODEL
from parent_verify import AUDIT
from worker_verify import OPUS

from lattice.runner.guarded import TOOLS
from lattice.worker.journal import update
from lattice.worker.oracle import ORACLE_TOOLS
from lattice.worker.scope import SCOPE_TOOLS

BARE = {"github": DOCS, "baseBranch": "main"}  # a member with no settings
READ_ONLY = {**BARE, "gateCheck": "docs / gate"}  # one that names part of its gate: Lattice reads it, never builds on it
ARCHIVED = "it is archived on GitHub"
ONLY_B = "only-b-tool"


class Duo(Routed):
    """The pair's root with its project file replaced by `duo` (members a and b, a tool on each member's own path): folders, or repositories on GitHub."""

    def __init__(self, scratch, github=True):
        super().__init__(scratch, github)
        self.bins = {key: scratch / f"bin-{key}" for key in "ab"}
        for key, folder in self.bins.items():
            folder.mkdir()
        tool = self.bins["b"] / ONLY_B
        tool.write_text("#!/bin/sh\n")
        tool.chmod(0o700)
        (self.root.path / "repos/lattice.json").unlink()
        self.write("duo", {"a": {**self.member(self.primary), "pathPrepend": [str(self.bins["a"])]},
                           "b": {**self.member(self.other), "pathPrepend": [str(self.bins["b"]), str(self.bins["a"])]}})
        self.seen = 0

    def write(self, name, members, key="DUO", **extra):
        path = self.root.path / f"repos/{name}.json"
        path.write_text(json.dumps({"project": key, "branchPrefix": "work/", "members": members, **extra}))
        path.chmod(0o600)
        init = self.root.run("init", "--repo", name)
        require_exit(init, 0, f"init {name}")
        return init.stdout

    def sessions(self, *entries):
        for stale in (*self.world.claude.parent.glob("claude.taken*"), *self.world.claude.parent.glob("claude.prompt-*")):
            stale.unlink()
        Path(f"{self.world.claude}.json").write_text(json.dumps({"sessions": list(entries)}))

    def archive(self, *repos):
        """GitHub says these repositories, and no others, are archived."""
        path = Path(f"{self.world.gh}.json")
        state = json.loads(path.read_text())
        for each in (state, *state["others"].values()):
            each["closed"] = dict.fromkeys(repos, "true true true")
        path.write_text(json.dumps(state))

    def worker(self, *argv, timeout=120):
        return self.root.run("worker", *argv, "--until-idle", timeout=timeout)

    def observe(self):
        """A shell line that records what a session's PATH finds of the tool only b's path provides."""
        self.seen += 1
        record = self.scratch / f"found-{self.seen}.txt"
        return f"command -v {ONLY_B} > {record} || true", record


def answer(evidence):
    return {"verdict": "answered", "findings": [], "answers": [{"index": 0, "answer": "Both members.", "evidence": evidence}]}


def question(fixture, evidence, observe=None):
    """A `question --repo duo` filed and the worker run over it: (the issue, the worker's result)."""
    entry = {"model": MODEL, "effort": EFFORT, "tools": list(ORACLE_TOOLS), "output": answer(evidence)}
    if observe:
        entry["observe"] = observe
    fixture.sessions(entry, entry)
    filed = fixture.root.run("question", "--repo", "duo", QUESTION)
    require_exit(filed, 0, "file the question")
    return filed.stdout.strip(), fixture.worker()


def prove_question(fixture):
    a, b = fixture.a, fixture.b
    observe, found = fixture.observe()
    evidence = [f"a/lattice/state/database.py:15@{a}", f"b/extra.txt:1@{b}", f"commit:b@{b}"]
    identifier, result = question(fixture, evidence, observe)
    require_exit(result, 0, "question")
    require(result.stdout == f"done {identifier} answer\nidle\n", f"the worker printed {result.stdout!r} and {result.stderr!r}")
    shown = fixture.root.run("show", identifier).stdout.splitlines()
    require([line for line in shown if line.startswith("evidence: ")] == [f"evidence: {cite}" for cite in evidence], f"show printed {shown}")
    prompt = Path(f"{fixture.world.claude}.prompt-0").read_text()
    require(f"a: {a}" in prompt and f"b: {b}" in prompt, "the prompt does not give each member's head")
    union = found.read_text().strip()
    require(union == str(fixture.bins["b"] / ONLY_B), f"a session found {union!r}, not the tool only b's path provides")
    print("PASS worker with no --repo serves a project of two members: a question is answered with a/<path>:<line>@<head>, b/<path>:<line>@<head> "
          "and commit:b@<sha> citations, and a session's PATH finds a tool only member b's pathPrepend provides")


def prove_refused(fixture):
    a, b = fixture.a, fixture.b
    for case, cite in (("wrong head", f"b/extra.txt:1@{a}"), ("wrong member", f"b/only-a.txt:1@{b}"), ("unqualified", f"extra.txt:1@{b}")):
        identifier, result = question(fixture, [cite])
        require_exit(result, 0, case)
        require(result.stdout == f"retry {identifier} answer\nclosed {identifier} answer\nidle\n", f"{case}: the worker printed {result.stdout!r}")
        shown = fixture.root.run("show", identifier).stdout
        require("closed: could not answer with citations: " in shown and "evidence:" not in shown, f"{case}: show printed {shown!r}")
    print("PASS a citation at the other member's head, a path only in the other member, and an unqualified path are each refused and retried once, "
          "then the question closes with the diagnostic")


def prove_change(fixture):
    """`change --repo duo` through the worker to a closed root: scope and plan over both members, each leaf built, verified and merged
    on its own member's origin, then the parent verified over a clone of each member at the composite head."""
    plan = member_plan(("alpha", "a", ["lattice/alpha.py"]), ("beta", "b", ["lattice/beta.py"]), repos=("a", "b"))
    high = {"model": SCOPE_MODEL, "effort": "high", "tools": list(SCOPE_TOOLS), "match": ""}  # every prompt holds "", so these go in order
    low = {"model": BUILD_MODEL, "tools": list(TOOLS), "match": ""}
    seen = fixture.scratch / "seen-duo.txt"
    parent = session(["test -f a/calc.py && test -f b/calc.py"], "@COMPOSITE", SEEN % seen)
    filed = fixture.root.run("change", "--repo", "duo", "Insights page")
    require_exit(filed, 0, "file the change")
    root = filed.stdout.strip()
    key, number = root.rsplit("-", 1)
    alpha, beta = f"{key}-{int(number) + 1}", f"{key}-{int(number) + 2}"  # the plan's leaves, numbered after the root in chunk order
    fixture.sessions({**high, "output": {**SCOPE, "plan": True}}, {**high, "output": plan}, {**high, "output": review("pass")},
                     {**low, **fixture.build(alpha)}, {**low, **HONEST}, {**low, **fixture.build(beta)}, {**low, **HONEST},
                     {**low, **parent}, {"model": OPUS, "effort": "high", "tools": [], "match": "", "output": {"proposals": []}})  # the PM's own launch
    both_green(fixture)
    result = fixture.worker()
    require_exit(result, 0, "change")
    require(f"audit {root} skipped: project DUO has several members, which the audit cannot read\n" in result.stdout,
            f"the worker did not name the audit skip: {result.stdout!r}")
    (event,) = (json.loads(line) for line in (fixture.root.state / "pm.jsonl").read_text().splitlines())
    require(event["parent"] == root and event["outcome"] == "empty", f"the PM's session did not return its empty proposals: {event}")
    if fixture.github:
        for origin in (GITHUB, OTHER):
            require(len(fixture.gh_state(origin).get("merges", [])) == 1, f"the leaf was not merged once on {origin}: {result.stdout!r} {result.stderr!r}")
    else:
        require(not fixture.calls(), f"a folder project reached gh: {fixture.calls()}")
    own, fixture.database = fixture.database, fixture.root.path / "db/lattice.sqlite"  # read what the worker wrote, as the proofs of the routers do
    fixture.queue, theirs = fixture.queue_of(fixture.members), fixture.queue
    try:
        if not fixture.github:  # each folder holds the ask's one branch and no other
            for folder in (fixture.primary, fixture.other):
                held = git(fixture.world.home, Path(folder), "for-each-ref", "--format=%(refname:short)", "refs/heads/lattice")
                require(held == ask_branch_of(fixture, root), f"{folder} holds {held!r}, not the ask's one branch {ask_branch_of(fixture, root)}")
        prove_closed(fixture, root, None, seen)
    finally:
        fixture.database, fixture.queue = own, theirs
    print("PASS change --repo duo is scoped and planned over both members, each leaf is built, verified and merged on its own member's origin, "
          "the parent is verified over both and closed, and the milestone audit of the project is a named skip")


def prove_undeliverable(fixture):
    (fixture.root.path / "repos/duo.json").unlink()
    out = fixture.write("trio", {"a": fixture.member(GITHUB), "b": fixture.member(OTHER), "docs": BARE}, "TRI")
    require("can deliver: no" not in out, f"init printed {out!r}")
    fixture.archive(DOCS)
    plan = member_plan(("alpha", "a", ["lattice/alpha.py"]), ("beta", "docs", ["lattice/beta.py"]), repos=("a", "docs"))
    high = {"model": SCOPE_MODEL, "effort": "high", "tools": list(SCOPE_TOOLS), "match": ""}  # every prompt holds "", so these go in order
    fixture.sessions({**high, "output": {**SCOPE, "plan": True}}, {**high, "output": plan}, {**high, "output": plan})
    require_exit(fixture.root.run("change", "--repo", "trio", "Insights page"), 0, "file")
    result = fixture.worker("--repo", "trio")
    claims = fixture.root.claims()
    require(f"docs, which cannot deliver: {ARCHIVED}" in json.dumps(claims), f"the plan naming docs was not refused: {result.stdout!r} {claims}")
    print("PASS a project of two members and one archived on GitHub is served on the two, and a plan naming the archived one is refused with that reason")


def prove_one_deliverer(fixture):
    """A project of one member that delivers and one that is read only: the scope session sees both, the leaf on the first is built,
    verified and merged, and the milestone audit runs, as it does for a project of a single member."""
    (fixture.root.path / "repos/trio.json").unlink(missing_ok=True)
    fixture.write("one", {"a": fixture.member(GITHUB), "docs": READ_ONLY}, "ONE")
    plan = member_plan(("alpha", "a", ["lattice/alpha.py"]), repos=("a", "docs"))
    high = {"model": SCOPE_MODEL, "effort": "high", "tools": list(SCOPE_TOOLS), "match": ""}
    low = {"model": BUILD_MODEL, "tools": list(TOOLS), "match": ""}
    filed = fixture.root.run("change", "--repo", "one", "Insights page")
    require_exit(filed, 0, "file the change")
    root = filed.stdout.strip()
    key, number = root.rsplit("-", 1)
    alpha = f"{key}-{int(number) + 1}"
    parent = session(["test -f calc.py"])  # one member delivers, so the parent is verified over its plain clone
    fixture.sessions({**high, "output": {**SCOPE, "plan": True}}, {**high, "output": plan}, {**high, "output": review("pass")},
                     {**low, **fixture.build(alpha)}, {**low, **HONEST}, {**low, **parent}, {**AUDIT, "match": ""},
                     {"model": OPUS, "effort": "high", "tools": [], "match": "", "output": {"proposals": []}})
    both_green(fixture)
    merged = len(fixture.gh_state(GITHUB).get("merges", []))
    result = fixture.worker()
    require_exit(result, 0, "change")
    prompt = Path(f"{fixture.world.claude}.prompt-0").read_text()
    require("Read only (Lattice cannot deliver to these, so no chunk may change them): docs: missing" in prompt, "the scope session was not told docs is read only")
    require(len(fixture.gh_state(GITHUB).get("merges", [])) == merged + 1, f"the leaf was not merged once: {result.stdout!r} {result.stderr!r}")
    require(f"audit {root} no findings\n" in result.stdout, f"the audit did not run: {result.stdout!r}")
    print("PASS a project of one delivering and one read-only member is changed on the first and its milestone audit runs")


def prove_github_recovery(fixture):
    """A GitHub infra pause of the one-deliverer project heals by listing pull requests of the member that delivers, not of the read-only one."""
    update(fixture.root.state / "journal.json", paused=True, pauseReason="infra-streak:github", infraStreak=3)
    before = len(json.loads(Path(f"{fixture.world.gh}.json").read_text()).get("targets", []))
    result = fixture.worker()
    require_exit(result, 0, "recovery")
    require(result.stdout == "paused\nresumed\nidle\n", f"the worker printed {result.stdout!r} and {result.stderr!r}")
    state = json.loads(Path(f"{fixture.world.gh}.json").read_text())
    named = {repo for (command, _), (repo, _) in zip(state["calls"][before:], state["targets"][before:], strict=True) if command == "pr list"}
    require(named == {GITHUB}, f"the recovery listed pull requests of {named}")
    # A delivering repo GitHub no longer knows does not keep every other project paused; any other failure of it does.
    fixture.write("one", {"a": fixture.member(GITHUB), "docs": READ_ONLY, "gone": {"github": "example-owner/gone", "baseBranch": "main"}}, "ONE")
    update(fixture.root.state / "journal.json", paused=True, pauseReason="infra-streak:github", infraStreak=3)
    result = fixture.worker()
    require("resumed\n" in result.stdout, f"a repo that is gone held the pause: {result.stdout!r} and {result.stderr!r}")
    print("PASS a GitHub pause heals by listing pull requests of the delivering members only, and a repo GitHub cannot find holds nothing back")


def prove_read_only_project(fixture):
    """A project whose repos are archived on GitHub: a question is answered over both, a change closes with a reply naming
    why each member takes none (also when the scope asked a question instead, or a split chunk was filed), the project's own
    budget applies, and a member whose origin is gone fails the worker's probe."""
    (fixture.root.path / "repos/one.json").unlink()
    out = fixture.write("ro", {"a": {"github": GITHUB, "baseBranch": "main"}, "b": {"github": OTHER, "baseBranch": "main"}}, "RO", askTokenBudget=5000)
    require(out.count("can deliver: yes") == 2, f"init printed {out!r}")
    fixture.archive(GITHUB, OTHER)
    a, b = main_of(fixture, GITHUB), main_of(fixture, OTHER)  # the earlier proofs merged leaves, so the members' heads moved
    evidence = [f"a/lattice/state/database.py:15@{a}", f"b/extra.txt:1@{b}"]
    entry = {"model": MODEL, "effort": EFFORT, "tools": list(ORACLE_TOOLS), "output": answer(evidence)}
    fixture.sessions(entry)
    filed = fixture.root.run("question", "--repo", "ro", QUESTION)
    require_exit(filed, 0, "file the question")
    identifier = filed.stdout.strip()
    result = fixture.worker()
    require_exit(result, 0, "question")
    require(result.stdout == f"done {identifier} answer\nidle\n", f"the worker printed {result.stdout!r} and {result.stderr!r}")
    shown = fixture.root.run("show", identifier).stdout.splitlines()
    require([line for line in shown if line.startswith("evidence: ")] == [f"evidence: {cite}" for cite in evidence], f"show printed {shown}")
    print("PASS a question on a project with no delivering member is answered with a citation of each member at its head")
    prove_shared_repo(fixture)
    prove_change_parks(fixture)
    prove_budget(fixture)
    prove_unreadable_member(fixture)


def prove_shared_repo(fixture):
    """Two projects have one GitHub repo, spelled in two letter cases: one worker answers both from one clone."""
    fixture.write("again", {"a": {"github": GITHUB.title(), "baseBranch": "main"}}, "AGN")
    for name, folder in (("ro", "a/"), ("again", "")):  # a project of one member is cited by the repo's own paths
        cited = [f"{folder}lattice/state/database.py:15@{main_of(fixture, GITHUB)}"]
        fixture.sessions({"model": MODEL, "effort": EFFORT, "tools": list(ORACLE_TOOLS), "output": answer(cited)})
        filed = fixture.root.run("question", "--repo", name, QUESTION)
        require_exit(filed, 0, f"file the question of {name}")
        result = fixture.worker()
        require((result.returncode, result.stdout) == (0, f"done {filed.stdout.strip()} answer\nidle\n"), f"{name}: the worker printed {result.stdout!r} and {result.stderr!r}")
    clones = [clone.name for clone in (fixture.root.path / "clones").iterdir() if clone.name.lower() == GITHUB.replace("/", "@").lower()]
    require(len(clones) == 1, f"the repo has the clones {clones}")
    (fixture.root.path / "repos/again.json").unlink()
    print("PASS a GitHub repo that two projects spell in two letter cases is one clone, and one worker answers an ask of each")


def launched(fixture):
    return len(list(fixture.world.claude.parent.glob("claude.prompt-*")))


def closed_of(fixture, identifier):
    """What `show` says of an issue of one member closed for the owner: why it takes no change, the remedy before the member."""
    shown = fixture.root.run("show", identifier).stdout
    require("status: canceled" in shown and "closed: Closed as failed" in shown and f"{GITHUB}: {ARCHIVED}" in shown, f"show printed {shown!r}")
    require(shown.index("Put right what stands") < shown.index("Repository:"), f"the reply lists the member before the remedy: {shown!r}")


def parked_of(fixture, identifier):
    """What `show` says of an issue of several members parked for the owner: what to do, then why each takes no change."""
    shown = fixture.root.run("show", identifier).stdout
    require("parked:blocked" in shown and f"a: {ARCHIVED}" in shown and f"b: {ARCHIVED}" in shown, f"show printed {shown!r}")
    require(shown.index("Put right what stands") < shown.index("then answer") < shown.index("Repositories:"), f"the park lists the members before the remedy: {shown!r}")


def prove_change_parks(fixture):
    high = {"model": SCOPE_MODEL, "effort": "high", "tools": list(SCOPE_TOOLS), "match": ""}
    for name, output, sessions in (("plan", {**SCOPE, "plan": True}, 1), ("no done_when, a question", {**SCOPE, "done_when": [], "question": "Which?"}, 1),
                                   ("split chunk", None, 0), ("one member", SCOPE, 1)):
        word, said_of = ("closed", closed_of) if name == "one member" else ("park", parked_of)
        if name == "one member":
            fixture.write("ro", {"a": {"github": GITHUB, "baseBranch": "main"}}, "RO")
        fixture.sessions(*([{**high, "output": output}] if output else []))
        text = json.dumps({"split": True, "plan": {"slug": "wide", "depth": 0}, "goal": "Insights page"}) if output is None else "Insights page"
        filed = fixture.root.run("change", "--repo", "ro", text)
        require_exit(filed, 0, f"file the change: {name}")
        identifier = filed.stdout.strip()
        result = fixture.worker()
        require_exit(result, 0, name)
        require(result.stdout == f"{word} {identifier} plan\nidle\n", f"{name}: the worker printed {result.stdout!r} and {result.stderr!r}")
        require(launched(fixture) == sessions, f"{name}: {launched(fixture)} sessions ran")
        said_of(fixture, identifier)
        again = fixture.worker()
        require(again.stdout == "idle\n", f"{name}: a second worker printed {again.stdout!r}")
    print("PASS a change on a project of several members, none delivering, parks once with the remedy before the members, and of one such member closes, whether the scope planned, "
          "asked a question or the ask was a split chunk (which launches no session), and the next worker run is idle")


def pair_of(fixture):
    """Members a and b with no settings: archived repositories on GitHub, plain folders otherwise."""
    if fixture.github:
        return {"a": {"github": GITHUB, "baseBranch": "main"}, "b": {"github": OTHER, "baseBranch": "main"}}
    return {"a": {"local": fixture.primary}, "b": {"local": fixture.other}}


def prove_budget(fixture):
    """The project's own askTokenBudget is the one applied: a question answered badly spends more than 5 tokens, so the next claim parks over-budget."""
    fixture.write("ro", pair_of(fixture), "RO", askTokenBudget=5)
    wrong = {"model": MODEL, "effort": EFFORT, "tools": list(ORACLE_TOOLS), "output": answer([f"b/extra.txt:1@{fixture.a}"])}
    fixture.sessions(wrong, wrong)
    filed = fixture.root.run("question", "--repo", "ro", QUESTION)
    require_exit(filed, 0, "file the question")
    identifier = filed.stdout.strip()
    result = fixture.worker()
    require_exit(result, 0, "over budget")
    require(result.stdout == f"retry {identifier} answer\npark {identifier} answer\nidle\n" and launched(fixture) == 1, f"the worker printed {result.stdout!r}")
    require("parked:over-budget" in fixture.root.run("show", identifier).stdout, "the ask did not park over-budget")
    print("PASS a question whose first session spends more than the project's askTokenBudget parks over-budget before a second session")


def prove_gone_folder(fixture):
    """A folder member that is gone parks the question naming that folder, before any session: a folder is read as each ask reaches it, so it never pauses the worker
    (the GitHub probe cases below are GitHub's)."""
    fixture.write("ro", pair_of(fixture), "RO")
    away = Path(f"{fixture.other}.away")
    Path(fixture.other).rename(away)
    try:
        fixture.sessions({"model": MODEL, "effort": EFFORT, "tools": list(ORACLE_TOOLS), "output": answer([f"a/lattice/state/database.py:15@{fixture.a}"])})
        filed = fixture.root.run("question", "--repo", "ro", QUESTION)
        require_exit(filed, 0, "file the question")
        identifier = filed.stdout.strip()
        result = fixture.worker("--repo", "ro")
        require_exit(result, 0, "gone folder")
        require(result.stdout == f"park {identifier} answer\nidle\n" and not launched(fixture), f"the worker printed {result.stdout!r} and ran {launched(fixture)} sessions")
        shown = fixture.root.run("show", identifier).stdout
        require("parked:blocked" in shown and f"{Path(fixture.other).name}: it cannot be read" in shown, f"show printed {shown!r}")
    finally:
        away.rename(fixture.other)
    print("PASS a question on a project with a member folder that is gone parks naming that folder with no session")


def prove_unreadable_member(fixture):
    """A member whose origin is gone fails the worker's probe closed: the pause does not heal and nothing is answered."""
    fixture.write("ro", {"a": {"github": GITHUB, "baseBranch": "main"}, "b": {"github": "example-owner/gone", "baseBranch": "main"}}, "RO")
    update(fixture.root.state / "journal.json", paused=True, pauseReason="infra-streak:git", infraStreak=3)
    result = fixture.worker()
    require_exit(result, 3, "unreadable member")
    require("probe failed:" in result.stdout and "done" not in result.stdout, f"the worker printed {result.stdout!r} and {result.stderr!r}")
    # A reachable origin whose base branch is gone fails the probe the way the claim would, or the pause heals into the same failure.
    fixture.write("ro", {"a": {"github": GITHUB, "baseBranch": "main"}, "b": {"github": OTHER, "baseBranch": "deleted"}}, "RO")
    update(fixture.root.state / "journal.json", paused=True, pauseReason="infra-streak:git", infraStreak=3)
    result = fixture.worker()
    require_exit(result, 3, "missing base branch")
    require("probe failed:" in result.stdout and "base branch deleted not found" in result.stdout and "resumed" not in result.stdout,
            f"the worker printed {result.stdout!r} and {result.stderr!r}")
    print("PASS a member whose origin cannot be read, or whose base branch is gone, keeps the worker paused: the probe fails and nothing is answered")


def main(scratch):
    (scratch / "folders").mkdir()
    fixture = Duo(scratch / "folders", github=False)
    prove_question(fixture)
    prove_refused(fixture)
    prove_change(fixture)
    prove_budget(fixture)
    prove_gone_folder(fixture)
    # What follows is GitHub's: archived repositories, merges on each origin, a pause healed by listing pull requests (c5e deletes it with the route).
    (scratch / "github").mkdir()
    fixture = Duo(scratch / "github")
    prove_change(fixture)
    prove_undeliverable(fixture)
    prove_one_deliverer(fixture)
    prove_github_recovery(fixture)
    prove_read_only_project(fixture)
    print("worker duo proved")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-duo-") as directory:
        main(Path(directory).resolve())
