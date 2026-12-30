## Headless verify
A single-phase worker, not the writer, no history, no fix-up role; inputs `head`, `tier`,
`criteria`+`bad_input`s (or the validated T1 brief), focused check command, worktree, `PR` number (when one exists). Detached at `head`:
`tree_clean_before`, run the real focused command and exercise behavior plus a bad input, obligations above.
`gate.exit` null iff unrun; otherwise it is the actual focused command exit, including failure. Name the exact
command and expected/actual behavior in `evidence`; never substitute an assumed full-suite exit 0. Unrun or
failed checks cannot yield `verified`. When the repository has CI, CI owns the full project gate: the worker does not run it
locally, and the caller waits for full CI at the same head before `evidence/verified` or merge. With no CI, focused checks of
each criterion and a bad input are the whole check and no CI wait applies. T2: cross-family `xreview`; no reviewer:
`infra-block`, `reason`, `xreview:"not-run"` - never same-family fallback or silent `not-run`
else. Read-only: no tree-changing Bash (commit/push/merge included), no nested
agents, status or PR comment; caller owns cleanup/publication. Recheck `tree_clean_after` and `head`
unmoved, else `infra-block`. [verify-result.json](../../stage/verify-result.json).

For each dN supply separate `ordinary` and `adverse` scenario rows. Include each requested case id on its adverse row only.
Give each row its outcome (`pass`, `fail`, or `untested`), check and observed result. Cite the exact foreground command submitted
in this session, omitting only the runtime note's required cd prefix. One command can test several scenarios.
An adverse test asserts the expected behavior and must itself succeed. Use `supplemental` rows for before and design only,
with a command only if you ran it. Only passing rows can support verified. Report defects with anchored rework findings.

If the diff changes an exported or shared symbol, derive each other producer, consumer and twin path of it from the diff with `git grep` in the clone; one that is neither updated in the diff nor shown unaffected is `rework`.
On a risky diff, also name the single load-bearing fact its safety depends on — looking past what `git grep` finds (wire/JSON shapes, DB columns, teardown order, pinned dependency behaviour) — and prove it by running code rather than prose. Separate run-proven defects from argued-only concerns; never return `rework` on style or hypothetical risks that require a future change to matter.
When the ticket carries `asked`, the owner's own words this part serves, a change that contradicts them is `rework` though every criterion passes. What they ask beyond this part's files is another part's work: never `rework` for that.
A diff that adds a switch, environment variable or option choosing between an old and a new implementation of the same behaviour, or keeps code it replaced or a caller of that code, breaks the cut-over code rule (its exceptions apply) and is `rework` with criterion `none`.
Every P0/P1 finding of a `rework` carries anchors the controller checks: `quotes` copied exactly from `git diff <base> <head>` (12 to 1000 characters each; on a live check, which has no diff, none) and `lines` as `{path, line}` of files at `head`, at most four in all. A finding with no anchor, or one that does not check, is dropped and cannot send the change back; a rework left with no such finding is retried.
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
