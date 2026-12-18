"""The controller's own reads of GitHub, as its own identity: what a build session claims is checked against these."""

from datetime import datetime
from pathlib import Path, PurePosixPath
import re
import time
from collections.abc import Mapping, Sequence
from typing import Annotated, Literal, NamedTuple, Self
from urllib.parse import quote

from pydantic import AliasPath, BaseModel, Field, RootModel, TypeAdapter, ValidationError, model_validator

from lattice.domain.scrub import cut, one_line, scrub
from lattice.worker.processes import ProcessError, run_bounded

from .app_token import AppTokenError
from .session import Controller, controller_env

_DEADLINE_MS = 60_000
_OUTPUT_BYTES = 1024 * 1024
EVIDENCE = "evidence/verified"
_SHA = re.compile(r"[0-9a-f]{40}")
_LOGIN = re.compile(r"[A-Za-z0-9-]+(?:\[bot\])?")  # a user's or an App's
_SIGNED_OUT = re.compile(r"gh auth login|HTTP 401")  # gh's words when it has no login or GitHub refuses the one it has
_STATUS_LINE = re.compile(r"HTTP/[0-9.]+ ([0-9]{3})(?: .*)?")
FILES_CAP = 3000  # GitHub stops listing a PR's files here, so a list this long may be cut short
MAX_THREADS = 10
SHIPYARD_BOT = "github-actions"
SHIPYARD_FINDING = "<!-- shipyard-finding:"
SHIPYARD_EVIDENCE = "## Shipyard evidence"
_SHIPYARD_RETIREMENT = ("\n\n✅ **Resolved by the latest completed Shipyard review.**",
                       "\n\n↪️ **Superseded by a newer Shipyard finding.**")
# One trust policy with `trusted_actor` in lattice/ai_skills/scripts/pr-ready: a User counts by association (or as the controller itself,
# when that is a user), a Bot only when it is GitHub Actions or the controller itself as an App (its login with or without `[bot]`, as
# the viewer and a comment's author spell them), a deleted (null) author never.
TRUSTED_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
ACTIONS_BOTS = frozenset({"github-actions", "github-actions[bot]"})
Association = Literal["OWNER", "MEMBER", "COLLABORATOR", "CONTRIBUTOR", "FIRST_TIME_CONTRIBUTOR", "FIRST_TIMER", "MANNEQUIN", "NONE"]
THREADS_QUERY = """query($owner: String!, $repo: String!, $number: Int!, $endCursor: String) {
  repository(owner: $owner, name: $repo) { pullRequest(number: $number) {
    author { login __typename }
    reviewThreads(first: 100, after: $endCursor) {
      pageInfo { hasNextPage endCursor }
      nodes {
        id isResolved path line
        comments(first: 100) { pageInfo { hasNextPage endCursor } nodes { id url authorAssociation author { login __typename } } }
      }
    }
  } }
}"""
THREAD_COMMENTS_QUERY = """query($id: ID!, $endCursor: String) {
  node(id: $id) { ... on PullRequestReviewThread {
    comments(first: 100, after: $endCursor) {
      pageInfo { hasNextPage endCursor }
      nodes { id url authorAssociation author { login __typename } }
    }
  } }
}"""
# Bodies are asked for one trusted comment at a time: a stranger's long replies must not be able to push a read over the output cap.
COMMENT_BODY_QUERY = "query($id: ID!) { node(id: $id) { ... on PullRequestReviewComment { body } } }"


class GithubError(RuntimeError):
    """`gh` failed, timed out, could not run, or answered with something that is not the pull request asked for."""


class SignedOut(GithubError):
    """GitHub refused the controller's login, or the controller has none to offer."""


class Author(BaseModel):
    login: str = Field(min_length=1)
    typename: str = Field("", alias="__typename")  # the actor type: a Bot may share a User's bare login


class Commit(BaseModel):
    oid: str = Field(pattern=r"^[0-9a-f]{40}$")


class PullRequest(BaseModel):
    state: str
    headRefName: str
    headRefOid: str
    baseRefName: str
    author: Author
    isCrossRepository: bool
    mergeCommit: Commit | None


class PublishedPull(PullRequest):
    """The pull request as a publish part reads it: when it last changed (a push to its branch counts), when it merged, what review it still needs, and whether main conflicts with it or it is behind."""
    updatedAt: datetime
    mergedAt: datetime | None
    reviewDecision: str  # `REVIEW_REQUIRED`, `CHANGES_REQUESTED`, `APPROVED`, or "" where no review is asked for
    mergeable: str  # `MERGEABLE`, `CONFLICTING` or `UNKNOWN` (not yet worked out)
    mergeStateStatus: str  # `BEHIND` where the repo requires the branch up to date with main and it is not, `DIRTY` for a conflict, `CLEAN`, `BLOCKED`, ...


def _run(gh_bin: Path, env: dict[str, str], cwd: Path, *args: str) -> str:
    call = " ".join(args[:2] if args[0] == "pr" else args[:1])  # the subcommand words only: never a path, a token or a body
    try:
        result = run_bounded((str(gh_bin), *args), cwd=cwd, env=env, deadline_ms=_DEADLINE_MS, max_output_bytes=_OUTPUT_BYTES)
    except ProcessError as error:
        raise GithubError(f"gh {call} could not run: {error}") from error
    if result.timed_out or result.status != 0:
        error = SignedOut if _SIGNED_OUT.search(result.stderr) else GithubError
        raise error(f"gh {call} failed: {one_line(result.stderr, 300)}")
    return result.stdout


def _gh(controller: Controller, *args: str) -> str:
    try:
        env = controller_env(controller)
    except AppTokenError as error:
        raise SignedOut(f"gh {args[0]} could not run: {error}") from error
    return _run(controller.gh_bin, env, controller.home, *args)


_VIEWER = ("api", "graphql", "-f", "query={ viewer { login } }", "--jq", ".data.viewer.login")


def _viewer(reply: str) -> str:
    if not _LOGIN.fullmatch(reply := reply.strip()):
        raise GithubError("gh api answered with an unexpected shape")
    return reply


def login(gh_bin: Path, env: dict[str, str], cwd: Path) -> str:
    """The GitHub login the `gh` login in `env` is, as GraphQL's `viewer` reports it: `GET /user` is refused to an App's token."""
    return _viewer(_run(gh_bin, env, cwd, *_VIEWER))


def controller_login(controller: Controller) -> str:
    """The controller's own login (see `login`)."""
    return _viewer(_gh(controller, *_VIEWER))


def same_login(author: str, viewer: str) -> bool:
    """Whether a PR's author, as `gh` spells it, is the `viewer` login: `gh` names an App author `app/<slug>` where the viewer is
    `<slug>[bot]`, so a user whose login is the bare slug is never the App."""
    if author.startswith("app/"):
        author = f"{author.removeprefix('app/')}[bot]"
    return author.casefold() == viewer.casefold()


class MergeAnswer(BaseModel):
    message: str = ""


def merge_as(gh_bin: Path, env: dict[str, str], cwd: Path, github: str, number: int, head: str) -> tuple[int | None, str]:
    """Ask GitHub's REST endpoint to squash-merge pinned to `head` as the login in `env`, and give the HTTP status it answered with (None when
    no status line was read: a timeout, a `gh` that failed before any response, output that is not a response) and the `message` of its JSON
    body (empty when there is none). `gh api` exits 1 on an HTTP error and still prints the response, so the exit status decides nothing: the
    caller wants the outcome of an attempt that may be refused, so only a `gh` that could not start is an error here, and a 403 or 429 that
    GitHub's rate limit gave (a `retry-after` header, `x-ratelimit-remaining: 0`, or a message that names a rate limit; the message only ever rules
    a refusal out): that answer says nothing about the login's authority."""
    argv = (str(gh_bin), "api", "-i", "-X", "PUT", f"repos/{github}/pulls/{number}/merge", "-f", f"sha={_sha(head)}", "-f", "merge_method=squash")
    try:
        result = run_bounded(argv, cwd=cwd, env=env, deadline_ms=_DEADLINE_MS, max_output_bytes=_OUTPUT_BYTES)
    except ProcessError as error:
        raise GithubError(f"gh api could not run: {error}") from error
    if result.timed_out:
        return None, ""
    first, _, rest = result.stdout.partition("\n")
    if not (line := _STATUS_LINE.fullmatch(first.rstrip("\r"))) or not 100 <= (status := int(line[1])) <= 599:
        return None, ""
    head_lines, separator, body = rest.replace("\r\n", "\n").partition("\n\n")
    headers = {name.strip().casefold(): value.strip() for name, _, value in (line.partition(":") for line in head_lines.split("\n"))}
    try:
        message = MergeAnswer.model_validate_json(body if separator else "").message
    except ValidationError:
        message = ""
    if status in (403, 429) and ("retry-after" in headers or headers.get("x-ratelimit-remaining") == "0" or "rate limit" in message.casefold()):
        raise GithubError("GitHub rate-limited the merge request: run the drill again later")
    return status, message


class OpenPull(BaseModel):
    number: int


class OpenPulls(RootModel[list[OpenPull]]):
    pass


class CheckOutput(BaseModel):
    title: str | None = None
    summary: str | None = None


class Identified(BaseModel):
    id: int


class CheckRun(BaseModel):
    id: int  # rises with the run's creation: the newer run of a check has the higher id
    name: str
    status: str
    conclusion: str | None = None
    head_sha: str
    details_url: str | None = None
    html_url: str | None = None
    output: CheckOutput | None = None
    app: Identified | None = None
    check_suite: Identified | None = None


def check_head(run: CheckRun) -> str:
    """A check run's name and conclusion; only the name is cut, so a long name never takes the outcome with it."""
    return f"check-run {one_line(run.name, 200)} {run.conclusion or run.status}"


def check_detail(run: CheckRun) -> str:
    """One line of a check run: its name and conclusion, the start of its title and summary, and its URL, scrubbed whole. Title and
    summary are scrubbed before their cuts too, which a token could straddle."""
    parts = [check_head(run)]
    if run.output and run.output.title:
        parts.append(cut(run.output.title.strip(), 200))
    if run.output and run.output.summary:
        parts.append(one_line(run.output.summary, 400))
    if url := run.details_url or run.html_url:
        parts.append(url)
    return scrub(" — ".join(parts))


class Actor(BaseModel):
    login: str


class Status(BaseModel):
    context: str
    state: str
    creator: Actor | None = None
    target_url: str | None = None
    description: str | None = None


class Statuses(RootModel[list[Status]]):
    pass


def _parse[T: BaseModel](model: type[T], reply: str, what: str) -> T:
    try:
        return model.model_validate_json(reply)
    except ValidationError as error:
        raise GithubError(f"gh {what} answered with an unexpected shape") from error


def _sha(value: str) -> str:
    """A commit id is the only thing a head can be on a command line."""
    if not _SHA.fullmatch(value):
        raise GithubError("not a full commit id")
    return value


class MergeablePull(PullRequest):
    mergeable: str  # `MERGEABLE`, `CONFLICTING` or `UNKNOWN` (not yet worked out)


def _pull[Pull: PullRequest](controller: Controller, github: str, number: int, model: type[Pull]) -> Pull:
    fields = ",".join(model.model_fields)
    return _parse(model, _gh(controller, "pr", "view", str(number), "--repo", github, "--json", fields), "pr view")


def pull_request(controller: Controller, github: str, number: int) -> PullRequest:
    return _pull(controller, github, number, PullRequest)


def published_pull(controller: Controller, github: str, number: int) -> PublishedPull:
    return _pull(controller, github, number, PublishedPull)


def mergeable_pull(controller: Controller, github: str, number: int) -> MergeablePull:
    """The PR as `pull_request` reads it, with GitHub's `mergeable` in the same read."""
    return _pull(controller, github, number, MergeablePull)


def workflow_run_commit(controller: Controller, github: str, run_id: int) -> str:
    """The commit a workflow run of `github` is on. The API version is named so the request is the one that was read live."""
    reply = _gh(controller, "api", f"repos/{github}/actions/runs/{run_id}", "-H", "X-GitHub-Api-Version: 2026-03-10", "--jq", ".head_sha")
    return _sha(reply.strip())


class Comparison(NamedTuple):
    status: Literal["ahead", "identical", "behind", "diverged"]  # of `head` against `base`
    merge_base: str  # the newest commit both histories hold

    @property
    def contains(self) -> bool:
        """Whether the head has the base in its history."""
        return self.status in ("ahead", "identical")


def compare(controller: Controller, github: str, base: str, head: str) -> Comparison:
    """GitHub's own compare of `base` with `head`: no git runs in a session's clone. A status that is not one of its four is an error."""
    reply = _gh(controller, "api", f"repos/{github}/compare/{base}...{head}", "--jq",
                 '.status + " " + .merge_base_commit.sha').split()
    if len(reply) != 2 or reply[0] not in ("ahead", "identical", "behind", "diverged"):
        raise GithubError("gh api compare answered with an unexpected shape")
    return Comparison(reply[0], _sha(reply[1]))


def requires_status_checks(controller: Controller, github: str, base: str) -> bool:
    """Whether the active rules for `base` require a status check. The rule can accept a branch that is behind;
    Lattice still checks the head before it merges."""
    reply = _gh(controller, "api", f"repos/{github}/rules/branches/{quote(base, safe='')}", "--jq",
                '.[] | select(.type == "required_status_checks" and (.parameters.required_status_checks | type) == "array"'
                ' and any(.parameters.required_status_checks[]; (.context? | strings | length > 0))) | .ruleset_id')
    return any(line.isdigit() for line in reply.split())


def push_scopes(controller: Controller) -> list[str] | None:
    """The OAuth scopes GitHub reports for the controller's credential in `X-OAuth-Scopes` (the header of any authenticated call; `rate_limit`
    is free), else None: only a classic token carries the header, so a fine-grained or App token's scopes are not readable."""
    head = _gh(controller, "api", "-i", "rate_limit").replace("\r\n", "\n").partition("\n\n")[0]
    headers = {name.strip().casefold(): value for name, _, value in (line.partition(":") for line in head.split("\n")[1:])}
    return None if "x-oauth-scopes" not in headers else [scope.strip() for scope in headers["x-oauth-scopes"].split(",") if scope.strip()]


class BranchPull(BaseModel):
    """A PR as REST lists it: its author's login is `<slug>[bot]` for an App, which no user login can be."""
    number: int
    login: str = Field(validation_alias=AliasPath("user", "login"))
    base: str = Field(validation_alias=AliasPath("base", "ref"))
    repo: str | None = Field(None, validation_alias=AliasPath("head", "repo", "full_name"))
    state: str = "open"
    merged_at: str | None = None
    head: str = Field("", validation_alias=AliasPath("head", "sha"))


def branch_pulls(controller: Controller, github: str, branch: str, state: Literal["open", "all"] = "open") -> list[BranchPull]:
    """Every PR (the open ones, or of any state) from `branch` of this repository: REST's `head=<owner>:<branch>` filter leaves out a fork's
    branch of the same name before paging, so no number of fork PRs can push one of this repository's off the listing."""
    owner = github.split("/", 1)[0]
    reply = _gh(controller, "api", "--paginate", "--slurp",
                f"repos/{github}/pulls?state={state}&head={quote(f'{owner}:{branch}', safe='')}&per_page=100")
    pages = TypeAdapter(list[list[BranchPull]]).validate_json(reply)
    return [pull for page in pages for pull in page if (pull.repo or "").casefold() == github.casefold()]


def create_pull(controller: Controller, github: str, base: str, branch: str, title: str, body: str) -> int:
    """Open a PR from `branch` into `base` as the controller; its number, read from the address `gh` answers with."""
    url = _gh(controller, "pr", "create", "--repo", github, "--base", base, "--head", branch, "--title", title, "--body", body).strip()
    found = re.fullmatch(rf"https://github\.com/{re.escape(github.casefold())}/pull/([0-9]+)", url.casefold())
    if found is None:
        raise GithubError("gh pr create answered with an unexpected address")
    return int(found[1])


def open_pull_requests(controller: Controller, github: str) -> list[int]:
    """The numbers of the open PRs, up to GitHub's first hundred: a hundred is more than a fixture should ever hold."""
    reply = _gh(controller, "pr", "list", "--repo", github, "--state", "open", "--limit", "100", "--json", "number")
    return [pull.number for pull in _parse(OpenPulls, reply, "pr list").root]


def close_pull_request(controller: Controller, github: str, number: int) -> None:
    _gh(controller, "pr", "close", str(number), "--repo", github)


def contains(controller: Controller, github: str, base: str, head: str) -> bool:
    """Whether `head` has `base` in its history."""
    return compare(controller, github, base, head).contains


class BranchConflict(GithubError):
    """The base branch cannot be merged into the PR's branch."""


def update_branch(controller: Controller, github: str, number: int) -> None:
    """Merge the base branch into the PR's branch as the controller, a merge commit (never a rebase, never a force-push)."""
    try:
        _gh(controller, "pr", "update-branch", str(number), "--repo", github)
    except GithubError as error:
        if "conflict" in str(error).casefold():
            raise BranchConflict(str(error)) from error
        raise


class CheckRuns(BaseModel):
    check_runs: list[CheckRun]


class CheckRunPages(RootModel[list[CheckRuns]]):
    pass


class PullNumber(BaseModel):
    number: int


class HeadWorkflow(BaseModel):
    """A workflow run of one head, as `actions/runs?head_sha=` lists it: what a check run of its check suite belongs to."""
    check_suite_id: int
    workflow_id: int
    event: str
    head_branch: str | None
    pull_requests: list[PullNumber]  # GitHub lists the open PRs whose head sha or branch matches, not only those that triggered the run


class HeadWorkflows(BaseModel):
    workflow_runs: list[HeadWorkflow]


class HeadWorkflowPages(RootModel[list[HeadWorkflows]]):
    pass


def _quiet(run: CheckRun) -> bool:
    return run.status == "completed" and run.conclusion in ("skipped", "neutral")


def newest_checks(runs: Sequence[CheckRun], workflows: Sequence[HeadWorkflow]) -> list[CheckRun]:
    """The runs that count. Runs of one app, name, workflow, event, head branch and pull request are one check (the workflow, branch and pull request are those of
    the run's check suite; a run with no workflow run, another app's, or a workflow run with no head branch, or listing no pull request or several, is
    never grouped and always counts; a second PR from the same branch, closed after its review, cannot be told apart). A
    finished run is dropped when a newer run (higher id) of its check, in another check suite, was not skipped or neutral; nothing
    else is dropped. One rule with `newest_checks` in lattice/ai_skills/scripts/pr-ready."""
    suites = {flow.check_suite_id: flow for flow in workflows}
    keyed = []
    for run in runs:
        flow = suites.get(run.check_suite.id) if run.check_suite else None
        if flow is None or flow.head_branch is None or len(flow.pull_requests) != 1 or run.app is None:
            keyed.append((run, None))
        else:
            keyed.append((run, (run.app.id, run.name, flow.workflow_id, flow.event, flow.head_branch, flow.pull_requests[0].number)))
    return [run for run, key in keyed if key is None or run.status != "completed" or not any(
        other_key == key and other.id > run.id and other.check_suite != run.check_suite and not _quiet(other) for other, other_key in keyed)]


def check_runs(controller: Controller, github: str, head: str) -> list[CheckRun]:
    """Every check run at `head` that stands for its check (see `newest_checks`), all pages of both reads."""
    runs = _parse(CheckRunPages, _gh(controller, "api", "--paginate", "--slurp",
                                     f"repos/{github}/commits/{_sha(head)}/check-runs?filter=latest&per_page=100"), "api check-runs")
    flows = _parse(HeadWorkflowPages, _gh(controller, "api", "--paginate", "--slurp",
                                          f"repos/{github}/actions/runs?head_sha={_sha(head)}&per_page=100"), "api actions/runs")
    return newest_checks([run for page in runs.root for run in page.check_runs], [flow for page in flows.root for flow in page.workflow_runs])


class WorkflowRun(BaseModel):
    id: int
    status: str
    conclusion: str | None
    html_url: str
    run_attempt: int


class WorkflowRuns(BaseModel):
    workflow_runs: list[WorkflowRun]


class Job(BaseModel):
    name: str
    conclusion: str | None


class JobPage(BaseModel):
    jobs: list[Job]


class JobPages(RootModel[list[JobPage]]):
    pass


class RunFailed(NamedTuple):
    """A finished run that is not green, at this address; `rerunnable` when it is a first attempt that failed or timed out."""
    url: str
    id: int = 0
    rerunnable: bool = False


RERUN_SHOWN_SECONDS = 600  # how long GitHub may take to show a re-run it was asked for


def rerun_once(controller: Controller, github: str, failed: RunFailed) -> bool:
    """Whether main's red run is being re-run: a rerunnable run has its failed jobs re-run, once whoever reads it and however soon
    GitHub shows the new attempt (a marker per run under the controller's home), so a flaky test does not hold main red until a person
    re-runs it. False for a run that is not rerunnable: it is red for good; and for one asked for more than RERUN_SHOWN_SECONDS ago that
    GitHub still shows as its first attempt (the ask was lost, or a crash came between the marker and the ask), so it is never waited
    on quietly for ever."""
    if not failed.rerunnable:
        return False
    marker = controller.home / "main-reruns" / str(failed.id)
    marker.parent.mkdir(exist_ok=True)
    try:
        marker.touch(exist_ok=False)
    except FileExistsError:
        return time.time() - marker.stat().st_mtime < RERUN_SHOWN_SECONDS
    try:
        _gh(controller, "api", f"repos/{github}/actions/runs/{failed.id}/rerun-failed-jobs", "-X", "POST")
    except GithubError:
        marker.unlink()
        raise
    return True


def main_green(controller: Controller, github: str, base_branch: str, workflow: str, job: str) -> str | RunFailed | None:
    """`main_run` for the base branch's head, as GitHub has it."""
    head = _gh(controller, "api", f"repos/{github}/commits/{quote(base_branch, safe='')}", "--jq", ".sha").strip()
    return main_run(controller, github, base_branch, workflow, job, head)


def main_run(controller: Controller, github: str, base_branch: str, workflow: str, job: str, head: str) -> str | RunFailed | None:
    """The address of `head`'s finished green push run of `workflow` on the base branch whose one job named `job` is green; `RunFailed`
    when that run finished and is not green (a failed or cancelled run, or a green one without exactly one green `job`); else None
    (no run yet, or still going). The newest such run only, so a rerun that is still going is not yet, and a run of another branch,
    event or sha is not read."""
    query = f"head_sha={_sha(head)}&event=push&branch={quote(base_branch, safe='')}&per_page=1"
    reply = _gh(controller, "api", f"repos/{github}/actions/workflows/{PurePosixPath(workflow).name}/runs?{query}")
    runs = _parse(WorkflowRuns, reply, "api workflow runs").workflow_runs
    if not runs or runs[0].status != "completed":
        return None
    failed = RunFailed(runs[0].html_url, runs[0].id, runs[0].run_attempt == 1 and runs[0].conclusion in ("failure", "timed_out"))
    if runs[0].conclusion != "success":
        return failed
    pages = _gh(controller, "api", f"repos/{github}/actions/runs/{runs[0].id}/jobs?per_page=100", "--paginate", "--slurp")
    named = [found for page in _parse(JobPages, pages, "api workflow jobs").root for found in page.jobs if found.name == job]
    return runs[0].html_url if len(named) == 1 and named[0].conclusion == "success" else failed._replace(rerunnable=False)


def has_file(controller: Controller, github: str, ref: str, path: str) -> bool:
    """Whether the file `path` exists in the tree of `ref` (`heads/<branch>` or a commit). GitHub also answers 404 for a repository or
    a ref it will not show, so absence counts only once a read has resolved `ref` to a commit: that read, and any failure but a
    404 of the file itself, raises."""
    return file_at(controller, github, commit_sha(controller, github, ref), path)


def commit_sha(controller: Controller, github: str, ref: str) -> str:
    """The commit `ref` (`heads/<branch>` or a commit) resolves to; a repository or ref GitHub will not show raises."""
    return _sha(_gh(controller, "api", f"repos/{github}/commits/{quote(ref, safe='/')}", "--jq", ".sha").strip())


def file_at(controller: Controller, github: str, sha: str, path: str) -> bool:
    """Whether the file `path` exists at commit `sha`: a 404 is the absence, any other failure raises. Only a caller that has already
    read the repository (see `has_file`) may take a 404 for the commit's own."""
    try:
        return _gh(controller, "api", f"repos/{github}/contents/{quote(path)}?ref={_sha(sha)}", "--jq", ".type").strip() == "file"
    except GithubError as error:
        if "HTTP 404" in str(error):
            return False
        raise


_WORKFLOW_NAME = re.compile(r"[\w.-]+\.ya?ml")


def _workflow_names(controller: Controller, github: str, ref: str) -> list[str]:
    """The workflow files at `ref` (a branch or a commit); none when it has no workflows folder (a 404, as `file_at` takes it)."""
    try:
        names = _gh(controller, "api", f"repos/{github}/contents/.github/workflows?ref={quote(ref, safe='')}", "--jq",
                    '.[] | select(.type == "file") | .name').split()
    except GithubError as error:
        if "HTTP 404" in str(error):
            return []
        raise
    return [name for name in names if _WORKFLOW_NAME.fullmatch(name)]


def workflow_texts(controller: Controller, github: str, base_branch: str) -> list[str]:
    """The text of each workflow file on the base branch; none when it has no workflows folder."""
    ref = quote(base_branch, safe="")
    return [_gh(controller, "api", "-H", "Accept: application/vnd.github.raw", f"repos/{github}/contents/.github/workflows/{name}?ref={ref}")
            for name in _workflow_names(controller, github, base_branch)]


def has_workflows(controller: Controller, github: str, commit: str) -> bool:
    """Whether the tree at `commit` holds a workflow file, so that GitHub runs checks on a pull request that has it."""
    return bool(_workflow_names(controller, github, _sha(commit)))


def default_branch(controller: Controller, github: str) -> str:
    """The branch GitHub merges a pull request into by default."""
    return _gh(controller, "api", f"repos/{github}", "--jq", ".default_branch").strip()


def runner_count(controller: Controller, github: str) -> int | None:
    """How many self-hosted runners the repo has registered, None when GitHub will not say (a token without admin on the repo)."""
    try:
        reply = _gh(controller, "api", f"repos/{github}/actions/runners", "--jq", ".total_count").strip()
    except GithubError:
        return None
    return int(reply) if reply.isdigit() else None


Mode = Literal["ci", "first", "none", "removed"]


def why_closed(controller: Controller, github: str) -> str | None:
    """Why GitHub would let no change of this login land in the repository, or none. What GitHub leaves out of its answer closes nothing."""
    try:
        reply = _gh(controller, "api", f"repos/{github}", "--jq", "[.archived, .permissions.push, .allow_squash_merge] | map(tostring) | join(\" \")")
    except GithubError as error:
        if "HTTP 404" in str(error):
            return "this GitHub login cannot see it"
        raise
    if len(said := reply.split()) != 3:
        raise GithubError("gh api repository answered with an unexpected shape")
    archived, push, squash = said
    if archived == "true":
        return "it is archived on GitHub"
    if push == "false" and controller.app is None:  # a user's permission: GitHub answers an App false whatever it may do
        return "this GitHub login cannot push to it"
    return "it allows no squash merge on GitHub" if squash == "false" else None


def declared_mode(controller: Controller, github: str, base_branch: str, workflow: str, number: int, head: str) -> Mode:
    """Which gates PR `number` at `head` meets, read from the base branch's own tree (never the PR's, so a PR cannot pick a weaker
    gate): the base holds the main `workflow`, so CI is declared (the PR is "removed" only when it deletes the file: a branch cut
    before the base had CI lacks it and deletes nothing); the PR adds it, the first CI; or none is declared, as when no `workflow` is named. A tree
    that cannot be read raises GithubError: never "none". Merge and verify both follow this one reading."""
    if not workflow:
        return "none"
    base = has_file(controller, github, f"heads/{base_branch}", workflow)
    held = file_at(controller, github, head, workflow)  # the base read above proved the repository visible; a head it lacks is the PR checks' to refuse
    if not base:
        return "first" if held else "none"
    if held:
        return "ci"
    files = changed_files(controller, github, number)
    return "removed" if workflow.casefold() in (name.casefold() for name in files) else "ci"


def squash_allowed(controller: Controller, github: str) -> bool:
    return _gh(controller, "api", f"repos/{github}", "--jq", ".allow_squash_merge").strip() == "true"


def evidence_status(controller: Controller, github: str, head: str) -> Status | None:
    """The newest evidence status of `head` that the controller made: another creator's is ignored, as in `pr-ready`."""
    me = controller_login(controller)
    statuses = _parse(Statuses, _gh(controller, "api", f"repos/{github}/commits/{_sha(head)}/statuses?per_page=100"), "api statuses")
    return next((status for status in statuses.root if status.context == EVIDENCE and status.creator is not None and status.creator.login == me), None)


class IssueComment(BaseModel):
    issue_url: str
    body: str
    created_at: datetime
    user: Actor | None = None


def commit_date(controller: Controller, github: str, head: str) -> datetime:
    """The commit date of `head`, which `pr-ready` compares a verdict comment's age with."""
    reply = _gh(controller, "api", f"repos/{github}/commits/{_sha(head)}", "--jq", ".commit.committer.date").strip()
    try:
        return datetime.fromisoformat(reply)
    except ValueError as error:
        raise GithubError("gh api commit answered with an unexpected date") from error


def evidenced(controller: Controller, github: str, number: int, head: str, description: str) -> bool:
    """Whether `pr-ready` would accept the evidence of `head`: the newest evidence status is a success made by the controller and
    links a comment of the controller's on this PR, newer than the head commit, that holds the verdict line for `head`. The status
    description names the verification it binds, so one from another assignment is no evidence."""
    status = evidence_status(controller, github, head)
    me = controller_login(controller)
    if status is None or status.state != "success" or status.description != description:
        return False
    link = re.fullmatch(rf"https://github\.com/{re.escape(github)}/pull/{number}#issuecomment-([0-9]+)", status.target_url or "", re.IGNORECASE)
    if link is None:
        return False
    try:
        found = _parse(IssueComment, _gh(controller, "api", f"repos/{github}/issues/comments/{link[1]}"), "api comment")
    except GithubError:  # as `pr-ready`: a comment GitHub will not serve is no verdict
        return False
    verdict = re.search(rf"(?:^|\n)verdict: verified @ {head}[ \t\r]*(?:\n|$)", found.body)
    return (found.user is not None and found.user.login == me and found.issue_url.endswith(f"/issues/{number}") and verdict is not None
            and found.created_at > commit_date(controller, github, head))


def _cell(value: object) -> str:
    """One printable line (a control character in a `gh` argument stops the process), cut, and a code span: GitHub shows it literally, so no `@name` or `#123` in it notifies or links anyone."""
    text = " ".join("".join(char if char.isprintable() else " " for char in str(value)).split())[:200].replace("`", "'").replace("|", "\\|")
    return f"`{text}`"


def evidence_comment(head: str, rows: Sequence[Mapping], mode: str) -> str:
    """The verifier's rows are quoted as data, each on its own table line: none can be, or end, the verdict line, which is the
    controller's own and last. A repo that names no gate, or has no CI, is told no gate check was read."""
    table = [f"| {_cell(row.get('criterion'))} | {_cell(row.get('check'))} | {_cell(row.get('result'))} |" for row in rows[:30]]
    lead = "Independent verify. The rows are the verifier's own words, quoted as data."
    if mode == "none":
        lead += " No gate check was read: this merge rests on the verifier's evidence and on the checks GitHub ran on the pull request, if any."
    return "\n".join([lead, "", "| criterion | check | result |", "|---|---|---|", *table, "", f"verdict: verified @ {head}"])


def evidence_description(assignment: int | None) -> str:
    """The evidence status's description, which binds it to the verification's assignment: a redirect binds a fresh one, so the
    evidence of a verification before it is published again, never reused."""
    return "verified by an independent session" + (f" for assignment {assignment}" if assignment is not None else "")


class PullComment(BaseModel):
    body: str
    url: str
    author: Actor | None


class PullComments(BaseModel):
    comments: list[PullComment]


def verdict_comment(controller: Controller, github: str, number: int, head: str) -> str | None:
    """The address of the controller's own comment on the PR that holds the verdict line for `head`, so a restart after the comment and before
    its status posts the status and no second comment."""
    me = controller_login(controller)
    found = _parse(PullComments, _gh(controller, "pr", "view", str(number), "--repo", github, "--json", "comments"), "pr view").comments
    verdict = re.compile(rf"(?:^|\n)verdict: verified @ {head}[ \t\r]*(?:\n|$)")
    return next((one.url for one in reversed(found) if one.author is not None and one.author.login == me and verdict.search(one.body)), None)


def post_comment(controller: Controller, github: str, number: int, body: str) -> str:
    """Comment on the PR; the comment's address, which only a PR comment of this repository can be."""
    url = _gh(controller, "pr", "comment", str(number), "--repo", github, "--body", body).strip()
    # GitHub names a repository in its own casing, which a profile's need not match.
    if not re.fullmatch(rf"https://github\.com/{re.escape(github.casefold())}/pull/{number}#issuecomment-[0-9]+", url.casefold()):
        raise GithubError("gh pr comment answered with an unexpected address")
    return url


def post_status(controller: Controller, github: str, head: str, target_url: str, description: str) -> None:
    _gh(controller, "api", f"repos/{github}/statuses/{_sha(head)}", "-f", "state=success", "-f", f"context={EVIDENCE}",
        "-f", f"description={description}", "-f", f"target_url={target_url}")


def merge(controller: Controller, github: str, number: int, head: str, *, bypass: bool = False) -> None:
    """Squash-merge, which GitHub refuses unless the PR's head is still `head`. `bypass` asks for it as an explicit bypass (`--admin`), for an App
    under the restrict-updates ruleset, where every PR reads BLOCKED and a plain `gh pr merge` refuses client side; the gate's required checks
    have no bypass actor, so GitHub still refuses a red head. Without it the owner's own branch rules hold, a required review among them."""
    _gh(controller, "pr", "merge", str(number), "--repo", github, "--squash", *(("--admin",) if bypass else ()), "--match-head-commit", _sha(head))


_FILE_NAMES = TypeAdapter(tuple[str, str | None])


def changed_files(controller: Controller, github: str, number: int) -> list[str]:
    """Every path the PR changes, a rename counted by both names; a list that may be incomplete is an error, never a short list.
    GitHub's reply carries a patch per file, so only the names are asked for: one `[name, previous name or null]` line each."""
    reply = _gh(controller, "api", f"repos/{github}/pulls/{number}/files?per_page=100", "--paginate",
                "--jq", ".[] | [.filename, .previous_filename] | @json")
    lines = [line for line in reply.split("\n") if line]  # not splitlines(): @json leaves U+2028 and U+0085 in a name
    if not lines:
        raise GithubError("gh api files lists no files, but a PR changes at least one")
    if len(lines) >= FILES_CAP:
        raise GithubError(f"gh api files lists {FILES_CAP} or more files, so the list may be incomplete")
    try:
        return [name for line in lines for name in _FILE_NAMES.validate_json(line, strict=True) if name is not None]
    except ValidationError as error:
        raise GithubError("gh api files answered with an unexpected shape") from error


class Comment(BaseModel):
    """A thread comment as its trust is judged, without its body: a response without these is not whole, so it is an error."""
    id: str
    url: str | None
    association: Association = Field(alias="authorAssociation")
    author: Author | None  # null for an account that was deleted

    @model_validator(mode="after")
    def _typed_author(self) -> Self:
        if self.author is not None and "typename" not in self.author.model_fields_set:
            raise ValueError("the comment's author has no __typename")
        return self


class Page(BaseModel):
    hasNextPage: bool
    endCursor: str | None


class Comments(BaseModel):
    page: Page = Field(validation_alias="pageInfo")
    comments: list[Comment] = Field(validation_alias="nodes")


class Thread(BaseModel):
    id: str
    isResolved: bool
    path: str | None
    line: int | None
    thread_comments: Comments = Field(validation_alias="comments")


class ThreadPage(BaseModel):
    author: Author = Field(validation_alias=AliasPath("data", "repository", "pullRequest", "author"))
    more: Page = Field(validation_alias=AliasPath("data", "repository", "pullRequest", "reviewThreads", "pageInfo"))
    threads: list[Thread] = Field(validation_alias=AliasPath("data", "repository", "pullRequest", "reviewThreads", "nodes"))


class ThreadPages(RootModel[Annotated[list[ThreadPage], Field(min_length=1)]]):
    pass


class Body(BaseModel):
    body: str = Field(validation_alias=AliasPath("data", "node", "body"))


class CommentsPage(BaseModel):
    comments: Comments = Field(validation_alias=AliasPath("data", "node", "comments"))


class CommentsPages(RootModel[Annotated[list[CommentsPage], Field(min_length=1)]]):
    pass


def _bot(comment: Comment) -> bool:
    return comment.author is not None and comment.author.typename == "Bot"


class Trust(NamedTuple):
    bots: frozenset[str]  # the Bot logins whose comments count
    user: str | None  # the controller's own login when it is a user, whose comments count whatever its association


def trust(controller: Controller) -> Trust:
    """GitHub Actions, and the controller itself: as an App (`<slug>[bot]` from the viewer) both spellings of a Bot, the bare slug being how
    a comment's author names it; as a user, only that exact User, so an App of the same slug is a stranger's."""
    me = controller_login(controller)
    if me.endswith("[bot]"):
        return Trust(ACTIONS_BOTS | {me.removesuffix("[bot]"), me}, None)
    return Trust(ACTIONS_BOTS, me)


def _trusted(comment: Comment, trusted: Trust) -> bool:
    """Only the repo's owner, members and collaborators, or a trusted actor, count; a deleted author never."""
    if comment.author is None:
        return False
    if _bot(comment):
        return comment.author.login in trusted.bots
    return comment.association in TRUSTED_ASSOCIATIONS or (comment.author.typename == "User" and comment.author.login == trusted.user)


def _by_author(comment: Comment, author: Author) -> bool:
    """The PR's author is the same login and the same actor type: a Bot may share a User's bare login."""
    return comment.author is not None and comment.author.login == author.login and comment.author.typename == author.typename


def _bot_discussion(comments: Sequence[Comment], author: Author) -> bool:
    """Cleanup requires a complete discussion between bots and the PR author, started by a bot."""
    return _bot(comments[0]) and all(_bot(comment) or _by_author(comment, author) for comment in comments)


def _login(comment: Comment) -> str | None:
    return comment.author.login if comment.author else None


def _shipyard_finding(opening: Comment, body: str) -> bool:
    return _bot(opening) and _login(opening) == SHIPYARD_BOT and body.startswith(SHIPYARD_FINDING)


def _body(controller: Controller, comment: Comment) -> str:
    return _parse(Body, _gh(controller, "api", "graphql", "-f", f"query={COMMENT_BODY_QUERY}", "-f", f"id={comment.id}"), "api graphql comment").body


def _thread_comments(controller: Controller, thread: Thread) -> list[Comment]:
    """Every comment of the thread: the rest of a long one is read page by page, and a set that may be short is an error."""
    first = thread.thread_comments
    if not first.comments:
        raise GithubError("gh api graphql thread has no comments")
    comments = list(first.comments)
    if not first.page.hasNextPage:
        return comments
    if not first.page.endCursor:
        raise GithubError("gh api graphql thread comments lack the cursor of their next page")
    reply = _gh(controller, "api", "graphql", "--paginate", "--slurp", "-f", f"query={THREAD_COMMENTS_QUERY}", "-f", f"id={thread.id}",
                "-f", f"endCursor={first.page.endCursor}")
    pages = _parse(CommentsPages, reply, "api graphql thread comments").root
    if pages[-1].comments.page.hasNextPage:
        raise GithubError("gh api graphql thread comments are incomplete")
    return comments + [comment for page in pages for comment in page.comments.comments]


def _counted(comments: Sequence[Comment], author: Author, trusted: Trust) -> bool:
    """As `pr-ready`: the opener is trusted, or any trusted comment is not the PR author's."""
    return _trusted(comments[0], trusted) or any(_trusted(comment, trusted) and not _by_author(comment, author) for comment in comments)


def _handled(comments: Sequence[Comment], author: Author, trusted: Trust) -> bool:
    """As `pr-ready`: the PR's author has the last word, among trusted comments and their own, in a thread another login opened."""
    last = [comment for comment in comments if _trusted(comment, trusted) or _by_author(comment, author)][-1]
    return not _by_author(comments[0], author) and _by_author(last, author)


def open_threads(controller: Controller, github: str, number: int) -> list[dict[str, object]]:
    """Up to MAX_THREADS unresolved review threads still waiting for the PR's author, counted as `pr-ready` counts them: the opener is
    trusted (owner, member, collaborator, GitHub Actions or the controller itself), or a trusted comment other than the PR author's
    is anywhere in the thread, whoever opened it. Each comes with its first counted comment's URL and cut text: an untrusted opener's
    text never reaches the builder, only the trusted comments' do. The `bot` field says whether generic note cleanup may apply.
    A read that is not whole, comments included, is an error."""
    owner, repo = github.split("/")
    reply = _gh(controller, "api", "graphql", "--paginate", "--slurp", "-f", f"query={THREADS_QUERY}", "-f", f"owner={owner}",
                "-f", f"repo={repo}", "-F", f"number={number}")
    pages = _parse(ThreadPages, reply, "api graphql threads").root
    if pages[-1].more.hasNextPage:
        raise GithubError("gh api graphql threads are incomplete")
    author = pages[0].author
    trusted = trust(controller)
    shown: list[dict[str, object]] = []
    for thread in (thread for page in pages for thread in page.threads if not thread.isResolved):
        comments = _thread_comments(controller, thread)
        if not _counted(comments, author, trusted) or _handled(comments, author, trusted):
            continue
        if len(shown) == MAX_THREADS:
            break
        opening = comments[0]
        opened = _trusted(opening, trusted)
        # Newest first when an outsider opened it, so the latest trusted objection survives the cut.
        heard = [opening] if opened else [comment for comment in reversed(comments) if _trusted(comment, trusted) and not _by_author(comment, author)]
        bodies = [_body(controller, comment) for comment in heard]
        shipyard = opened and _shipyard_finding(opening, bodies[0])  # GitHub Actions is trusted, so a Shipyard opener is always heard
        bot_discussion = opened and _bot_discussion(comments, author)
        shown.append({"id": thread.id, "path": thread.path and one_line(thread.path, 200), "line": thread.line,
                      "body": one_line("\n".join(bodies), 500), "url": heard[0].url,
                      "bot": bot_discussion and not shipyard, "shipyard": shipyard,
                      "retired": bot_discussion and shipyard and bodies[0].rstrip("\r\n").endswith(_SHIPYARD_RETIREMENT)})
    return shown


REPLY_THREAD = """mutation($id: ID!, $body: String!) {
  addPullRequestReviewThreadReply(input: {pullRequestReviewThreadId: $id, body: $body}) { comment { id url } }
}"""
RESOLVE_THREAD = "mutation($id: ID!) { resolveReviewThread(input: {threadId: $id}) { thread { id } } }"


def resolve_thread(controller: Controller, thread_id: str) -> None:
    """Resolve the review thread as the controller's own login."""
    _gh(controller, "api", "graphql", "-f", f"query={RESOLVE_THREAD}", "-f", f"id={thread_id}")


class Reply(BaseModel):
    url: str


class Replied(BaseModel):
    data: dict[str, dict[str, Reply]]


def reply_thread(controller: Controller, thread_id: str, reply: str) -> str:
    """Reply on the review thread as the controller's own login; the reply's address."""
    answer = _gh(controller, "api", "graphql", "-f", f"query={REPLY_THREAD}", "-f", f"id={thread_id}", "-f", f"body={reply}")
    return _parse(Replied, answer, "api graphql").data["addPullRequestReviewThreadReply"]["comment"].url


class Described(BaseModel):
    body: str


def link_evidence(controller: Controller, github: str, number: int, urls: list[str]) -> bool:
    """Append each address not yet in the PR's description under its Shipyard evidence heading, as the controller; whether it edited."""
    body = _parse(Described, _gh(controller, "pr", "view", str(number), "--repo", github, "--json", "body"), "pr view").body
    missing = [url for url in urls if url not in body]
    if not missing:
        return False
    if SHIPYARD_EVIDENCE not in body:
        body = f"{body}\n\n{SHIPYARD_EVIDENCE}"
    _gh(controller, "pr", "edit", str(number), "--repo", github, "--body", "\n".join([body, *missing]))
    return True


class Titled(Described):
    title: str


def retext_pull(controller: Controller, github: str, number: int, title: str, body: str) -> None:
    """Give the PR this title and description as the controller, keeping the links under its Shipyard evidence heading; no edit (which
    would run CI again) when both already read so. `body` holds no such heading of its own (see `pull_text`)."""
    current = _parse(Titled, _gh(controller, "pr", "view", str(number), "--repo", github, "--json", "title,body"), "pr view")
    start = current.body.rfind(SHIPYARD_EVIDENCE)
    text = f"{body}\n\n{current.body[start:]}" if start >= 0 else body
    if (title, text) != (current.title, current.body):
        _gh(controller, "pr", "edit", str(number), "--repo", github, "--title", title, "--body", text)


def close_threads(controller: Controller, github: str, ids: list[str], body: str | None) -> None:
    """Resolve each review thread, then add an optional reply; the first call that fails stops the rest. Resolving comes first,
    so a failed resolve leaves no reply for a retry to repeat."""
    for thread_id in ids:
        resolve_thread(controller, thread_id)
        if body is not None:
            reply_thread(controller, thread_id, body)
