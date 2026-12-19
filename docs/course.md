# Course

What this project is for, how "done" is measured, and where the evidence lives. The `course-check`
skill reads this file: `direction` (a fresh critic tries to break the path at every wave boundary and
before every deploy) and `proof` (the real end-to-end with one bad input before any chunk is called
done). Agents read it; the owner edits it. Gates and thresholds belong to the owner.

## Goal

The owner, 2026-11-05: "a Codex/Claude replacement I can deploy in any repo, ask it questions, and it
executes like a SWE team would, instead of me prompting a single chat thread."

As three tests:

1. **Executes, you don't steer.** An ask goes in; verified work comes out as a branch, published when the owner presses Publish. The owner hears
   from it only for a real decision.
2. **Answers as well as builds.** A question is a valid ask.
3. **Goes anywhere.** A repo is a parameter, not a project.

Full statement and reasoning: `docs/vision.md`.

## Gates (Done when), each with its bad input

Measured on the default branch and the running system, never on a PR. A gate with no evidence reports
*no evidence*, never a pass.

| Gate | Done when | Bad input |
| --- | --- | --- |
| G1 Any repo | A new repo is onboarded by opening its folder, with no change to this repo; one press of Publish then meets the one-page CI contract. Proof: example-dashboard, one change built and verified on a branch in its folder, then published hands-off. | A bad profile is refused at start with the field named; a project file with a `github` member is refused ("open its folder"). |
| G2 Ask a question | A question issue closes done with a cited answer on the issue page and no PR. | An uncited answer closes with the reason. |
| G3 Risky work runs | A migration leaf is built and verified on a branch in its folder, and reaches GitHub only when the owner presses Publish, at the head it approved. | A branch rewritten after the press stops Publish. |
| G4 Parks clear themselves | A publish wait for checks, or an infra park, requeues within one tick of the cause clearing, with no owner action. | An owner-only park does not. |
| G5 No shell | Resume and deploy from the UI or one command; "Investigate" is gone as an owner action. | — |
| G6 Host | The worker-host decision is recorded and implemented. | — |
| G7 Proportion | Obsolete code removed, remaining tests protect behaviour someone relies on or a real bug, the simplification programme closed, and every chunk's e2e proof tied to one of G1–G6 or a priority below. | A chunk with no proof record, or one whose "Serves" names no gate. |

## Priorities, in order (North Star §3)

When two goals conflict, the higher one wins.

1. **Correct and robust.** Every stage output is a claim the dispatcher checks against the real
   artifact; bugs found by audits or drills are fixed before new features. Measured by escaped
   defects, drill pass rate, duplicate claims (0).
2. **Self-healing.** Every failure has a detector and an automatic response back to a clean state;
   a human hears only when that runs out. Measured by time from fault to clean state and drills
   passed with no human.
3. **Autonomous.** No human between agents; questions by push, everything else by policy. Measured
   by human touches and blocking questions per finished issue.
4. **Fast and efficient.** Ceremony in proportion to risk; one full test run per head; quota spent on
   work. Measured by lead time ask → finished branch, quota per finished change, rework rounds per change.

Constraints on every change: KISS, one general mechanism per concern (no per-case handlers), reuse
before building, small PRs (500–1,000 changed lines as a guide), few tests and e2e first through the
real entry point.

## Task Execution Protocol

The Task Execution Protocol is the skill [`execution-protocol`](../lattice/ai_skills/skills/execution-protocol/SKILL.md).

The Code Rules are the skill [`code-rules`](../lattice/ai_skills/skills/code-rules/SKILL.md).

## Live evidence

Read these; do not ask.

- **Insights** (vitals, deliveries, reworks): `GET /api/insights` (`lattice/api/insights.py`, built in `lattice/state/insights.py`): deliveries, reworks and the time ledger over a window.
- **The database**: the worker's `$ROOT/db/lattice.sqlite` (read only): `claims` (one row per stage
  run: `stage`, `state`, `outcome`, `next_stage`, `end_reason`, `result`, and, later, `kind` and
  `code`), `run_spans` (phases, sessions, tokens), `outbox` (the event ledger: `job.claimed`,
  `job.released` with its `park` flag, `job.completed`, `issue.*`, `stage.*`), `dispatcher_status`
  (the worker's liveness, re-reported every 15 seconds). `python -m lattice --root "$ROOT" show
  <identifier>` prints one issue's status, stage, PR, head, merge and last outcome.
- **The worker**: `python -m lattice --root "$ROOT" list` leads with the worker's liveness line.
  `python -m lattice worker` prints one line per tick, and `$ROOT/state/` holds its journal and
  process records.
- **Git**: `git log origin/main`, with line counts between two named commits split into production
  and test files.
- **CI history**: GitHub Actions on `hwhh/lattice` (`main-gate` in `main.yml` is the check over a web job and four
  hosted Python shards).
- **Proofs**: `bash tests/reference/run.sh`, the Python system's end-to-end proofs, which CI runs on
  every PR and on main. There are no drills for the Python system yet.

## Where verdicts and proof records go

- `course-check direction` verdicts: a comment on the course tracking issue, path statement + verdict + every finding
  answered (accept / rebut with evidence / escalate).
- `course-check proof` records: the closing comment on the chunk's ticket, with one line linking it
  from the course tracking issue.
- The auditor, `python -m lattice audit`, is run by hand: it prints its findings and files each
  evidenced one as a backlog issue. With `pushUrl` set, the worker's daily digest sends one line per
  MVP gate, then how many issues are done and parked.
