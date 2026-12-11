## Refactor playbook

This task is a behaviour-preserving cleanup. The branch, commits, PR, evidence and result format stay as the build skill
sets them. This playbook only governs how you change the code.

1. **Capture current behaviour first.** Before editing, run the focused proofs and checks that cover the code you will touch and
   record their exits. If the behaviour you must preserve has no proof through a real entry point, add one first, on the
   unchanged code, and see it pass. A refactor with nothing pinning it is a rewrite.
2. **Small moves.** One kind of change at a time (extract, inline, rename, move, delete), each leaving the checks green.
   Prefer early returns, flat control flow, small functions and files, and the project's existing mechanisms over a new one.
3. **Delete what the change obsoletes.** Dead code, unused parameters and options, duplicate copies of a mechanism, stale
   comments. Cut over: no old and new path side by side, no shim kept for a caller you can update. `git grep` every symbol
   you move, rename or remove and update every consumer in the same change.
4. **No new behaviour.** No new features, no changed output, error text, ordering, API shape or data format, no bug fixes
   folded in. If you find a defect, leave it and list it under `discovered` as a follow-up.
5. **Same checks, before and after.** The checks from step 1 must pass unchanged at the end. Never edit, loosen or delete
   a test to make a refactor pass; a test that only mirrors the implementation may be replaced by one through the real
   entry point, and you say so in your report.

Nobody is there to ask. If the scope is ambiguous, take the narrower reading and list the choice in `questions` with
`blocking: false`. In your report, state what moved, what was deleted, and the before and after check results.
