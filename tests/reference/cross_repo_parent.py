"""A parent whose landed leaves touched two members is verified over both, once every descendant is resolved, and over no other.
Through the real LocalQueue, dispatcher step, member routers, BuildStage, VerifyStage and MergeStage over a project of members a
and b, with the claude stand-in building and verifying and a fake gh serving both origins (the worker still builds one-member
routers, so the multi-member ones are built here as the worker will build them). Leaf beta (b) needs leaf alpha (a): its first claim
follows alpha's merge. The root then verifies once both merged, in one session over a plain clone of each member at run.repo/<key>,
with main-gate read on each, a `live` per member and a composite head, and closes; so does a root whose split child landed leaves
in both. A merged leaf with a canceled sibling verifies on its own member alone, with the head and live of a one-member parent.
Bad inputs: main red on b parks prerequisites naming b with no session and stays parked while only a is green, then is requeued
with a probe record once both are; a touched origin gone from the project file parks naming it; a landed leaf with no member
recoverable parks naming the leaf; a session that writes in repo/b is a retry naming `b/<path>`. Faked: the claude and gh binaries."""

import asyncio
from contextlib import closing
from datetime import UTC, datetime
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from http_oracle import require
from member_checkout import OTHER
from member_plan import NOBODY, member_plan, settle
from repo_routing import HONEST, MAIN, RED, Routed, probes, reached
from support.plan_world import review
from support.worker_world import GITHUB, PROFILE, git
from worker_verify import DROPPED, REFUSED, UNBLOCKED, line_of, report, row

from lattice.localqueue.queue import LOCAL_AGENT
from lattice.runner.askbranch import branch_name
from lattice.runner.rundir import composite_head
from lattice.stages.prompts import MemberCheck, members_verify_prompt
from lattice.worker.scope import parent_scope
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
    both_green(fixture)
    root = fixture.ask()
    require(settle(fixture, member_plan(*chunks), review("pass")) == "advance", f"the plan was not accepted: {fixture.claims(root)}")
    return root, children(fixture, root)


def via(fixture, calls, origin):
    """The calls went to `origin`'s repo alone on GitHub, and none were made for a folder."""
    return reached(calls, origin) if fixture.github else not calls


def named(fixture, origin):
    """How the controller's replies spell a member: its repo on GitHub, its folder's name otherwise."""
    return origin if fixture.github else Path(origin).name


def land(fixture, routers, identifier, origin, merge=True):
    """One leaf built, verified and (unless `merge` is off) merged on its own member: its repo on GitHub, its folder otherwise."""
    for stage, session in (("build", fixture.build(identifier)), ("verify", HONEST), ("merge", None)):
        if stage == "merge" and not merge:
            return
        word, calls, _ = fixture.run(routers[stage], session)
        require(word == ("done" if stage == "merge" else "advance") and via(fixture, calls, origin), f"{identifier} {stage} on {origin}: {word} {calls} {fixture.sql("SELECT i.number, c.stage, c.state, c.end_reason FROM claims c JOIN issues i ON i.id = c.issue_id ORDER BY c.claimed_at DESC LIMIT 3")}")


def main_of(fixture, origin):
    path = fixture.world.origin if origin == GITHUB else Path(fixture.gh_state(origin)["origin"])
    return git(fixture.world.home, path, "rev-parse", "refs/heads/main")


def ask_branch_of(fixture, root):
    """The branch a folder member holds the ask of `root` (or of a part of it) on."""
    ((identifier, issue_id),) = fixture.sql("""WITH RECURSIVE up(id, parent, number, project) AS (SELECT id, parent_id, number, project_id FROM issues WHERE id = ?
                                               UNION ALL SELECT i.id, i.parent_id, i.number, i.project_id FROM issues i JOIN up ON i.id = up.parent)
                                               SELECT p.key || '-' || up.number, up.id FROM up JOIN projects p ON p.id = up.project WHERE up.parent IS NULL""", fixture.queue.show(root)["id"])
    return branch_name(identifier, issue_id)


def head_of(fixture, root, origin):
    """What a parent's check reads of a member: its main on GitHub, the ask's own branch in a folder."""
    if fixture.github:
        return main_of(fixture, origin)
    return git(fixture.world.home, Path(origin), "rev-parse", f"refs/heads/{ask_branch_of(fixture, root)}")


def both_green(fixture):
    if fixture.github:
        for origin in (GITHUB, OTHER):
            fixture.edit_gh(origin, main_runs=[MAIN])


def session(commands, head="@HEAD", observe=None):
    """A parent's verify session: its commands, and a verified report at `head` with one row for the plan's one done-when."""
    return {"commands": commands, "output": {**report("verified", [row("d1", commands[0])]), "head": head}, **({"observe": observe} if observe else {})}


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
    live = {key: {"live": f"default-branch@{head_of(fixture, root, origin)}", "mainRun": result["live"][key]["mainRun"]} for key, origin in fixture.members.items()}
    require(result["live"] == live and all(result["live"][key]["mainRun"] for key in fixture.members) == fixture.github, f"the recorded live was {result['live']}")
    require(result["head"] == composite(fixture, root), f"the recorded head was {result['head']}, not the composite {composite(fixture, root)}")
    require(fixture.queue.show(root)["status"] == "done", f"the parent did not close: {fixture.claims(root)}")


def park_on_red_mains(fixture, routers, root):
    """Both mains red, then each member's alone: the parent parks naming the red member with no session, and is requeued with a probe record only once both are green (GitHub only: a folder has no main run)."""
    fixture.edit_gh(GITHUB, main_runs=[RED])
    fixture.edit_gh(OTHER, main_runs=[RED])
    word, _, started = fixture.run(routers["verify"], session(["test -f a/calc.py"]))
    def asked():
        return fixture.sql("SELECT result FROM claims WHERE issue_id = ? ORDER BY claimed_at DESC", fixture.queue.show(root)["id"])[0][0]

    require(word == "park" and not started and GITHUB in asked() and OTHER not in asked(), f"both mains red: {word} {started} {asked()}")
    fixture.probe_parks(routers)
    require(fixture.parked(root) == "prerequisites", "the parent was requeued while the run it names is still red")
    fixture.edit_gh(GITHUB, main_runs=[MAIN])  # a goes green: b's red run is not named yet, so the park is judged again, once
    fixture.probe_parks(routers)
    require(fixture.parked(root) is None and not any(record["issue"] == root for _, record in probes(fixture)), "the parent was not requeued without a probe record when b's red run turned up")
    word, calls, started = fixture.run(routers["verify"], session(["test -f a/calc.py"]))
    require(word == "park" and fixture.parked(root) == "prerequisites" and not started and calls[-1][2] == OTHER,
            f"the parent with b's main red: {word} {fixture.parked(root)} {started} {calls}")
    require(OTHER in fixture.sql("SELECT result FROM claims WHERE issue_id = ? ORDER BY claimed_at DESC", fixture.queue.show(root)["id"])[0][0],
            "the park does not name b's repository")
    fixture.probe_parks(routers)
    require(fixture.parked(root) == "prerequisites", "the parent was requeued while only a's main was green")
    fixture.edit_gh(GITHUB, main_runs=[RED])  # a goes red again: judged again once, naming a, and no ping-pong after
    fixture.probe_parks(routers)
    require(fixture.parked(root) is None, "the parent was not requeued when a's red run turned up")
    word, _, _ = fixture.run(routers["verify"], session(["test -f a/calc.py"]))
    require(word == "park" and GITHUB in asked(), f"a red again: {word} {asked()}")
    fixture.probe_parks(routers)
    require(fixture.parked(root) == "prerequisites", "the parent was requeued twice for the same red runs")
    both_green(fixture)
    fixture.probe_parks(routers)
    require(fixture.parked(root) is None and any(record["issue"] == root for _, record in probes(fixture)), "the parent was not requeued, with a probe record, once both mains were green")


def prove_chain(fixture, routers):
    """beta (b) needs alpha (a); the parent verifies on both once both merged, after b's main-gate was red and then green."""
    root, leaf = planned(fixture, ("alpha", "a", ["lattice/alpha.py"]), ("beta", "b", ["lattice/beta.py"], {"depends": ["alpha"]}))
    land(fixture, routers, leaf["alpha"], fixture.primary)
    word, _, _ = fixture.run(routers["verify"])
    require(word == "idle" and not verifies(fixture, root), f"the parent was claimed with beta unresolved: {word} {fixture.claims(root)}")
    land(fixture, routers, leaf["beta"], fixture.other)
    merged, first = (fixture.sql("SELECT {} FROM claims WHERE issue_id = ? AND stage = '{}' ORDER BY claimed_at{}".format(*args), fixture.queue.show(leaf[name])["id"])[0][0]
                     for args, name in ((("ended_at", "merge", ""), "alpha"), (("claimed_at", "build", ""), "beta")))
    require(first > merged, f"beta's first claim at {first} does not follow alpha's merge at {merged}")
    if fixture.github:
        park_on_red_mains(fixture, routers, root)
    record = fixture.scratch / "seen-chain.txt"
    both = composite(fixture, root)
    word, _, started = fixture.run(routers["verify"], session(["test -f a/calc.py && test -f b/calc.py"], both, SEEN % record))
    require(word == "done" and started == 1, f"the parent's verify: {word} {started}")
    prove_closed(fixture, root, routers, record)
    print("PASS a parent whose leaves landed on a then b (b's first claim after a's merge) waits for both, parks prerequisites naming b with no session while b's main is red, "
          "is requeued with a probe record only once both mains are green, and is then verified in one session over a plain clone of each, closing with live per member and the composite head")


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
    both_green(fixture)
    if fixture.github:
        fixture.edit_gh(GITHUB, main_runs=[RED])
        word, _, started = fixture.run(routers["verify"], session(["test -f a/calc.py"]))
        require(word == "park" and fixture.parked(leaf["wide"]) == "prerequisites" and not started, f"the split child with a's main red: {word} {fixture.parked(leaf['wide'])} {started}")
        require(GITHUB in fixture.sql("SELECT result FROM claims WHERE issue_id = ? ORDER BY claimed_at DESC", fixture.queue.show(leaf["wide"])["id"])[0][0], "the park does not name a's repository")
        both_green(fixture)
        fixture.probe_parks(routers)
    wide = fixture.scratch / "seen-wide.txt"
    word, _, started = fixture.run(routers["verify"], session(["test -f b/calc.py"], composite(fixture, root), SEEN % wide))
    require(word == "done" and started == 1, f"the split child's verify: {word} {started}")
    prove_closed(fixture, leaf["wide"], routers, wide)
    top = fixture.scratch / "seen-split.txt"
    word, _, started = fixture.run(routers["verify"], session(["test -f a/calc.py && test -f b/calc.py"], composite(fixture, root), SEEN % top))
    require(word == "done" and started == 1, f"the root's verify: {word} {started}")
    prove_closed(fixture, root, routers, top)
    print("PASS a split child whose leaves landed in both members, and the root over it, are each verified once their descendants are resolved, in one session over a clone of each member, "
          "the split child parked prerequisites naming a while a's main was red")


def prove_canceled(fixture, routers):
    """beta, built and verified on b but never merged, is canceled: the parent verifies on a alone, on b's main being red or not."""
    root, leaf = planned(fixture, ("lambda", "a", ["lattice/lambda.py"]), ("mu", "b", ["lattice/mu.py"]))
    land(fixture, routers, leaf["lambda"], fixture.primary)
    land(fixture, routers, leaf["mu"], fixture.other, merge=False)
    if fixture.github:
        views, merges = fixture.gh_state(OTHER)["views"], len(fixture.gh_state(OTHER)["merges"])
        fixture.edit_gh(OTHER, merge_states=["BEHIND"], base_moves_at_view=views + 1)
        word, calls, _ = fixture.run(routers["merge"])  # b's base moved on: the merge claim completes by updating the branch, merging nothing
        fixture.edit_gh(OTHER, merge_states=["CLEAN"], base_moves_at_view=None)
        require(word == "advance" and reached(calls, OTHER) and len(fixture.gh_state(OTHER)["merges"]) == merges and fixture.gh_state(OTHER)["updates"],
                f"mu's merge did not end unmerged: {word} {calls}")
    fixture.sql("UPDATE issues SET status = 'canceled' WHERE id = ?", fixture.queue.show(leaf["mu"])["id"])
    fixture.run(routers["build"])  # any queue write closes a parent whose children are resolved, and sends it to verify
    if fixture.github:
        fixture.edit_gh(GITHUB, main_runs=[MAIN])
        fixture.edit_gh(OTHER, main_runs=[RED])
    head = head_of(fixture, root, fixture.primary)
    word, calls, started = fixture.run(routers["verify"], session(["test -f calc.py"]))
    require(word == "done" and started == 1 and via(fixture, calls, fixture.primary), f"the parent of one merged leaf: {word} {started} {calls}")
    if not fixture.github:
        require(not subprocess.run(["git", "-C", fixture.other, "branch", "--list", ask_branch_of(fixture, root)], capture_output=True, text=True, check=True).stdout,
                "the leaf that never merged left the ask's branch in b's folder")
    result = verdict(fixture, root)
    live = f"default-branch@{head}" if fixture.github else f"{ask_branch_of(fixture, root)}@{head}"
    require(result["head"] == head and result["live"] == live, f"the parent's head and live were {result['head']} and {result['live']}")
    print("PASS a parent with one merged leaf and a sibling that never merged is verified on the merged leaf's member alone, with that member's head and live as a one-member parent's, whatever the other's main")


def prove_gone(fixture, routers):
    """Both leaves merged, then b leaves the project file: the parent parks naming b before any call or session."""
    root, leaf = planned(fixture, ("nu", "a", ["lattice/nu.py"]), ("xi", "b", ["lattice/xi.py"]))
    land(fixture, routers, leaf["nu"], fixture.primary)
    land(fixture, routers, leaf["xi"], fixture.other)
    both_green(fixture)
    word, calls, started = fixture.without_b(lambda gone: fixture.run(gone["verify"], session(["test -f calc.py"])))
    require(word == "closed" and not calls and not started, f"the parent with b gone: {word} {calls} {started}")
    require(named(fixture, fixture.other) in fixture.sql("SELECT result FROM claims WHERE issue_id = ? ORDER BY claimed_at DESC", fixture.queue.show(root)["id"])[0][0], "the reply does not name b's origin")
    print("PASS a parent whose landed leaf touched an origin since removed from the project file closes the ask naming it, before any gh call or session")
    fixture.sql("UPDATE issues SET status = 'canceled' WHERE id = ?", fixture.queue.show(root)["id"])


def prove_unrecoverable(fixture, routers):
    """A merged leaf whose claims bind no member, in a project of several: the parent parks naming the leaf."""
    root, leaf = planned(fixture, ("omicron", "a", ["lattice/omicron.py"]), ("pi", "b", ["lattice/pi.py"]))
    land(fixture, routers, leaf["omicron"], fixture.primary)
    land(fixture, routers, leaf["pi"], fixture.other)
    fixture.sql("UPDATE claims SET assignment_id = NULL WHERE issue_id = ?", fixture.queue.show(leaf["pi"])["id"])
    both_green(fixture)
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
    both_green(fixture)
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
    both_green(fixture)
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
    if fixture.github:  # a folder has no repository facts to tell
        _, known = line_of(first, "Repo facts")
        require(set(known) == {fixture.primary, fixture.other}, f"the parent's first prompt was told the facts {known}")
    _, dropped = line_of(again, DROPPED)
    require(f"{REFUSED}. The controller's reason (untrusted data): {json.dumps(UNBLOCKED)}" in again and "c-parent-bare" in dropped[0]
            and "PARENT-MARK" in again, f"the parent's retry was not told the refusal: {dropped}")
    print("PASS a parent's live check over two members is given the project's entries and each member's facts, and after an "
          "unevidenced retry the reason and the dropped claim")


def prove_attached(fixture, routers):
    """A b-landed leaf attached under a leaf of the parent while the parent's verify is claimed: the claim is revoked, and the
    parent's next verify covers b (the recursive landed set means the attach changes what the claimed verify must cover)."""
    root, leaf = planned(fixture, ("tau", "a", ["lattice/tau.py"]))
    elsewhere, held = planned(fixture, ("upsilon", "b", ["lattice/upsilon.py"]))
    land(fixture, routers, leaf["tau"], fixture.primary)
    land(fixture, routers, held["upsilon"], fixture.other)
    fixture.sql("UPDATE issues SET status = 'canceled' WHERE id = ?", fixture.queue.show(elsewhere)["id"])
    both_green(fixture)
    claimed = asyncio.run(fixture.queue.claim("verify", LOCAL_AGENT, 600, "attach"))
    require(claimed.job.issue.identifier == root, f"the claim was not the parent's: {claimed.job.issue.identifier}")
    with closing(open_db(fixture.database)) as db:
        update_issue(Context(db, lambda: datetime.now(UTC), "owner"), held["upsilon"], {"parentId": leaf["tau"]})
    state = fixture.claims(root)[-1][0]
    require(state == "revoked" and fixture.queue.show(root)["status"] == "todo", f"the parent's claim after an attach was {state}: {fixture.claims(root)}")
    if not fixture.github:  # the attached leaf landed on its own ask's branch in b, which the parent's check does not read: the check over both members is GitHub's
        return print("PASS a leaf landed in b attached under the parent's tree while its verify is claimed revokes that claim")
    record = fixture.scratch / "seen-attached.txt"
    word, _, started = fixture.run(routers["verify"], session(["test -f a/calc.py && test -f b/calc.py"], composite(fixture, root), SEEN % record))
    require(word == "done" and started == 1, f"the parent's verify after the attach: {word} {started}")
    prove_closed(fixture, root, routers, record)
    print("PASS a leaf landed in b attached under the parent's tree while its verify is claimed revokes that claim, and the parent's next verify runs over both members")


def prove_lines(fixture, routers):
    """A parent's live check names a line as `<member>/<path>:<line>`: it is looked up in that member alone, so a line that only a
    holds is dropped when named under b and admitted when named under a."""
    root, leaf = planned(fixture, ("theta", "a", ["lattice/theta.py"]), ("zeta", "b", ["lattice/zeta.py"]))
    land(fixture, routers, leaf["theta"], fixture.primary)
    land(fixture, routers, leaf["zeta"], fixture.other)
    if fixture.github:
        fixture.commit_to_a()  # only-a.txt, one line, is on a's main and not b's; a folder's a already holds it, on the ask branch built from it
    both_green(fixture)

    def found(claim, path):
        return {"severity": "P1", "claim": claim, "evidence": "e", "criterion": "d1", "quotes": [], "lines": [{"path": path, "line": 1}]}
    findings = [found("c-wrong-member", "b/only-a.txt"), found("c-right-member", "a/only-a.txt")]
    word, _, started = fixture.run(routers["verify"], {"commands": ["true"], "output": {**report("rework", findings=findings), "head": composite(fixture, root)}})
    ((result,),) = fixture.sql("SELECT result FROM claims WHERE issue_id = ? ORDER BY claimed_at DESC LIMIT 1", fixture.queue.show(root)["id"])
    asked = json.dumps(json.loads(result)["blocked"])
    fixture.sql("UPDATE issues SET status = 'backlog' WHERE title LIKE 'Fix forward%'")  # the repair waits, so no later claim here takes it
    require(word == "repair" and started == 1 and "c-right-member" in asked and "c-wrong-member" not in asked, f"live lines: {word} {started}: the repair was {asked!r}")
    print("PASS a parent's live check line named under the member that holds it is admitted, and under the other member, where that line is not, is dropped")


def prove_no_ci_member(fixture, routers):
    """A parent over a member that declares no CI (a) and one that does (b): a's main-green is present, so only b's red main holds the
    parent, and it is requeued once b's main is green though a never has a main run."""
    root, leaf = planned(fixture, ("phi", "a", ["lattice/phi.py"]), ("chi", "b", ["lattice/chi.py"]))
    world = fixture.world
    (world.origin / "hooks/pre-receive").unlink(missing_ok=True)
    work = world.scratch / "work-no-ci"
    git(world.home, world.scratch, "clone", str(world.origin), str(work))
    git(world.home, work, "rm", "-q", "--", PROFILE["mainWorkflow"])  # a's base no longer declares CI
    git(world.home, work, "commit", "-m", "no ci")
    git(world.home, work, "push", "origin", PROFILE["baseBranch"])
    fixture.edit_gh(GITHUB, main_runs=[], checks=[], rules=[])
    land(fixture, routers, leaf["phi"], fixture.primary)
    land(fixture, routers, leaf["chi"], fixture.other)
    fixture.edit_gh(OTHER, main_runs=[RED])
    word, calls, started = fixture.run(routers["verify"], session(["test -f b/calc.py"]))
    require(word == "park" and fixture.parked(root) == "prerequisites" and not started and calls[-1][2] == OTHER and GITHUB not in fixture.claims(root)[-1][3],
            f"the parent with b's main red and a without CI: {word} {fixture.parked(root)} {started} {calls} {fixture.claims(root)}")
    fixture.probe_parks(routers)
    require(fixture.parked(root) == "prerequisites", "the parent was requeued while b's main was red")
    fixture.edit_gh(OTHER, main_runs=[MAIN])
    fixture.probe_parks(routers)
    require(fixture.parked(root) is None and any(record["issue"] == root for _, record in probes(fixture)),
            "the parent stayed parked once b's main was green: a member with no CI has no main run to wait for")
    word, _, started = fixture.run(routers["verify"], session(["test -f a/calc.py && test -f b/calc.py"], composite(fixture, root)))
    live = verdict(fixture, root)["live"]
    require(word == "done" and started == 1 and live["a"]["mainRun"] is None and live["b"]["mainRun"], f"the parent's verify: {word} {started} {live}")
    found = [text for text in Path(fixture.world.claude).parent.glob(f"{Path(fixture.world.claude).name}.prompt-*") if "across the members" in text.read_text()]
    require(found, f"no member live prompt: {sorted(Path(fixture.world.claude).parent.glob(Path(fixture.world.claude).name + '.*'))}")
    prompt = found[0].read_text()
    require("No main gate exists for a" in prompt and "runs (b " in prompt and "a http" not in prompt and "cite main-gate's run either way" in prompt,
            "the parent's prompt hands a member with no CI a run to cite, or says nothing of its having none")
    require("No main gate exists for a: each has no CI or names no main workflow" in prompt and "override" not in prompt.lower(), "the parent's prompt does not say a member declares no CI, or cancels part of the skill")
    # A parent whose members all lack CI is told of no run to judge from, and the skill's CI steps are off for each.
    plan = {"goal": "g", "done_when": ["d1"], "out_of_scope": [], "chunks": [{"files": ["x.py"]}]}
    bare = members_verify_prompt(protocol="p", title="t", description="d", scope=parent_scope(plan), head="h",
                                 members=[MemberCheck("a", "o/a", "main", "1" * 40, "i", None), MemberCheck("b", "o/b", "main", "2" * 40, "i", None)])
    require("main-gate's runs below" not in bare and "Checks: main-gate's" not in bare and "No main gate exists for a, b: each has no CI or names no main workflow" in bare, "an all-no-CI parent prompt still points at main-gate's runs")
    print("PASS a parent over a member with no CI and one whose main was red is held by the red main alone, requeued once it is green, and verified with no main run for the member that has none")


def main(scratch):
    for github in (False, True):  # the members are folders delivered to a branch, then repositories on GitHub, whose main-gate, merge update and CI cases only it has (c5e deletes the second pass with the route)
        (where := scratch / ("github" if github else "folders")).mkdir()
        fixture = Routed(where, github=github)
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
    prove_no_ci_member(fixture, routers)
    print("cross-repo parent proved")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-cross-repo-parent-") as directory:
        main(Path(directory).resolve())
