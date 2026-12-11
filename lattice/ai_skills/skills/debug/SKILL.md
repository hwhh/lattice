## Debug playbook

This task is a defect. Work it in this order; a fix for a bug you have not reproduced is a guess. The branch, commits,
PR, evidence and result format stay as the build skill sets them. This playbook only governs how you find and fix the cause.

1. **Reproduce first.** Get a deterministic reproduction through the real entry point (the command, request or proof the
   user of the code would run) and capture what actually happens: the full output, stack trace, the actual values. Add
   temporary logging if the existing output is too coarse. Reading code is not reproduction; a theory from reading alone is
   a hypothesis. If it will not reproduce, say so, investigate to the most likely mechanism and mark the diagnosis
   unverified; never present an unverified fix as confirmed.
2. **Name the mechanism.** Trace from the evidence to the cause: what input, state or ordering makes this code produce
   that result? Write the causal chain in one or two sentences. Separate the line that failed from the reason it was
   reachable in that state; fixing only the first brings the bug back under a different trace. Other reachable call paths
   of the root cause are part of this bug.
3. **Fix the cause, minimally.** A null check over a value that is wrongly null is a cover-up. No drive-by refactors or
   renames. Never fix a bug by weakening what caught it: do not loosen an assertion, delete a failing test or edit a check.
4. **Prove it.** Re-run the exact reproduction from step 1: it must now pass. Add a regression check that fails at base
   (the commit you started from) and passes with the fix; if you cannot make it fail at base it is not testing the bug.
   Exercise the failure sequence the mechanism can affect: repeated failures and recovery, concurrent calls, child
   processes surviving cleanup.
5. **Strip what you added to look.** Debug prints, extra log lines, temporary flags, hardcoded values, sleeps. Read
   `git diff` and keep only lines that are part of the fix.

Nobody is there to ask. If two intended behaviours are both plausible, take the one the code, docs and tests already
imply and list the choice in `questions` with `blocking: false`. In your report, state the symptom, the root cause, the
fix and the proof, and anything left unverified.
