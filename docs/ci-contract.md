# The CI contract

What a repo must have before Lattice can merge its pull requests. It lists only what Lattice's code relies on today. Where Lattice does not check something yet, the page says "not yet checked". The profile fields are in `docs/python-mvp.md`.

## 0. CI is optional

Lattice uses CI when a repo has it and never requires it. What the merge stage demands depends on the base branch's own tree, read live (never the pull request's), for the profile's `mainWorkflow` file. A profile that names no gate (`gateCheck`, `mainWorkflow` and `mainJob` all left out) has none to read: it merges as a base with no CI does, held by `pr-ready`, which waits while GitHub calls the pull request blocked or a check is unfinished and refuses any red check:

- **The base holds `mainWorkflow`.** Everything below applies: the ruleset, the gate check, the reviewer check and a green main. The pull request's head must still hold `mainWorkflow`: one that deletes it closes the ask as failed, with or without the owner's approval.
- **The base lacks it and the head adds it (the first CI).** The pull request needs the owner's `approve <head>` and its own `gateCheck`, one completed green run at the head, which is also the check `pr-ready` waits for in place of `reviewerCheck`. The ruleset and a green main are not read: neither can exist yet.
- **Neither has it.** The pull request merges on the verifier's evidence alone: `pr-ready` runs with `--reviewer none`, no ruleset, gate check or main run is read, and the evidence comment says no gate check was read.

The mode is read again just before the merge call: a base that gained CI meanwhile is judged by the first mode. A change to `.github/workflows/` still needs the owner's approval in every mode (section 2). `gateCheck`, `mainWorkflow` and `mainJob` are named together or not at all; a profile with `reviewerCheck`, which hosted review (`hostedReviewRepoId`) requires, names them too.

Verify follows the same reading (`declared_mode` in `lattice/runner/github.py`, the one copy merge and verify both call). Where no CI is declared, verify starts with no wait for a gate check, and the live check after the merge runs with no main run and is told no main gate exists. Where the base holds `mainWorkflow` (every other mode, a first CI included once it has merged), verify waits for the gate check at the head and the live check requires a green main run at the base head. A tree that cannot be read is never read as no CI: the stage retries, or for the live check parks `prerequisites` naming `main-green`.

## 1. The gate

The profile's optional `gateCheck` is the name of one CI check. It is a name, not a command: Lattice never runs the gate itself. Build and verify sessions run `installCmd` and focused checks of their own change, and are told not to run the gate locally, because CI owns it.

So a repo whose profile names one needs one CI job that runs the whole gate on every pull request and shows up as a check run named exactly `gateCheck`. How the job is written is not checked: that the command exits non-zero on any failure, runs from a clean clone after `installCmd` and needs no secret are not checked: `onboard` reads that the gate was green on one pull request and red on another (section 5). It cannot tell why the red run failed, so you confirm it failed at the planted break; open the break PR as one commit on top of the base the passing PR was green on.

## 2. The checks on a pull request

- **The gate check.** Before merging, Lattice reads the check runs of the pull request's head commit and requires exactly one run named `gateCheck`, completed, successful, at that commit. Zero runs, two runs of that name (a matrix, say), a failed run or a run at another commit parks the issue `full-ci-not-green`.
- **The reviewer check.** `reviewerCheck` is the name of a check run that must exist at the head and end `success`. Until it appears, Lattice waits. A `neutral` or `skipped` result does not count for it. A repo that enrols no hosted review may leave it out (it is required with `hostedReviewRepoId`): `pr-ready` then requires no reviewer check, the gate check is still enforced separately, and the verifier's `evidence/verified` is the review.
- **Every other check run** at the head must end `success`, `neutral` or `skipped`. A pending one makes Lattice wait. A failed one sends the change back to the builder.
- **The newest run of a check counts.** Runs of one app, name, workflow, event, head branch and pull request at a head are one check (a run whose workflow run has no head branch, or lists no pull request or several, is never grouped, so it always counts; a second PR from the same branch, closed after its review, cannot be told apart). A finished run is dropped when a newer run of the check, in another check suite, was not skipped or neutral: a second run at the same head (an edited description starts the workflows again) replaces the first, so a newer pass replaces an older fail. Nothing else is dropped: an unfinished older run still counts, a skipped or neutral run replaces nothing and hides nothing, and the runs of one suite are judged one by one. After the rule, a gate check with a newer skipped repeat is two runs, which parks `full-ci-not-green` as before, as do two runs of it from two workflows. A run with no workflow run (another app's) always counts.
- **Check runs, not commit statuses.** Both checks above are read from check runs. A check reported only as a commit status is not seen.
- **Merge state.** GitHub must report the pull request as clean (all branch rules met, no conflict, not behind the base branch, not a draft, no changes requested), and no review thread may stay unresolved.
- **Evidence.** Lattice itself adds the `evidence/verified` status and a verdict comment before it asks if the pull request is ready. The repo does not provide them.
- **No asynchronous merge.** Lattice calls a squash merge and then expects to read the pull request as merged. A repo that merges later (a merge queue, say) is not handled: the issue retries and then closes as failed. Not yet checked.
- **Changes that need the owner.** A pull request that changes an `ownerPaths` entry parks `approve-merge` until the owner answers that park with the line `approve <head>`, naming the head Lattice would merge. Lattice then merges that head, passing `pr-ready` the head-bound `--owner-approved-gate-change` flag. A change to `.github/workflows/`, `.github/actions/` or a CODEOWNERS file is merged this way (in every mode of section 0) only when `ownerPaths` covers it; for one it does not cover, the approval does not carry the flag and the ask closes as failed.

## 3. The main workflow

A profile that names a `gateCheck` also names `mainWorkflow` (a file under `.github/workflows/`) and `mainJob` (a job name): the workflow and job that say whether the base branch is green.

The worker reads them before every merge: the newest push run of that workflow on the base branch at its head must be completed and successful, and exactly one job of that name in it must be successful, or the merge parks `prerequisites` naming `main-green` (see `docs/python-mvp.md`). A run that finished and is not green, or is green without exactly one green `mainJob`, parks it as `main-green!` at P0, and the owner is pushed. A run still going waits as `main-green`. So the workflow must run on every push to the base branch, or merging stops; a red run on another branch or event is not read. `mainJob` must be the job's plain name, a job that runs on every push (a skipped one reads as failed): a matrix job (`name (x)`) never matches. A job inside a reusable workflow is named `caller / name` and must be given as that full name. Merging stops on a name that does not match. The file and job are not looked for when a profile is loaded: the first merge claim finds out.

**A repo that deploys on push:** its main workflow is green only when nothing merged is left undeployed. Lattice does not deploy, trigger or re-run it: a green main run lets the live check of a merged change start, and the change is done once that check passes, so a deploy that failed or was cancelled is told to the owner, who re-runs it or lands the fix outside Lattice.

## 4. Branch rules and identities

- The pull request must target `baseBranch` and come from a branch in the same repo, opened by the controller (the worker delivers the session's `brief/change.bundle` itself).
- The controller merges with `gh pr merge --squash` pinned to the verified head. Only as the App (`githubApp`) does it add `--admin`, which bypasses only the restrict-updates ruleset that exempts the App, not the required checks; `pr-ready` ready plus `evidence/verified` still come first. So squash merge must be allowed, and branch protection must let the controller's login merge once the checks above pass.
- The controller does not push to the base branch.
- A change under `.github/workflows/` needs the `workflow` scope on a `gh` login (workflows permission on a GitHub App) to be pushed; otherwise GitHub refuses the push and the ask parks `prerequisites` naming `workflow-push`.
- The base branch needs an active GitHub ruleset with at least one required status check. The worker parks `prerequisites` naming `ruleset` if it cannot confirm that rule, together with any other missing prerequisite. Either setting of "Require branches to be up to date before merging" is supported. Whichever it is, a PR merges only at a verified head that holds the base branch's head: when the base has moved since verify (GitHub reports `BEHIND`, or under loose checks still reports it clean), Lattice updates the PR branch and verifies the new head before merging.
- `gh` and `jq` must be on the worker's PATH.
- The worker reads active ruleset status checks. Classic branch protection and direct-push restrictions are outside that read.

## 5. Checklist for `onboard` (block 7.2)

Each line is something a machine can test.

- [x] The profile loads: every required field is present and valid.
- [x] `github` exists and `baseBranch` exists in it.
- [x] The controller's login can read the repo's pull requests, check runs and statuses.
- [x] Squash merge is allowed on the repo.
- [ ] `mainWorkflow` exists on `baseBranch` and defines the job `mainJob` (read by the merge stage; not yet checked at onboarding).
- [x] On a pull request you name (`--passing-pr`), exactly one completed check run is named `gateCheck` and one `reviewerCheck` (when the profile sets one), both successful.
- [ ] No merge queue is on the base branch (not yet checked).
- [x] `gateCheck` is green on that pull request.
- [x] `gateCheck` is red on a pull request you opened with a planted break (`--break-pr`; never merge it). That it failed at the break is yours to confirm.
