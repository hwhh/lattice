"""A parent whose landed leaves touched two members is verified over both, once every descendant is resolved, and over no other.
Through the real LocalQueue, dispatcher step, member routers, BuildStage, VerifyStage and BranchMergeStage over a project of members a
and b, two folders, with the claude stand-in building and verifying (the worker still builds one-member
routers, so the multi-member ones are built here as the worker will build them). Leaf beta (b) needs leaf alpha (a): its first claim
follows alpha's merge. The root then verifies once both merged, in one session over a plain clone of each member at run.repo/<key>,
with a `live` per member and a composite head, and closes; so does a root whose split child landed leaves
in both. A merged leaf with a canceled sibling verifies on its own member alone, with the head and live of a one-member parent.
Bad inputs: a touched folder gone from the project file parks naming it; a landed leaf with no member
recoverable parks naming the leaf; a session that writes in repo/b is a retry naming `b/<path>`. Faked: the claude binary."""

import asyncio
from contextlib import closing
from datetime import UTC, datetime
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from http_oracle import require
from member_plan import NOBODY, member_plan, settle
from repo_routing import HONEST, Routed
from support.plan_world import review
from support.worker_world import git
from worker_verify import DROPPED, REFUSED, UNBLOCKED, line_of, report, row

from lattice.localqueue.queue import LOCAL_AGENT
from lattice.runner.askbranch import branch_name
from lattice.runner.rundir import composite_head
from lattice.state.database import open_db
from lattice.state.issues import update_issue
from lattice.state.workflow import Context

SPLIT = {"split": True, "est_loc": 1500, "size": "XL"}
SEEN = "for k in a b; do if [ -d $k/.git ]; then echo \"$k clone $(git -C $k rev-parse HEAD)\"; else echo \"$k none\"; fi; done > %s"


def children(fixture, identifier):
    """The leaves under `identifier`, by chunk name, as identifiers."""
    return {title.removeprefix("Block "): f"LAT-{number}" for title, number in
            fixture.sql("SELECT title, number FROM issues WHERE parent_id = ?", fixture.queue.show(identifier)["id"])}


def planned(fixture, *chunks):
    """An ask planned into these chunks: its identifier and its leaves."""
    root = fixture.ask()
    require(settle(fixture, member_plan(*chunks), review("pass")) == "advance", f"the plan was not accepted: {fixture.claims(root)}")
    return root, children(fixture, root)


def land(fixture, routers, identifier, origin, merge=True):
    """One leaf built, verified and (unless `merge` is off) merged on its own member's folder."""
    for stage, session in (("build", fixture.build(identifier)), ("verify", HONEST), ("merge", None)):
        if stage == "merge" and not merge:
            return
        word, calls, _ = fixture.run(routers[stage], session)
        require(word == ("done" if stage == "merge" else "advance") and not calls, f"{identifier} {stage} on {origin}: {word} {calls} {fixture.sql("SELECT i.number, c.stage, c.state, c.end_reason FROM claims c JOIN issues i ON i.id = c.issue_id ORDER BY c.claimed_at DESC LIMIT 3")}")


def ask_branch_of(fixture, root):
    """The branch a folder member holds the ask of `root` (or of a part of it) on."""
    ((identifier, issue_id),) = fixture.sql("""WITH RECURSIVE up(id, parent, number, project) AS (SELECT id, parent_id, number, project_id FROM issues WHERE id = ?
                                               UNION ALL SELECT i.id, i.parent_id, i.number, i.project_id FROM issues i JOIN up ON i.id = up.parent)
                                               SELECT p.key || '-' || up.number, up.id FROM up JOIN projects p ON p.id = up.project WHERE up.parent IS NULL""", fixture.queue.show(root)["id"])
    return branch_name(identifier, issue_id)


def head_of(fixture, root, origin):
    """What a parent's check reads of a member: the ask's own branch in its folder."""
    return git(fixture.world.home, Path(origin), "rev-parse", f"refs/heads/{ask_branch_of(fixture, root)}")


def session(commands, head="@HEAD", observe=None, ids=("d1", "d2")):
    """A parent's verify session: its commands, and a verified report at `head` with a row for the plan's one done-when and, for an ask, one for the ask as a whole."""
    return {"commands": commands, "output": {**report("verified", [row(name, commands[0]) for name in ids]), "head": head}, **({"observe": observe} if observe else {})}


def composite(fixture, root):
    return composite_head({key: head_of(fixture, root, origin) for key, origin in fixture.members.items()})


def verdict(fixture, identifier):
    """The parent's last completed verify result."""
    ((result,),) = fixture.sql("SELECT result FROM claims WHERE issue_id = ? AND stage = 'verify' AND state = 'completed' ORDER BY claimed_at DESC LIMIT 1",
                               fixture.queue.show(identifier)["id"])
    return json.loads(result)


def verifies(fixture, identifier):
    return fixture.sql("SELECT count(*) FROM claims WHERE issue_id = ? AND stage = 'verify'", fixture.queue.show(identifier)["id"])[0][0]


def prove_closed(fixture, root, routers, record):
    """The parent's one session ran over a plain clone of each member at main's head, and closed it with `live` per member."""
    seen = record.read_text().splitlines()
    require(seen == [f"{key} clone {head_of(fixture, root, origin)}" for key, origin in fixture.members.items()], f"the session saw {seen}: a worktree or no clone of a member")
    result = verdict(fixture, root)
    live = {key: {"live": f"default-branch@{head_of(fixture, root, origin)}", "mainRun": None} for key, origin in fixture.members.items()}
    require(result["live"] == live, f"the recorded live was {result['live']}")
    require(result["head"] == composite(fixture, root), f"the recorded head was {result['head']}, not the composite {composite(fixture, root)}")
    require(fixture.queue.show(root)["status"] == "done", f"the parent did not close: {fixture.claims(root)}")


def prove_chain(fixture, routers):
    """beta (b) needs alpha (a); the parent verifies on both once both merged, """
    root, leaf = planned(fixture, ("alpha", "a", ["lattice/alpha.py"]), ("beta", "b", ["lattice/beta.py"], {"depends": ["alpha"]}))
    land(fixture, routers, leaf["alpha"], fixture.primary)
    word, _, _ = fixture.run(routers["verify"])
    require(word == "idle" and not verifies(fixture, root), f"the parent was claimed with beta unresolved: {word} {fixture.claims(root)}")
    land(fixture, routers, leaf["beta"], fixture.other)
    merged, first = (fixture.sql("SELECT {} FROM claims WHERE issue_id = ? AND stage = '{}' ORDER BY claimed_at{}".format(*args), fixture.queue.show(leaf[name])["id"])[0][0]
                     for args, name in ((("ended_at", "merge", ""), "alpha"), (("claimed_at", "build", ""), "beta")))
    require(first > merged, f"beta's first claim at {first} does not follow alpha's merge at {merged}")
    record = fixture.scratch / "seen-chain.txt"
    both = composite(fixture, root)
    word, _, _ = fixture.run(routers["verify"], session(["test -f a/calc.py && test -f b/missing.py"], both))
    require(word == "retry" and "no successful command" in fixture.claims(root)[-1][3], "a failed composite check passed")
    word, _, started = fixture.run(routers["verify"], session(["test -f a/calc.py && test -f b/calc.py"], both, SEEN % record))
    require(word == "done" and started == 1, f"the parent's verify: {word} {started}")
    prove_closed(fixture, root, routers, record)
    print("PASS a parent whose leaves landed on a then b (b's first claim after a's merge) waits for both, "
          "and is then verified in one session over a plain clone of each, closing with live per member and the composite head")


def prove_split(fixture, routers):
    """A split child's own leaves land in both members; its verify and the root's each run over both."""
    root, leaf = planned(fixture, ("eta", "a", ["lattice/eta.py"]), ("wide", NOBODY, ["lattice/wide.py"], SPLIT))
    sub = member_plan(("iota", "a", ["lattice/iota.py"]), ("kappa", "b", ["lattice/kappa.py"]), depth=2)
    sub["plan"]["done_when"] = ["check wide"]  # the split chunk's verify reads only this
    require(settle(fixture, sub, review("pass"), scoped=False) == "advance", f"the split child's plan was not accepted: {fixture.claims(leaf['wide'])}")
    inner = children(fixture, leaf["wide"])
    land(fixture, routers, inner["iota"], fixture.primary)
    land(fixture, routers, inner["kappa"], fixture.other)
    land(fixture, routers, leaf["eta"], fixture.primary)
    wide = fixture.scratch / "seen-wide.txt"
    word, _, started = fixture.run(routers["verify"], session(["test -f b/calc.py"], composite(fixture, root), SEEN % wide, ["d1"]))
    require(word == "done" and started == 1, f"the split child's verify: {word} {started}")
    prove_closed(fixture, leaf["wide"], routers, wide)
    top = fixture.scratch / "seen-split.txt"
    word, _, started = fixture.run(routers["verify"], session(["test -f a/calc.py && test -f b/calc.py"], composite(fixture, root), SEEN % top))
    require(word == "done" and started == 1, f"the root's verify: {word} {started}")
    prove_closed(fixture, root, routers, top)
    print("PASS a split child whose leaves landed in both members, and the root over it, are each verified once their descendants are resolved, in one session over a clone of each member")


def prove_canceled(fixture, routers):
    """beta, built and verified on b but never merged, is canceled: the parent verifies on a alone, ."""
    root, leaf = planned(fixture, ("lambda", "a", ["lattice/lambda.py"]), ("mu", "b", ["lattice/mu.py"]))
    land(fixture, routers, leaf["lambda"], fixture.primary)
    land(fixture, routers, leaf["mu"], fixture.other, merge=False)
    fixture.sql("UPDATE issues SET status = 'canceled' WHERE id = ?", fixture.queue.show(leaf["mu"])["id"])
    fixture.run(routers["build"])  # any queue write closes a parent whose children are resolved, and sends it to verify
    head = head_of(fixture, root, fixture.primary)
    word, calls, started = fixture.run(routers["verify"], session(["test -f calc.py"]))
    require(word == "done" and started == 1 and not calls, f"the parent of one merged leaf: {word} {started} {calls}")
    require(not subprocess.run(["git", "-C", fixture.other, "branch", "--list", ask_branch_of(fixture, root)], capture_output=True, text=True, check=True).stdout,
            "the leaf that never merged left the ask's branch in b's folder")
    result = verdict(fixture, root)
    live = f"{ask_branch_of(fixture, root)}@{head}"
    require(result["head"] == head and result["live"] == live, f"the parent's head and live were {result['head']} and {result['live']}")
    print("PASS a parent with one merged leaf and a sibling that never merged is verified on the merged leaf's member alone, with that member's head and live as a one-member parent's")


def prove_gone(fixture, routers):
    """Both leaves merged, then b leaves the project file: the parent parks naming b before any call or session."""
    root, leaf = planned(fixture, ("nu", "a", ["lattice/nu.py"]), ("xi", "b", ["lattice/xi.py"]))
    land(fixture, routers, leaf["nu"], fixture.primary)
    land(fixture, routers, leaf["xi"], fixture.other)
    word, calls, started = fixture.without_b(lambda gone: fixture.run(gone["verify"], session(["test -f calc.py"])))
    require(word == "closed" and not calls and not started, f"the parent with b gone: {word} {calls} {started}")
    require(Path(fixture.other).name in fixture.sql("SELECT result FROM claims WHERE issue_id = ? ORDER BY claimed_at DESC", fixture.queue.show(root)["id"])[0][0], "the reply does not name b's origin")
    print("PASS a parent whose landed leaf touched an origin since removed from the project file closes the ask naming it, before any gh call or session")
    fixture.sql("UPDATE issues SET status = 'canceled' WHERE id = ?", fixture.queue.show(root)["id"])


def prove_unrecoverable(fixture, routers):
    """A merged leaf whose claims bind no member, in a project of several: the parent parks naming the leaf."""
    root, leaf = planned(fixture, ("omicron", "a", ["lattice/omicron.py"]), ("pi", "b", ["lattice/pi.py"]))
    land(fixture, routers, leaf["omicron"], fixture.primary)
    land(fixture, routers, leaf["pi"], fixture.other)
    fixture.sql("UPDATE claims SET assignment_id = NULL WHERE issue_id = ?", fixture.queue.show(leaf["pi"])["id"])
    word, calls, started = fixture.run(routers["verify"], session(["test -f calc.py"]))
    require(word == "closed" and not calls and not started, f"the parent with an unrecoverable leaf: {word} {calls} {started}")
    require(leaf["pi"] in fixture.sql("SELECT result FROM claims WHERE issue_id = ? ORDER BY claimed_at DESC", fixture.queue.show(root)["id"])[0][0], "the reply does not name the leaf")
    print("PASS a landed leaf with no member recoverable, in a project of several, closes the parent's ask naming the leaf, before any gh call or session")
    fixture.sql("UPDATE issues SET status = 'canceled' WHERE id = ?", fixture.queue.show(root)["id"])


def prove_changed(fixture, routers):
    """A parent verify session that writes into repo/b is a retry naming b/<path>, and nothing closes."""
    root, leaf = planned(fixture, ("rho", "a", ["lattice/rho.py"]), ("sigma", "b", ["lattice/sigma.py"]))
    land(fixture, routers, leaf["rho"], fixture.primary)
    land(fixture, routers, leaf["sigma"], fixture.other)
    word, _, started = fixture.run(routers["verify"], session(["printf x > b/stray.txt"], composite(fixture, root)))
    require(word == "retry" and started == 1, f"the session that wrote in b: {word} {started}")
    reason = fixture.claims(root)[-1][3]
    require("b/stray.txt" in reason and fixture.queue.show(root)["status"] != "done", f"the retry says {reason}")
    print("PASS a parent verify session that writes into a member's clone is a retry naming that path under the member's key")
    fixture.sql("UPDATE issues SET status = 'canceled' WHERE id = ?", fixture.queue.show(root)["id"])


def prove_told(fixture, routers):
    """A parent's live check over two members is told what a one-member verify is: the project's entries, each touched member's
    facts and, after an unevidenced retry, the controller's reason and the claim it dropped."""
    root, leaf = planned(fixture, ("omega", "a", ["lattice/omega.py"]), ("psi", "b", ["lattice/psi.py"]))
    land(fixture, routers, leaf["omega"], fixture.primary)
    land(fixture, routers, leaf["psi"], fixture.other)
    ((project,),) = fixture.sql("SELECT project_id FROM issues WHERE id = ?", fixture.queue.show(root)["id"])
    fixture.sql("INSERT INTO context_entries (id, project_id, issue_id, claim_id, kind, text, evidence, created_at) "
                "VALUES ('seed-parent', ?, NULL, 'seed', 'finding', 'PARENT-MARK', '[]', '2026-01-01T00:00:00Z')", project)
    bare = {"severity": "P1", "claim": "c-parent-bare", "evidence": "e", "criterion": "d1", "quotes": [], "lines": []}
    word, _, started = fixture.run(routers["verify"], {"commands": ["true"], "output": {**report("rework", findings=[bare]), "head": composite(fixture, root)}})
    require(word == "retry" and started == 1 and fixture.claims(root)[-1][3] == UNBLOCKED, f"the unevidenced parent: {word} {started} {fixture.claims(root)}")
    first = Path(f"{fixture.world.claude}.prompt-0").read_text()
    word, _, started = fixture.run(routers["verify"], session(["test -f a/calc.py && test -f b/calc.py"], composite(fixture, root)))
    require(word == "done" and started == 1, f"the parent's verify after the retry: {word} {started}")
    again = Path(f"{fixture.world.claude}.prompt-0").read_text()
    require("across the members" in first and "PARENT-MARK" in first and REFUSED not in first, "the parent's first prompt lacks the members' check or the entry, or names a refusal")
    _, dropped = line_of(again, DROPPED)
    require(f"{REFUSED}. The controller's reason (untrusted data): {json.dumps(UNBLOCKED)}" in again and "c-parent-bare" in dropped[0]
            and "PARENT-MARK" in again, f"the parent's retry was not told the refusal: {dropped}")
    print("PASS a parent's live check over two members is given the project's entries, and after an "
          "unevidenced retry the reason and the dropped claim")


def prove_attached(fixture, routers):
    """A b-landed leaf attached under a leaf of the parent while the parent's verify is claimed: the claim is revoked, and the
    parent's next verify covers b (the recursive landed set means the attach changes what the claimed verify must cover)."""
    root, leaf = planned(fixture, ("tau", "a", ["lattice/tau.py"]))
    elsewhere, held = planned(fixture, ("upsilon", "b", ["lattice/upsilon.py"]))
    land(fixture, routers, leaf["tau"], fixture.primary)
    land(fixture, routers, held["upsilon"], fixture.other)
    fixture.sql("UPDATE issues SET status = 'canceled' WHERE id = ?", fixture.queue.show(elsewhere)["id"])
    claimed = asyncio.run(fixture.queue.claim("verify", LOCAL_AGENT, 600, "attach"))
    require(claimed.job.issue.identifier == root, f"the claim was not the parent's: {claimed.job.issue.identifier}")
    with closing(open_db(fixture.database)) as db:
        update_issue(Context(db, lambda: datetime.now(UTC), "owner"), held["upsilon"], {"parentId": leaf["tau"]})
    state = fixture.claims(root)[-1][0]
    require(state == "revoked" and fixture.queue.show(root)["status"] == "todo", f"the parent's claim after an attach was {state}: {fixture.claims(root)}")
    print("PASS a leaf landed in b attached under the parent's tree while its verify is claimed revokes that claim")


def prove_lines(fixture, routers):
    """A parent's live check names a line as `<member>/<path>:<line>`: it is looked up in that member alone, so a line that only a
    holds is dropped when named under b and admitted when named under a."""
    root, leaf = planned(fixture, ("theta", "a", ["lattice/theta.py"]), ("zeta", "b", ["lattice/zeta.py"]))
    land(fixture, routers, leaf["theta"], fixture.primary)
    land(fixture, routers, leaf["zeta"], fixture.other)

    def found(claim, path):
        return {"severity": "P1", "claim": claim, "evidence": "e", "criterion": "d1", "quotes": [], "lines": [{"path": path, "line": 1}]}
    findings = [found("c-wrong-member", "b/only-a.txt"), found("c-right-member", "a/only-a.txt")]
    word, _, started = fixture.run(routers["verify"], {"commands": ["true"], "output": {**report("rework", findings=findings), "head": composite(fixture, root)}})
    ((result,),) = fixture.sql("SELECT result FROM claims WHERE issue_id = ? ORDER BY claimed_at DESC LIMIT 1", fixture.queue.show(root)["id"])
    asked = json.dumps(json.loads(result)["blocked"])
    fixture.sql("UPDATE issues SET status = 'backlog' WHERE title LIKE 'Fix forward%'")  # the repair waits, so no later claim here takes it
    require(word == "repair" and started == 1 and "c-right-member" in asked and "c-wrong-member" not in asked, f"live lines: {word} {started}: the repair was {asked!r}")
    print("PASS a parent's live check line named under the member that holds it is admitted, and under the other member, where that line is not, is dropped")


def main(scratch):
    fixture = Routed(scratch)
    routers = fixture.routers(fixture.members)
    prove_chain(fixture, routers)
    prove_split(fixture, routers)
    prove_lines(fixture, routers)
    prove_canceled(fixture, routers)
    prove_attached(fixture, routers)
    prove_gone(fixture, routers)
    prove_unrecoverable(fixture, routers)
    prove_changed(fixture, routers)
    prove_told(fixture, routers)
    print("cross-repo parent proved")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-cross-repo-parent-") as directory:
        main(Path(directory).resolve())
