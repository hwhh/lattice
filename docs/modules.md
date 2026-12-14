# Modules

The Python system, cut into the seven components of the North Star (§4). The goal, gates G1–G7 and
priorities are in `docs/course.md`, and the Task Execution Protocol and Code Rules are the skills
`execution-protocol` and `code-rules` in `lattice/ai_skills/skills`; they bind every module and are
not repeated here.

"Exists" lists what is on the default branch today.

## Rules every module follows

- **A claim, then a check.** No module trusts an agent's or another module's statement about the world.
  It checks the real artifact: the branch head, the PR, the file, the exit code.
- **Every failure has three things:** a detector, an automatic response that returns to a clean state,
  and the point at which the owner hears. A failure with no row in the module's table is a bug.
- **No human between agents.** A module asks the owner only for a decision that is truly theirs, once,
  by push. Everything else is policy in code.
- **One general mechanism per concern.** No per-case handler, flag or fallback. If a second case needs
  different handling, change the mechanism.
- **Pure decisions, thin shells.** What to do next is a pure function of state; I/O is a thin shell
  around it. Modules are Python packages in one process tree, not services.
- **Proof.** One end-to-end check per behaviour through the real entry point, with one bad input. A
  unit test only for a pure decision table. Nothing compares Python with the legacy code.

## Removable modules

A feature is built as a module with three parts, and nothing else (no plugin framework, hook registry or loader, and no
switch: a module is plain code that always runs):

1. one file under `lattice/team/` that holds all of its logic, and at most one pinned script that its sessions run; the
   module's entry below names every shared file it also edits;
2. one call site in existing code;
3. one proof under `tests/reference/` through `python -m lattice --root ROOT worker ...`, with one bad input.

A module is removed by deleting its file, its call site and the shared sites its entry names. No module is keyed off in `host.json`; `slots` and
`autopilot` are settings of limits, not switches.

**The shepherd** (`lattice/team/shepherd.py`): a build session may ask up to three questions with fixed options
through the pinned `lattice/ai_skills/scripts/ask`, and `decide()` answers each. Besides those two files it edits
`lattice/team/decide.py` (the `deadline` keyword) and `lattice/cli/log.py` (printing `kind: "ask"` lines); the call site is `BuildStage.run` in `lattice/stages/build.py`.

**Mixed asks** (`lattice/stages/mixed.py`): scope may call an ask both a question and a change (kind `mixed`, with a `change` text). The issue is answered as a question; when that answer settles successfully, the same settlement transaction files one new issue at stage `plan` for the change, whose description holds the change text and the complete stored answer as quoted data (one shared size limit, `MAX_CHANGE_TEXT` and `MAX_CHANGE_DESCRIPTION` in `state/completion_inputs.py`; an over-limit change is refused at admission, never cut). An issue Lattice filed (a published child, or one with a discovery row, which includes the filed change) is never mixed; issues filed by the PM are still eligible, a stated limit. An ask edited after its scope run and before its answer run is claimed files no change, and the answer's result says so in a `note` that `show` prints. An edit made after the answer run is claimed is not seen: the change scoped from the earlier text is still filed, with no note. The filed description can be longer than the editor's 50,000-character limit, so editing it there means shortening it.

**Scope assumes or closes** (`lattice/stages/scope.py`, `lattice/worker/scope.py`): scope does not park a vague ask. The session picks the most reasonable reading, writes the done-when for it and states the reading in `assumption`; the scope's completion carries it and the settlement transaction posts one system comment starting `Assumed: ` (session text, scrubbed and cut to `MAX_ASSUMPTION`; a replayed completion posts nothing more; it is never an instruction from the owner or controller). When the ask is planned, the planner, critic, repair and recheck prompts quote the reading and its done-when as data beside the ask (the kept plan's digest reads only the ask), and a plan that parks keeps them in its `resume` record, so the plan the owner's answer resumes plans for the same reading and posts the comment once; a redirect drops them. An ask no repository of the project can hold is scoped with `close`, which closes it with that reply (`Closed` in `lattice/state/closure.py`); `close` beside any other scoped field is a retry. Only an AGENTS.md rule conflict still parks, `needs-input` for the owner with no decide session and once (`owner_asked` in `lattice/stages/consult.py`). `question` beside a done-when, an assumption, plan true or a kind other than change is a retry, never a build, plan or answer. The scope record keeps the same scrubbed, bounded reading (`assumption` in the scope), so the build and verify prompts quote it as data beside the done-when, and the answer prompt quotes it as data to answer for only while the ask's title and description are as scope read them (its `askDigest`; an edited ask is answered with no reading). The controller's own scope stops (no member can deliver, an over-long question, a forced answer skill with no usable text, a forced change skill on a question) close with a reply, and so does an answer the stage cannot cite (`could not answer with citations: <diagnostic>`); the `unanswered` park code is gone and stored ones still read.

**Moved head** (`lattice/stages/moved.py`): the one rule verify and merge share for a PR that is not at the head Lattice judged. The PR must still be the same number, base branch, head branch and repository, else the ask closes (`Closed`, with a reply naming the PR, its state and the way out). GitHub's compare of the judged head with the observed one then decides: ahead completes the stage to verify as `moved@<head>` (verify to verify, or merge to verify) with the merge base as its base, whoever pushed it; behind is a `Retry` with a fixed reason, which the failure ladder closes if it persists; diverged (a rewrite) closes; and a second move in a row (`once`: the handoff being worked is itself a `moved@` one) closes. Nothing earlier is reused for the new head: it waits for its own CI through `preverify-ci`, gets its own verifier, evidence and approval. A park probe of a merge wait (`full-ci-not-green`, `prerequisites`) or a pre-verify wait whose PR is no longer open at the verified head and base requeues the issue for a fresh claim, which applies the rule; the only wait left is `preverify-head`, the 120 seconds after the build's own push during which GitHub may still report the push's predecessor.

**Parallel slots** (`slots`, `lattice/cli/worker.py`): with `"slots": N` (1 to 4) in `host.json`, the worker runs up to N independent runs at once through one loop; absent means 1, and then nothing differs from a worker without the key (the same output, the same journal bytes, no `state/slots`). Slot 0 is the worker's own state directory; slot n keeps its journal in `state/slots/<n>` and names its run directories `s<n>-<hex>`. With N above 1 the queue's file rule is on (a build, verify or merge claim waits while an in-flight issue holds overlapping files; an issue declaring none overlaps everything) and `build`, `verify` and `answer` each admit N claims (`capacity_for`); plan and merge stay at one. The key is strict (`host.json: slots:` refuses 0, 5, a string or a boolean, exit 2). Removal: (1) remove `slots` from `host.json` on every root; (2) run the worker once with `--until-idle`, which locks and recovers every existing `state/slots/<n>` before its first claim; (3) check that each `state/slots/<n>/journal.json` has no `run`, that no `oracle-process-*.json` remains under `state/slots/*` and no `runs/s<n>-*` directory remains, then delete `state/slots`; (4) delete `HostConfig.slots` (`cli/host.py`), `capacity_for` (`localqueue/queue.py`) and its use and the `file_rule=slots > 1` switch (`cli/main.py`'s `_queue` and `_profile_queue`), the N-slot loop of `cli/worker.py` (`_Slots` and `_lock_slots`' lanes: keep the loop at one slot, `may_claim`, `Worker.admitting` and `journal.update`), the post-pause guard (`outage` in `dispatch/settle.py`'s `failed_run`), the clone lock (`_clones_locked` in `runner/rundir.py` and its three uses: `refresh_clone`, `_clone` and `take_bundle`), the `require_no_stranded` call in `cli/eval.py` and then the function itself in `cli/worker.py`, which has no other caller, the `match` and `usage_limit` entries of `tests/reference/support/stand_in_session.py`, and this paragraph and the `slots` lines of `docs/python-mvp.md`; (5) `bash tests/reference/run.sh` passes.

**The PM** (`lattice/team/pm.py`): one tool-free session after a published root parent's verify settles done (the done event, the only event); its proposals are judged by the module's own policy and filed at backlog. Call site: `_pm_events`, called from `_finished` in `lattice/cli/worker.py` after every finished step of any word, before the audit's call: each served repo's PM, the ticked repo first, gets one call that runs the done event when that step was that repo's parent done, else nothing. The sessions run one at a time, with slot 0's state directory; their run directory `pm-<hex>` is owned by no step's sweep (`PM_PREFIX`, `lattice/runner/rundir.py`) and the startup phase removes a crashed PM's with `sweep_pm`. Guard, read right before the session starts: no session starts while `pause_on_file` finds a pause or the worker no longer admits (`Worker.admitting`, closed by a slot's usage limit or failure, a peer's or the finishing step's own); the done event prints `skipped: owner pause`, `skipped: worker paused` or `skipped: worker not admitting` and is lost. Limits: a provider usage limit in a PM session is a `failed` record and a `pm ... failed: OracleUsageLimit` line, with no hold stored and the worker going on, and the event is lost; it is not retried. Proof: `tests/reference/parent_verify.py`: after a parent settles done the PM's session runs and files its proposal, and after a rework none runs. Backlog grooming runs on every install, with no key: after a step that finished work, and otherwise at most every five minutes per repo, the PM claims up to eight open backlog items that are due (a comment notified to the PM and not yet reviewed, a `review_after` time that has come, or no review yet and either a title starting `audit ` or an age over 12 hours; a parked item is due only for an unreviewed comment that is not the owner's, such as a merge overlap notice) and puts them to one tool-free session, which may promote, comment on, defer or close each; a claimed item is not due again for six hours unless a new comment is notified to the PM, whether the session succeeds or fails, and nothing is claimed when no item is due, so an empty project spends no session. Proof: `tests/reference/north_star_v2.py` (the recovered merge notifies a backlog item and the groom tick then claims it and logs a non-failed `groom` in `pm.jsonl`).

**Replies** (`lattice/team/reply.py`): one short read-only session per owner message, whose only effect is one comment linked to it, which may offer a change the owner can click (`make_change`, `lattice/state/comments.py`). Call site: `_keep_replying` in `lattice/cli/worker.py`, a task of `_ticks`, started after the startup sweep; its failure ends the worker as a failed step does: no slot claims again, the steps in flight settle, then it is raised. Its run directory is `pm-reply-<hex>`, so no step's sweep owns it and `sweep_pm` removes a crashed one. State: `reply_tries`, `reply_to` and `change` on `issue_comments` (`lattice/state/comments.py`). Guard: the PM's (`hold`), read before a message is taken and again right before the launch. Behaviour: "Replies" and "Changes" in `docs/python-mvp.md`. Proof: `tests/reference/north_star_v2.py`, `tests/reference/worker_owner_answer.py`.

**The milestone audit** (`lattice/team/milestone_audit.py`): one read-only audit session, the one the `audit` command runs, after a published root parent's verify settles done; the controller files what its evidence check accepts at backlog only, never at todo. Call site: `_finished` in `lattice/cli/worker.py`, right after the PM's call (`_pm_events`), under the `_parent_done` condition, with the finishing slot's state directory and slot; the pause it checks is the worker journal's, through `pause_on_file` in `lattice/worker/journal.py`, the PM's rule. Proof: `tests/reference/parent_verify.py`, after the PM's session. Not built: correctness findings that start on their own (the doc's reach is proposed, not decided).

**The autopilot** (`autopilot`, `lattice/team/autopilot.py`): control laws resolved at the guarded launch, inside the `{maxDifficulty, maxTurns}` envelope, which the owner may set in `host.json` and is `high`, 400 when absent: a rebuild after a rework launches one difficulty tier higher (low to medium, medium to high), and after a session of the stage stopped at its limit, the next launches with twice that limit, capped at 400, and never below the recorded limit; a result with any field the autopilot raised above the envelope is refused whole and logged, a field left as the scope recorded it is never above the envelope and a recorded choice is never lowered, and after `autopilot undo LAT-n` the autopilot changes no later launch of that issue. The verify of a rebuild launches at least at that build's launched difficulty (its handoff records it) by the core verify step's own rule in `lattice/stages/verify.py`, which stays when the module is removed. Call site: `GuardedStage._choice` in `lattice/stages/guarded.py`, which also holds the turn doubling, called by `BuildStage.run` and `VerifyStage._session` before they launch; a second entry point, the `autopilot` command in `lattice/cli/main.py`, because undo runs beside a live worker. Proof: `prove_autopilot` in `tests/reference/worker_verify.py` (the difficulty law and the envelope's refusal at start) and `prove_parks` there (the default envelope raises a rebuild with no `autopilot` key); the turn law and undo are not proven. Laws built: difficulty and turn limits. Not built: slots (they wait on block 5's several slots), critic rounds and budgets (no law is stated yet: the owner states one or drops it), quota (it waits on feature 8's quota sensors).

**Provider probe** (`providerProbe`, `lattice/dispatch/probe.py`): with `"providerProbe": true` in `host.json`, a failed session process (a protocol or process error) is put to one probe session before it is counted: a tool-less session on the decide route (low difficulty) in an empty run directory of the failing slot, three turns, a 60 second deadline, cleaned up like any other run (a cleanup that cannot be proven still stops the worker). An answer leaves the failure counted as before (the slot strikes, and the issue's retries count toward its failure window), exactly as with the switch off; the probe's own tokens are not recorded against the issue or its ask (so the probe's spend is not measured). The probe reports only whether its routed session answered. A refusal for the usage limit is the existing usage hold. No answer (the session is refused, cannot start, ends in a protocol error, its turn limit included, or runs past the deadline) means the provider is down: the claim is released as a usage hold, which adds no strike, and the worker pauses with the reason `infra-streak:provider`; a hold that settles while the worker is already paused releases its claim and leaves that pause as it is. A pause `infra-streak:provider` is cleared by the probe session instead of git (the same 10 seconds, `probe failed:` on no answer). A hold adds no strike, so a provider pause does not spend the budget of automatic resumes: a provider that keeps going down and coming back is held and resumed each time. Absent or `false` changes nothing (a failure strikes as before, and a journal paused `infra-streak:provider` clears on the git probe); the key is strict (`host.json: providerProbe:` refuses anything but a boolean, exit 2). The setting applies to `worker`. Eval uses its normal retry handling. Removal: (1) stop the worker and remove `providerProbe` from `host.json` on every root (a pause `infra-streak:provider` already on file then clears on the git probe at the next start); (2) delete `lattice/dispatch/probe.py`, undo the other sites (`cli/host.py` the key; `cli/worker.py` the `provider` argument of `drive` and its construction in `run_worker`, `_probe`'s provider branch (the rest of `_probe` is the git probe) and `ProviderDown` in `_healed`; `dispatch/worker.py` the `provider` field; `dispatch/tick.py`'s `whose` call in `_outcome` (back to the two `Retry(..., INFRA_STREAK)` returns), the `provider` argument of `_outcome` and its caller `_work` passing `worker.provider`; `dispatch/settle.py` the `Held` case), and delete this paragraph and the `providerProbe` lines of `docs/python-mvp.md`; (3) `bash tests/reference/run.sh` passes (the probe hints of `cli/worker.py` stay `Awaitable`: `_probe` is async either way).

**Builder resume** (`lattice/team/builder_resume.py`): a GitHub-backed build that verify or merge sent back resumes the builder's own Claude conversation in the fresh clone (a `Continuation` the Claude adapter turns into `--resume` with `--system-prompt-snapshot off`, plus a prompt note naming the clone, the branch and the clone's `HEAD`); any other GitHub-backed build starts a persisted conversation (a `Continuation`, `--session-id` in the Claude adapter). Local-folder builds stay stateless and can fall back across providers. The session id is derived from the issue and the originating build claim, never stored or read from a run result; one record per build, `state/builder-resume/<claim id>.json` (`{"issue", "origin"}`), is written before each launch and used only when it names this issue and this issue's own build claims. A resume that fails is an ordinary failed run and the next attempt starts cold. Besides the module file it edits `lattice/stages/build.py`, `SessionSpec.continuation` in `lattice/runner/phase.py`, `claude_argv`'s `continuation` in `lattice/runner/claude.py` and `GuardedStage.spec` and `_converse` in `lattice/stages/guarded.py`. Limit: the worker deletes no transcripts. They stay in `claudeConfigDir` until Claude's own retention removes them (`cleanupPeriodDays`, default 30) or you remove them by hand with the path-scoped `claude purge <run clone path> --dry-run`, then `claude purge <run clone path> -i`; never use the all-project form.

## Packages and the import rule

Six packages are new, and all six exist. Highest first:

- `lattice.cli` (entry point): commands, host config and the worker loop.
- `lattice.dispatch` (5 Dispatcher): the tick, and settling through the failure ladder.
- `lattice.gate` (6 Gate): the merge stage and the run of `pr-ready` that decides it.
- `lattice.stages` (4 Stage agents): one controller per stage, prompts and the `Outcome` type.
- `lattice.runner` (3 Process adapter): run directory, session environment, cleanup, sweep and GitHub facts.
- `lattice.localqueue` (1 Queue): the in-process face of the queue.

A package imports only packages below it in this list, plus the existing `lattice.worker`,
`lattice.state`, `lattice.domain` and `lattice.ai_skills`. None imports `lattice.api` or
`lattice.auth`. Ruff's C901, PLR0912 and PLR0915 apply to these packages with no ignores.

## 1. Queue (`lattice/state`, `lattice/api`, `lattice/auth`, `lattice/domain`; the React UI in `src/`)

**Job.** Hold all scheduling state and show it: issues, the dependency graph, claims, run history.
Only the dispatcher changes scheduling state; people change it through the UI.

- **Exists.** Issues, readiness and cycle rules (`domain/graph.py`); claims with leases and fencing
  tokens; settlement, plan publication and discovered work, each in one IMMEDIATE transaction
  (`state/workflow.py`); GitHub sign-in and native sign-in;
  decisions; the React UI, not yet moved onto this API.
- **Failures.** A lease that expires is swept on the next write and the issue returns to the queue. A
  write that loses its fencing token is refused and changes nothing. A busy database answers 503, never
  a partial write.

## 2. Contract (`lattice/worker/*_models.py`, `lattice/worker/profile.py`, `lattice/ai_skills/stage`, `lattice/ai_skills/schemas`)

**Job.** One schema for every boundary: worker and API, agent output and dispatcher, repository
profile and worker.

- **Exists.** Queue, status and telemetry models; the profile loader; the scope, answer and verify
  result schemas; the build, plan and review schemas in the pinned skills. Between worker and API,
  every projection forbids unknown keys, and every refusal names the field and echoes no value.
- **Failures.** Input that does not match its schema is refused at the boundary. Nothing is repaired
  or guessed.

## 3. Process adapter (`lattice/worker/oracle_process.py`, `lattice/worker/processes.py`)

**Job.** Start one agent phase in a fresh place, bound it, kill it, and prove nothing is left.

- **Exists.** A supervised process with a guardian that kills the whole group when the worker dies;
  bounded helper runs; a fresh run directory per phase, where the agent works in a throwaway clone
  (`lattice/runner`).
- **Failures.** A phase past its deadline is killed and released as a timeout. A process or directory
  left behind is found and removed before the next claim. A worker that dies restarts and releases its
  journaled claim as interrupted.

## 4. Stage agents (`lattice/stages`, `lattice/worker/oracle.py`, `scope.py`, `routing.py`, `lattice/ai_skills`)

**Job.** Do one phase of one issue with a fresh model session: scope, plan, critic, build, verify,
answer. Return structured output that matches the contract, then be killed.

- **Exists.** The read-only answer and scope roles and the guarded build and verify roles, each
  routed by `route()` in `routing.py` across the installed providers by role, model family and fresh
  quota readings; the pinned skills; the protocol and Code Rules skills quoted in every prompt.
- **Failures.** Output that fails its schema, or a stream that breaks, is a failed run, never a guess.
  A usage limit releases the claim as a hold with no strike and the work resumes when quota returns.
  An agent that says its approach is flawed sends the issue back to plan once.

## 5. Dispatcher (`lattice/worker/wire.py`, `lease.py`, `journal.py`, `control.py`, `ladder.py`)

**Job.** The loop, plain code with no model: read the queue, decide, act, record. One worker process
per slot moves an issue through scope → plan → build → verify → merge, or to an answer.

- **Exists.** The in-process queue client, lease heartbeat, crash journal, slot lock and pause, and the failure
  ladder (retry, progress test, park). The worker entry point and tick (`lattice/cli`,
  `lattice/dispatch`), and one controller per stage that follows the same shape: claim, prepare, run the
  agent, check its claim against the artifact, settle.
- **Failures.** A failed run retries; the progress test parks the issue with one push when the same failure signature appears twice (or six failures in all). A
  park whose cause clears (main red, infrastructure) requeues itself within one tick (G4); an
  owner-only park does not. A paused worker resumes with one command (G5).

## 6. Gate (`lattice/ai_skills/scripts/pr-ready`, `plan-check`, `agent-wait`; CI `main-gate`)

**Job.** Decide a merge, fail closed. Only the merge stage merges.

- **Exists.** `pr-ready`, `plan-check`, `agent-wait` and the CI check `main-gate` (the aggregate of a web job and four hosted Python shards), with the verifier's `evidence/verified` as the fail-closed review. The
  merge stage (`lattice/gate`): CI green, `pr-ready` exit 0, squash pinned to the verified head; a PR
  that changes an owner path parks `approve-merge` and is merged at that head only on the owner's exact
  answer `approve <head>`.
- **Failures.** A head that moves after verification is not merged; it goes back to verify. A red main
  pauses merging and resumes when it is green. Two PRs for one issue, or a merge outside this stage,
  is an alarm to the owner.

## 7. Visibility (`lattice/state/telemetry.py`, `trace.py`, `events.py`, `lattice/api/dispatcher.py`)

**Job.** Show what happened with evidence: run history, worker status, a digest that leads with the
gate scorecard, and a push when the owner is needed.

- **Exists.** Run spans and traces, the event outbox, and worker liveness: the worker re-reports its
  status every 15 seconds, `python -m lattice list` leads with it, and the API's worker status route
  reads the same record. With `pushUrl` set, the worker pushes a park, finished work and a pause to
  the owner, and once a day a digest that leads with the MVP gates.
- **Failures.** A worker that stops reporting shows as stale within two intervals. A gate with no
  evidence reports "no evidence", never a pass.

## Optional: local folders (a profile with `local`)

A profile may name a folder on this Mac instead of a GitHub repo. One with no git is read from a copy; to a git one Lattice delivers by moving the folder's base branch
by fast-forward after its own confined gate, or, with no delivery settings, by making a branch of the ask there (`docs/python-mvp.md`, "The profile"). It is one removable module: no queue,
contract or other stage depends on it, and a profile without `local` runs exactly as before. Removal recipe, every site at head:

- First remove the optional `onboard --break` module (`lattice/gate/recon.py`, the section below): it imports `_tail` from `local.py` and uses `profile.gate_cmd`, so the grep matches it until then.
- `lattice/gate/local.py`: delete the file (`LocalMergeStage`, `LocalRefused`).
- `lattice/gate/branch.py` (`BranchMergeStage`) and `lattice/runner/askbranch.py`: delete the files, with the `receive` argument of `push_branch` (`rundir.py`), `Landed.merge` (`lattice/state/assignments.py`), and `prerequisiteOf`
  (`queue_models.py`, `_prerequisite_of` in `lattice/state/queue.py`).
- `lattice/runner/snapshot.py`: delete the file; `Controller.protected` (`lattice/runner/session.py`) and its value in `_controller`.
- `lattice/cli/worker.py`: `_merge`, `_local_merge`, the `BranchMergeStage`/`LocalMergeStage`/`LocalRefused`/`Unconfined`/`check_confinement`/`hidden_paths`
  imports, the `except LocalRefused` in the start-check loop, (keep `MergeStage` in `_stages`), the `by_branch` test in `_milestone_audit` and its words in `lattice/team/milestone_audit.py`;
  in `_git_probe` the two `is_folder(origin)` tests and the `is_folder` import.
- `lattice/runner/rundir.py`: `is_folder`, the folder branch of `_location`, `push_fast_forward`, `checked_out`, `FolderError`, `folder_failures`, `without_paths`, `rename_paths`,
  `_adopt_old_clone`, `_git_dirs`, `_protected`, `_has_git`, `_capture`, `_drop_old_captures`, `_capture_message`, `_commit_files`, `is_capture`, `_CAPTURED`, `_CAPTURE_KEPT_S`, `_STAGING`, `_LEFT_OUT_SHOWN`, `_CHECKED_OUT` and the `checked_out` argument of `refresh_clone`
  (`take_bundle` and `refs/lattice/` stay: a GitHub build hands over a bundle too).
- `lattice/stages/build.py`: the `profile.local` tests (no `gate_check`, a handoff with no PR); `verify.py`: the
  same test and the `number is None` path; `prompts.py`: `_local_checks`, `_LOCAL_VERIFY`, `_LOCAL_LIVE` and
  their uses, `_NO_INSTALL`, `_install` and the `gated` argument of `build_prompt`; `handoff.py`: the bundle/`merge` rework reading (`result.get("pr")`); `answer.py`: the two `is_folder(github)` guards and the `is_folder` import.
- The ask's own branch: `_for_ask` in `members.py`, the `by_branch` half of `GuardedStage._base` (`guarded.py`), of `build.py`'s base and of `_design`, `_branch_failed`, `holding` and
  the `by_branch` tests in `verify.py`, `on_branch`, `placed` and `branch_park` in `results.py`, and the `ask` argument of `capture_base`.
- `lattice/stages/readonly.py`: `ReadOnlyBase.captured`; `scope.py`: its park in `_undeliverable`.
- `lattice/cli/listing.py`: `"merge"` and `"branch"` in the `result_lines` pick, and `branch` and `gate` in `SHOWN`; `lattice/cli/onboard.py` and `lattice/cli/eval.py`: the
  `profile.local` refusals.
- `lattice/dispatch/tick.py`: `_git_failed` (keep its `Retry`); `lattice/stages/results.py`: `folder_park`; `fault.py`: `without_paths`.
- `lattice/worker/profile.py`: `local`, `gateCmd`, `_GITHUB_ONLY`, `_local_problems`, `RepoProfile.local`/`by_branch`/`gate_cmd`/`hub` being None; `project.py`: `_LOCAL_DELIVERY`, `_BY_BRANCH`.
- Harmless leftovers: `RepoProfile.origin` (the GitHub name), `lattice/runner/confined.py` (also used by `eval`), and any
  `refs/lattice/*`, `refs/lattice-delivered/*`, `refs/lattice-intended/*`, `clones/local-*` or `clones/captured` already on disk.

The grep that lists the sites a local-only name marks (empty after removal, apart from the leftovers). It does not print the
three sites with no such name: `handoff.py` (`result.get("pr")`), `listing.py` (the `"merge"` pick) and `verify.py` (the
`number is None` path); find those from the list above.
`git grep -nE 'profile[.]local|[.]local\b|by_branch|prerequisiteOf|ask_branch|ask_base|askbranch|branch_park|on_branch|gate_cmd|BranchMergeStage|LocalMergeStage|push_fast_forward|checked_out|is_folder|is_capture|[.]captured|copy_folder|_local_checks|_LOCAL_VERIFY|_LOCAL_LIVE|LocalRefused|FolderError|folder_park|without_paths|rename_paths|_local_merge|_GITHUB_ONLY|_local_problems' -- lattice ':(exclude)lattice/ai_skills'`

## Optional: `onboard --break` (a local folder's gate shown to go red)

`onboard --repo <local> --break PATCH` runs the profile's `gateCmd` on the base head and on that head with the owner's patch
applied, and refuses a gate that stays green (`docs/python-mvp.md`, `onboard`). It is one removable module: nothing else depends
on it, but it must be removed before local folders (it uses `LocalMergeStage`, `_tail` and `gate_cmd`), and without `--break` the command is what it was. It reuses local delivery's runner (`lattice/runner/confined.py`,
`supervised_process`) and imports `_tail` from `lattice/gate/local.py` and `_git` from `lattice/runner/rundir.py`, which stay
as they are. Removal recipe, every site at head:

- Delete `lattice/gate/recon.py`.
- `lattice/cli/onboard.py`: restore the file as it was before this module (`git show <merge-base>:lattice/cli/onboard.py`): no
  `--break`, `--passing-pr` and `--break-pr` `required=True`, no slot lock, no patch read; the `profile.local` refusal stays.
- Revert this module's lines in `docs/python-mvp.md` (the `onboard --break` bullet and the `onboard` limit in the local folder
  paragraph) and delete this section.
- Check: `git diff --exit-code <merge-base> -- lattice/cli/onboard.py lattice/gate` exits 0 and
  `bash tests/reference/run.sh` passes.

## Module proofs

Every module of the owner's register, with the proof that drives it through its entry point and the field of the eval
record that measures it in a real run. A proof is a file under `tests/reference/` run by `bash tests/reference/run.sh
tests/reference/<name>.py`, unless its row says otherwise. No proof here runs a real `claude`, `codex` or `gh`; where one
starts a session or calls GitHub it is a stand-in or a fake. A proof cell reads `none` where the module's proof file is gone. The PR that changes a row checks that the proof does what the row says.

Statuses (a row may hold two): `proven end to end` (a proof drives it through its entry point and asserts what the
clause says); `component proof only` (the proof calls the module, not its entry point); `types only` (only a type check
covers it); `manual` (a proof exists and is run by hand, outside CI); `unwired` (built, and no caller reaches it);
`no proof` (its proof was deleted to keep CI lean; nothing in CI exercises it); `deferred` (not built); `gap` (a caller reaches it and no proof drives it; the clause names the claim with no proof).

The eval measure is a field of the eval record (`<root>/eval/runs/<time>.json`): a row of `asks` holds, among its fields, `verdict`,
`seconds`, `usage`, `stages`, `repo`, `contract` and `merged`, and the record holds `stop` and `asksSha256`
(`lattice/eval/record.py`, filled in `lattice/cli/eval.py`). `stages.<stage>` holds `runs`, `sendBacks`, `parks` and
`tokens` for the runs of one stage over the ask and every issue beneath it (`lattice/eval/usage.py`, `stage_counts`);
the stages are `plan`, `build`, `verify`, `merge` and `answer`, and the scope, planner and critic sessions of one claim
are one `plan` run. `eval/evidence/<gate>/` records are not in that record: the worker, `answer`, `onboard`
write them and `gate` reads them. The bracket after a `stages.<stage>` cell names the sub-fields that stage's runs can move
(a merge claim runs no session: it adds no model tokens and counts one under `tokens.unattributed.missing`). `none` means the eval counts nothing for the module.

| Layer | Module | Entry point | Status | Proof | What the proof drives and asserts | Eval measure |
| --- | --- | --- | --- | --- | --- | --- |
| Pipeline | Intake (CLI) | `python -m lattice init`, `question`, `change`, `ask` | `proven end to end` | `tests/reference/cli_ask.py` | The installed commands file asks that `show` reports at their stage; a bad `host.json`, a shared root, empty, non-UTF-8 or over-long text and an unknown repo are refused, writing no row | `none` |
| Pipeline | Scope | `python -m lattice worker` | `proven end to end` | `tests/reference/worker_scope.py` | A change moves from stage plan to stage build and its usage is recorded; a scope that cannot go to build, an empty `done_when` or an over-limit result is a retry. | `stages.plan` (`runs`, `parks`, `tokens`; shared with plan and critic) |
| Pipeline | Answer | `python -m lattice question`, `worker` | `proven end to end` | `tests/reference/worker_answer.py` | `worker` answers a question from a recorded session and recovers from a crash | `stages.answer` (`runs`, `parks`, `tokens`), `verdict` of question asks |
| Pipeline | Plan | `python -m lattice worker` | `proven end to end` | `tests/reference/worker_plan.py` | Through `worker`, a scripted planner's three-block plan passes `plan-check` and its blocks are published as children with their edges, and only the one with no open dependency is built; two blocks on one file with no edge are refused as a retry that publishes nothing and tells the next planner why | `stages.plan` (`runs`, `parks`, `tokens`; shared with scope and critic) |
| Pipeline | Critic | `python -m lattice worker` | `proven end to end` | `tests/reference/worker_plan.py` | A critic that passes lets the blocks publish; when the critic reports a planted missing edge the plan is repaired once and reviewed once; a must-fix still open after the repair on some chunks cuts them out as split children carrying the findings as `blocking` and waiting on every unordered sibling (so a missing edge cannot let them or their descendants start early), the rest publishes and proceeds, and the cut-out's planner is told to answer them (a depth-2 sub-plan cuts out again at depth 3; dismissing a parked cut-out sends its dependents back to plan with the dropped note); one naming every chunk or a non-chunk part, at `maxDepth`, past the bounds, or over a cap parks `needs-input` with one question and publishes nothing, and the owner's answer reaches the next planner prompt, which revises the kept candidate within the findings' parts and is reviewed once on them (`lattice/stages/resume.py`; a changed ask, settings, parent or base, or a broken record, plans fresh with `resumed.fresh` saying why); a split sub-plan whose `done_when` drops or rewords an inherited check, or that lists an unordered sibling's file (carried down a level), is a retry naming it | `stages.plan` (`runs`, `parks`, `tokens`; shared with scope and plan) |
| Pipeline | Build | `python -m lattice worker` | `proven end to end` | `tests/reference/worker_build.py` | A scripted builder commits, pushes and opens a PR, and the issue moves to verify only after the controller reads the PR; a claim GitHub does not bear out is retried; a blocked build parks naming its blocker | `stages.build` (`runs`, `parks`, `tokens`) |
| Pipeline | Verify | `python -m lattice worker` | `proven end to end` | `tests/reference/worker_verify.py` | A verifier's defect sends the issue back to build with its finding on the same PR; a verify of the fixed head reaches merge with the verified head; a hidden edit to the work tree or evidence that leaves a criterion bare is retried and never reaches merge; a PR merged before verify parks with no session; the third rework parks | `stages.verify` (`runs`, `sendBacks`, `parks`, `tokens`) |
| Pipeline | Merge gate | `python -m lattice worker` (the merge stage, with the real pinned `pr-ready`) | `proven end to end` | `tests/reference/worker_merge.py`, `tests/reference/worker_main_green.py` | The controller merges at the verified head with no model session; a head pushed after verify, a PR retargeted elsewhere, a ready PR with no gate check run and a base whose main run is not green park with no merge call; a PR that changes an owner path parks `approve-merge`; a moved base goes back to verify | `stages.merge` (`runs`, `sendBacks`, `parks`, `tokens` as `unattributed.missing` only), `merged` |
| Pipeline | Combine (parent verified on main) | `python -m lattice worker` | `proven end to end` | `tests/reference/parent_verify.py` | A plan's two blocks build, verify and merge in dependency order, then the parent is verified at the origin's main head and closes at it; a verify that reports rework parks the parent after one session; a failed block keeps the parent open with no verify claimed | `verdict` of `multi` asks (the whole ask's outcome; shared with the graph executor) |
| Pipeline | Proof records | `python -m lattice worker` (verify and merge) | `proven end to end` | `tests/reference/worker_verify.py`, `tests/reference/worker_merge.py` | A verify result that leaves a criterion without a row is retried; the merge stage posts the evidence comment and the `evidence/verified` status for the head, and the comment ends in the controller's one verdict line however hostile the verifier's cells | `none` |
| Pipeline | Answering a park | `python -m lattice answer` | `proven end to end` | `tests/reference/worker_owner_answer.py` | A parked issue is answered with one text, requeued, and its next run gets the answer in a fenced block the answer cannot close, at stage answer and at stage build; a not-parked, unknown or empty answer is refused, and `show` and `list` are unchanged | `eval/evidence/parks/answer-*.json` (written when an answer requeues, read by the Parks gate) |
| Substrate | Dispatcher loop | `python -m lattice worker` | `proven end to end` | `tests/reference/worker_build.py`, `tests/reference/worker_ladder.py` | The tick carries an issue from scope to verify through the real worker; the failure ladder is a table of run histories, each with the retry, rework, close or park it must give | `seconds` (the whole ask's), `stop` (the exit code that stopped the whole eval run, else 0) |
| Substrate | Queue, claims, leases | `python -m lattice question`, `change`; claims by `worker` | `component proof only` | `tests/reference/cli_ask.py`, `tests/reference/worker_lease.py` | Through `LocalQueue`, not a command: bodies the HTTP layer refuses are refused writing nothing, an expired or unknown token is fenced and leaves the rows untouched, and the shared stage lease renews through cleanup and fences its loss | `none` |
| Substrate | State and persistence | `python -m lattice.state` | `component proof only` | `tests/reference/sqlite_migration.py` | Through `open_db`, not the command: it upgrades each older version, keeps the rows of a version-9 database, refuses a negative version, rolls back a failed migration and survives racing openers | `none` |
| Substrate | Journal | `python -m lattice worker` | `component proof only` | `tests/reference/worker_journal.py` | The journal functions survive write faults and process kills and bound their reads; no worker command is driven | `none` |
| Substrate | Work graph | `python -m lattice worker` (a plan's blocks publish through it); `lattice.api` | `proven end to end` | `tests/reference/queue_graph.py`, `tests/reference/worker_plan.py` | A dependency closing a cycle is refused, a plan publishes its children and edges together or not at all, and a discovered blocker holds its issue (through `LocalQueue` and the API); `worker` publishes an accepted plan's blocks | `none` |
| Substrate | Graph executor | `python -m lattice worker` | `component proof only` | `tests/reference/graph_executor.py` | Through the worker's claim and settle calls, and its tick for a refused settlement, over a local queue, not the command: fixture plans run block by block in dependency order, each parent goes to verify once its last child is done, a failed child keeps the parent open, a looped plan is a failed run that publishes nothing, a reported blocker with evidence becomes a new block the original waits on, and a plan the queue refuses inside its transaction is a failed run | `verdict` of `multi` asks (the whole ask's outcome; shared with combine) |
| Substrate | Self-healing | `python -m lattice worker` | `no proof` | `none` | An origin down for one claim is waited out, for three it pauses `infra-streak` and the worker's probe clears it; a spent budget and a worker-defect pause are never probed; a `full-ci-not-green` park requeues itself once the gate is green, and an owner park never does. With `providerProbe` enabled, a failed session process is put to the provider probe first | `eval/evidence/parks/probe-*.json` (written when the worker's probe requeues a cleared park, read by the Parks gate) |
| Substrate | Park model | `python -m lattice worker`, `list --parked` | `no proof` | `none` | `list` shows each park with its code, reason, remedy and question, and a code the table lacks with its stored reason; a second turn-limit hit closes the ask as failed naming both limits and the next tick launches no third session | `stages.<stage>.parks` (released runs the owner must answer) |
| Substrate | Runner | `python -m lattice worker` | `component proof only` | `tests/reference/agent_phase.py`, `tests/reference/process_adapter.py`, `tests/reference/write_session.py` | `SessionRunner` and the cleanup functions, not a command: a phase runs in a throwaway clone with a clean environment and leaves nothing, no process or run record survives any way a run can end | `stages.<stage>.runs` (every claim at the stage, session or not; a merge claim runs no session) |
| Substrate | Worker liveness | `python -m lattice worker`, `list` | `no proof` | `none` | A worker is live inside twice its report interval and stale past it, first on the `list` output; a paused worker is listed; a report that meets a busy database does not stop the worker | `none` |
| Substrate | Multi-repo and slots | `python -m lattice worker [--repo]` | `no proof` | `none` | Two profiles in one root each claim only their own project's issues; one served repo down keeps a pause. Parallel slots are off by default (`slots`): two disjoint builds run at once, each slot journals apart, and the file rule refuses an overlapping claim | `none` |
| Intelligence | Provider runner | `python -m lattice worker` | `component proof only` | `tests/reference/claude_runner.py`, `tests/reference/agent_phase.py` | `SessionRunner` runs a Claude session on a stand-in `claude` replaying a recording; a recovered run settles as a failed run | `usage` |
| Intelligence | Claude adapter | `python -m lattice worker` | `proven end to end` | `tests/reference/claude_runner.py`, `tests/reference/worker_answer.py` | `claude_runner.py` decodes the five committed Claude recordings and replays one (`claude-build-tools.jsonl`) through the process entry point, the turn-limit and sandbox-denial ones as decoder coverage only; `worker` answers from a real recorded answer, and on a synthetic usage-limit stream releases the claim as a usage hold and exits 4; no real `claude` runs | `usage` (the `claude` group), `stages.<stage>.tokens` |
| Intelligence | Codex adapter | `python -m lattice worker` (the router picks Codex when it is installed, eligible and has quota headroom; critic and verify prefer it when the writer is another family) | `proven end to end` | `tests/reference/routing_capacity.py`, `tests/reference/worker_verify_routing.py` | `host.json` `codexBin` feeds `SessionRunner`; real read sessions ran through `SessionRunner` on 2026-11-21 (codex-cli 0.171.0); CI runs a stand-in. A continuation, a missing `codex_bin` and a clone with its own `.codex` (`CLONE_CONFIG`) are refused before a process starts, by the one refusal table (`refusal` in `lattice/runner/policy.py`) | `usage` (the `codex` group) |
| Intelligence | Antigravity adapter | `python -m lattice worker` (routes by stage access and tools) | `proven end to end` | `tests/reference/provider_policy.py`, `tests/reference/provider_check.py` | A tool-free call runs under the seatbelt profile with the deny-all hook, as before. A read call with tools or added folders runs on the CLI's own `--sandbox` (`proceed-in-sandbox`, never a `command` allow) under the shared Policy; a write call runs as the agent user without `--sandbox` and with a `command(*)` allow, since without the sandbox that mode refuses every command not allowed: the `lattice-tools` agent lists only file tools, plus shell tools when `Bash` is asked for and write tools at write, and `search_web` never; `/tmp`, `/var/tmp`, the host temp folder, the run's temp folder and the pictures are write-denied to the file tools, and in a read call to the shell too; a write call's shell has the agent user's file permissions only (`docs/agent-user.md`). The CLI must report exactly version 1.5.20 (`PROVEN_VERSION`) or a tool session is refused; a `run_command` that never started (`Command failed to run:`) fails the call. A tool conversation resumes only with its original effective sandbox and workspace. A clone that carries `.agents` is refused by the one refusal table (`refusal` in `lattice/runner/policy.py`). The real CLI was run on 2026-11-29; CI runs a stand-in | `usage` (the `antigravity` group) |
| Intelligence | Quota sensors | `python -m lattice worker` (a stale reading is refreshed before routing) and the Connections page | `proven end to end` | `tests/reference/routing_capacity.py`, `tests/reference/claude_session_quota.py`, `tests/reference/connections.py` | `collect_quota` (`lattice/worker/quota_refresh.py`) caches each provider's usage windows; the router reads only readings under `QUOTA_TTL` old (`_live_quotas` in `lattice/worker/routing.py`). Claude falls back to the windows its own sessions report when its usage read has none | `none` |
| Intelligence | Router | `python -m lattice worker` (every session's route comes from `route()`) | `proven end to end` | `tests/reference/worker_scope.py`, `tests/reference/worker_build.py`, `tests/reference/worker_verify.py` | Through `worker`, the build launches at the table row of the difficulty the scope rated (low: claude-sonnet-5-5, medium; high: claude-opus-5-5, high), a stored legacy scope's model word picks the row (opus high, sonnet medium) and its effort is ignored, and the verify at the highest of its rating, the build's and the build's recorded difficulty; quota admission and spreading by headroom are proven in `tests/reference/routing_capacity.py` (`route()` in `lattice/worker/routing.py`) | `none` |
| Intelligence | `decide()` | `python -m lattice worker` | `proven end to end` | `tests/reference/worker_build.py` | A stage stop that asks a question is put to one tool-free session per question, offered the session's options (or proceed on the most reasonable reading) and a fixed owner-only option; a verdict inside the options at 0.8 or more releases the park as `oracle: answered` and the next prompt quotes it as a binding decision; owner-only parks once with oracle verdict `owner-only`; any other verdict is a retry that binds nothing; a second question at the stage closes the ask; `log --replay` fails on an edited log; the proofs drive a decided, an undecided and an owner-only question in `worker_build.py`, and `log --replay` is not proven | `none` |
| Intelligence | Context store | `python -m lattice worker` | `no proof` | `none` | A block's brief holds its parent's, dependency's and project's entries and nothing else, and a superseded entry drops out, and a follow-up with no evidence is refused (through `LocalQueue`); `worker` puts a verified block's criteria and follow-ups in the dependent's build prompt | `none` |
| Intelligence | Shepherd / PM | `python -m lattice worker` | `proven end to end` | `tests/reference/worker_verify.py`, `tests/reference/parent_verify.py` | A build may ask up to three questions through the pinned `ask` tool and each is put to one no-tools session; the PM runs one tool-free session after a root parent's done, files what its policy accepts at backlog and refuses the rest by name; the proof shows only that a build prompt carries the `ask` tool and that the PM files one follow-up, not the three-question limit or its refusals | `none` |
| Intelligence | Autopilot | `python -m lattice worker` | `proven end to end` | `tests/reference/worker_verify.py` | A rebuild after a rework launches one difficulty tier higher and a session after a turn-limit hit gets twice the turns, only while every raised field is inside the envelope (`host.json`'s `autopilot`, `high` and 400 when absent); a launch with a proposal is logged before it starts, and after `autopilot undo` the autopilot changes no later launch of the issue (the core verify rule still applies: the verify of a build that launched at high still launches at high) | `none` |
| Intelligence | Auditor | `python -m lattice audit`; `worker` | `proven end to end` | `tests/reference/parent_verify.py` | The command files findings whose evidence is a file at the commit read at backlog and refuses the rest by name; one read-only session starts after a published root parent's verify settles done, within the ask's token allowance; the proof drives only the worker's audit finding nothing, and the `audit` command, its filing and refusals and the allowance are not proven | `none` |
| Intelligence | Skills library | `python -m lattice worker` | `proven end to end` | `tests/reference/worker_skills.py` | The wheel ships the pinned skills intact, the shipped guard runs, the worker checks the pins at start and the answer session's prompt quotes the protocol, code-rules and answer skills | `none` |
| Surfaces | HTTP API | `python -m lattice.api` | `no proof` | `none` | The installed server starts and refuses bad configuration; each JSON read route the UI calls matches the body committed for the UI's types; insights, pictures and the UI's actions answer over HTTP; the API serves the database the worker lives on | `none` |
| Surfaces | Auth | `python -m lattice.auth bootstrap-owner`; the sign-in routes of `lattice.api` | `no proof` | `none` | The owner is bootstrapped by the command; sign-in runs over loopback HTTP against a synthetic GitHub server, native and browser; the store refuses a foreign database; the UI export is served only to a signed-in session (an anonymous one is sent to sign in, a wrong `Host` is refused) | `none` |
| Surfaces | React UI | `pnpm check` in CI (`.github/workflows/pr.yml:24`) | `types only` | `none` | `pnpm check` lints, type-checks the UI's sources with `tsc` and builds it; no rendered page is driven and no API route body is checked against the UI's types | `none` |
| Surfaces | Notifications | `python -m lattice worker` (with `pushUrl`) | `no proof` | `none` | One POST to `pushUrl` for a park, a done answer, a merge and a pause the worker gives up on, never repeated; a refused URL exits 2; a failing receiver costs one `push failed` line a try and changes nothing else | `none` |
| Surfaces | Insights and observability | `python -m lattice list`, `show`; `GET /api/insights` | `no proof` | `none` | `list` shows each open issue and park, `show` ends with the seconds and usage of the issue and every issue beneath it, the insights route returns the numbers worked out by hand, and a direct call of `source_story` keeps a merge step that brought the branch up to date | `none` |
| Surfaces | Service and supervision | `python -m lattice service install`, `deploy`, `pause`, `resume` | `no proof` | `none` | The plist has one label per root; a crash restarts the worker and a pause keeps it down (launchd, on macOS only); `deploy` moves the link once per commit and a running worker hands itself over (exit 5; launchd's restart is not proven); `pause` stops the worker and `resume` clears it; a lease expired in a sleep is fenced | `eval/evidence/unattended/*.json` (one per worker invocation, read by the Unattended gate) |
| Surfaces | Any repo | `python -m lattice onboard`, `eval` | `no proof` | `none` | `onboard` reads a repo's CI on two PRs and exits 2 naming the cause for a gate that stays green on the break PR, a cancelled run, two gate runs or no reviewer run, writing an onboard record each time; the proof runs one repo through `onboard` and `eval` and makes the second repo's row and record as copies; `gate any-repo` judges the two from those rows and records | `repo`, `contract`, `merged` of each ask; `eval/evidence/any-repo/onboard-*.json` |
| Surfaces | Safe gate | `python -m lattice onboard`, `gate safe` | `component proof only` | `tests/reference/write_session.py` | Through the session runner, not `onboard` or `gate safe`: a build session's planted push to main is blocked, `git credential fill` gives nothing in a build or verify session, a push to an endpoint demanding credentials and `gh pr create` fail for lack of one, and the parser reads each session's result | `eval/evidence/safe-app/*.json` (identity and boundary records, read by the Safe gate) |
| Surfaces | Eval harness and gates | `python -m lattice eval`, `gate` | `no proof` | `none` | `eval` runs the asks through the worker and the held-out acceptance command decides each verdict; an ask the worker parks is no evidence; `gate` judges the eight gates from the newest record, the gates' evidence records and the thresholds and refuses a bad gate name or threshold; asks are listed without their acceptance commands, and a fixture is put back to its tag | `verdict`, `stop`, `asksSha256` |
| Surfaces | Lattice's own CI | the PR workflow (`.github/workflows/pr.yml`), which runs `bash tests/reference/run.sh` | `no proof` | `none` | `run.sh` scheduling, fixture ownership and failure handling against a fake `uv`; the workflows in `.github/workflows` are not driven | `none` |
