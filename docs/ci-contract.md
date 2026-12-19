# The CI contract

What a GitHub repo must have before Publish can merge its pull request. It lists only what Lattice's code relies on today (`lattice/gate/publish.py`). Lattice writes to GitHub only when the owner presses Publish, and the profile of a folder names no gate, workflow or reviewer: Publish reads the repo's own checks. Where Lattice does not check something yet, the page says "not yet checked". The profile fields are in `docs/python-mvp.md`, the identity in `docs/github-identity.md`.

## 0. CI is optional

Lattice uses CI when a repo has it and never requires it. Publish asks GitHub whether the commit has workflow files:

- **Workflow files, checks pending or none yet.** Publish parks `publish-checks` (a wait that clears by itself and frees the worker's merge slot) until every check has finished. If a repo has workflow files and no check registers within 10 minutes of the pull request's last update, Publish stops and says a workflow may not run on pull requests.
- **No workflow files.** Nothing is waited for: the pull request merges once nothing else holds it (section 2).

## 1. The checks on a pull request

- **Every check run counts.** Publish reads the check runs of the pull request's head commit, with no name configured. A run must end `success`, `neutral` or `skipped`. A pending one makes Lattice wait. A failed one sends the change back to a build and verify of the fix, and then to Publish again; the same failure twice stops it.
- **The newest run of a check counts.** Runs of one app, name, workflow, event, head branch and pull request at a head are one check (a run whose workflow run has no head branch, or lists no pull request or several, is never grouped, so it always counts). A finished run is dropped when a newer run of the check, in another check suite, was not skipped or neutral: a second run at the same head (an edited description starts the workflows again) replaces the first, so a newer pass replaces an older fail. Nothing else is dropped: an unfinished older run still counts, and a skipped or neutral run replaces nothing.
- **Check runs, not commit statuses.** Waiting and failing are read from check runs. A check reported only as a commit status is not waited for; a red required one makes GitHub refuse the merge, which Publish reads again and stops on with GitHub's words.
- **Evidence.** Publish adds the verifier's rows as a comment and the `evidence/verified` status, only at a commit Lattice verified. The repo does not provide them, and need not require them.

## 2. Merge state

- **Conflict, or behind.** If the pull request conflicts with the default branch, or the repo requires the branch to be up to date and it is not, Publish sends the part to a build that merges the default branch into the branch, then verifies and publishes again. Either setting of "Require branches to be up to date before merging" works.
- **Review notes.** Open review threads from people with write access are sent back to a build, which fixes or answers them.
- **A review a person owes.** `REVIEW_REQUIRED` or `CHANGES_REQUESTED` stops Publish with the reason. The next press goes on once the review is given.
- **No asynchronous merge.** Publish squash-merges at the head it checked (`gh pr merge --squash --match-head-commit`) and then expects to read the pull request as merged. A repo that merges later (a merge queue, say) is not handled: the part retries. Not yet checked.
- **Squash merge must be allowed** on the repo, and a plain merge must be allowed to the controller's login once the checks pass. Publish never merges as an administrator.

## 3. After the merge

- **A repo in the middle of an ask.** Publish waits for the checks on the merge commit, then starts the next repo. A red result is shown and does not stop the next one, so a repo that publishes a package on main is done before its dependents' checks run.
- **The last repo.** Publish waits for the checks on the merge commit and for every workflow that runs on a push to the base branch to register and pass. A missing or red one parks `publish-checks` as overdue (the owner is told), and the part finishes on green without merging twice. A repo with only pull request workflows need not produce a push run.

Lattice does not deploy, trigger or re-run a workflow. A repo that deploys on push is done when its checks are green; a deploy that failed or was cancelled is told to the owner, who re-runs it or lands the fix outside Lattice.

## 4. Changes that need the owner

A fix Publish makes after the press may not turn a check green by editing the check. If it changes a file under an `ownerPaths` entry (always `.github/workflows`, `.github/actions`, CODEOWNERS files and the goal file, plus any entries the member lists) that the approved commit did not, compared with the default branch, Publish pushes and merges nothing and stops. The branch in the folder holds the fix. The owner looks at it and presses Publish again to approve it.

## 5. Branch rules and identities

- The pull request targets the repo's default branch, from a branch of the same repo that Lattice pushes, never forced. If that branch name already holds other commits on GitHub, Publish stops.
- The branch in the folder must still hold the commit the owner approved. If it was deleted or rewritten, Publish stops and says so.
- A folder with no GitHub remote keeps its change on the branch; Publish ends there.
- Archived repos, a login that may not push, and a closed pull request stop Publish with the reason. Reopen it on GitHub, or press again once fixed.
- A change under `.github/workflows/` needs the `workflow` scope on a `gh` login (workflows permission on a GitHub App) to be pushed; otherwise GitHub refuses the push and Publish stops with that refusal.
- GitHub not answering is tried three times; then only that part stops. The worker is not paused.
- `gh` (`ghBin` in `host.json`) must work for the controller identity.

## 6. Checklist for a repo

Each line is something a person can check by hand; no command reads them for you.

- The folder's `origin` is a GitHub repo, and the controller's login can read its pull requests, check runs and statuses and push a branch to it.
- Squash merge is allowed on the repo.
- Every required check runs on pull requests (a repo with workflow files and no pull request run stops Publish after 10 minutes).
- No merge queue is on the default branch.
- No rule makes a person's review a requirement, unless you will give it.
