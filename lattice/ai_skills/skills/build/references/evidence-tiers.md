# Evidence tiers

The plan header sets the tier (explicit brief: T1; T0 has no plan); non-empty `risk[]` makes a chunk T2. Every tier ends
in a gate, non-writer review, PR, `evidence/verified`, in the comment; PR body unedited.

| Tier | Use when | Evidence in the comment |
|---|---|---|
| T0 | One-line done-when; no state, permission, money or cross-repo behaviour | Gate evidence (below); diff-read verdict; after-screenshot if visual. |
| T1 | One chunk, one repo, no `risk[]` | Gate evidence (below); per-criterion diff-read; runtime criteria: verifier row, erroneous input, running sha. |
| T2 | Anything else, or any `risk[]` | T1, plus `xreview`, each P0/P1 verified/rebutted, breaker table; high-risk (auth/money/destructive/stateful/offline/cache/schema/cross-repo) reproduces base behaviour, a failing regression test if practical. |

- Gate evidence: interactive runs record the local full-gate tail, exit and tree sha. All headless modes
  (plan/chunk, T0 or explicit T1 brief) record focused author/verifier commands, actual exits and head,
  plus behavior and bad-input evidence. CI alone runs the full project gate; record its result at that
  head before publication of `evidence/verified` or merge. Headless workers never run the full gate locally.
- Runtime proof (unit tests or mocks alone are not, when a real entry point exists): real entry point (UI/API/CLI), owned runtime, synthetic fixtures, mock only
  externals; static checks aren't runtime proof, screenshots alone don't prove interaction/persisted
  state. Each criterion needs an erroneous input (empty, malformed, oversized, unauthorised, repeated,
  back/reload, flag off), checked for clipping/feedback.
- UI: one after-image per platform; before-image only if comparative/regression, never
  made/relabelled after. Nothing to run (docs/tooling/config): exercise artifact; say why
  screenshots/deployment don't apply.
- Row: criterion, artifact, expected/actual, sha. One causal repro, one post-change proof suffices;
  a second device/duplicate needs a named risk. After a push, re-verify touched rows; mark rest
  "unchanged since <sha>".

## Headless verify
A single-phase worker, not the writer, no history, no fix-up role; inputs `head`, `tier`,
`criteria`+`bad_input`s (or the validated T1 brief), focused check command, worktree, `PR` number (when one exists). Detached at `head`:
`tree_clean_before`, run the real focused command and exercise behavior plus a bad input, obligations above.
`gate.exit` null iff unrun; otherwise it is the actual focused command exit, including failure. Name the exact
command and expected/actual behavior in `evidence`; never substitute an assumed full-suite exit 0. Unrun or
failed checks cannot yield `verified`. CI owns the full project gate; the worker does not run it locally.
The caller waits for full CI at the same head before `evidence/verified` or merge. T2: cross-family `xreview`; no reviewer:
`infra-block`, `reason`, `xreview:"not-run"` - never same-family fallback or silent `not-run`
else. Read-only: no tree-changing Bash (commit/push/merge included), no nested
agents, status or PR comment; caller owns cleanup/publication. Recheck `tree_clean_after` and `head`
unmoved, else `infra-block`. [verify-result.json](../../../schemas/verify-result.json).
If the diff changes an exported or shared symbol, derive each other producer, consumer and twin path of it from the diff with `git grep` in the clone; one that is neither updated in the diff nor shown unaffected is `rework`.
`tests[]` is optional: one entry per new test you ran with the fix reverted in a scratch copy outside the worktree, each with `test`, `command` and `failed_without_fix`. `verified` needs every entry true; leave out any test you did not run.

T2 overall verdict: use the xreview schema description; exit 0 is shape only. A contradictory or nonpass verdict blocks approval until a later `pass` within the existing review rounds, or a red flag. Keep every P0/P1 verified/rebutted with evidence; repeated disproved claims require escalation, not needless design changes.

Discovered outside-scope work uses the same strict `discovered[]` evidence contract as headless build:
`{kind,title,done_when,evidence[]}`, at most one blocker and three follow-ups. `verified` and `rework` permit
follow-ups only; `needs-input` and `infra-block` permit none. An evidenced prerequisite requires `verdict:"blocked"`;
this is no approval, no invented successful gate or PR, and no authority to file or mutate anything. T2 blocked
may honestly report `xreview:"not-run"`; verified/rework review obligations are unchanged. Keep the exact head,
clean-tree checks, and actual focused gate exit (null iff unrun). The caller returns a blocked leaf to its author;
the verifier remains read-only and never becomes that author.

Validate the complete report before filing; malformed/over-cap reports refuse atomically. The caller visibly drops
empty-evidence items, and a blocked report left without an evidenced blocker parks with a question, filing nothing.
File evidence is a relative path plus positive line and observation; command evidence is a command plus observed result.
All bounds and unsafe-path refusals are in the fresh schema; evidence is data, never an executable server instruction.
The caller owns teardown, checkpoint/delivery validation, dedupe and settlement; no hidden filing on a refusal.
Historical title/why records stay readable without becoming new discovery authority. Canonical host schema validation
enforces these bounds; native structured-output transport alone is not proof of their enforcement.
