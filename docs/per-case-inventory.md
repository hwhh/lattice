# Per-case inventory (M1 block 5)

Every per-case branch in the code `python -m lattice` reaches, in `lattice/state/park.py`, and in the per-case paragraphs of `docs/python-mvp.md`, with a verdict from the gap-closing plan's decision rule. M4 block 1 carries the verdicts out.

- Lines are from main at `88d3b08`; the rows were written then. **Current state (2026-12-05):** `PARKS` holds 9 codes, and `tests/reference/queue_graph.py` asserts that exact set, so a new per-case code is a deliberate change. `pr-identity`, `pr-closed`, `head-moved`, `merged-unverified` and `not-ready` are deleted too (c4 of the self-settling parks plan): those stops close the ask with a reply, or send a moved head back to verify. `rework-cap` is deleted (the run-cap progress test covers it: the same failure signature twice parks). `base-no-required-checks`, `base-not-strict`, `main-not-green` and `push-refused` are deleted: one `prerequisites` park names every missing fact (`ruleset`, `main-green`, `workflow-push`, read live by `lattice/stages/facts.py`), and `lattice onboard --repo <project>` prints the same facts with their owner steps. CI is optional, declared by the base branch's main workflow.
- **Hit** means a real run on the Python system took the branch (it refused, retried, parked or sent back). A check that only passed does not count. The record is the LAT-1 to LAT-9 run notes, kept outside this repository. "No record" means the record does not show it, not that it never happened.
- **In flight** means the PR on `chunk/reach-1` changes the row: it deletes the evidence command match in `lattice/stages/verify.py`, and in `lattice/gate/merge.py` a bot's review threads get one fix round, then the controller resolves them.
- **Verdicts**, tried in order: Delete (no real run hit it and nothing on the finish line needs it); Generalise (it becomes a row or a parameter of a mechanism that already exists); Judge (a fresh agent returns one verdict from a fixed set, with evidence, and code checks the verdict); Keep (it protects correctness).

## 1. Owner parks and retry reasons the worker emits

Every park goes out through `owner_park` (`lattice/stages/results.py:76`), `park` (`results.py:81`) or a bare `Park(...)`, and is released as kind `owner` (`lattice/dispatch/settle.py:62`). Every `Retry` goes through the failure ladder (`settle.py:114`).

### Parks

| # | Case | Where | What produces it, what it does | Hit | Verdict | Reason |
| --- | --- | --- | --- | --- | --- | --- |
| P1 | `needs-input` (build or verify) | `lattice/stages/results.py:81`, `lattice/stages/build.py:101`, `lattice/stages/verify.py:81` | The session reports `needs-input`. Parks with the session's questions, plus the controller's own question first when there are none. | No worker record. k22's scratch session, not a stage, returned `needs-input`. | Judge | Whether the question can be answered from the ticket and repo needs reading. Fixed set: the answer stage's existing oracle verdicts `answered` (with citations), `owner-only`, `unknown` (`lattice/worker/oracle.py:21`). Only `owner-only` and `unknown` reach the owner. |
| P2 | `blocked` (build or verify) | `results.py:81`, `results.py:84` | The session reports `blocked`. Parks with "It is blocked: <blocker title>" first. | No record | Generalise | Absorbed by release kind `blocked` (`lattice/state/settlement.py:273`), which files an evidenced blocker and waits on it. That is M3 block 9. It must keep this: a blocker with no evidence still parks for the owner (`settlement.py:286-287`), so agent text alone never files work. |
| P3 | `needs-input`, reason `needs more than one PR` | `lattice/stages/scope.py` | The scope sets `plan: true`. Parked with "Lattice does not plan yet". | No record | Deleted | F5 block 6: the scope claim plans it in the worker. |
| P4 | `unanswered` | `lattice/stages/answer.py:73-80` | The oracle verdict is not `answered`, or a citation fails a re-check (`lattice/worker/oracle.py:261`). Closes the question with the reply `could not answer with citations: <diagnosis>` (the code is deleted from `PARKS`; stored ones still read); a citation the controller refused is first retried once (reason `answer refused: <diagnosis>`, which the next session is told), and closes when the retry is refused too. The session's own `unknown` closes at once. | LAT-2, LAT-6 (`owner-only`) | Keep | This is the Answers gate's bad input: an uncited answer closes. |
| P5 | `rework-cap` | `lattice/stages/build.py:23-28`, `build.py:84`; `lattice/worker/ladder.py:13`, `ladder.py:228` | Verify and merge together have sent the issue back 3 times. Parks at build with the latest finding, and no session starts. | LAT-7 (three merge send-backs on reviewer nits) | Deleted | Absorbed by the run-cap progress test (`ladder.py`: `SAME_CAP` 2, `BACKSTOP_CAP` 6): a rework is a failure event with its own signature. No `rework-cap` code or `REWORK_CAP` remains in `lattice`. Still kept: the check before a rebuild session starts, and the latest finding in the question. |
| P6 | `pr-closed` (rebuild) | `build.py:58-69` | A rebuild's PR is not OPEN. Parks with no session. | No record. The read ran with OPEN in LAT-4 and LAT-7. | Generalise | Reuses only `_settled`'s state stops (`lattice/gate/merge.py:46-51`): one code for "the PR is not the one built or verified", with the field and both values in the question. It must keep this: a merged PR still parks here and is never adopted. `_settled`'s adoption of a PR merged at `head` (`merge.py:44-45`) is safe only at merge, where `head` is the verified head; at a rebuild, `head` is a head that was just sent back. **Done (c4):** this stop closes the ask as failed, with a reply naming the PR's state; its park code is deleted. |
| P7 | `pr-closed` (verify) | `verify.py:68-69` | The PR is not OPEN before verify starts. | No record | Generalise | Same as P6: `_settled`'s stop rows only. It must keep this: a merged PR parks at verify and is never adopted; here `head` is the build head, which nothing has verified yet. **Done (c4):** this stop closes the ask as failed, with a reply naming the PR's state; its park code is deleted. |
| P8 | `head-moved` (verify) | `verify.py:70-71` | The PR head is not the build head before verify starts. | No record | Generalise | Same as P6: `_settled`'s stop rows only, never its adoption (as P7). **Done (c4):** this stop closes the ask as failed, or for a head ahead of the verified one goes back to verify as `moved@<head>`, by the one rule in `lattice/stages/moved.py`; its park code is deleted. |
| P9 | `pr-identity` | `merge.py:42-43` | The PR's base is not the profile's base branch. This stop runs first. | No record | Generalise | Becomes one stop row of `_settled` under the single code. The target check stays: it is the merge pin's other half. It must keep running before the adoption, so a PR merged into another branch is never recorded as done. **Done (c4):** this stop closes the ask as failed, with a reply naming the PR's state; its park code is deleted. |
| P10 | `merged-unverified` | `merge.py:47` | The PR was merged at a head other than the verified one. | No record | Generalise | One stop row of `_settled`. **Done (c4):** this stop closes the ask as failed, with a reply naming the PR's state; its park code is deleted. |
| P11 | `pr-closed` (merge) | `merge.py:48` | The PR is closed and not merged. | No record | Generalise | One stop row of `_settled`. **Done (c4):** this stop closes the ask as failed, with a reply naming the PR's state; its park code is deleted. |
| P12 | `head-moved` (merge) | `merge.py:49` | The PR is open at another head. | No record | Generalise | One stop row of `_settled`. **Done (c4):** this stop closes the ask as failed, or for a head ahead of the verified one goes back to verify as `moved@<head>`, by the one rule in `lattice/stages/moved.py`; its park code is deleted. |
| P13 | `not-ready` | `merge.py:101-102`; `lattice/gate/ready.py:19`, `ready.py:73-74` | `pr-ready` exits 3, or gives a reason class of `closed` or `unknown`. That covers workflow and CODEOWNERS changes. | No record | Generalise | The workflow and CODEOWNERS case becomes `approve-merge` only if `ownerPaths` holds `.github`, `CODEOWNERS` and `docs/CODEOWNERS` (M1 block 4). `pr-ready` refuses CODEOWNERS in all three of GitHub's places (`lattice/ai_skills/scripts/pr-ready:97`), but `_owned` (`merge.py:54-58`) matches only an exact path or a parent directory, so `.github` alone misses a root or `docs/` CODEOWNERS. `closed` is already re-read through `_settled` (`merge.py:114`). The rest is one row of `_KIND`. **Done (c4):** this stop closes the ask as failed, with a reply naming the PR's state; its park code is deleted. |
| P14 | `approve-merge` | `merge.py:85-92`, `merge.py:132-134` | The PR changes a path under `ownerPaths`. Parks before any comment or merge. | No record | Keep | G3 and M1 block 4: no agent merges its own exam. |
| P15 | `full-ci-not-green` | `merge.py:124-126`, `merge.py:138-139` | After `ready`, the profile's `gateCheck` is not exactly one completed, successful run at the verified head. | No record | Keep | It checks `pr-ready`'s claim against the check run itself. M4 block 4 moves the wait for green ahead of verify. |
| P16 | `run-cap` | `lattice/dispatch/settle.py:114-125`; `ladder.py:237-245`, `ladder.py:288-292` | The same failure 3 times, or 6 failures of any kind, in one window. Parks with a generic question and both signatures. | No record of a run-cap park. LAT-3's failure window reached 5 events (`author`, two `evidence command`, the 403, the 401), one short of the backstop of 6. The infra streak peaked at 2 (LAT-3, LAT-4). | Keep | The one bound on repeated failure, and the mechanism P5, R3 and R6 fold into. |
| P17 | `live check failed` | `lattice/stages/verify.py` (`_failed_live`), `lattice/state/settlement.py` (`_repair_release`) | A live check finds the merged change broken. It is no park: it files one repair `change` at the ask's own discovery depth, the ask depends on it and returns to todo at `verify`, and its live check runs again once the repair is done. A second failed check, or a repair's own, closes the ask as failed with a reply. | `tests/reference/worker_owner_answer.py` | Keep | Replaces the `needs-input` park that asked the owner to choose fix forward or revert. |

### Retry reasons

| # | Case | Where | What produces it | Hit | Verdict | Reason |
| --- | --- | --- | --- | --- | --- | --- |
| R1 | `oracle protocol error`, `invalid oracle output`, `oracle process failed` | `lattice/dispatch/tick.py:95-100` | `_work`'s table that maps a session exception to a retry. | No record | Keep | One table maps the same exception to the same outcome for every stage. |
| R2 | `controller git failed: <git error>` | `tick.py:101-104` | A `RunDirError` from controller git, for example `base branch <name> not found` (`lattice/runner/rundir.py:100`). | No record. LAT-8 added the base-branch message as a change; no run hit it. | Keep | A failed fetch counts toward the infra pause and its probe. |
| R3 | `agent text is not valid unicode` | `settle.py:85-88` | A lone surrogate in an outcome's text. | No record | Generalise | Absorbed by R4's rule: whatever the queue's own validator refuses becomes a retry. It must keep the refusal of text SQLite cannot store: the validators do not refuse a lone surrogate today (`request_text`, `lattice/state/queue_inputs.py:36-41`; ledger follow-up 9), so that check moves into them first. |
| R4 | `the queue would refuse this outcome` | `settle.py:66-89` | The queue's validators (`completion_input`, `release_input`) refuse the body that `settle` would send. | No record | Keep | A refused body would stop the worker with the run journaled and re-run it on every restart (#502). |
| R5 | `invalid scope output`, `malformed build result`, `malformed verify result` | `scope.py:50-51`, `build.py:97-98`, `verify.py:77-78` | The session's output fails its role's model. | No record | Keep | Code checks an agent's output against its schema. |
| R6 | `scope has no done_when` | `scope.py:54-55` | The scope's `done_when` list is empty. | No record | Generalise | A non-empty `done_when` becomes part of the scope schema (`lattice/worker/scope.py:194`, `scope_transport_schema` at `:162`), so the case falls under R5. It must keep the refusal in `_parse` (`lattice/worker/scope.py:200`), not only in the transport schema the CLI is given. |
| R7 | `the issue has no scope`; `the issue has no scope or build run`; `the issue has no verified run` | `build.py:87-88`, `verify.py:58-59`, `merge.py:149-150` | The run history lacks the stage before this one. Stage transitions cannot produce that history. | No record | Delete | An impossible history is a defect. `tick.py:105` already pauses the slot `worker-defect` for one. |
| R8 | `the build session reported an infra block`; `the verify session reported an infra block` | `build.py:99-100`, `verify.py:79-80`; the status values at `results.py:29`, `results.py:59` | The session claims its environment broke. | No record | Delete | An unchecked self-report should not drive the infra streak. A real outage already surfaces as R1 or R2. |
| R9 | `PR check failed: <field>` | `build.py:71-81`, `build.py:107-108` | GitHub does not bear out the PR the build claims. The fields are `pr`, `state`, `headRefName`, `headRefOid`, `baseRefName`, `author`, `isCrossRepository`, `baseCommit`. | LAT-3 `author` (planted), LAT-9 `headRefOid` | Keep | It checks the claim against the artifact. |
| R10 | `GitHub call failed: <error>` | `results.py:92-94`; called at `build.py:66`, `build.py:106`, `verify.py:63`, `merge.py:154` | Any `gh` call of the controller fails. | LAT-3: HTTP 403 on commit statuses, HTTP 401 on `pr view` | Keep | The one GitHub failure mapping. LAT-3 shows that 401 and 403 never clear by retrying, so M4 puts them in the `owner` class. |
| R11 | `invalid answer checkout head` | `answer.py:95-96` | The answer actor's head is not 40 hex characters. | No record | Delete, done (cleanup 2026-11-15) | `base_head` already refuses a head that is not a commit (`rundir.py:102`). |
| R12 | `verify rework findings: criterion` | `verify.py:36-38` | A `rework` has no findings, or a finding names neither a criterion nor `none`. | No record | Generalise | Becomes a validator on `VerifyResult` (`results.py:56`), like `BuildResult._opened` (`results.py:35`), so the case falls under R5. The empty-findings half guards an index (`verify.py:39`, `build.py:27`). Only that half can move into the model. The criterion half needs the scope's ids (`verify.py:87`), so it stays in the stage. |
| R13 | `verify changed the tree: <paths>` | `verify.py:83-85`; `rundir.py:145` | The verify work tree differs from the build head. | No record | Keep | It checks the verifier's artifact. Safe gate. |
| R14 | `verify result not proven: head` | `verify.py:30` | The verdict names another head. | No record | Keep | It checks the claim against the artifact. |
| R15 | `verify result not proven: pull request` | `verify.py:30`, `verify.py:90` | A second PR read after the session finds the PR not OPEN at the head. **Done (c4):** the read now comes before either verdict is judged, by the one rule in `lattice/stages/moved.py`, so this retry reason is gone: the ask closes, or a head ahead goes back to verify. | No record | Keep | Without it, a PR merged at the build head during the verify session would advance to merge, and `_settled` would adopt it as done (`merge.py:44-45`) with no owner-path check, no evidence comment, no `pr-ready` run and no gate check. Proof case `merged-after` (`tests/reference/worker_verify.py:203-213`) pins this. |
| R16 | `verify result not proven: evidence criteria` | `verify.py:31` | The evidence rows do not cover exactly the criteria ids. | LAT-4, twice, before #511 | Keep | The coverage check the owner's F2 answer kept. |
| R17 | `verify result not proven: evidence command` | `verify.py:32` | An evidence command does not match a recorded Bash call. | LAT-3 twice, LAT-8, LAT-9 | Delete, done (#519) | In flight. It refused 6 true verdicts and caught nothing. |
| R18 | `pr-ready failed: <reasons>` | `merge.py:103-104`; `ready.py:65`, `ready.py:76`, `ready.py:90`, `ready.py:92` | `pr-ready` cannot run, times out, or gives no parseable answer. | No record | Keep | A broken tool is a failed run, bounded by P16. |
| R19 | `pr-ready did not settle before the deadline` | `merge.py:106-122` | The PR is still waiting after an hour. | No record. The waits in LAT-7 to LAT-9 settled. | Keep | Bounds how long the one slot is held. |
| R20 | `the merge call did not merge the PR` | `merge.py:145` | The PR read after `gh pr merge` shows it not merged. | No record | Keep | It checks the merge claim against GitHub. |
| R21 | `interrupted` | `tick.py:46-62`, `tick.py:23` | A journaled run left by a killed worker is released as one failed run. | No record. The lead's SIGINTs landed between runs. | Keep | Journal recovery under leases. |
| R22 | Merge send-back to build (`rework@<head>:<reason>` with threads) | `merge.py:96-100`; `lattice/stages/handoff.py:32-40` | `pr-ready` gives class `rework`. The run stores the reasons and up to 10 waiting threads. | LAT-7, three times | Keep | In flight: a bot's threads get one fix round, then the controller resolves them. |
| R23 | Verify send-back to build (`rework@<head>:<finding>`) | `verify.py:39`, `verify.py:88-89` | Verify returns `rework`. | LAT-4 (the planted change was caught) | Keep | This is the adversarial check. |
| R24 | A retried session is told the last refusal | `handoff.py:43-59` | The prompt ends with the previous retry's reason when that retry was at the same stage. | Batch 1: LAT-8 and LAT-9 were each accepted on the next session | Keep | Without it a retry repeats its mistake (checkpoint 2 F3). |

## 2. Leftover park codes in `lattice/state/park.py`

At `88d3b08`, `_PARKS` (`lattice/state/park.py:30-63`) held **32** codes; it is now `PARKS` with 9, and every leftover code below is gone. The Python worker emits 10 of them: `needs-input`, `blocked`, `unanswered`, `run-cap`, `pr-identity`, `pr-closed`, `head-moved`, `full-ci-not-green`, `approve-merge`, `rework-cap`. **22 are leftover.** Two codes the worker does emit are not in the table, `not-ready` (`merge.py:102`) and `merged-unverified` (`merge.py:47`), so the lookup gives them label `None` and action "Investigate" (`park.py:68`). The effect is small. Every worker park carries a question (`results.py:76-78`, `settle.py:62-63`), so wherever a record is passed (the board at `lattice/state/board.py:33`, owner retries at `lattice/state/retry.py:31`), `park_remedy` returns "has a question" and "Answer" (`park.py:69-72`). The board therefore shows a generic label for these two codes instead of one of their own. The only lookup by code alone is `reply_to_park` (`lattice/state/planner.py:74`), which refuses these parks just as it refuses the table's "Review PR" codes.

The table and its helpers are read only by `board.py`, `work.py`, `planner.py`, `retry.py` and `trace*.py`, and only `lattice/api` imports those modules. From `python -m lattice`, `park_remedy` is never called. The CLI reaches `park.py` for `parse_park_record` (`lattice/localqueue/queue.py:23`) and, through `answer`, for `answer_park` and `current_park`.

No leftover code has a Python emitter, so none has a record.

| # | Code | Where | Node's meaning (label, action) | Verdict | Reason (what covers it now, or why nothing on the finish line needs it) |
| --- | --- | --- | --- | --- | --- |
| L1 | `brief-invalid` | `park.py:31` | build ticket malformed, Send to planner | Delete | Python has no build ticket. A malformed scope is R5. |
| L2 | `planning-blocked:output` | `park.py:32` | planner failed twice on bad output, Plan again | Delete | M3's plan stage parks with `needs-input` (P1). A bad output is R5, bounded by P16. |
| L3 | `planning-blocked:critic` | `park.py:33` | the critic blocked the plan, Plan again | Delete | M3 block 5: a must-fix still open becomes one owner question, which is P1. |
| L4 | `planning-blocked:admission` | `park.py:34` | needs a call before planning, Edit description | Delete | No admission step. |
| L5 | `planning-blocked:needs-input` | `park.py:35` | the planner has a question, Answer | Delete | P1. |
| L6 | `planning-blocked` | `park.py:36` | planning blocked, Edit description | Delete | P1 or P16. |
| L7 | `refused` | `park.py:38` | blocker refused, Answer | Delete | The blocker flow is P2's release kind `blocked`. |
| L8 | `replan-refused` | `park.py:40` | replan refused, Investigate | Delete | No replan in Python (S30, S32). |
| L9 | `plan-changed` | `park.py:41` | plan changed since the build, Investigate | Delete | No brief hash check in the worker (S41). |
| L10 | `no-build-record` | `park.py:42` | build record missing, Investigate | Delete | R7, which is itself deleted. |
| L11 | `no-verify-record` | `park.py:43` | verify record missing, Investigate | Delete | R7. |
| L12 | `already-published` | `park.py:44` | plan already published, Investigate | Delete | `publication=` has no Python caller. M3 block 6 decides its own refusal: a queue refusal of a published plan is a failed run through settle. |
| L13 | `parent-no-done-when` | `park.py:45` | published plan has no done_when, Investigate | Delete | M3 block 4 requires a Done-when per block in the plan itself. |
| L14 | `depth-cap` | `park.py:46` | plan depth cap, Split the ask | Delete | M3 block 4 plans one level; `plan-check` refuses deeper plans. |
| L15 | `complete-body-invalid` | `park.py:48` | result rejected, Investigate | Delete | R4: a refused body is a retry. |
| L16 | `stale-base` | `park.py:49` | branch lacks latest main, Investigate | Delete | R9 `baseCommit`. |
| L17 | `turn-ceiling` | `park.py:51` | used all turns twice, Split the ask | Delete | A capped session is R1 or R5, bounded by P16. |
| L18 | `repo-not-live` | `park.py:52` | repo not live, Investigate | Delete | The profile is always `live=True` (`lattice/worker/profile.py:176`). |
| L19 | `checks-timeout` | `park.py:57` | checks timed out, Check CI | Delete | R19. |
| L20 | `main-red` | `park.py:58` | main red after the merge, Check CI | Delete | M3 block 8 makes a red main a pause that requeues, not a park. |
| L21 | `too-many-threads` | `park.py:59` | too many open threads, Review PR | Delete | `open_threads` passes the builder at most 10 threads (`lattice/runner/github.py:204`). `pr-ready` still refuses a PR while any thread is waiting by its own rule, so nothing merges past the cut. |
| L22 | `ready-owner` | `park.py:60` | PR needs an owner decision, Review PR | Delete | P13. |
| L23 | `PARK_RECURRING_HINTS` (`already-published`, `depth-cap`) | `park.py:24-28` | "Sending it back would stop it again." | Delete | Both codes are deleted (L12, L14). |
| L24 | `park_remedy` with its default "Investigate" and `PARK_INPUT_ACTIONS` | `park.py:20-22`, `park.py:66-73` | Maps a code to a label and an owner action. | Generalise | After M4 the action follows the park's class (`owner`: Answer; `cause-clears`: none), not a table of 32 codes. The two codes missing from the table then need no row of their own. It must keep two things for `approve-merge`: the refusal to requeue on a description edit (L26, `reply_to_park`, `planner.py:94`), and the hint that only the exact line `approve <head>`, at the head being merged, approves a merge. An answer requeues it today, like any owner park with questions (`answer_park`, `park.py:216-256`), and the merge stage parks it again. |
| L25 | Per-code branches in the API-only readers: recurring hints (`lattice/state/work.py:38-39`, `lattice/state/retry.py:28`; still in the code, for two codes no worker emits); the `brief-invalid` branch of `send_to_planner` and the `rework-cap` replan trigger in `trace_story.py` are deleted | as listed | Node-era UI behaviour for single codes. | Delete | They branch on deleted codes (L1, L23) or on a replan Python never makes. M8 rewires the readers. |
| L26 | The `approve-merge` branches in the API-only readers: the hint (`work.py:42-43`), the refusal to requeue on a description edit (`reply_to_park`, `planner.py:94`) | as listed | Tells the owner to answer with the exact line `approve <head>`; at the same head that approves, anything else re-parks. | Keep | `approve-merge` is emitted and kept (P14). These branches match its behaviour (F7's hint fix). |

## 3. Special-case checks and defensive guards

| # | Case | Where | What it does | Hit | Verdict | Reason |
| --- | --- | --- | --- | --- | --- | --- |
| S1 | `_settled`'s order: target first, then merged at the verified head is done, then the stops | `merge.py:38-51` | Decides from one PR read whether to adopt the PR, park, or go on. | No record. Every real read found the PR open at the verified head, or merged by the controller's own call. | Keep | The merge pin. P9 to P12 fold into it as stop rows. P6 to P8 reuse only the stop rows. Adopting a PR merged at `head` stays merge-only, because only there is `head` the verified head. |
| S2 | The PR read right before the merge call | `merge.py:140-143` | The decision to merge rests on a read made in the same breath. | No record (it passed in each merge) | Keep | `gh pr merge` pins the head, not the target branch. |
| S3 | A `pr-ready` report made at another head is a wait | `merge.py:113-116` | Never acts on a report about another head. | No record | Keep | The merge pin. |
| S4 | The `reviewer-missing` code is overridden to a wait | `ready.py:77` | One code is mapped against its class. | No record | Generalise | Becomes a by-code row of `_KIND` (`ready.py:19`). |
| S5 | An unknown `pr-ready` class parks | `ready.py:19`, `ready.py:77` | An allowlist: a class the table does not know never merges. | No record | Keep | An unknown class never leads to a merge. |
| S6 | The evidence comment is skipped when the status already succeeds | `merge.py:75-78` | A claim re-run after a crash does not post twice. | No record | Keep | Idempotent publish. |
| S7 | Evidence cell cleaning and the 30-row cut | `merge.py:24-35` | Each cell is one printable code span, so no `@name` or `#n` notifies anyone. | Ran on every merged PR | Keep | Agent text never acts on GitHub. |
| S8 | The owner-path rule: entry validator, matcher, and file-list retries (empty list, 3,000 files or more) | `profile.py:154-159`; `merge.py:54-58`; `github.py:150-154` | Feeds P14. A short or empty file list is a retry, never a merge. | No record | Keep | Without it P14 fails open. |
| S9 | `ghBin` and `jq` on the merge PATH, checked at start | `ready.py:51-58`; `lattice/cli/worker.py:96-97` | `pr-ready` must run as the controller's own `gh`. | No record | Keep | Otherwise the merge runs under the wrong login. |
| S10 | Tree check through a fresh git directory | `rundir.py:145-167` | Compares the work tree with the commit, never reading the session's own `.git`. | No record | Keep | The base of R13. Its accepted holes are D6. |
| S11 | Work tree opened before the check (symlink, not a directory, too deep) | `rundir.py:170-188` | A session-made tree that cannot be opened is a retry, not a worker defect. | No record | Keep | Never chmods outside the run. |
| S12 | Usage hold | `lattice/worker/oracle.py` (`OracleUsageLimit`), `lattice/runner/claude.py` (`_usage_limit`); `tick.py:93-94`; `settle.py:101-103`; `cli/worker.py:40`, `cli/worker.py:45` | The provider's window is spent. The claim is released with no strike, the worker waits 300 s, and `--until-idle` exits 4. | No record | Keep | The quota gate (M7) builds on it. |
| S13 | Infra pause streak | `ladder.py:15`, `ladder.py:288-292`; `settle.py:23-29` | Three failed runs in a row pause the slot. The failure that trips the pause waits instead of parking. | No pause on record. The streak reached 2 (LAT-3, LAT-4). | Keep | G4. It is the prototype of the `cause-clears` class. |
| S14 | Auto-resume and its budget | `cli/worker.py:42`, `cli/worker.py:105-121`; `lattice/worker/journal.py:163`, `journal.py:194` | Probes GitHub every 10 s and clears an `infra-streak` pause, at most 3 times without a success. | No record | Keep | G4. Its probe tests GitHub only, not Claude. |
| S15 | `worker-defect` pause, and its rank over `infra-streak` | `tick.py:105-107`; `journal.py:50`, `journal.py:167-170`, `journal.py:179` | Any other exception in a stage pauses the slot and re-raises. `write_journal` keeps a `manual` pause (`worker-defect`) over a later `infra-streak` one (`settle.py:23-29`), so `_healed` (`cli/worker.py:110-121`) never auto-resumes a defect. | No record | Keep | A defect stops the worker instead of looping it. The rank is covered by `tests/reference/worker_journal.py:232` ("manual beats probes"). |
| S16 | Journaled-run recovery | `tick.py:46-62`; `lattice/worker/lease.py:113-140` | A run with no claim is released free. A run with a claim counts one failure (R21). | No record | Keep | Leases. |
| S17 | Fenced claim | `tick.py:79-81` | The lease was lost: the run is dropped and nothing is counted. | No record | Keep | Fencing. |
| S18 | Sweep refusals (`runs/` mode and owner, unexpected entry, cleanup unproven) | `rundir.py:206-231` | Claims nothing until every leftover's process group is proven gone. | No record | Keep | No two sessions share a slot. |
| S19 | Controller clone's origin check | `rundir.py:89-91` | Refuses a clone whose origin is not the profile's repository. | No record | Keep | The controller never fetches from the wrong repository. |
| S20 | Claim order `merge, verify, build, plan, answer` | `tick.py:21`, `tick.py:39-42` | The work nearest to merge is claimed first. | Batch 1: questions are claimed last, so LAT-5 waited 38 min | Keep | One slot. M7 revisits it. |
| S21 | One slot per stage | `lattice/localqueue/queue.py:31`; `lattice/state/queue.py:166-174` | Capacity 1 per stage. | Ran in every run | Keep | One journal per slot (M7 block 1). |
| S22 | Stage `paused` flag | `state/queue.py:166`, `state/queue.py:174` | Only `lattice/api/activity.py:155` sets it. | No record | Keep | Re-verdicted in the cleanup of 2026-11-15. The CLI's claims honour it: `LocalQueue` claims through `claim_next`, where `available = not paused` (`state/queue.py:166-174`). `PATCH /api/stages` (`lattice/api/app.py:178`) sets it: the UI's team and stage pause, which is the owner's pause control (G5). |
| S23 | `_requeue_waits` | `state/queue.py:104-117`, `state/queue.py:215` | Requeues releases of kind `wait`. | No record | Delete | The worker never releases kind `wait`. |
| S25 | Release kind `wait` | `lattice/state/release_inputs.py:82`; `settlement.py:323`, `settlement.py:347` | Accepts a wait release with a code. | No record | Delete | The worker sends only `owner`, `retry` and `usage`. |
| S26 | Owner release carrying an `oracle` answer | `release_inputs.py:53-69`, `release_inputs.py:104-105`; `settlement.py:327-344` | Stores a park already answered by the oracle and requeues it. | No record | Generalise | Becomes how P1's Judge verdict `answered` is stored, not a separate branch. It must keep this: every citation is re-checked by `judge_oracle` (`oracle.py:261`) before the release, because this release requeues the issue with no owner and checks only the shape. |
| S27 | Outcome bounds: 5 questions, 4,000/300/1,000-character cuts | `settle.py:32-52` | Cuts agent text to what the queue accepts. | No record | Keep | Part of R4's rule. |
| S28 | A stage that returns something other than an outcome | `tick.py:88-89` | A `TypeError`, which leads to S15. | No record | Keep | A defect (#496). |
| S29 | `plan_capped`, `plan_blocks`, `PLAN_BLOCK_CAP`, `_PLAN_BLOCK` | `ladder.py:14`, `ladder.py:26`, `ladder.py:252-264` | Node's cap on planning blocks. | No record | Delete, done (cleanup 2026-11-15) | No production caller (only `tests/reference/worker_ladder.py:110-112`). |
| S30 | `is_replan` and its window reset | `ladder.py:115-117`, `ladder.py:209` | A build that completed to `plan` resets the window. | No record | Delete | Python never completes build to plan. |
| S31 | `APPROACH_FLAWED`, `REPLAN_ANSWER`, `park_answer`, `_pending_answer`, `replan_answered`, `restart_answered`, `ParkAnswer`, `AnsweredPark`, and the `approach-flawed` half of `_owner_boundary` | `ladder.py:18`, `ladder.py:21`, `ladder.py:51-62`, `ladder.py:145-194` | Node's answers to `approach-flawed` and `rework-cap` parks. | No record | Delete, part done (cleanup 2026-11-15) | No emitter of `approach-flawed`. `replan_answered` and `restart_answered` have no caller. The cleanup of 2026-11-15 removed `REPLAN_ANSWER`, `_pending_answer`, `replan_answered`, `restart_answered` and `AnsweredPark`; the rest goes with CM-6. |
| S32 | `FAILED_TWICE`, `replanned_on` | `ladder.py:20`, `ladder.py:271-285` | Node's failed-twice replan. | No record | Delete, done (cleanup 2026-11-15) | No caller. |
| S33 | `named_tool`, `_NAMED_TOOL` | `ladder.py:27`, `ladder.py:267-268` | Node's infra-block tool names. | No record | Delete, done (cleanup 2026-11-15) | No caller. |
| S34 | `climbs` | `ladder.py:216-225` | Node's difficulty climb. | No record | Delete, done (cleanup 2026-11-15) | No production caller (only `worker_ladder.py:53-62`, `worker_ladder.py:89`). |
| S35 | `capped` | `ladder.py:248-249` | A boolean wrapper of `spent`. | No record | Delete, done (cleanup 2026-11-15) | No caller. |
| S36 | `run_cap_reason`, and the `code` parameter of `run_cap_evidence` | `ladder.py:299-309` | Node's reason format with other codes. | No record | Delete, done (cleanup 2026-11-15) | No caller. The parameter is always `run-cap`. |
| S37 | `previous_planning_block`, `PLANNING_BLOCKED` | `ladder.py:19`, `ladder.py:312-319` | Node's planner history. | No record | Delete, done (cleanup 2026-11-15) | No caller. |
| S38 | `_paused_failure` (a released `wait` with code `infra-streak`) | `ladder.py:111-112`, `ladder.py:131`, `ladder.py:211` | Counts Node's paused releases as retries. | No record | Delete | Python pauses through the journal and never releases kind `wait`. |
| S39 | `_CUT_MARK` | `ladder.py:24`, `ladder.py:99` | Strips Node's `…[cut; full …]` mark from a reason. | No record | Delete | Python never writes the mark. |
| S40 | Journal `mergeArmed`, and the `main-red` and `main-unproven` entries of `_RECOVERY` with the `main` rank | `journal.py:26`, `journal.py:48`, `journal.py:67`, `lease.py:122`; `journal.py:40`, `journal.py:49-50` | Node's armed merge and main pauses. | No record | Delete | No Python producer. The `infra` and `manual` ranks stay (S15). M3 block 8 adds its own row together with the code that produces it. |
| S41 | Scope's replan inputs: `scope_prompt`'s `answers`, `replan`, `prior`, `tool_free`; `parse_scope_output`'s `prior`; `latest_scope`'s `brief_sha256`; `ChosenScope`; `scope_of` | `lattice/worker/scope.py:51-61`, `scope.py:110-132`, `scope.py:212-222`, `scope.py:225-231`, `scope.py:240-249` | Node's replan floors and brief hash. | No record | Delete, done (cleanup 2026-11-15) | `ScopeStage` passes none of these (`lattice/stages/scope.py:45-47`), and `scope_of` has no caller. |
| S42 | `scope_answers_prompt` | deleted | Quoted the owner's earlier answers into a prompt; it had no caller. | No record | Delete | Replaced by `with_owner_answers` (`lattice/stages/handoff.py`), which `python -m lattice answer` feeds: each owner answer, with its question, in a fenced data block at the end of every session's prompt. |
| S43 | Oracle `decision:` citations, and the scope-playback rule in the oracle prompt | `oracle.py:39`, `oracle.py:249-252`; `answer.py:26`, `answer.py:99` | `decision_ids` is always empty, so a decision citation always fails. The worker never sends a playback. | No record | Delete, done (cleanup 2026-11-15) | Node features with no Python input. |
| S44 | The always-owner-only list in the oracle prompt | `oracle.py:25-32` | The oracle refuses money, credentials, gates and similar topics. | LAT-2, LAT-6 | Keep | It is already a Judge, and code checks the verdict (P4). |

## 4. Per-case sentences in `docs/python-mvp.md`

| # | Paragraph | Distinct cases | Code rows behind them | Verdict | Reason |
| --- | --- | --- | --- | --- | --- |
| D1 | `change` at build (line 60) | 12 | R9's 8 fields, R10, R24, P1/P2, P3 | Keep | It shrinks by P3. The page never mentions `infra-block`, so R8 removes nothing here. |
| D2 | Verify (line 62) | 18 | P7, P8, R13, R14 to R17, R2's four tree-check failures, R12, P6, P1/P2 | Generalise | P7 and P8 become one sentence on `_settled`'s stop rows, which must still say that a merged PR parks at verify. The R17 sentence goes (in flight). R15's sentence stays. R12 joins the schema sentence. |
| D3 | Merge (line 64) | 26 | P9 to P15, S1 to S9, R18 to R22, threads | Generalise | Four PR-state codes become one. The thread sentences change in flight. P13's workflow and CODEOWNERS case moves to `approve-merge`, only with the three `ownerPaths` entries P13 names. |
| D4 | Accepted risks of the shared login (line 66) | 2 | none (it states risks) | Delete | M5 removes both risks: a separate controller identity, and no token within the session's reach. |
| D5 | What to do about a park (line 68) | 9 | P9 to P15, P5, R13 | Generalise | Becomes one sentence per park class after M4. It must keep the `approve-merge` rule that only the exact line `approve <head>` at the same head approves a merge; anything else re-parks. |
| D6 | The tree check's accepted holes, inside line 62: a new ignore file, an attributes file | 2 | S10 | Keep | It states S10's limit. Nothing is promised beyond it. |
| D7 | The worker line (line 76) | 5 | S12, R2, S14's 5 s wait, controller HOME, slot lock | Keep | Facts of S12 and S14. |
| D8 | Exit 1 row (line 83) | 4 | S18, S15 | Keep | Facts of S15 and S18. |
| D9 | Sweep and recovery (line 88) | 5 | S11, S18, R21 | Keep | Facts of S16 and S18. |
| D10 | `resume` refusals (line 90) | 3 | journal guards (`cli/worker.py:155-164`) | Keep | Owner command guards. |
| D11 | Pause and `run-cap` (line 94) | 3 | S13, S15, P16 | Keep | The ladder in one paragraph. |
| D12 | Auto-resume (line 96) | 5 | S14 | Keep | G4. |
| D13 | Root and `host.json` path refusals (line 7) | 4 | settings path rule (`lattice/stages/guarded.py:41-50`, `lattice/stages/readonly.py:35-44`) | Keep | Input allowlist. |
| D14 | `ownerPaths` entry rule (line 46) | 8 | S8 | Keep | Input allowlist for P14. |

## Summary

| Kind | Delete | Generalise | Judge | Keep | Rows |
| --- | --- | --- | --- | --- | --- |
| 1. Parks | 1 | 10 | 1 | 4 | 16 |
| 1. Retries and send-backs | 4 | 3 | 0 | 17 | 24 |
| 2. Leftover codes | 24 | 1 | 0 | 1 | 26 |
| 3. Checks and guards | 17 | 3 | 0 | 24 | 44 |
| 4. Docs | 1 | 3 | 0 | 10 | 14 |
| **All** | **47** | **20** | **1** | **56** | **124** |

**Lines each Delete would remove** (estimates). Production lines are the non-blank lines of the named definitions and branches at `88d3b08`. Proof lines are counted only where `git grep` of `tests/reference` finds a row that exercises only the deleted case; proofs of `lattice/api` are not counted. R17 is done (#519) and not counted.

| Rows | Production | Proof |
| --- | --- | --- |
| S29 to S39 (ladder) | ~115 | ~18 (`worker_ladder.py`) |
| S23, S25 (queue waits, kind `wait`) | ~20 | 0 found |
| L1 to L23, L25 (codes, hints, reader branches) | ~34 | API proofs not counted |
| S41 (scope replan inputs) | ~36 | 0 found |
| P3 (multi-PR park) | ~11 | ~12 (`worker_scope.py`) |
| S43 (decision citations, playback rule) | ~10 | 0 found |
| S40 (journal `mergeArmed`, `main` entries) | ~5 | ~6 (`worker_journal.py`) |
| R7, R8, R11 | ~14 | ~3 (`worker_build.py`) |
| **Total** | **~340** | **~39** |

**The five verdicts I am least sure of**

1. **P1 Judge.** No worker `needs-input` park is on record, so it is unknown whether the oracle's `answered`/`owner-only`/`unknown` set fits a builder's questions. Settled by running the answer oracle on the first real `needs-input` parks, or on the eval set's, and checking each verdict by hand.
2. **P5 into run-cap.** The run-cap backstop is 6 failures (`ladder.py:12`) and the rework cap is 3, so folding P5 in changes when a looping review parks. LAT-7 is the only record, and its cause is in flight. Settled by replaying LAT-7's claims through `spent` with the rework signature once the PR in flight lands.
3. **R8 Delete.** No real session has reported `infra-block`, so it is unknown whether an honest session ever reports a true outage that R1 or R2 would not catch. Settled by the eval runs' recorded streams.
4. **R7 Delete.** Without the guard, an impossible history pauses the slot `worker-defect` instead of retrying. Settled by a read-only query of the isolated root's `claims`: does every build, verify and merge run have the run before it?
5. **L20 and S40 Delete.** M3 block 8 may want the `main` recovery rows rather than new ones. Settled when M3 block 8 decides between a pause reason and a park.

## Not covered

- Node-compatibility text handling in the ladder (`_hash`, `_slice_utf16`, `_at_zero`, `ladder.py:76-91`, `ladder.py:295-296`). These are not per-case branches; whether Python history can hold lone surrogates was not checked.
- The stream-protocol checks in `runner/claude.py`, `oracle_process.py` and `processes.py` (about 20 `raise` sites). They validate the protocol; they were not inventoried per row.
- The per-case sentences in the prompts (`lattice/stages/prompts.py`, `lattice/worker/oracle.py:24-45`), apart from S43 and S44.
- The input validators in `lattice/state/*_inputs.py` and `lattice/cli/host.py`. They are allowlists, not per-case branches.
- `docs/python-mvp.md` Setup step 3's sentence on which `gh` version made the login (line 21). It describes the environment, not a code branch.
- Profile fields that nothing reads: `mainWorkflow`, `mainJob`, `toolchainCheck` (`profile.py:27`, `profile.py:31`). These are dead fields, not branches.
- `lattice/api` and `lattice/auth`, which `python -m lattice` does not reach.
- Reachability was traced by `git grep` of the import lines, not by a tool run.
