"""A fake `gh` for proofs, installed as the host's `ghBin`: git's credential helper `get`, and the pull-request calls a
build and its controller make, answered from `<gh>.json` (see `seed`) and from the local origin with git, and recorded
there with the `GH_CONFIG_DIR` each ran under (`calls`). A response
object starts from the recorded `gh pr view --json` output with only the values this fake owns overwritten (the
recording has no `isCrossRepository` or `mergeCommit`, so those are the fake's own). The calls `pr-ready` makes (its
pull-request and review-thread GraphQL queries, files, check runs, statuses, a comment) start from the recorded view, and
answer the seeded review threads (none by default), which the thread mutations resolve or reply on; the recorded `gh pr checks` rows are the form a seeded check run starts from. Comments, statuses and
`pr merge` calls are recorded in the state (`comments`, `statuses`, `merges`; each status with its `creator`, each merge's [login, token] in `merged_by`), and the `--json` fields each `pr view` asked for in `view_fields`."""

from datetime import UTC, datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from time import monotonic, sleep
from urllib.parse import parse_qsl

# Obviously not a token: nothing here may look like one a scanner or a reader could mistake for real.
PASSWORD = "fake-gh-stand-in-credential"
RECORDINGS = Path(__file__).resolve().parent.parent / "fixtures/providers"


def seed(gh: Path, origin: Path, login: str, prs: list[dict] | None = None, merged_at_view: int | None = None,
         moved_at_view: int | None = None, merge: dict | None = None, others: dict[str, dict] | None = None) -> None:
    """The state beside the installed fake: the origin standing in for GitHub, the login pull requests are made by, and
    the pull requests that exist already: {"number", "state", "head", "base", "login"}, and "fork": true for one from a fork.
    From the `merged_at_view`th `pr view` on, every pull request reads as MERGED: a merge between two reads of the controller;
    at the `moved_at_view`th, a commit is pushed to its branch. `merge` is what the merge stage meets: "merge_states" (the
    mergeStateStatus of each `pr-ready` run in turn, the last one for every run after; default CLEAN), "checks" (the names of
    the check runs, each successful at the head; defaults to "ci / gate"), "check_fields" (overrides on every read, keyed by check name), "push_after_checks" (once: a commit is pushed to each open PR's branch right after the check runs are read),
    "view_head" (override the head returned by pr view only), "view_head_once" (take precedence for one read), "gate_pending_until" (monotonic time until which "ci / gate" is pending), "failing" (check names that ended in failure at the head),
    "mergeable" (what `pr view` reads as `mergeable`; default MERGEABLE), "view_fails_after_attempts" (`pr view` fails once more merge attempts than this were made), "hold" (`pr merge` answers only once `<gh>.release` exists),
    "closed_at_view" / "retarget_at_view" (at that `pr view` every pull request is closed / its target branch becomes another
    one, its head unmoved), "retarget_at_ready" (the same at that `pr-ready` run, between the controller's reads), "controller_runs" ({check name: fields} laid over a check run in the controller's own read of check
    runs, and not in `pr-ready`'s), "runs" (the check runs whole instead of "checks": each {name, suite (its check suite), id, workflow (the
    workflow's id; none: another app's run), event, branch, pulls, app, status, conclusion, after_edit, after_reads}, an `after_edit` one listed once a PR
    description was edited and `after_reads` check-run reads followed; the workflow runs are read from them), "runs_page" (the page size of those lists),
    "workflows_fail" / "workflows_raw" (the workflow runs read fails / answers this), "workflows_fail_nth" (only the nth such read fails, counted in `workflow_reads`), "files" (the pages of the PR's changed files, each a list of a path
    or of a `files` item as GitHub gives it), "main_runs" (the base branch's workflow runs, newest first, each {id, head_sha,
    head_branch, event, status, conclusion, jobs: [{name, conclusion}]}, a head_sha of "@main" being main's head when asked; the default is one finished green push run of the job
    `main` at the base head), "base_moves_at_view" (at that `pr view` the base branch gets a commit the PR's branch lacks),
    "rewrite_at_update" (the PR's branch is force-pushed to a new commit on an older base just before `pr update-branch` lands), "conflict_at_update" (that call is refused for a conflict),
    "rules" (the base branch's active rules; default: a ruleset that requires up-to-date branches, which also makes `pr merge`
    refuse a PR behind its base), "retarget_at_contents" (the same at that file read), "contents_fail" (every read of a file in a tree fails with HTTP 502), "ref_404" (every read of a commit by ref answers HTTP 404), "push_at_ready" (a commit is pushed to the PR's branch once that `pr-ready` run has read its head), "ci_at_ready" (at that `pr-ready` run the base branch gains the main workflow file), "rules_fail" (that read fails; with HTTP 502, or the status it is), "runs_fail" (the reads of a workflow's runs, after the first "runs_fail_after" of the whole proof, fail with HTTP 403), "ready_rules_fail" (only `pr-ready`'s read of them fails), "restricted" (`pr merge` without `--admin` is refused), "unreadable_merge" (the REST merge request lands but prints no answer), "refuse_merge" (the HTTP status the REST merge request is refused with, the PR left open), "refuse_message" (the message of that refusal; default `Required status check "<a failing check>" is failing.`), "scopes" (the `X-OAuth-Scopes` header `api -i rate_limit` answers with, as a classic token has it; none, as a fine-grained or App token has it, when absent), "protection" (the branch read says `protection.enabled` true; default false, as under rulesets only), "branch_fail" (that read fails), "bypass" (the ruleset's `current_user_can_bypass`; default `never`)
    "bad_heads" (the commits the failing checks, "mergeable", and "view_merge_state" hold for; a PR at any other commit reads green and mergeable, as after a fix) or "bad_count" (the first that many commits the PR is read at), "view_merge_state" (what `pr view` reads as `mergeStateStatus`),
    "pr_age" (seconds since the PR last changed and merged, which `pr view` reads as `updatedAt` and `mergedAt`), "review_decision" (what `pr view` reads as `reviewDecision`), "main_check_fields" and "main_checks" (the
    "check_fields" and "checks" of main's head, where the merge commits are), "hold_create" (`pr create` answers only once `<gh>.release-create` exists), "unreachable" (every call but git's credential helper fails with HTTP 502) and "signed_out" (with HTTP 401),
    and "threads" (the PR's review threads, each {"id", "by" (the opener's login), "body", "bot", "path" (default calc.py)}; see `thread_node`). Each `pr-ready` run is counted in `ready_runs`.
    `others` ({`<owner>/<name>`: {"origin", "prs", "main_runs", "merge", "hosted_repo"}}, whose `merge` takes the knobs above and `hosted_repo` is what `repositories/<its id>` answers) are more repositories this fake stands in for, each answered from its own origin and
    pull requests; a call names its repository with `--repo` or a `repos/<owner>/<name>` path, and any other name reaches the first one, which refuses it.
    Each call's named repository and the one that answered it are recorded in `targets`."""
    recorded = {name: json.loads((RECORDINGS / f"gh-{name}.json").read_text()) for name in ("pr-view", "pr-checks")}
    merge = merge or {}
    state = {"origin": str(origin), "login": login, "recorded": recorded, "prs": prs or [],
             "views": 0, "merged_at_view": merged_at_view, "moved_at_view": moved_at_view, "merge": merge}
    state["others"] = {repo: {**state, "origin": str(other["origin"]), "prs": other.get("prs", []),
                              "merge": {**({"main_runs": other["main_runs"]} if "main_runs" in other else {}), **other.get("merge", {})},
                              **({"hosted_repo": other["hosted_repo"]} if "hosted_repo" in other else {})}
                       for repo, other in (others or {}).items()}
    Path(f"{gh}.json").write_text(json.dumps(state))


def fail(message: str) -> int:
    sys.stderr.write(f"fake gh: {message}\n")
    return 1


def git(state: dict, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "--git-dir", state["origin"], *args], capture_output=True, text=True)


def create(state: dict, argv: list[str]) -> int:
    """A PR from a branch the origin has, made by the caller's login."""
    head, base = (argv[argv.index(flag) + 1] for flag in ("--head", "--base"))
    if git(state, "rev-parse", "--verify", "--quiet", f"refs/heads/{head}").returncode != 0:
        return fail(f"head branch {head} does not exist")
    if any(pr["head"] == head and pr["state"] == "OPEN" for pr in state["prs"]):
        return fail(f"a pull request for branch {head} already exists")
    body = argv[argv.index("--body") + 1] if "--body" in argv else ""
    title = argv[argv.index("--title") + 1] if "--title" in argv else ""
    state["prs"].append({"number": len(state["prs"]) + 1, "state": "OPEN", "head": head, "base": base, "login": caller(state), "body": body, "title": title})
    state.setdefault("creates", []).append({"title": title, "body": body})
    print(f"https://github.com/{served(state)}/pull/{len(state['prs'])}")
    return 0


def find(state: dict, number: str) -> dict | None:
    return next((pr for pr in state["prs"] if str(pr["number"]) == number), None)


def head_of(state: dict, pr: dict) -> str:
    return git(state, "rev-parse", "--verify", f"refs/heads/{pr['head']}").stdout.strip()


def merge_commit(pr: dict, head: str) -> dict | None:
    return {"oid": pr.get("merge_oid") or hashlib.sha1(f"merge {pr['number']} {head}".encode()).hexdigest()} if pr["state"] == "MERGED" else None


def add_commit(state: dict, branch: str, *parents: str) -> None:
    """A commit on `branch` (a merge commit with more than one parent), on the tree of its head."""
    head = git(state, "rev-parse", "--verify", f"refs/heads/{branch}").stdout.strip()
    tree = git(state, "rev-parse", f"{head}^{{tree}}").stdout.strip()
    ident = ("-c", "user.name=fake", "-c", "user.email=fake@example.test")
    parented = [arg for parent in (head, *parents) for arg in ("-p", parent)]
    git(state, "update-ref", f"refs/heads/{branch}", git(state, *ident, "commit-tree", tree, *parented, "-m", "moved").stdout.strip())


def push_commit(state: dict, pr: dict) -> None:
    """A commit on the PR's branch, as a push after verification would make."""
    add_commit(state, pr["head"])


def squash(state: dict, pr: dict) -> bool:
    """Create a squash commit on the current base with the merged tree. A conflict leaves both branches untouched."""
    ref, head = f"refs/heads/{pr['base']}", head_of(state, pr)
    base = git(state, "rev-parse", "--verify", ref).stdout.strip()
    tree = git(state, "merge-tree", "--write-tree", base, head)
    if tree.returncode == 1:
        return False
    tree.check_returncode()
    ident = ("-c", "user.name=fake", "-c", "user.email=fake@example.test")
    commit = git(state, *ident, "commit-tree", tree.stdout.strip(), "-p", base, "-m", f"squash {pr['number']}")
    commit.check_returncode()
    git(state, "update-ref", ref, commit.stdout.strip()).check_returncode()
    return True


def end_all(state: dict, to: str) -> None:
    for each in state["prs"]:
        each["state"] = to


def retarget_all(state: dict) -> None:
    for each in state["prs"]:
        each["base"] = "elsewhere"


def served(state: dict) -> str:
    """The repository this fake stands in for: its origin's last two path parts, `<owner>/<repo>`."""
    return "/".join(Path(state["origin"]).with_suffix("").parts[-2:])


def bad(state: dict, head: str) -> bool:
    """Whether the seeded faults of the PR (failing checks, a conflict, a branch behind, a requested change) hold at this commit: at all of them, at the "bad_heads"
    only, or at the first "bad_count" commits it is read at (a fix is a new commit, which reads as green after that many)."""
    merge = state["merge"]
    if "bad_count" not in merge:
        return head in merge.get("bad_heads", [head])
    seen = state.setdefault("seen_heads", [])
    seen += [] if head in seen else [head]
    return seen.index(head) < merge["bad_count"]


def view(state: dict, argv: list[str]) -> int:
    if "--repo" in argv and argv[argv.index("--repo") + 1] != served(state):
        return fail("no pull requests found")
    pr = find(state, argv[2])
    if pr is None:
        return fail("no pull requests found")
    if len(state.get("attempts", [])) > state["merge"].get("view_fails_after_attempts", 10**9):
        return fail("HTTP 502: Bad Gateway")
    recorded = state["recorded"]["pr-view"]
    state["views"] += 1
    if state["views"] == state["moved_at_view"]:
        push_commit(state, pr)
    if state["views"] == state["merged_at_view"]:
        end_all(state, "MERGED")
    if state["views"] == state["merge"].get("closed_at_view"):
        end_all(state, "CLOSED")
    if state["views"] == state["merge"].get("retarget_at_view"):
        retarget_all(state)
    if state["views"] == state["merge"].get("base_moves_at_view"):
        add_commit(state, pr["base"])
    head = head_of(state, pr)
    merge = state["merge"]
    view_head = merge.pop("view_head_once", merge.get("view_head", head))
    stamp = (datetime.now(UTC) - timedelta(seconds=merge.get("pr_age", 0))).strftime("%Y-%m-%dT%H:%M:%SZ")  # how long ago the PR last changed and merged
    shown = {**recorded, "number": pr["number"], "state": pr["state"], "mergedAt": stamp if pr["state"] == "MERGED" else None, "updatedAt": stamp,
             "reviewDecision": merge.get("review_decision", ""), "headRefName": pr["head"],
             "headRefOid": view_head, "mergeCommit": merge_commit(pr, head),
             "baseRefName": pr["base"], "author": {**recorded["author"], "login": pr["login"]},
             "body": pr.get("body", recorded.get("body", "")), "title": pr.get("title", recorded.get("title", "")),
             "isCrossRepository": pr.get("fork", False), "mergeable": state["merge"].get("mergeable", "MERGEABLE") if bad(state, head) else "MERGEABLE",
             "mergeStateStatus": state["merge"].get("view_merge_state", recorded["mergeStateStatus"]) if bad(state, head) else recorded["mergeStateStatus"],
             "comments": [{"body": comment["body"], "url": f"https://github.com/{served(state)}/pull/{pr['number']}#issuecomment-{number}", "author": comment["user"]}
                          for number, comment in enumerate(state.get("comments", []), 1) if comment["issue"] == pr["number"]]}
    fields = argv[argv.index("--json") + 1].split(",")
    state.setdefault("view_fields", []).append(fields)
    print(json.dumps({field: shown[field] for field in fields}))
    return 0


def listing(state: dict, argv: list[str]) -> int:
    """The eval's `pr list --repo <repo> --state open --limit <n> --json number`."""
    if "--repo" in argv and argv[argv.index("--repo") + 1] != served(state):
        return fail(f"GraphQL: Could not resolve to a Repository with the name '{argv[argv.index('--repo') + 1]}'. (repository)")
    opened = [pr for pr in state["prs"] if pr["state"] == "OPEN"]
    if argv[2:] == ["--repo", argv[3], "--state", "open", "--limit", argv[7], "--json", "number"]:
        print(json.dumps([{"number": pr["number"]} for pr in opened]))
        return 0
    return fail(f"unsupported arguments {argv}")


def close(state: dict, argv: list[str]) -> int:
    pr = find(state, argv[2])
    if pr is None:
        return fail("no pull requests found")
    pr["state"] = "CLOSED"
    return 0


def compare(state: dict, argv: list[str]) -> int:
    """Only the form the controller uses: `api repos/<repo>/compare/<base>...<head> --jq` of the status and the merge base."""
    base, head = argv[1].rsplit("/", 1)[1].split("...")
    if argv[2:] != ["--jq", '.status + " " + .merge_base_commit.sha']:
        return fail(f"unsupported arguments {argv}")
    tip = git(state, "rev-parse", "--verify", f"{base}^{{commit}}")
    reached = git(state, "rev-parse", "--verify", f"{head}^{{commit}}")
    if tip.returncode or reached.returncode:
        return fail("Not Found (HTTP 404)")
    tip, head = tip.stdout.strip(), reached.stdout.strip()
    common = git(state, "merge-base", tip, head)
    if common.returncode > 1:
        return fail("Not Found (HTTP 404)")
    shared = common.stdout.strip()
    status = "identical" if tip == head else "ahead" if shared == tip else "behind" if shared == head else "diverged"
    print(status, shared)
    return 0


STRICT = [{"type": "required_status_checks", "ruleset_id": 1,
           "parameters": {"strict_required_status_checks_policy": True, "required_status_checks": [{"context": "gate"}]}}]


def ruleset(state: dict, argv: list[str]) -> int:
    """`api repos/<repo>/rulesets/<id> --jq <expression>`: "bypass" is its `current_user_can_bypass` (default `never`)."""
    body = {"id": 1, "current_user_can_bypass": state["merge"].get("bypass", "never")}
    done = subprocess.run(["jq", "-r", argv[argv.index("--jq") + 1]], input=json.dumps(body), capture_output=True, text=True)
    sys.stdout.write(done.stdout)
    return done.returncode


def strict(state: dict) -> bool:
    # GitHub enforces the up-to-date setting only with at least one required check.
    return any(rule["type"] == "required_status_checks" and rule["parameters"]["strict_required_status_checks_policy"]
               and rule["parameters"].get("required_status_checks") for rule in state["merge"].get("rules", STRICT))


def rules(state: dict, argv: list[str]) -> int:
    """`api repos/<repo>/rules/branches/<base> --jq <expression>`: the base branch's active rules, "rules" laid over a ruleset that
    requires up-to-date branches, "rules_fail" (the read fails)."""
    if failing := state["merge"].get("rules_fail"):
        return fail(f"HTTP {502 if failing is True else failing} (rules)")
    if "--jq" not in argv:  # `pr-ready`'s read, slurped
        if state["merge"].get("ready_rules_fail"):
            return fail("HTTP 502 (rules)")
        print(json.dumps([state["merge"].get("rules", STRICT)]))
        return 0
    done = subprocess.run(["jq", "-r", argv[argv.index("--jq") + 1]], input=json.dumps(state["merge"].get("rules", STRICT)), capture_output=True, text=True)
    sys.stdout.write(done.stdout)
    return done.returncode


def commit(state: dict, ref: str, argv: list[str]) -> int:
    """`api repos/<repo>/commits/<ref> --jq .sha` (or `.commit.committer.date`): the commit of a `heads/<branch>` or a sha, else HTTP 404; "ref_404" makes every ref unresolvable, as a repository GitHub will not show is."""
    found = git(state, "rev-parse", "--verify", "-q", f"refs/{ref}^{{commit}}" if ref.startswith("heads/") else f"{ref}^{{commit}}")
    if state["merge"].get("ref_404") or found.returncode != 0:
        return fail("Not Found (HTTP 404)")
    print(state["recorded"]["pr-view"]["commits"][-1]["committedDate"] if ".commit.committer.date" in argv else found.stdout.strip())
    return 0


def contents(state: dict, path: str, query: str, argv: list[str]) -> int:
    """`api repos/<repo>/contents/<path>?ref=<ref> --jq .type`: `file` for a file in the tree of the ref, else HTTP 404. A folder is listed as GitHub
    lists it, the `--jq` over its files and folders."""
    if state["merge"].get("contents_fail"):
        return fail("Bad Gateway (HTTP 502)")
    name = re.fullmatch(r"repos/[^/]+/[^/]+/contents/(.+)", path)[1]
    state["contents"] = state.get("contents", 0) + 1
    if state["contents"] == state["merge"].get("retarget_at_contents"):
        retarget_all(state)
    at = f"{dict(parse_qsl(query))['ref']}:{name}"
    if git(state, "cat-file", "-e", at).returncode != 0:
        return fail("Not Found (HTTP 404)")
    if git(state, "cat-file", "-t", at).stdout.strip() == "tree":
        listed = [{"type": "file" if kind == "blob" else "dir", "name": entry} for _, kind, _, entry in
                  (line.replace("\t", " ").split(None, 3) for line in git(state, "ls-tree", at).stdout.splitlines())]
        result = subprocess.run(["jq", "-r", argv[argv.index("--jq") + 1]], input=json.dumps(listed), capture_output=True, text=True)
        sys.stdout.write(result.stdout)
        return result.returncode
    print("file")
    return 0


def gain_ci(state: dict, name: str) -> None:
    """A commit on the base branch that adds the file `name`."""
    ref = "refs/heads/main"
    index = {**os.environ, "GIT_INDEX_FILE": str(Path(state["origin"]) / "ci-index")}
    def run(*args: str, stdin: str | None = None) -> str:
        return subprocess.run(["git", "--git-dir", state["origin"], *args], env=index, input=stdin, capture_output=True, text=True).stdout.strip()

    blob = run("hash-object", "-w", "--stdin", stdin="name: main\n")
    run("read-tree", ref)
    run("update-index", "--add", "--cacheinfo", f"100644,{blob},{name}")
    ident = ("-c", "user.name=fake", "-c", "user.email=fake@example.test")
    commit = run(*ident, "commit-tree", run("write-tree"), "-p", git(state, "rev-parse", ref).stdout.strip(), "-m", "ci")
    git(state, "update-ref", ref, commit)


def rate_limit(state: dict, argv: list[str]) -> int:
    """`api -i rate_limit`: the response head of any authenticated call, with `X-OAuth-Scopes` only when "scopes" is seeded."""
    if argv != ["api", "-i", "rate_limit"]:
        return fail(f"unsupported arguments {argv}")
    scopes = state["merge"].get("scopes")
    print("HTTP/2.0 200 OK\r\nContent-Type: application/json" + ("" if scopes is None else f"\r\nX-OAuth-Scopes: {scopes}") + "\r\n\r\n{}")
    return 0


def update_branch(state: dict, argv: list[str]) -> int:
    """`pr update-branch <n>`: a merge commit of the base branch on the PR's branch, GitHub's default, never a rebase."""
    pr = find(state, argv[2])
    if "--rebase" in argv:
        return fail("a rebase is not what the controller asks for")
    if state["merge"].get("rewrite_at_update"):
        git(state, "update-ref", f"refs/heads/{pr['head']}", f"refs/heads/{pr['base']}^")
        add_commit(state, pr["head"])
    if state["merge"].get("conflict_at_update"):
        return fail("Cannot update PR branch due to conflicts")
    add_commit(state, pr["head"], git(state, "rev-parse", "--verify", f"refs/heads/{pr['base']}").stdout.strip())
    state.setdefault("updates", []).append(argv)
    return 0


def comment(state: dict, argv: list[str]) -> int:
    repo, body = (argv[argv.index(flag) + 1] for flag in ("--repo", "--body"))
    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    state.setdefault("comments", []).append({"issue": int(argv[2]), "body": body, "created_at": now, "user": {"login": caller(state)}})
    print(f"https://github.com/{repo}/pull/{argv[2]}#issuecomment-{len(state['comments'])}")
    return 0


def merge(state: dict, argv: list[str]) -> int:
    """`pr merge`, recorded in `attempts` ([`GH_CONFIG_DIR` name, argv]) whether or not it lands."""
    pr = find(state, argv[2])
    config = Path(os.environ.get("GH_CONFIG_DIR", "")).name
    state.setdefault("attempts", []).append([config, argv])
    if state["merge"].get("restricted") and "--admin" not in argv:  # restrict-updates: every PR is BLOCKED, and gh refuses client side
        return fail("the base branch policy prohibits the merge; use `--admin` to bypass it")
    state.setdefault("merged_by", []).append(identity())
    pin = argv[argv.index("--match-head-commit") + 1] if "--match-head-commit" in argv else None
    return land(state, pr, argv, pin)


def land(state: dict, pr: dict, argv: list[str], pin: str | None) -> int:
    """The merge itself, as `pr merge` and the REST merge request make it: refused for a moved head, strict staleness, or a conflict."""
    if pin not in (None, head_of(state, pr)):
        return fail("Head branch was modified. Review the changes and try again.")
    tip = git(state, "rev-parse", "--verify", f"refs/heads/{pr['base']}").stdout.strip()
    if strict(state) and git(state, "merge-base", "--is-ancestor", tip, head_of(state, pr)).returncode != 0:
        return fail("Head branch is out of date. Review the changes and try again.")
    if not squash(state, pr):
        return fail("Pull request has merge conflicts")
    state.setdefault("merges", []).append(argv)
    pr["state"] = "MERGED"
    pr["merge_oid"] = git(state, "rev-parse", "--verify", f"refs/heads/{pr['base']}").stdout.strip()  # the squash commit `squash` made
    return 0


REASONS = {200: "OK", 403: "Forbidden", 405: "Method Not Allowed", 409: "Conflict", 429: "Too Many Requests", 500: "Internal Server Error"}


def respond(status: int, message: str) -> int:
    """What `gh api -i` prints for an answer: the status line, its headers, a blank line and the JSON body; exit 1 on an HTTP error."""
    lines = "".join(f"{line}\r\n" for line in ("Content-Type: application/json; charset=utf-8", "x-ratelimit-remaining: 4999"))
    sys.stdout.write(f"HTTP/2.0 {status} {REASONS.get(status, 'Status')}\r\n{lines}\r\n{json.dumps({'message': message})}\n")
    return 0 if status < 400 else 1


def merge_request(state: dict, argv: list[str]) -> int:
    """`api -i -X PUT repos/<repo>/pulls/<n>/merge -f sha=<head> -f merge_method=squash`, recorded in `attempts` like `pr merge`."""
    found = re.fullmatch(r"repos/[^/]+/[^/]+/pulls/(\d+)/merge", argv[4])
    if argv[:4] != ["api", "-i", "-X", "PUT"] or not found:
        return fail(f"unsupported arguments {argv}")
    pr = find(state, found[1])
    config = Path(os.environ.get("GH_CONFIG_DIR", "")).name
    state.setdefault("attempts", []).append([config, argv])
    pin = next(pair.split("=", 1)[1] for flag, pair in zip(argv, argv[1:]) if flag == "-f" and pair.startswith("sha="))
    if pin != head_of(state, pr):
        return respond(409, "Head branch was modified. Review the changes and try again.")
    if refusal := state["merge"].get("refuse_merge"):
        failing = state["merge"].get("failing", ["check"])
        return respond(refusal, state["merge"].get("refuse_message", f'Required status check "{failing[0] if failing else "check"}" is failing.'))
    code = land(state, pr, argv, pin)
    if state["merge"].get("unreadable_merge"):  # the merge lands but no status line comes back, as after a timeout
        return 0
    return respond(200, "Pull Request successfully merged") if code == 0 else respond(405, "Pull Request is not mergeable")


def identity() -> list[str | None]:
    """[login, token] of the `GH_CONFIG_DIR`'s `hosts.yml` (a controller as the App has the App's login and the token it minted), else
    [None, None]."""
    path = Path(os.environ.get("GH_CONFIG_DIR", "")) / "hosts.yml"
    if not path.is_file():
        return [None, None]
    found = {key: json.loads(value) for key, value in re.findall(r'^\s+(user|oauth_token): (".*")$', path.read_text(), re.MULTILINE)}
    return [found.get("user"), found.get("oauth_token")]


def caller(state: dict) -> str:
    return identity()[0] or "controller-bot"


def edit_body(state: dict, argv: list[str]) -> int:
    """Edit the PR description, and with `--title` its title too; each edit is recorded with the author and the branch's head at the write."""
    pr = find(state, argv[2])
    flags = dict(zip(argv[5::2], argv[6::2]))
    if pr is None or argv[3:5] != ["--repo", served(state)] or len(argv) % 2 == 0 or "--body" not in flags or not set(flags) <= {"--body", "--title"}:
        return fail(f"unsupported arguments {argv}")
    pr["body"] = flags["--body"]
    pr["title"] = flags.get("--title", pr.get("title", ""))
    state.setdefault("body_edits", []).append(
        {"body": pr["body"], "title": flags.get("--title"), "by": caller(state), "head": head_of(state, pr)})
    return 0


def thread_comments(thread: dict) -> list[dict]:
    """Every comment of a seeded review thread, in order, each with its node id, body, address and association: the opener, then each
    reply (`{login}`), then "reply_comments" (first page) and "late_replies" (a second page, which only the thread's own query answers)."""
    opening = {"body": thread["body"], "url": thread.get("url"), "authorAssociation": thread.get("association", "COLLABORATOR"),
               "author": {"login": thread["by"], "__typename": "Bot" if thread.get("bot") else "User"}}
    if thread.get("null_author"):  # a deleted account: GitHub answers an explicit null
        opening["author"] = None
    if thread.get("empty_login"):
        opening["author"]["login"] = ""
    if thread.get("no_typename"):  # likewise: the author keeps its login but loses its type
        del opening["author"]["__typename"]
    if thread.get("association") is None and "association" in thread:  # a response GitHub's schema forbids: the field is absent
        del opening["authorAssociation"]
    replies = [{"body": f"reply by {login}", "authorAssociation": "COLLABORATOR", "author": {"login": login, "__typename": "User"}} for login in thread.get("replies", [])]
    late = [{"url": None, "body": "", "authorAssociation": "COLLABORATOR", **comment} for comment in thread.get("late_replies", [])]
    first = [] if thread.get("no_comments") else [opening, *replies, *thread.get("reply_comments", [])]
    return [{"id": f"{thread['id']}:{number}", "url": f"https://github.com/x/y/pull/1#discussion_{thread['id']}", **comment}
            for number, comment in enumerate([*first, *late])]


def metadata(comments: list[dict], query: str) -> list[dict]:
    """The comments with only the fields the query selects: a body is sent only when the query asks for one, as GitHub does."""
    return comments if re.search(r"nodes \{[^}]*\bbody\b", query) else [{key: value for key, value in comment.items() if key != "body"} for comment in comments]


def thread_node(thread: dict, query: str) -> dict:
    """A seeded review thread as `pr-ready` and the controller ask for it: its first page of comments."""
    comments = thread_comments(thread)
    first = comments[:len(comments) - len(thread.get("late_replies", []))]
    page = {"pageInfo": {"hasNextPage": bool(thread.get("late_replies")), "endCursor": "Y3Vyc29yOjE=" if thread.get("late_replies") else None}, "nodes": metadata(first, query)}
    node = {"id": thread["id"], "isResolved": thread.get("resolved", False), "path": thread.get("path", "calc.py"), "line": 1, "comments": page}
    if "opening:" in query:  # a pinned `pr-ready` older than the one that reads the opener from the first page asks for it apart
        node["opening"] = {"nodes": [thread_comments({**thread, "no_comments": False})[0]]}
    return node


def review_pages(state: dict) -> list[dict]:
    """The PR's reviews as `pr-ready` pages through them: each seeded page a list of {"by", "state", "association", "bot", "null_author"} (default
    one empty page), every page but the last, or the last too with "reviews_cut", saying another follows. A review's "drop" names
    the keys GitHub's schema never leaves out that it leaves out ("authorAssociation", "author", "__typename")."""
    pages = state["merge"].get("reviews", [[]])

    def node(review: dict) -> dict:
        found = {"state": review.get("state", "CHANGES_REQUESTED"), "authorAssociation": review.get("association", "COLLABORATOR"),
                 "author": None if review.get("null_author") else {"login": review["by"], "__typename": "Bot" if review.get("bot") else "User"}}
        for key in review.get("drop", []):
            (found["author"] if key == "__typename" else found).pop(key)
        return found

    nodes = [[node(review) for review in page] for page in pages]
    more = [True] * (len(pages) - 1) + [bool(state["merge"].get("reviews_cut"))]
    return [{"data": {"repository": {"pullRequest": {"latestOpinionatedReviews": {"pageInfo": {"hasNextPage": flag, "endCursor": "Y3Vyc29yOjE="}, "nodes": page}}}}}
            for page, flag in zip(nodes, more, strict=True)]


def thread_mutation(state: dict, fields: dict, pr: dict) -> dict:
    """`resolveReviewThread` and `addPullRequestReviewThreadReply` on a seeded thread (each reply's body kept in `reply_bodies`), each
    recorded in `thread_calls` as [mutation, thread id, caller's login]. Replies also record the body and the PR's head at the write."""
    thread = next(item for item in state["merge"]["threads"] if item["id"] == fields["id"])
    name = "resolveReviewThread" if "resolveReviewThread" in fields["query"] else "addPullRequestReviewThreadReply"
    state.setdefault("thread_calls", []).append([name, thread["id"], caller(state)])
    if name == "resolveReviewThread":
        thread["resolved"] = True
        return {"data": {name: {"thread": {"id": thread["id"]}}}}
    state.setdefault("reply_bodies", []).append(fields["body"])
    replies = state.setdefault("thread_replies", [])
    number = len(replies) + 100
    reply = {"id": f"R{number}", "body": fields["body"], "url": f"https://github.com/{served(state)}/pull/{pr['number']}#discussion_r{number}"}
    replies.append({**reply, "parent": thread["id"], "by": caller(state), "head": head_of(state, pr)})
    thread.setdefault("reply_comments", []).append({**reply, "authorAssociation": "COLLABORATOR", "author": {"login": caller(state), "__typename": "User"}})
    return {"data": {name: {"comment": reply}}}


def graphql(state: dict, fields: dict, pr: dict) -> dict:
    """What `pr-ready` and the controller query, as GitHub shapes it: the PR's state and its review threads (the seeded
    `threads`, none by default), and the two thread mutations."""
    if "mutation" in fields["query"]:
        return thread_mutation(state, fields, pr)
    recorded, head = state["recorded"]["pr-view"], head_of(state, pr)
    if "latestOpinionatedReviews" in fields["query"]:
        return review_pages(state)
    if "PullRequestReviewComment" in fields["query"]:  # one comment's body, by its node id
        thread = next(item for item in state["merge"]["threads"] if item["id"] == fields["id"].rpartition(":")[0])
        return {"data": {"node": next(comment for comment in thread_comments(thread) if comment["id"] == fields["id"])}}
    if "node(id" in fields["query"]:  # a thread's later comments
        thread = next(item for item in state["merge"]["threads"] if item["id"] == fields["id"])
        late = thread_comments(thread)[len(thread_comments(thread)) - len(thread.get("late_replies", [])):]
        return {"data": {"node": {"comments": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": metadata(late, fields["query"])}}}}
    if "reviewThreads" in fields["query"]:
        nodes = [thread_node(thread, fields["query"]) for thread in state["merge"].get("threads", [])]
        paged = {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": nodes}
        return {"data": {"repository": {"pullRequest": {"headRefOid": head, "author": {"login": pr["login"], "__typename": "User"}, "reviewThreads": paged}}}}
    states = state["merge"].get("merge_states", ["CLEAN"])
    state["ready_runs"] = state.get("ready_runs", 0) + 1
    if state["ready_runs"] == state["merge"].get("retarget_at_ready"):
        retarget_all(state)
    if state["ready_runs"] == state["merge"].get("push_at_ready"):
        push_commit(state, pr)
    if state["ready_runs"] == state["merge"].get("ci_at_ready"):
        gain_ci(state, ".github/workflows/main.yml")
    committed = recorded["commits"][-1]["committedDate"]
    return {"data": {"repository": {"pullRequest": {
        "state": pr["state"], "isDraft": recorded["isDraft"], "mergeStateStatus": states[min(state["ready_runs"], len(states)) - 1],
        "headRefOid": head, "baseRefName": pr["base"], "additions": recorded["additions"], "deletions": recorded["deletions"], "author": {"login": pr["login"], "__typename": "User"},
        "commits": {"nodes": [{"commit": {"committedDate": committed}}]},
        # the shape the PR query had before reviews were paged: a pinned `pr-ready` older than that still reads them here
        "latestOpinionatedReviews": {"nodes": [{"state": review["state"], "author": review.get("author") and {"login": review["author"]["login"]}}
                                               for page in review_pages(state) for review in page["data"]["repository"]["pullRequest"]["latestOpinionatedReviews"]["nodes"]]}}}}}


def seeded_runs(state: dict, head: str, from_ready: bool) -> list[dict]:
    """The check runs of the head, each with the `id` and `check_suite` GitHub gives. A seeded name becomes a check run starting from a
    recorded passing `gh pr checks` row, in the REST shape; "runs" instead lists each run whole (see `seed`), and a run that comes
    `after_edit` shows only once a PR description was edited and `edit_reads` check-run reads have followed."""
    row = next(row for row in state["recorded"]["pr-checks"] if row["bucket"] == "pass")
    merge = state["merge"]
    if (specs := merge.get("runs")) is not None:
        return [{**row, "id": spec["id"], "name": spec["name"], "status": spec.get("status", "completed"), "conclusion": spec.get("conclusion", "success"),
                 "head_sha": head, "app": {"id": spec.get("app", 15368)}, "check_suite": {"id": spec["suite"]}} for spec in shown(state, specs)]
    once = merge.pop("check_overrides_once", {})
    laid = once if from_ready else {**merge.get("controller_runs", {}), **once}
    fields = merge.get("main_check_fields", merge.get("check_fields", {})) if head == git(state, "rev-parse", "refs/heads/main").stdout.strip() else merge.get("check_fields", {}) if bad(state, head) else {}
    if monotonic() < merge.get("gate_pending_until", 0):
        fields = {**fields, "ci / gate": {"status": "in_progress", "conclusion": None}}
    runs = [{**row, "name": name, "status": "completed", "conclusion": row["state"].lower(), "head_sha": head,
             "app": {"id": 15368}, **fields.get(name, {}), **laid.get(name, {})}
            for name in merge.get("main_checks" if head == git(state, "rev-parse", "refs/heads/main").stdout.strip() and "main_checks" in merge else "checks", ["ci / gate"])]
    runs += [{**row, "name": name, "status": "completed", "conclusion": "failure", "head_sha": head, "app": {"id": 15368}}
             for name in merge.get("failing", []) if bad(state, head)]
    return [{**run, "id": 100 + index, "check_suite": {"id": 5000 + index}} for index, run in enumerate(runs)]


def shown(state: dict, specs: list[dict]) -> list[dict]:
    """The seeded `runs` GitHub lists now, in the order given: the ones that come `after_edit` only after an edit and `after_reads` reads of it."""
    edited = bool(state.get("body_edits"))
    return [spec for spec in specs if not spec.get("after_edit") or (edited and state.get("edit_reads", 0) > spec.get("after_reads", 0))]


def paged(state: dict, items: list[dict], argv: list[str], key: str) -> list[dict]:
    """The items as pages of "runs_page" (default all in one), `{key: [...]}` each; only the first without `--paginate`, as `gh` answers."""
    size = state["merge"].get("runs_page") or len(items) or 1
    pages = [{"total_count": len(items), key: items[start:start + size]} for start in range(0, len(items), size)] or [{"total_count": 0, key: []}]
    return pages if "--paginate" in argv else pages[:1]


def check_runs(state: dict, head: str, argv: list[str], query: str) -> list[dict]:
    """The pages of check runs; the read by `pr-ready` (its query lists `per_page` first) is told apart from the controller's own."""
    if state["merge"].get("runs") is not None and state.get("body_edits"):
        state["edit_reads"] = state.get("edit_reads", 0) + 1
    runs = paged(state, seeded_runs(state, head, query.startswith("per_page")), argv, "check_runs")
    if state["merge"].pop("push_after_checks", False):  # "push_after_checks": a commit lands on each open PR's branch right after these checks are read
        for pr in state["prs"]:
            if pr["state"] == "OPEN":
                push_commit(state, pr)
    return runs


def head_workflows(state: dict, argv: list[str]) -> int:
    """`actions/runs?head_sha=`: the workflow run of each seeded run that has a `workflow` (its id), with its `event` and `branch`; "workflows_fail"
    fails the read and "workflows_raw" answers that instead of the pages."""
    merge = state["merge"]
    state["workflow_reads"] = state.get("workflow_reads", 0) + 1
    if merge.get("workflows_fail") or merge.get("workflows_fail_nth") == state["workflow_reads"]:
        return fail("HTTP 502 (actions runs)")
    if merge.get("workflows_raw") is not None:
        print(json.dumps(merge["workflows_raw"]))
        return 0
    flows = [{"id": 9000 + spec["suite"], "check_suite_id": spec["suite"], "workflow_id": spec["workflow"], "event": spec.get("event", "pull_request"),
              "head_branch": spec.get("branch", "feature"), "pull_requests": [{"number": number} for number in spec.get("pulls", [1])]} for spec in shown(state, merge.get("runs", [])) if spec.get("workflow") is not None]
    pages = paged(state, flows, argv, "workflow_runs")
    print(json.dumps(pages if "--slurp" in argv else pages[0]))
    return 0


PATCH = "@@ -1,3 +1,3 @@\n" + "-    old = compute(value)\n+    new = compute(value, mode)\n" * 20  # about what a modest edit weighs in GitHub's reply


def files(state: dict, argv: list[str]) -> int:
    """A PR's changed files, one page per seeded page (only the first without `--paginate`, as `gh` answers), each item with a
    patch as GitHub gives it: slurped, or, for a call with `--jq`, the real `jq -r` over each page."""
    pages = [[{"status": "modified", "patch": PATCH, "blob_url": "https://github.com/x/y/blob/z", **(item if isinstance(item, dict) else {"filename": item})}
              for item in page] for page in state["merge"].get("files", [["calc.py"]])]
    pages = pages if "--paginate" in argv else pages[:1]
    if "--jq" not in argv:
        print(json.dumps(pages))
        return 0
    expression = argv[argv.index("--jq") + 1]
    for page in pages:
        result = subprocess.run(["jq", "-r", expression], input=json.dumps(page), capture_output=True, text=True)
        if result.returncode != 0:
            return fail(f"jq: {result.stderr}")
        sys.stdout.write(result.stdout)
    return 0


def main_runs(state: dict) -> list[dict]:
    """The seeded runs, a `head_sha` of "@main" read as main's head when asked: a run at a head a merge has yet to make."""
    main = git(state, "rev-parse", "refs/heads/main").stdout.strip()
    default = {"id": 1, "head_sha": "@main", "head_branch": "main", "event": "push",
               "status": "completed", "conclusion": "success", "jobs": [{"name": "main", "conclusion": "success"}]}
    return [{**run, "head_sha": main if run["head_sha"] == "@main" else run["head_sha"]} for run in state["merge"].get("main_runs", [default])]


def workflow_runs(state: dict, query: str) -> dict:
    """The runs of the workflow that match the query's `head_sha`, `event` and `branch`, cut to its `per_page`."""
    asked = dict(pair.split("=", 1) for pair in query.split("&"))
    fields = {"head_sha": "head_sha", "event": "event", "branch": "head_branch"}  # a filter the query lacks does not filter, as on GitHub
    kept = [run for run in main_runs(state) if all(run[field] == asked[key] for key, field in fields.items() if key in asked)]
    # A seeded run has had its one re-run unless it says otherwise: a red one is red for good, and the controller re-runs none.
    shown = [{**{key: run[key] for key in ("id", "status", "conclusion")}, "run_attempt": run.get("run_attempt", 2), "html_url": f"https://github.com/{served(state).upper()}/actions/runs/{run['id']}"}  # GitHub's spelling, not the profile's
             for run in kept[: int(asked.get("per_page", 30))]]
    return {"total_count": len(kept), "workflow_runs": shown}


def run_jobs(state: dict, run_id: str) -> list[dict]:
    """A run's jobs, two to a page whatever `per_page` says: a proof of paging needs no hundred jobs."""
    jobs = next(run["jobs"] for run in main_runs(state) if str(run["id"]) == run_id)
    return [{"jobs": jobs[start : start + 2]} for start in range(0, max(len(jobs), 1), 2)]


def run_head(state: dict, argv: list[str]) -> int:
    """Only the form the controller uses: `api repos/<served>/actions/runs/<id> -H "X-GitHub-Api-Version: 2026-03-10" --jq .head_sha`."""
    repo, run_id = re.fullmatch(r"repos/([^/]+/[^/]+)/actions/runs/(\d+)", argv[1]).groups()
    if argv[2:] != ["-H", "X-GitHub-Api-Version: 2026-03-10", "--jq", ".head_sha"]:
        return fail(f"unsupported arguments {argv}")
    run = next((run for run in main_runs(state) if str(run["id"]) == run_id), None)
    if repo != served(state) or run is None:
        return fail("Not Found (HTTP 404)")
    print(run["head_sha"])
    return 0


def rerun(state: dict, argv: list[str], run_id: str) -> int:
    """`api repos/<served>/actions/runs/<id>/rerun-failed-jobs -X POST`: the run's next attempt starts, as GitHub does; GitHub refuses
    a run that is still going or has no failed job."""
    run = next((run for run in state["merge"].get("main_runs", []) if str(run["id"]) == run_id), None)
    if argv[2:] != ["-X", "POST"] or run is None:
        return fail(f"unsupported arguments {argv}")
    if run["status"] != "completed" or run["conclusion"] == "success":
        return fail("This workflow run cannot be rerun (HTTP 403)")
    state.setdefault("reruns", []).append(int(run_id))
    run.update(run_attempt=run.get("run_attempt", 2) + 1, status="in_progress", conclusion=None)
    return 0


def branch_read(state: dict, argv: list[str], path: str, query: str) -> int:
    """The three reads of main's workflow: the base branch's head sha, a workflow's runs, and one run's jobs (slurped pages)."""
    if path.endswith("/commits/main"):
        print(git(state, "rev-parse", "refs/heads/main").stdout.strip())
        return 0
    if path.endswith("/runs"):
        state["runs_reads"] = state.get("runs_reads", 0) + 1
        if state["merge"].get("runs_fail") and state["runs_reads"] > state["merge"].get("runs_fail_after", 0):
            return fail("HTTP 403 (runs)")
        print(json.dumps(workflow_runs(state, query)))
        return 0
    print(json.dumps(run_jobs(state, path.split("/")[-2])))
    return 0


def whoami(state: dict) -> int:
    """`api user` (a user token) or `api graphql -f query={ viewer { login } } --jq .data.viewer.login`: the login of the `GH_CONFIG_DIR`'s `hosts.yml` when it names one, else of its name
    (`controller-gh`): `controller-bot`; each call's name and `HOME` are recorded in `user_homes`."""
    name = Path(os.environ.get("GH_CONFIG_DIR", "")).name
    state.setdefault("user_homes", []).append([name, os.environ.get("HOME")])
    login = identity()[0] or {"controller-gh": "controller-bot"}.get(name)
    if login is None:
        return fail(f"HTTP 401 (user, {name})")
    print(login)
    return 0


def branch(state: dict, path: str) -> int:
    """`GET branches/<b>` as the App may read it; `/protection` needs the administration permission it lacks."""
    if path.endswith("/protection"):
        return fail("Resource not accessible by integration (HTTP 403)")
    if state["merge"].get("branch_fail"):
        return fail("HTTP 502 (branch)")
    print(json.dumps({"protected": True, "protection": {"enabled": bool(state["merge"].get("protection"))}}))
    return 0


def graphql_early(state: dict, argv: list[str]) -> int | None:
    """The viewer's login."""
    return whoami(state) if any("viewer" in arg for arg in argv) else None


def repo_reads(state: dict, path: str, argv: list[str], query: str) -> int | None:
    """The reads of a repository's own settings and files: its base branch's rules, branch, rulesets and file contents, and the repository (`--jq .allow_squash_merge`)."""
    if "/contents/" in path:
        return contents(state, path, query, argv)
    if ref := re.fullmatch(r"repos/[^/]+/[^/]+/commits/(heads/[^/]+|[0-9a-f]{40})", path):
        return commit(state, ref[1], argv)
    if "/rules/branches/" in path:
        return rules(state, argv)
    if re.fullmatch(r"repos/[^/]+/[^/]+/branches/[^/]+(/protection)?", path):
        return branch(state, path)
    if re.fullmatch(r"repos/[^/]+/[^/]+/rulesets/\d+", path):
        return ruleset(state, argv)
    if re.fullmatch(r"repos/[^/]+/[^/]+", path) and argv[-1] == ".default_branch":
        print("main")
        return 0
    if re.fullmatch(r"repos/[^/]+/[^/]+", path):  # `archived push squash` when asked for all three: "closed" gives a repository its own answer
        open_to = "false false null" if "app-gh" in os.environ.get("GH_CONFIG_DIR", "") else "false true true"  # GitHub gives an App no user permissions
        print(state.get("closed", {}).get(path.removeprefix("repos/"), open_to) if ".archived" in argv[-1] else "true")
        return 0
    return None


def early(state: dict, path: str, argv: list[str], query: str) -> int | None:
    """The `api` calls answered whole: the logged-in user, a compare, main's workflow reads and the repository (`--jq .allow_squash_merge`)."""
    if path == "user":  # a user token reads its login here; an App's installation token is refused
        return fail("Resource not accessible by integration (HTTP 403)") if (identity()[0] or "").endswith("[bot]") else whoami(state)
    if path == "graphql" and (code := graphql_early(state, argv)) is not None:
        return code
    if "/compare/" in path:
        return compare(state, argv)
    if re.fullmatch(r"repos/[^/]+/[^/]+/actions/runs/\d+", path):
        return run_head(state, argv)
    if m := re.fullmatch(r"repos/[^/]+/[^/]+/actions/runs/(\d+)/rerun-failed-jobs", path):
        return rerun(state, argv, m[1])
    if re.fullmatch(r"repos/[^/]+/[^/]+/actions/runs", path) and "head_sha" in query:
        return head_workflows(state, argv)
    if re.fullmatch(r"repos/[^/]+/[^/]+/(commits/main|actions/.+)", path):
        return branch_read(state, argv, path, query)
    return repo_reads(state, path, argv, query)


def hosted_review_api(state: dict, path: str, argv: list[str]) -> int | None:
    repo = {"full_name": served(state), "id": 413, "private": True, "visibility": "private", **state.get("hosted_repo", {})}
    if path.startswith("repositories/"):
        if path != f"repositories/{repo['id']}":
            return fail("repository not found")
        if repo["visibility"] == "private":
            print(json.dumps(repo))
        return 0
    match = re.fullmatch(rf"repos/{re.escape(served(state))}/pulls/(\d+)(/reviews)?", path)
    if match is None:
        return None
    pr = find(state, match[1])
    if not pr:
        return fail("pull request not found")
    if not match[2]:
        head = {"ref": pr["head"], "sha": head_of(state, pr), "repo": {**repo, "id": 999} if pr.get("fork") else repo}
        base = {"ref": pr["base"], "sha": git(state, "rev-parse", f"refs/heads/{pr['base']}").stdout.strip(), "repo": repo}
        print(json.dumps({"number": pr["number"], "state": pr["state"].lower(), "head": head, "base": base}))
        return 0
    reviews = pr.setdefault("reviews", [])
    if "--input" in argv:
        packet = json.loads(Path(argv[argv.index("--input") + 1]).read_text())
        if argv[argv.index("--method") + 1] != "POST" or packet["event"] != "COMMENT" or packet["commit_id"] != head_of(state, pr):
            return fail("unexpected hosted review submission")
        review = {"id": len(reviews) + 1, "state": "COMMENTED", "body": packet["body"], "commit_id": packet["commit_id"],
                  "submitted_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}
        reviews.append(review)
        print(json.dumps(review))
        return 0
    result = subprocess.run(["jq", "-r", argv[argv.index("--jq") + 1]], input=json.dumps(reviews), capture_output=True, text=True)
    sys.stdout.write(result.stdout)
    return result.returncode


def branch_listing(state: dict, argv: list[str], query: str) -> int:
    """The build's `api --paginate --slurp repos/<repo>/pulls?state=open&head=<owner>:<branch>&per_page=100`: as REST does, only the
    open PRs whose head is that owner's branch, so never a fork's, each with its author's REST login (`<slug>[bot]` for an App)."""
    asked = dict(parse_qsl(query))
    owner, _, branch = asked.get("head", "").partition(":")
    if asked.keys() != {"state", "head", "per_page"} or asked["state"] not in ("open", "all") or owner != served(state).split("/")[0] or not branch \
            or not {"--paginate", "--slurp"} <= set(argv):
        return fail(f"unsupported arguments {argv}")
    page = [{"number": pr["number"], "user": {"login": pr["login"], "type": "Bot" if pr["login"].endswith("[bot]") else "User"}, "state": "open" if pr["state"] == "OPEN" else "closed",
             "merged_at": "2026-01-01T00:00:00Z" if pr["state"] == "MERGED" else None,
             "base": {"ref": pr["base"]}, "head": {"ref": pr["head"], "sha": head_of(state, pr), "repo": {"full_name": served(state)}}}
            for pr in state["prs"] if (pr["state"] == "OPEN" or asked["state"] == "all") and pr["head"] == branch and not pr.get("fork")]
    print(json.dumps([page]))
    return 0


def api(state: dict, argv: list[str]) -> int:
    """The forms the controller and `pr-ready` use; `--paginate --slurp` wraps the one page in a list, as gh does."""
    args = [arg for arg in argv[1:] if arg not in ("--paginate", "--slurp")]
    fields = {key: value for flag, pair in zip(args, args[1:]) if flag in ("-f", "-F") for key, value in [pair.split("=", 1)]}
    path, _, query = args[0].partition("?")
    pr = find(state, fields.get("number", "1"))
    statuses = state.setdefault("statuses", [])
    if (code := hosted_review_api(state, path, argv)) is not None:
        return code
    if (code := early(state, path, argv, query)) is not None:
        return code
    if path == "graphql":
        page = graphql(state, fields, pr)
    elif path == f"repos/{served(state)}/pulls":
        return branch_listing(state, argv, query)
    elif re.fullmatch(r"repos/[^/]+/[^/]+/pulls/\d+/files", path):
        return files(state, argv)
    elif m := re.fullmatch(r"repos/[^/]+/[^/]+/commits/(\w+)/check-runs", path):
        page = check_runs(state, m[1], argv, query)
    elif m := re.fullmatch(r"repos/[^/]+/[^/]+/commits/(\w+)/statuses", path):
        page = [status for status in reversed(statuses) if status["sha"] == m[1]]
    elif m := re.fullmatch(r"repos/[^/]+/[^/]+/statuses/(\w+)", path):
        page = {**fields, "sha": m[1], "creator": {"login": caller(state)}}
        statuses.append(page)
    elif m := re.fullmatch(r"repos/[^/]+/[^/]+/issues/comments/(\d+)", path):
        page = {**state["comments"][int(m[1]) - 1], "issue_url": f"https://api.github.com/repos/x/y/issues/{state['comments'][int(m[1]) - 1]['issue']}"}
    else:
        return fail(f"unsupported arguments {argv}")
    pages = page if isinstance(page, list) and (path == "graphql" or path.endswith("/check-runs")) else [page]
    print(json.dumps(pages if "--slurp" in argv else pages[0]))
    return 0


def target_repo(argv: list[str]) -> str | None:
    """The repository a call names: its `--repo`, else a GraphQL call's `-f owner=` and `-f repo=`, else the `repos/<owner>/<name>` of an
    `api` path; None when it names none."""
    if "--repo" in argv:
        return argv[argv.index("--repo") + 1]
    fields = dict(pair.split("=", 1) for flag, pair in zip(argv, argv[1:]) if flag == "-f" and "=" in pair)
    if argv[:2] == ["api", "graphql"] and {"owner", "repo"} <= fields.keys():
        return f"{fields['owner']}/{fields['repo']}"
    return next((found[1] for arg in argv if (found := re.match(r"repos/([^/]+/[^/]+)", arg))), None)


def hosted_target(state: dict, argv: list[str]) -> str | None:
    """The repository a `repositories/<id>` path names, which carries no repository name: the one whose `hosted_repo` has that id."""
    ids = [match[1] for arg in argv if (match := re.fullmatch(r"repositories/(\d+)", arg))]
    return next((name for name, other in state.get("others", {}).items() if str(other.get("hosted_repo", {}).get("id")) in ids), None)


def main(argv: list[str]) -> int:
    if argv == ["auth", "git-credential", "get"]:
        sys.stdout.write(f"username=fake-worker\npassword={PASSWORD}\n")
        return 0
    config = Path(os.environ.get("GH_CONFIG_DIR", ""))
    if config.name == "gh" and not (config / "hosts.yml").is_file():  # a session's own, empty `gh` folder: it holds no login
        return fail("To get started with GitHub CLI, please run:  gh auth login")
    path = Path(sys.argv[0] + ".json")
    state = json.loads(path.read_text())
    state.setdefault("calls", []).append([" ".join(argv[: 2 if argv[0] == "pr" else 1]), os.environ.get("GH_CONFIG_DIR")])
    commands = {("pr", "create"): create, ("pr", "view"): view, ("pr", "comment"): comment, ("pr", "merge"): merge, ("pr", "update-branch"): update_branch,
                ("pr", "list"): listing, ("pr", "close"): close, ("pr", "edit"): edit_body, ("api",): api, ("api", "-i"): rate_limit}
    repo = target_repo(argv) or hosted_target(state, argv)
    active = state.get("others", {}).get(repo, state)
    state.setdefault("targets", []).append([repo, served(active)])
    if argv[:1] != ["auth"] and (down := active["merge"].get("unreachable") or active["merge"].get("signed_out") and "HTTP 401: Bad credentials"):
        return fail("HTTP 502: Bad Gateway" if down is True else down)
    command = merge_request if argv[:4] == ["api", "-i", "-X", "PUT"] else commands.get(tuple(argv[:2])) or commands.get(tuple(argv[:1]))
    if command is None:
        return fail(f"unsupported arguments {argv}")
    code = command(active, argv)
    # Replaced whole: a proof that polls this file while the worker makes calls must never read it half written.
    scratch = path.with_name(path.name + ".tmp")
    scratch.write_text(json.dumps(state))
    os.replace(scratch, path)
    held = {("pr", "merge"): "hold", ("pr", "create"): "hold_create"}.get(tuple(argv[:2]))  # a held call answers once the proof has killed the worker that made it
    release = Path(sys.argv[0] + (".release" if held == "hold" else ".release-create"))
    until = monotonic() + 60
    while code == 0 and held and active["merge"].get(held) and not release.exists() and monotonic() < until:
        sleep(0.1)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
