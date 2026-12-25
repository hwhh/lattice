"""A worker with no --repo serves a project of two members through the real CLI, with the claude stand-in. `question --repo duo` is answered with
member-qualified citations at each member's head, and a citation of the wrong member or head is retried, then parked. `change --repo duo` is scoped and
planned over a checkout of each member; each leaf is built on the member it is bound to, in a session whose PATH holds the union of the members' pathPrepend.
A project of two members where one cannot deliver is served on the other, reads the one that cannot, and refuses a plan that names it; the milestone audit
runs for a project with one member that delivers and is a named skip for several. A project none of whose members can deliver is served for questions and
parks a change for the owner once; its own askTokenBudget applies; a member folder that is gone parks the question naming it. Faked: the claude binary."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory

from http_oracle import require
from member_citations import EFFORT, MODEL
from cross_repo_parent import SEEN, ask_branch_of, prove_closed, session
from member_plan import member_plan
from repo_routing import HONEST, Routed
from support.plan_world import review
from support.worker_world import QUESTION, git, require_exit
from worker_scope import BUILD_MODEL, SCOPE, SCOPE_MODEL
from parent_verify import AUDIT
from worker_verify import OPUS

from lattice.runner.guarded import TOOLS
from lattice.worker.oracle import ORACLE_TOOLS
from lattice.worker.scope import SCOPE_TOOLS

MISSING = "missing installCmd, pathPrepend"  # a folder that names its base branch and no install: Lattice reads it, never builds on it
ONLY_B = "only-b-tool"


class Duo(Routed):
    """The pair's root with its project file replaced by `duo` (members a and b, a tool on each member's own path)."""

    def __init__(self, scratch):
        super().__init__(scratch)
        self.bins = {key: scratch / f"bin-{key}" for key in "ab"}
        for key, folder in self.bins.items():
            folder.mkdir()
        tool = self.bins["b"] / ONLY_B
        tool.write_text("#!/bin/sh\n")
        tool.chmod(0o700)
        (self.root.path / "repos/lattice.json").unlink()
        self.write("duo", {"a": {**self.member(self.primary), "pathPrepend": [str(self.bins["a"])]},
                           "b": {**self.member(self.other), "pathPrepend": [str(self.bins["b"]), str(self.bins["a"])]}}, askTokenBudget=2525)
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
    """`change --repo duo` through the worker to a closed root: scope and plan over both members, each leaf built, verified and delivered
    on its own member's folder, then the parent verified over a clone of each member at the composite head."""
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
                     {**low, **fixture.build(alpha)}, {**low, **HONEST, "usage": {"input_tokens": 1201, "cache_read_input_tokens": 9000}},
                     {**low, **fixture.build(beta)}, {**low, **HONEST},
                     {**low, **parent}, {"model": OPUS, "effort": "high", "tools": [], "match": "", "output": {"proposals": []}})  # the PM's own launch
    result = fixture.worker()
    require_exit(result, 0, "change")
    # Four 46-token sessions, then a 1235-token verify. The second builder sees both numbers and still works.
    prompts = [Path(f"{fixture.world.claude}.prompt-{n}").read_text() for n in range(8)]
    require([i for i, text in enumerate(prompts) if "1106" in text and "1235" in text] == [5],
            "the remaining budget and last verification cost did not reach just the second builder")
    print("PASS only the tight build sees its remaining budget and the previous verify cost, excluding cache reads")
    require(f"audit {root} skipped: project DUO has several members, which the audit cannot read\n" in result.stdout,
            f"the worker did not name the audit skip: {result.stdout!r}")
    (event,) = (json.loads(line) for line in (fixture.root.state / "pm.jsonl").read_text().splitlines())
    require(event["parent"] == root and event["outcome"] == "empty", f"the PM's session did not return its empty proposals: {event}")
    require(not fixture.calls(), f"a folder project reached gh: {fixture.calls()}")
    own, fixture.database = fixture.database, fixture.root.path / "db/lattice.sqlite"  # read what the worker wrote, as the proofs of the routers do
    fixture.queue, theirs = fixture.queue_of(fixture.members), fixture.queue
    try:
        for folder in (fixture.primary, fixture.other):  # each folder holds the ask's one branch and no other
            held = git(fixture.world.home, Path(folder), "for-each-ref", "--format=%(refname:short)", "refs/heads/lattice")
            require(held == ask_branch_of(fixture, root), f"{folder} holds {held!r}, not the ask's one branch {ask_branch_of(fixture, root)}")
        prove_closed(fixture, root, None, seen)
    finally:
        fixture.database, fixture.queue = own, theirs
    print("PASS change --repo duo is scoped and planned over both members, each leaf is built, verified and delivered on its own member's folder, "
          "the parent is verified over both and closed, and the milestone audit of the project is a named skip")


def prove_one_deliverer(fixture):
    """A project of one member that delivers and one that is read only: the scope session sees both, the leaf on the first is built,
    verified and delivered, and the milestone audit runs, as it does for a project of a single member."""
    (fixture.root.path / "repos/trio.json").unlink(missing_ok=True)
    fixture.write("one", {"a": fixture.member(fixture.primary), "docs": {"local": fixture.docs, "baseBranch": "main"}}, "ONE")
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
    result = fixture.worker()
    require_exit(result, 0, "change")
    prompt = Path(f"{fixture.world.claude}.prompt-0").read_text()
    require("Read only (Lattice cannot deliver to these, so no chunk may change them): docs: missing" in prompt, "the scope session was not told docs is read only")
    require(not fixture.calls(), f"a folder project reached gh: {fixture.calls()}")
    require(f"audit {root} no findings\n" in result.stdout, f"the audit did not run: {result.stdout!r}")
    print("PASS a project of one delivering and one read-only member is changed on the first and its milestone audit runs")


def prove_read_only_project(fixture):
    """A project whose folders take no change: a question is answered over both, a change closes with a reply naming
    why each member takes none (also when the scope asked a question instead, or a split chunk was filed)."""
    (fixture.root.path / "repos/one.json").unlink()
    out = fixture.write("ro", {"a": {"local": fixture.primary, "baseBranch": "main"}, "b": {"local": fixture.other, "baseBranch": "main"}}, "RO", askTokenBudget=5000)
    require(out.count("can deliver: no") == 2, f"init printed {out!r}")
    a, b = fixture.a, fixture.b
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
    prove_change_parks(fixture)


def launched(fixture):
    return len(list(fixture.world.claude.parent.glob("claude.prompt-*")))


def closed_of(fixture, identifier):
    """What `show` says of an issue of one member closed for the owner: why it takes no change, the remedy before the member."""
    shown = fixture.root.run("show", identifier).stdout
    require("status: canceled" in shown and "closed: This asks for a change" in shown and f"a: {MISSING}" in shown, f"show printed {shown!r}")
    require(shown.index("Put right what stands") < shown.index("Repository:"), f"the reply lists the member before the remedy: {shown!r}")


def parked_of(fixture, identifier):
    """What `show` says of an issue of several members parked for the owner: what to do, then why each takes no change."""
    shown = fixture.root.run("show", identifier).stdout
    require("parked:blocked" in shown and f"a: {MISSING}" in shown and f"b: {MISSING}" in shown, f"show printed {shown!r}")
    require(shown.index("Put right what stands") < shown.index("then answer") < shown.index("Repositories:"), f"the park lists the members before the remedy: {shown!r}")


def prove_change_parks(fixture):
    high = {"model": SCOPE_MODEL, "effort": "high", "tools": list(SCOPE_TOOLS), "match": ""}
    for name, output, sessions in (("plan", {**SCOPE, "plan": True}, 1), ("no done_when, a question", {**SCOPE, "done_when": [], "question": "Which?"}, 1),
                                   ("split chunk", None, 0), ("one member", SCOPE, 1)):
        word, said_of = ("closed", closed_of) if name == "one member" else ("park", parked_of)
        if name == "one member":
            fixture.write("ro", {"a": {"local": fixture.primary, "baseBranch": "main"}}, "RO")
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
    """Members a and b with no settings: plain folders."""
    return {"a": {"local": fixture.primary}, "b": {"local": fixture.other}}


def prove_budget(fixture):
    """The project's own askTokenBudget is the one applied: a question answered badly spends more than 40 tokens, so the next claim parks over-budget."""
    fixture.write("ro", pair_of(fixture), "RO", askTokenBudget=40)
    wrong = {"model": MODEL, "effort": EFFORT, "tools": list(ORACLE_TOOLS), "output": answer([f"b/extra.txt:1@{fixture.a}"])}
    fixture.sessions(wrong, wrong)
    filed = fixture.root.run("question", "--repo", "ro", QUESTION)
    require_exit(filed, 0, "file the question")
    identifier = filed.stdout.strip()
    result = fixture.worker()
    require_exit(result, 0, "over budget")
    require(result.stdout == f"retry {identifier} answer\npark {identifier} answer\nidle\n" and launched(fixture) == 1, f"the worker printed {result.stdout!r}")
    require("parked:over-budget" in fixture.root.run("show", identifier).stdout, "the ask did not park over-budget")
    require_exit(fixture.root.run("answer", identifier, "Continue"), 0, "extend budget")
    fixture.sessions({**wrong, "output": answer([f"b/extra.txt:1@{fixture.b}"])})
    again = fixture.worker()
    require_exit(again, 0, "extended budget")
    require(again.stdout == f"done {identifier} answer\nidle\n", f"the answered park did not allow another session: {again.stdout!r}")
    print("PASS a question exceeding its project budget parks before the next session and resumes on the owner's answer")


def prove_gone_folder(fixture):
    """A folder member that is gone parks the question naming that folder, before any session: a folder is read as each ask reaches it, so it never pauses the worker."""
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


def main(scratch):
    fixture = Duo(scratch)
    prove_question(fixture)
    prove_refused(fixture)
    prove_change(fixture)
    prove_budget(fixture)
    prove_gone_folder(fixture)
    prove_one_deliverer(fixture)
    prove_read_only_project(fixture)
    print("worker duo proved")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-duo-") as directory:
        main(Path(directory).resolve())
