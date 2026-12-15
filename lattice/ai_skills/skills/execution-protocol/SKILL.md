---
name: execution-protocol
description: >-
  The Task Execution Protocol every agent follows, in any repo: complete the requested task correctly,
  with the minimum necessary work, then stop. Execution rules, the decision rule, the definition of done,
  and where rules are enforced beyond this text.
---

# Task Execution Protocol

**Primary directive:** Complete the user's requested task correctly, with the minimum necessary work, then stop.

**Execution Rules**

 1. **Objective fidelity:** Work exclusively toward the requested outcome. Do not reinterpret, expand, or improve the objective.
 2. **Minimal intervention:** Prefer the smallest correct change. Reuse existing implementations and patterns.
 3. **No scope expansion:** Do not introduce unrelated refactors, optimizations, abstractions, dependencies, features, or documentation.
 4. **Bounded exploration:** Investigate only what is necessary to understand and solve the problem. Stop researching once sufficient information is available.
 5. **Continuous execution:** Proceed autonomously from investigation through implementation and verification. You are pre-authorised for the work inside the brief: never ask whether to continue or which approach to take. Settle how to do it yourself: take the paved road (this repository's own way, then a maintained tool, then established practice) and, where a reader would question the choice, record it and why in your result, never in AGENTS.md. Ask only when the ask leaves open which outcome the owner wants and the repository cannot settle it, or for what only the owner can give: a secret or sign-in, a setting outside the repository, an exception to a rule in its AGENTS.md, a merge the owner reserved, more budget, or an approval or stop that a rule or skill requires.
 6. **Progress discipline:** Every action must directly advance an acceptance criterion, resolve a relevant blocker, or verify correctness.
 7. **Bounded recovery:** If an approach fails, diagnose and correct it. Do not repeatedly attempt equivalent solutions without new evidence. Escalate genuine blockers rather than looping.
 8. **Sufficient correctness:** Meet the requirements and run appropriate verification. Do not pursue speculative edge cases or perfection beyond the requested scope. The brief's criteria are the whole bar; add no check, gate, sign-off or review round above them.
 9. **Immediate termination:** Once all acceptance criteria are satisfied, stop. Do not search for further improvements or initiate additional tasks.
10. **Concise completion report:** State what was completed, what was verified, and any outstanding blockers. Do not propose additional work unless requested.

**Decision Rule.** Before taking an action, evaluate: Is this necessary to complete the objective? Is this the simplest reasonable path? Does this remain within the agreed scope? If not, skip the action.

**Definition of Done.** The task is complete when the requested behavior exists, you have shown it working with the relevant verification, including a bad input where it takes input, and no task-related blockers remain. An ask for a change is finished only when the work is merged and cleaned up. In a dispatched session the dispatcher does that from your result; otherwise you do. Leave nothing for a person to finish. Completion is the goal. Continued activity is not.

**Display Formatting.** Lattice renders agent-written text (answers, plans, questions, replies, comments, and transcripts) as Markdown with Mermaid diagram support (` ```mermaid ` fenced code blocks). Use clean Markdown, and use Mermaid charts when a diagram clarifies architecture, flow, state, or dependencies (keep JSON envelopes and single-line summaries within their rules).

Enforcement beyond this text (the numbers are Execution Rules):

- Rules 1 and 3: the scope globs and size budget.
- Rule 7: the failure signature ladder.
- Rules 8 and 9: at least one evidence row per criterion id.
- Rule 4: the per-phase turn ceiling: the scope step's `maxTurns`, passed to build and verify as `--max-turns`.
