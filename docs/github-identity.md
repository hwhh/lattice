# GitHub identity and the restrict-updates ruleset

How Lattice merges as a GitHub App behind a "restrict updates" ruleset, and what GitHub does about it. Each answer below was observed on a throwaway private repo, not taken from the docs.

## Setting up the App identity

- **Create a GitHub App** installed only on your own account or organisation, with these repository permissions. Write: contents, pull requests, issues, statuses, actions. Read: checks, metadata. No `workflows` and no `administration` permission; webhook off.
- **Keep the private key outside every repo,** mode 0600, and never print it. Name the App in `host.json`'s `githubApp` block (`appId`, `installationId`, `login`; see `docs/python-mvp.md`) and put the key at `app.pem` in `controllerGithubConfigDir`.
- **Two rulesets on the default branch:**
  - **the gate ruleset**: pull request required (0 approvals), no force push, no deletion, and your required checks. Pin the gate check to GitHub Actions (integration 15368). Leave `evidence/verified` with **no pinned integration**: the controller posts it as a commit status, which `pr-ready` accepts only when no integration is pinned, and it checks the status's creator and the linked verdict itself. **No bypass actors.**
  - **`restrict-updates`**: `update`, `non_fast_forward` and `deletion` rules. The only bypass actor is the App, in `pull_request` mode, so it can merge a pull request but cannot push to the branch directly.

## What GitHub does

| Who and what | Result | GitHub's words |
|---|---|---|
| The repo admin, not a bypass actor, merges a green PR with `--admin` | refused | `Cannot update this protected ref. (mergePullRequest)`. An admin outranks a write collaborator, so a write collaborator is refused too |
| The App merges a red PR with `--admin` | refused | `Required status check "<name>" is failing. (mergePullRequest)` |
| The App merges a green PR with `--admin` | merged | `merged_by` is the App's bot login |
| The App pushes a commit straight to the default branch | refused | `GH013: Repository rule violations found`: `Changes must be made through a pull request.` |
| The App pushes a branch that changes a workflow file | refused | ``refusing to allow a GitHub App to create or update workflow `<file>` without `workflows` permission`` |
| The App updates a PR branch that is behind the default branch (`PUT …/pulls/<n>/update-branch`) | allowed | the update commit is authored by the App's bot login and committed by `web-flow`; this holds when the incoming diff changes a workflow file too |
| The App squash-merges an owner-pushed workflow PR with `--admin` | allowed | |

So nobody can merge a red PR: the gate ruleset has no bypass, so the App's bypass reaches only `restrict-updates`. Nobody but the App can merge at all. The App cannot push to the default branch or write a workflow file. A workflow change still needs the owner to push it, but the App can then update its branch and merge it.

## The catch: every PR reads `BLOCKED`

Under `restrict-updates` GitHub reports `mergeStateStatus: BLOCKED` for every viewer, the App included, even on a green PR; with the ruleset disabled the same PR reads `CLEAN`. `viewerCanMergeAsAdmin` reads `false` for the App, even though its `--admin` merge succeeds. A plain `gh pr merge` refuses on gh's own side (`the base branch policy prohibits the merge`). A bypass actor must ask for the bypass explicitly: `gh pr merge --admin --match-head-commit <sha>` (GraphQL `mergePullRequest`) or the REST merge with `sha`.

What the controller does with these answers:

- **The merge call.** `lattice/runner/github.py` `merge()` runs `gh pr merge --admin --squash --match-head-commit <sha>` when the controller is the App, and the plain call otherwise. `--admin` is only for the App's merge: the agent rules forbid it for every session, and no session holds the App's credentials. The bypass reaches only `restrict-updates` and never the gate, so `pr-ready` exit 0 and the independent verifier's sign-off stay required before it.
- **Readiness.** `pr-ready` clears `BLOCKED` only when every active rule on the base branch is accounted for: `non_fast_forward`, `deletion` and `update`; `pull_request` with 0 required approvals and no code-owner review; `required_status_checks` that are not strict, each check green at the head from the integration it is pinned to (a check with no integration needs a successful status of that name); and the branch read (`GET branches/{b}`, which needs only contents access, not the administration permission the App lacks) says `protection.enabled` is exactly `false`. It also needs an active `update` rule, every `pull_request` field it knows of set to its no-op value (no last-push approval, no thread resolution), and a non-empty check list. Any other rule type or field value, a failed or malformed read of either, a missing field or `protection.enabled: true` leaves it `merge-state-blocked`, which waits. A controller that is not the App merges without `--admin`, which GitHub refuses under `restrict-updates`, a `retry`.
- **The backstop.** The gate ruleset with no bypass still stops a red or incomplete merge on GitHub's side, but Lattice counts a refused merge as a GitHub infra failure and retries (`lattice/stages/results.py` `github_failed`), so readiness does not lean on it.

## How the App logs in

- **Spellings.** GraphQL `viewer.login` and REST `merged_by.login` are `<app-slug>[bot]`; an update-branch commit has that author and committer `web-flow`. `gh api user` fails with `Resource not accessible by integration (HTTP 403)`, so code must not ask "who am I" through REST `/user`. `lattice/runner/github.py` `login()` therefore asks GraphQL `viewer { login }`, and the login patterns there and in `lattice/eval/safe.py` accept a trailing `[bot]`.
- **Token.** The worker, and every controller `gh` or `git` call after it, signs a JWT (RS256, `iss` = the App id, valid 9 minutes) with the key and posts it to `/app/installations/<installation id>/access_tokens`. The installation token lasts one hour and is minted again once less than 15 minutes of it remain (`lattice/runner/app_token.py`). The key is `app.pem` in `controllerGithubConfigDir`: a regular file (a symlink is refused) of mode 0600 owned by the worker's user, checked at every call; an encrypted, EC or malformed key is refused naming `app.pem`. A token's permissions are fixed when it is minted, so the park for a missing `workflow-push` probes with a token of its own; one that carries `workflows: write` replaces the cached login (under the same lock, in the same directory), so the push that follows runs on it. The token is written to `state/controller-home/app-gh/<installationId>/` under the root, never to `controllerGithubConfigDir`, so a login the owner left there is untouched. Each token is kept only for the App block, key and `hosts.yml` it was minted for, and a lock file there makes concurrent refreshes mint once. A refresh that fails after start is an infra failure of the call that asked for it (the worker retries, then pauses `infra-streak`).
- **gh and git.** The token goes into `hosts.yml` in a scratch `GH_CONFIG_DIR` (mode 0600) as `oauth_token` with `user: <app-slug>[bot]`. With that directory set, `gh api installation/repositories` lists the installed repos, and `git` authenticates through `credential.helper=!gh auth git-credential`.

## The `restrict-updates` ruleset

Create it with `gh api -X POST repos/<owner>/<repo>/rulesets --input -`:

```json
{
  "name": "restrict-updates",
  "target": "branch",
  "enforcement": "active",
  "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
  "rules": [{"type": "update"}, {"type": "non_fast_forward"}, {"type": "deletion"}],
  "bypass_actors": [{"actor_id": <app id>, "actor_type": "Integration", "bypass_mode": "pull_request"}]
}
```

Turn it on only once a controller that merges as the App under `BLOCKED` is live and has merged a green fixture PR and been refused a red one, and a boundary record (see `docs/python-mvp.md`, `gate safe`) shows GitHub refusing a red fixture PR's merge; before that, `restrict-updates` would stop every merge. Save the gate ruleset's definition first and read each ruleset back by id after every change. Then create `restrict-updates`, and only then remove any owner bypass from the gate ruleset.

**Rollback** (each step read back by id):

1. Put the saved gate definition back: `gh api -X PUT repos/<repo>/rulesets/<gate id> --input <saved.json>`, sending only `name`, `target`, `enforcement`, `conditions`, `rules` and `bypass_actors`.
2. Turn off `restrict-updates`: `gh api -X PUT repos/<repo>/rulesets/<id> -f enforcement=disabled`.
