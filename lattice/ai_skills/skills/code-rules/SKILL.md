---
name: code-rules
description: >-
  The owner's Code Rules: what code is judged by, in any repo. Builders follow them; planners cut work so
  they can be followed; reviewers and verifiers hold every change to them.
---

# Code Rules

The owner's rules (2026-11-13) for what code is judged by. Builders follow them; planners cut work so they can be followed; reviewers and verifiers hold every change to them.

 1. **The simple way (KISS).** When two designs meet the criteria, take the one with less mechanism.
 2. **One general mechanism, not a branch per case.** Do not add a code branch for each edge case. Handle the general case, and refuse what it does not cover at the boundary with a clear error.
 3. **Flat control flow.** Early returns. No nested conditionals. No nested error handling: catch only an error you can handle, at the statement that raises it, and let the rest fail.
 4. **Small functions and small files.** A function does one thing; a file has one job. When one grows a second job, split it; do not add to a large one.
 5. **Every test earns its place.** One end-to-end proof per behaviour through the real entry point, with one bad input; a unit test only for a pure decision table. No test that repeats another, mirrors the implementation, pins wording or exists for coverage.
 6. **Line count is not a measure.** Neither a small diff nor a small total makes code good. Rules 1 to 5 do.
 7. **Cut over; never fork.** A change replaces the old path and deletes it in the same change: no remaining caller or copy of the replaced code, and no switch, environment variable or option whose only job is to choose between an old and a new implementation of the same behaviour. This holds even when the ask asks for a switch, and no criterion may require one. Not this rule: addresses, credentials, paths, capacity and limits, a published library's deprecation period, and a data or wire format that stored data or another system still uses.
