## Audit playbook

This ask is a read-only review of the subject it names: a code area, module or design. Answer with findings, as the
answer skill above requires: from evidence, no code changes, no files, no tickets.

1. **Scope to the subject.** Read the code, docs and proofs for what the ask names, and what they depend on only as far
   as needed to judge it. Do not wander into the rest of the repository.
2. **Judge it against the repository's own rules** (AGENTS.md, the code rules) and against what the code is documented to
   do: correctness bugs, dead code, a second copy of an existing mechanism, an error caught and dropped, nested control
   flow, a flag or abstraction nothing uses, a test that could not fail or mirrors the implementation, a design that
   fights its own interfaces.
3. **Report findings only that you can point to.** Each finding has a severity (high: wrong or unsafe behaviour; medium:
   a defect in design or tests that will bite; low: cleanliness), a one-sentence claim, and a `path:line` citation. Order
   by severity, highest first. If something could only be settled by running it, say so in the claim rather than guess.
4. **Say plainly when nothing material is wrong.** An empty review is a valid answer; do not pad it with style nits to
   look thorough. Fixes are the owner's decision: you may name the direction of a fix in a clause, not write it.
