# GitHub identity

Lattice reaches GitHub in three places only: the fetch that starts an ask from the folder's default branch, Publish (push the branch, open the pull request, read its checks, post the verifier's evidence, merge), and the lookup of a `pr:` or `ci:` citation in an answer. All three run as the controller identity. This page is how that identity is set up, and how a GitHub App logs in. Each answer below was observed on a throwaway private repo, not taken from the docs.

No session holds a GitHub credential. A build session hands back a bundle, and the controller does every push.

## Which identity

- **A `gh` login** in `controllerGithubConfigDir`, made as `docs/python-mvp.md` (Setup) says. This is the default.
- **A GitHub App**, named in `host.json`'s `githubApp` block (`appId`, `installationId`, `login`; see `docs/python-mvp.md`), with its private key as `app.pem` in `controllerGithubConfigDir`.

For an App:

- **Create it** on your own account or organisation, installed only on the repos you publish. Repository permissions. Write: contents, pull requests, issues, statuses, actions. Read: checks, metadata. No `workflows` and no `administration` permission; webhook off.
- **Keep the private key outside every repo,** mode 0600, and never print it.

## The ruleset Publish works with

Publish squash-merges with a plain `gh pr merge --squash --match-head-commit <sha>`, never `--admin`, so it needs no bypass. A ruleset on the default branch that requires a pull request (0 approvals), forbids force push and deletion, and requires your checks fits. Leave `evidence/verified` out of the required checks' pinned integration: the controller posts it as a commit status.

Do not put the App behind a `restrict-updates` ruleset (`update` rule with the App as bypass actor). GitHub then reads every pull request as `BLOCKED` for the App, and a plain merge is refused client side (`the base branch policy prohibits the merge`); only `--admin` gets through, which Publish does not ask for.

A required human review stops Publish with the reason: it merges nothing, and the next press goes on once the review is given.

## What GitHub does

| Who and what | Result | GitHub's words |
|---|---|---|
| The App pushes a commit straight to the default branch | refused | `GH013: Repository rule violations found`: `Changes must be made through a pull request.` |
| The App pushes a branch that changes a workflow file | refused | ``refusing to allow a GitHub App to create or update workflow `<file>` without `workflows` permission`` |

So a change under `.github/workflows/` can be pushed only by a `gh` login with the `workflow` scope; Publish stops with GitHub's refusal otherwise.

## How the App logs in

- **Spellings.** GraphQL `viewer.login` and REST `merged_by.login` are `<app-slug>[bot]`. `gh api user` fails with `Resource not accessible by integration (HTTP 403)`, so `controller_login` in `lattice/runner/github.py` asks GraphQL `viewer { login }`, and `same_login` reads a pull request author `app/<slug>` as `<slug>[bot]`.
- **Token.** Every controller `gh` or `git` call signs a JWT (RS256, `iss` = the App id, valid 9 minutes) with the key and posts it to `/app/installations/<installation id>/access_tokens`. The installation token lasts one hour and is minted again once less than 15 minutes of it remain (`lattice/runner/app_token.py`). The key is `app.pem` in `controllerGithubConfigDir`: a regular file (a symlink is refused) of mode 0600 owned by the worker's user, checked at every call; an encrypted, EC or malformed key is refused naming `app.pem`. The token is written to `state/controller-home/app-gh/<installationId>/` under the root, never to `controllerGithubConfigDir`, so a login the owner left there is untouched. Each token is kept only for the App block, key and `hosts.yml` it was minted for, and a lock file there makes concurrent refreshes mint once. A refresh that fails is a GitHub failure of that call: a publish part tries three times and then stops with the reason, and the worker is not paused.
- **gh and git.** The token goes into `hosts.yml` in a scratch `GH_CONFIG_DIR` (mode 0600) as `oauth_token` with `user: <app-slug>[bot]`. With that directory set, `gh api installation/repositories` lists the installed repos, and `git` authenticates through `credential.helper=!gh auth git-credential`.
