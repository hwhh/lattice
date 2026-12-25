"""A fake `gh` for proofs, installed as the host's `ghBin`: git's credential helper `get`, and the calls Publish and the answer stage make
(`lattice/runner/github.py`), answered from `<gh>.json` (see `seed`) and from the local origin with git. A response object starts from the recorded
`gh pr view --json` output with only the values this fake owns overwritten (the recording has no `isCrossRepository` or `mergeCommit`, so those are
the fake's own); the recorded `gh pr checks` rows are the form a seeded check run starts from. Comments, statuses and `pr merge` calls are recorded in the
state (`comments`, `statuses`, `merges`, `attempts`)."""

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


def seed(gh: Path, origin: Path, login: str, prs: list[dict] | None = None, moved_at_view: int | None = None,
         merge: dict | None = None, others: dict[str, dict] | None = None) -> None:
    """The state beside the installed fake: the origin standing in for GitHub, the login pull requests are made by, and
    the pull requests that exist already: {"number", "state", "head", "base", "login"}, and "fork": true for one from a fork.
    At the `moved_at_view`th `pr view` a commit is pushed to the PR's branch. `merge` is what the publish gate meets: "checks" (the names of
    the check runs, each successful at the head; defaults to "ci / gate"), "check_fields" (overrides on every read, keyed by check name),
    "main_checks" and "main_check_fields" (the same for main's head, where the merge commits are), "push_after_checks" (once: a commit is pushed to each
    open PR's branch right after the check runs are read), "bad_count" (the faults below hold for the first that many commits the PR is read at; a fix is a
    new commit, which reads as green after that; absent, they hold at every commit), the faults being failing checks, "mergeable" (what `pr view` reads as
    `mergeable`; default MERGEABLE) and "view_merge_state" (as `mergeStateStatus`), "review_decision" (as `reviewDecision`), "pr_age" (seconds since the PR
    last changed and merged, which `pr view` reads as `updatedAt` and `mergedAt`), "restricted" (`pr merge` without `--admin` is refused), "lost_merges" (the first that many `pr merge` calls fail with HTTP 502), "jobs"
    ({job id: {"age", "runner_id"}} for `actions/jobs/<id>`), "files" (the pages of the PR's changed files, each a list of paths), "main_runs" (the base
    branch's workflow runs, newest first, each {id, head_sha, head_branch, event, status, conclusion}, a head_sha of "@main" being main's head when asked;
    the default is one finished green push run at the base head), "workflow_text" (a workflow file's text), "workflows_fail" (the workflow runs read fails),
    "threads" (the PR's review threads, each {"id", "by" (the opener's login), "body", "association", "path" (default calc.py)}; resolving one marks it resolved), "hold" / "hold_create" (`pr merge` / `pr create` answers only once `<gh>.release` / `<gh>.release-create` exists),
    "unreachable" (every call but git's credential helper fails with HTTP 502) and "signed_out" (with HTTP 401).
    `others` ({`<owner>/<name>`: {"origin", "prs", "main_runs", "merge"}}, whose `merge` takes the knobs above) are more repositories this fake stands in for, each
    answered from its own origin and pull requests; a call names its repository with `--repo` or a `repos/<owner>/<name>` path, and any other name reaches the
    first one, which refuses it."""
    recorded = {name: json.loads((RECORDINGS / f"gh-{name}.json").read_text()) for name in ("pr-view", "pr-checks")}
    merge = merge or {}
    state = {"origin": str(origin), "login": login, "recorded": recorded, "prs": prs or [],
             "views": 0, "moved_at_view": moved_at_view, "merge": merge}
    state["others"] = {repo: {**state, "origin": str(other["origin"]), "prs": other.get("prs", []),
                              "merge": {**({"main_runs": other["main_runs"]} if "main_runs" in other else {}), **other.get("merge", {})}}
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


def served(state: dict) -> str:
    """The repository this fake stands in for: its origin's last two path parts, `<owner>/<repo>`."""
    return "/".join(Path(state["origin"]).with_suffix("").parts[-2:])


def bad(state: dict, head: str) -> bool:
    """Whether the seeded faults of the PR (failing checks, a conflict, a branch behind) hold at this commit: at all of them, or at the first "bad_count"
    commits it is read at (a fix is a new commit, which reads as green after that many)."""
    merge = state["merge"]
    if "bad_count" not in merge:
        return True
    seen = state.setdefault("seen_heads", [])
    seen += [] if head in seen else [head]
    return seen.index(head) < merge["bad_count"]


def view(state: dict, argv: list[str]) -> int:
    if "--repo" in argv and argv[argv.index("--repo") + 1] != served(state):
        return fail("no pull requests found")
    pr = find(state, argv[2])
    if pr is None:
        return fail("no pull requests found")
    recorded = state["recorded"]["pr-view"]
    state["views"] += 1
    if state["views"] == state["moved_at_view"]:
        push_commit(state, pr)
    head = head_of(state, pr)
    merge = state["merge"]
    stamp = (datetime.now(UTC) - timedelta(seconds=merge.get("pr_age", 0))).strftime("%Y-%m-%dT%H:%M:%SZ")  # how long ago the PR last changed and merged
    shown = {**recorded, "number": pr["number"], "state": pr["state"], "mergedAt": stamp if pr["state"] == "MERGED" else None, "updatedAt": stamp,
             "reviewDecision": merge.get("review_decision", ""), "headRefName": pr["head"],
             "headRefOid": head, "mergeCommit": merge_commit(pr, head),
             "baseRefName": pr["base"], "author": {**recorded["author"], "login": pr["login"]},
             "body": pr.get("body", recorded.get("body", "")), "title": pr.get("title", recorded.get("title", "")),
             "isCrossRepository": pr.get("fork", False), "mergeable": state["merge"].get("mergeable", "MERGEABLE") if bad(state, head) else "MERGEABLE",
             "mergeStateStatus": state["merge"].get("view_merge_state", recorded["mergeStateStatus"]) if bad(state, head) else recorded["mergeStateStatus"],
             "comments": [{"body": comment["body"], "url": f"https://github.com/{served(state)}/pull/{pr['number']}#issuecomment-{number}", "author": comment["user"]}
                          for number, comment in enumerate(state.get("comments", []), 1) if comment["issue"] == pr["number"]]}
    fields = argv[argv.index("--json") + 1].split(",")
    print(json.dumps({field: shown[field] for field in fields}))
    return 0


def commit(state: dict, ref: str, argv: list[str]) -> int:
    """`api repos/<repo>/commits/<sha> --jq .commit.committer.date`: the recorded commit date of a commit the origin has, else HTTP 404."""
    if git(state, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}").returncode != 0:
        return fail("Not Found (HTTP 404)")
    print(state["recorded"]["pr-view"]["commits"][-1]["committedDate"])
    return 0


def contents(state: dict, path: str, query: str, argv: list[str]) -> int:
    """`api repos/<repo>/contents/<path>?ref=<ref> --jq .type`: `file` for a file in the tree of the ref, else HTTP 404. A folder is listed as GitHub
    lists it, the `--jq` over its files and folders."""
    name = re.fullmatch(r"repos/[^/]+/[^/]+/contents/(.+)", path)[1]
    at = f"{dict(parse_qsl(query))['ref']}:{name}"
    if git(state, "cat-file", "-e", at).returncode != 0:
        return fail("Not Found (HTTP 404)")
    if git(state, "cat-file", "-t", at).stdout.strip() == "tree":
        listed = [{"type": "file" if kind == "blob" else "dir", "name": entry} for _, kind, _, entry in
                  (line.replace("\t", " ").split(None, 3) for line in git(state, "ls-tree", at).stdout.splitlines())]
        result = subprocess.run(["jq", "-r", argv[argv.index("--jq") + 1]], input=json.dumps(listed), capture_output=True, text=True)
        sys.stdout.write(result.stdout)
        return result.returncode
    if "Accept: application/vnd.github.raw" in argv:
        print(state["merge"].get("workflow_text", "on: [pull_request, push]"))
        return 0
    print("file")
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
    if len(state["attempts"]) <= state["merge"].get("lost_merges", 0):
        return fail("HTTP 502: Bad Gateway (https://api.github.com/graphql)")
    if state["merge"].get("restricted") and "--admin" not in argv:  # restrict-updates: every PR is BLOCKED, and gh refuses client side
        return fail("the base branch policy prohibits the merge; use `--admin` to bypass it")
    pin = argv[argv.index("--match-head-commit") + 1] if "--match-head-commit" in argv else None
    return land(state, pr, argv, pin)


def land(state: dict, pr: dict, argv: list[str], pin: str | None) -> int:
    """The merge itself, as `pr merge` makes it: refused for a moved head, a branch behind its base, or a conflict."""
    if pin not in (None, head_of(state, pr)):
        return fail("Head branch was modified. Review the changes and try again.")
    tip = git(state, "rev-parse", "--verify", f"refs/heads/{pr['base']}").stdout.strip()
    if git(state, "merge-base", "--is-ancestor", tip, head_of(state, pr)).returncode != 0:
        return fail("Head branch is out of date. Review the changes and try again.")
    if not squash(state, pr):
        return fail("Pull request has merge conflicts")
    state.setdefault("merges", []).append(argv)
    pr["state"] = "MERGED"
    pr["merge_oid"] = git(state, "rev-parse", "--verify", f"refs/heads/{pr['base']}").stdout.strip()  # the squash commit `squash` made
    return 0


def caller(state: dict) -> str:
    return "controller-bot"


def thread_comments(thread: dict) -> list[dict]:
    """The one comment of a seeded review thread, with its node id, body, address and association."""
    opening = {"body": thread["body"], "url": None, "authorAssociation": thread.get("association", "COLLABORATOR"),
               "author": {"login": thread["by"], "__typename": "User"}}
    return [{"id": f"{thread['id']}:0", **opening}]


def metadata(comments: list[dict], query: str) -> list[dict]:
    """The comments with only the fields the query selects: a body is sent only when the query asks for one, as GitHub does."""
    return comments if re.search(r"nodes \{[^}]*\bbody\b", query) else [{key: value for key, value in comment.items() if key != "body"} for comment in comments]


def thread_node(thread: dict, query: str) -> dict:
    """A seeded review thread as the controller asks for it: its first page of comments."""
    page = {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": metadata(thread_comments(thread), query)}
    return {"id": thread["id"], "isResolved": thread.get("resolved", False), "path": thread.get("path", "calc.py"), "line": 1, "comments": page}


def graphql(state: dict, fields: dict, pr: dict) -> dict:
    """What the controller queries, as GitHub shapes it: the PR's review threads (the seeded `threads`, none by default), one comment's body, and the
    `resolveReviewThread` mutation on a seeded thread."""
    if "mutation" in fields["query"]:
        thread = next(item for item in state["merge"]["threads"] if item["id"] == fields["id"])
        thread["resolved"] = True
        return {"data": {"resolveReviewThread": {"thread": {"id": thread["id"]}}}}
    if "PullRequestReviewComment" in fields["query"]:  # one comment's body, by its node id
        thread = next(item for item in state["merge"]["threads"] if item["id"] == fields["id"].rpartition(":")[0])
        return {"data": {"node": next(comment for comment in thread_comments(thread) if comment["id"] == fields["id"])}}
    nodes = [thread_node(thread, fields["query"]) for thread in state["merge"].get("threads", [])]
    paged = {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": nodes}
    return {"data": {"repository": {"pullRequest": {"author": {"login": pr["login"], "__typename": "User"}, "reviewThreads": paged}}}}


def seeded_runs(state: dict, head: str) -> list[dict]:
    """The check runs of the head, each with the `id` and `check_suite` GitHub gives. A seeded name becomes a check run starting from a
    recorded passing `gh pr checks` row, in the REST shape."""
    row = next(row for row in state["recorded"]["pr-checks"] if row["bucket"] == "pass")
    merge = state["merge"]
    on_main = head == git(state, "rev-parse", "refs/heads/main").stdout.strip()
    fields = merge.get("main_check_fields", merge.get("check_fields", {})) if on_main else merge.get("check_fields", {}) if bad(state, head) else {}
    runs = [{**row, "name": name, "status": "completed", "conclusion": row["state"].lower(), "head_sha": head,
             "app": {"id": 15368}, **fields.get(name, {})}
            for name in merge.get("main_checks" if on_main and "main_checks" in merge else "checks", ["ci / gate"])]
    return [{**run, "id": 100 + index, "check_suite": {"id": 5000 + index}} for index, run in enumerate(runs)]


def check_runs(state: dict, head: str) -> list[dict]:
    """The pages of check runs: one."""
    runs = seeded_runs(state, head)
    if state["merge"].pop("push_after_checks", False):  # "push_after_checks": a commit lands on each open PR's branch right after these checks are read
        for pr in state["prs"]:
            if pr["state"] == "OPEN":
                push_commit(state, pr)
    return [{"total_count": len(runs), "check_runs": runs}]


def head_workflows(state: dict, argv: list[str]) -> int:
    """`actions/runs?head_sha=`: no workflow run of the check runs, which this fake does not seed; "workflows_fail" fails the read."""
    if state["merge"].get("workflows_fail"):
        return fail("HTTP 502 (actions runs)")
    page = {"total_count": 0, "workflow_runs": []}
    print(json.dumps([page] if "--slurp" in argv else page))
    return 0


def files(state: dict, argv: list[str]) -> int:
    """A PR's changed files, one page per seeded page, as `gh api --paginate --jq` prints them: the real `jq -r` over each page."""
    expression = argv[argv.index("--jq") + 1]
    for page in state["merge"].get("files", [["calc.py"]]):
        result = subprocess.run(["jq", "-r", expression], input=json.dumps([{"filename": name} for name in page]), capture_output=True, text=True)
        if result.returncode != 0:
            return fail(f"jq: {result.stderr}")
        sys.stdout.write(result.stdout)
    return 0


def main_runs(state: dict) -> list[dict]:
    """The seeded runs, a `head_sha` of "@main" read as main's head when asked: a run at a head a merge has yet to make."""
    main = git(state, "rev-parse", "refs/heads/main").stdout.strip()
    default = {"id": 1, "head_sha": "@main", "head_branch": "main", "event": "push", "status": "completed", "conclusion": "success"}
    return [{**run, "head_sha": main if run["head_sha"] == "@main" else run["head_sha"]} for run in state["merge"].get("main_runs", [default])]


def workflow_runs(state: dict, query: str) -> dict:
    """The runs of the workflow that match the query's `head_sha`, `event` and `branch`, cut to its `per_page`."""
    asked = dict(pair.split("=", 1) for pair in query.split("&"))
    fields = {"head_sha": "head_sha", "event": "event", "branch": "head_branch"}  # a filter the query lacks does not filter, as on GitHub
    kept = [run for run in main_runs(state) if all(run[field] == asked[key] for key, field in fields.items() if key in asked)]
    shown = [{**{key: run[key] for key in ("id", "status", "conclusion")}, "html_url": f"https://github.com/{served(state).upper()}/actions/runs/{run['id']}"}  # GitHub's spelling, not the profile's
             for run in kept[: int(asked.get("per_page", 30))]]
    return {"total_count": len(kept), "workflow_runs": shown}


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


def branch_read(state: dict, argv: list[str], path: str, query: str) -> int:
    """A workflow's runs (`actions/workflows/<name>/runs`)."""
    print(json.dumps(workflow_runs(state, query)))
    return 0


def whoami(state: dict) -> int:
    """`api graphql -f query={ viewer { login } } --jq .data.viewer.login`: `controller-bot` for the controller's `GH_CONFIG_DIR` (`controller-gh`), else HTTP 401."""
    name = Path(os.environ.get("GH_CONFIG_DIR", "")).name
    if name != "controller-gh":
        return fail(f"HTTP 401 (user, {name})")
    print("controller-bot")
    return 0


def graphql_early(state: dict, argv: list[str]) -> int | None:
    """The viewer's login."""
    return whoami(state) if any("viewer" in arg for arg in argv) else None


def repo_reads(state: dict, path: str, argv: list[str], query: str) -> int | None:
    """The reads of a repository's own settings and files: file contents, a commit's date, the default branch, and the repository (`--jq [.archived, .permissions.push, .allow_squash_merge]`)."""
    if "/contents/" in path:
        return contents(state, path, query, argv)
    if ref := re.fullmatch(r"repos/[^/]+/[^/]+/commits/([0-9a-f]{40})", path):
        return commit(state, ref[1], argv)
    if re.fullmatch(r"repos/[^/]+/[^/]+", path) and argv[-1] == ".default_branch":
        print("main")
        return 0
    if re.fullmatch(r"repos/[^/]+/[^/]+", path):  # `archived push squash` when asked for all three: "closed" gives a repository its own answer
        print(state.get("closed", {}).get(path.removeprefix("repos/"), "false true true"))
        return 0
    return None


def early(state: dict, path: str, argv: list[str], query: str) -> int | None:
    """The `api` calls answered whole: the viewer, a job, a workflow run, workflow runs, and the repository."""
    if path == "graphql" and (code := graphql_early(state, argv)) is not None:
        return code
    if match := re.fullmatch(r"repos/[^/]+/[^/]+/actions/jobs/([0-9]+)", path):
        job = state["merge"].get("jobs", {}).get(match[1])
        if not job:
            return fail("Resource not accessible by integration (HTTP 403)")
        print(json.dumps({"created_at": (datetime.now(UTC) - timedelta(seconds=job["age"])).isoformat(), "runner_id": job["runner_id"]}))
        return 0
    if re.fullmatch(r"repos/[^/]+/[^/]+/actions/runs/\d+", path):
        return run_head(state, argv)
    if re.fullmatch(r"repos/[^/]+/[^/]+/actions/runs", path) and "head_sha" in query:
        return head_workflows(state, argv)
    if re.fullmatch(r"repos/[^/]+/[^/]+/actions/workflows/[^/]+/runs", path):
        return branch_read(state, argv, path, query)
    return repo_reads(state, path, argv, query)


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
    """The forms the controller uses; `--paginate --slurp` wraps the one page in a list, as gh does."""
    args = [arg for arg in argv[1:] if arg not in ("--paginate", "--slurp")]
    fields = {key: value for flag, pair in zip(args, args[1:]) if flag in ("-f", "-F") for key, value in [pair.split("=", 1)]}
    path, _, query = args[0].partition("?")
    pr = find(state, fields.get("number", "1"))
    statuses = state.setdefault("statuses", [])
    if (code := early(state, path, argv, query)) is not None:
        return code
    if path == "graphql":
        page = graphql(state, fields, pr)
    elif path == f"repos/{served(state)}/pulls":
        return branch_listing(state, argv, query)
    elif re.fullmatch(r"repos/[^/]+/[^/]+/pulls/\d+/files", path):
        return files(state, argv)
    elif m := re.fullmatch(r"repos/[^/]+/[^/]+/commits/(\w+)/check-runs", path):
        page = check_runs(state, m[1])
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
    commands = {("pr", "create"): create, ("pr", "view"): view, ("pr", "comment"): comment, ("pr", "merge"): merge,
                ("api",): api}
    active = state.get("others", {}).get(target_repo(argv), state)
    if argv[:1] != ["auth"] and (down := active["merge"].get("unreachable") or active["merge"].get("signed_out") and "HTTP 401: Bad credentials"):
        return fail("HTTP 502: Bad Gateway" if down is True else down)
    command = commands.get(tuple(argv[:2])) or commands.get(tuple(argv[:1]))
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
