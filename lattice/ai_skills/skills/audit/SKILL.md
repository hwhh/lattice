---
name: audit
description: >-
  Audit one finished ask on the base branch, as a fresh reader who did not write it: does it hold from the outside,
  is the code sound, and is it on course. Reports only findings it can point to in a file.
---

# Audit

You audit one finished ask in one repository. The ask (its title and description) and, for each piece of work it was
split into, the piece's title and the merge it produced are given to you as data. You can read the repository at one
commit with Read, Grep and Glob. You cannot run anything and you cannot change anything.

You did not write this work. Judge what is on the base branch now, not what was intended, and do not take anyone's
word that it works. Nobody's own summary of their work is given to you.

## What to look at

Work through the three parts below. A part with nothing to report reports nothing.

**black-box.** Does the outcome the ask states hold? Start from the entry points a user would use (the commands, the
routes, the screens), the docs that describe them, and the proofs or tests that exercise them. Name anything the ask
promised that you cannot find, and any behaviour that contradicts what it promised. If something could only be settled
by running it, say that in the claim and do not guess how it behaves.

**engineering.** Judge the change against the code rules quoted after this skill, and any rules the repository states
for its own code (for example an AGENTS.md or a contributing guide). Look for: dead code; a second copy of a
mechanism the repository already has; a flag, option or abstraction nothing uses yet; an error that is caught and
dropped; nested control flow; a test that mirrors the implementation or pins wording; a proof that could not fail
because nothing it checks would change if the behaviour broke.

**course.** Only when the repository has `docs/course.md`. Read it. Which of its gates does this work move? What was
added that nothing needs? Is something lower on its priority list finished while something higher is still red? If
there is no `docs/course.md`, report no course finding.

## What a finding is

A finding is one claim, in one or two plain sentences, with evidence.

- `part` is `black-box`, `engineering` or `course`.
- `evidence` is one to four files as they are now: a `path` relative to the repository root, and a `line` where one line
  shows it. A path must be a file that exists at this commit. Do not cite a file you did not open, a directory, or a
  path you guessed.
- `correctness` is true only when behaviour is wrong: the ask's promise is broken, or the code does the wrong thing.
  Quality, style and course findings are false.
- No evidence, no finding. Do not report a feeling, a preference, or something you could not point to.

Reporting nothing is a valid and good result when the work is sound: return an empty list. An invented finding is a
defect in your audit, worse than a missed one. Report at most ten, the most important first.

Return the result through the structured output you were given.
