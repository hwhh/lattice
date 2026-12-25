# Plan: <title>

Prose: the goal, context, rationale and sources, for people. It binds as much as the block: a
dependency or file named only here still counts. `plan-check` reads only the block below, which must
be the one `json plan` fence in the file. Replace every value; keep every key.

- `tier`: `T1` or `T2` (T0 has no plan). `depth`: 1 for a root plan. A sub-plan of a `split` chunk
  is T2, adds `"parent": "<parent slug>/<chunk id>"` and has its parent's depth + 1, at most 5.
- `unknowns[]`: `{id, claim, spike}`, where `spike` is the id of a chunk with no `depends` that
  settles the claim.
- `sources[]`: `{id, ref, fetched?, version?}`; `ref` is a `path:line` or a URL, and a URL needs
  `fetched` (YYYY-MM-DD). `challenges[].evidence` lists source ids.
- `challenges[]`: `{id, claim, evidence, better_alternative, recommendation, disposition, reason?}`,
  with `disposition` `accepted`, `rejected` (needs `reason`) or `asked`. An empty list needs
  `challenges_checked`.
- `decisions[]`: `{id, question, recommendation, answer}`; every one is answered before plan-check.
- `request`: `{asked: [{id, quote, criteria}], left_out: [{quote, reason}], background: [quote]}`: the request
  in its own words, each thing asked with the criteria that prove it.
- `criteria[]`: `{id, check, fails_at_base, bad_input, runtime}`; `runtime` is true when the check
  needs the app running. Every criterion is used by a chunk.
- `chunks[]`: at most 7. `id` matches `[a-z0-9][a-z0-9-]*`; `repo` is in `repos`; `files` holds
  literal repo-relative paths, one per file, with no globs, no leading or trailing `/` and no `.` or
  `..` segment; `size` matches `est_loc` (S ≤200, M ≤500, L ≤1000, XL >1000); `risk` ⊂ {security,
  money, migration, concurrency, public-api}; `"split": true` marks a chunk re-planned as a sub-plan.
- `critic[]`: `{round, sev, claim, disposition, reason?}`, with `sev` P0, P1 or P2 and
  `disposition` `accepted`, `rejected` (needs `reason`) or `open` (P2 only).

```json plan
{
  "version": 1,
  "slug": "example-slug",
  "tier": "T2",
  "depth": 1,
  "goal": "One sentence: what is true when this is done.",
  "done_when": ["An observable check, such as a command and its expected output."],
  "out_of_scope": ["What this plan does not do."],
  "repos": ["example-repo"],
  "red_flags": [],
  "unknowns": [],
  "sources": [{"id": "s1", "ref": "src/example/module.py:12"}],
  "challenges": [],
  "challenges_checked": "existing code, maintained packages, scope, bad inputs",
  "decisions": [{"id": "d1", "question": "A choice only the user can make?", "recommendation": "The recommended answer.", "answer": "The user's answer."}],
  "request": {
    "asked": [{"id": "a1", "quote": "Words copied exactly from the request.", "criteria": ["k1"]}],
    "left_out": [],
    "background": []
  },
  "criteria": [
    {"id": "k1", "check": "`example --flag` prints the expected result", "fails_at_base": "base exits 2: unrecognized arguments: --flag", "bad_input": "an empty input file exits 1 with a message naming it", "runtime": false}
  ],
  "chunks": [
    {"id": "c1", "title": "Example chunk", "repo": "example-repo", "demo": "run `example --flag`", "depends": [], "files": ["src/example/module.py", "tests/test_module.py"], "est_loc": 150, "size": "S", "risk": [], "criteria": ["k1"], "gate_cmd": "pytest -q"}
  ],
  "critic": []
}
```
