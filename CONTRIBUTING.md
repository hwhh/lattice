# Contributing

Lattice is licensed under Apache-2.0 (see `LICENSE`); by contributing you agree your changes are licensed the same way.

## Run the checks

```sh
bash tests/reference/run.sh
```

This runs ruff, import-linter and the type check, then every proof in `tests/reference` (about ten minutes). Pass one or more `tests/reference/<name>.py` paths to run only those. The UI is checked with `pnpm check`.

## Pull requests

Every change lands as a pull request into `main`. A PR needs the `main-gate` check green plus an independent verifier's `evidence/verified` sign-off before it merges. A change to a behaviour comes with a proof in `tests/reference` that fails when the behaviour breaks.
