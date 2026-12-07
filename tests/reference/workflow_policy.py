"""CI is safe for a public repo: .github/workflows holds one workflow that runs the gate on plain hosted runners with no secrets.
Its `main-gate` aggregates the web job and the python shards, and the shards together hold every proof exactly once.

The project has no Python YAML dependency, so Ruby's standard-library YAML parses the file."""

import itertools
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
SHA_USE = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$")
# main-gate must fail unless both results are success; the script is pinned and executed below.
GATE_RUN = """set -euo pipefail
[[ $WEB == success && $PYTHON == success ]] || { echo "web=$WEB python=$PYTHON" >&2; exit 1; }"""
GATE_ENV = {"WEB": "${{ needs.web.result }}", "PYTHON": "${{ needs.python.result }}"}
# Only the shard that runs live_ui installs Node deps and builds the UI, decided from the runner's own listing.
UI_IF = "steps.ui.outputs.needed == 'true'"
UI_LINES = ('proofs=$(LIST_ONLY=1 bash tests/reference/run.sh)', 'if grep -qx tests/reference/live_ui.py <<<"$proofs"; then')


class YamlError(ValueError):
    pass


def parse_yaml(path: Path):
    """Parse with Ruby's YAML (no Python YAML dependency); fail closed if ruby is missing or rejects the file."""
    script = "puts JSON.generate(YAML.safe_load(ARGF.read, aliases: false))"
    try:
        done = subprocess.run(["ruby", "-ryaml", "-rjson", "-e", script, str(path)], capture_output=True, text=True, check=False)
    except FileNotFoundError as exc:
        raise YamlError("ruby is required to parse the workflow and was not found") from exc
    if done.returncode != 0:
        raise YamlError(done.stderr.strip().splitlines()[0] if done.stderr.strip() else f"ruby exited {done.returncode}")
    doc = json.loads(done.stdout)
    # YAML 1.1 reads the bare key `on` as boolean true, which JSON spells "true".
    if isinstance(doc, dict) and "on" not in doc and "true" in doc:
        doc["on"] = doc.pop("true")
    return doc


def _walk(node):
    yield node
    for child in node.values() if isinstance(node, dict) else node if isinstance(node, list) else ():
        yield from _walk(child)


def shards(python: dict) -> list[str]:
    matrix = python.get("strategy", {}).get("matrix", {}) if isinstance(python.get("strategy"), dict) else {}
    values = matrix.get("shard") if isinstance(matrix, dict) else None
    return values if isinstance(values, list) else []


def shard_proofs(shard: str) -> list[str]:
    env = {**os.environ, "SHARD": shard, "LIST_ONLY": "1"}
    done = subprocess.run(["bash", str(ROOT / "tests/reference/run.sh")], capture_output=True, text=True, check=False, env=env)
    return done.stdout.split() if done.returncode == 0 else [f"run.sh exited {done.returncode} for SHARD={shard}"]


def shard_problem(python: dict) -> str | None:
    """Why the matrix would drop or repeat a proof: its shards must be 0/n .. n-1/n and together hold each proof exactly once."""
    strategy = python.get("strategy")
    if not (isinstance(strategy, dict) and set(strategy) == {"fail-fast", "matrix"}
            and isinstance(strategy["matrix"], dict) and set(strategy["matrix"]) == {"shard"}):
        return "python strategy must be only fail-fast and a matrix with only the shard axis (no include/exclude)"
    listed = shards(python)
    if not listed or any(not isinstance(s, str) for s in listed):
        return "python needs a matrix of shard strings"
    count = len(listed)
    if listed != [f"{i}/{count}" for i in range(count)]:
        return f"shards must be 0/{count} to {count - 1}/{count} in order, got {listed!r}"
    env = python.get("env")
    if not isinstance(env, dict) or env.get("SHARD") != "${{ matrix.shard }}":
        return "python must pass the matrix shard to run.sh as env SHARD"
    elsewhere = json.dumps({**python, "env": {k: v for k, v in env.items() if k != "SHARD"}})
    if "SHARD" in elsewhere:
        return "SHARD may only be set once, at the python job env"
    taken = [proof for shard in listed for proof in shard_proofs(shard)]
    every = sorted(f"tests/reference/{p.name}" for p in (ROOT / "tests/reference").glob("*.py"))
    if sorted(taken) != every:
        repeated = sorted({p for p in taken if taken.count(p) > 1})
        return f"shards must hold every proof once: missing {sorted(set(every) - set(taken))}, repeated {repeated}"
    return None


def job_runs(key: str, job, rule) -> list[str]:
    """Check one job against the per-job rules and return its run: scripts."""
    job = job if isinstance(job, dict) else {}
    rule(job.get("runs-on") == "ubuntu-24.04", "runner", f"{key}: runs-on must be ubuntu-24.04, got {job.get('runs-on')!r}")
    rule(job.get("permissions") in ({"contents": "read"}, {}), "job-permissions",
         f"{key}: must be contents: read or empty, got {job.get('permissions')!r}")
    rule("uses" not in job, "job-uses", f"{key}: a job-level uses (reusable workflow) is not allowed")
    rule(isinstance(job.get("steps"), list) and bool(job["steps"]) and all(isinstance(s, dict) for s in job["steps"]),
         "steps", f"{key}: needs steps")
    steps = [s for s in job["steps"] if isinstance(s, dict)] if isinstance(job.get("steps"), list) else []
    for step in steps:
        use = step.get("uses")
        rule(use is None or (isinstance(use, str) and SHA_USE.match(use) is not None), "unpinned-action",
             f"uses must be pinned to a 40-hex sha, got {use!r}")
        ui_step = isinstance(use, str) and use.startswith("actions/setup-node@") or "pnpm build" in str(step.get("run", "")).splitlines()
        rule("if" not in step or (key == "python" and step["if"] == UI_IF and ui_step), "gate-conditional",
             f"step {step.get('name') or use!r} has an if:")
    runs = [s["run"] for s in steps if isinstance(s.get("run"), str)]
    lines = {line.strip() for run in runs for line in run.splitlines()}
    if key == "python":
        rule(all(line in lines for line in UI_LINES) and any(s.get("id") == "ui" for s in steps), "ui-detect",
             "python must decide the UI build from the runner's listing (step id ui)")
        rule(any(s.get("if") == UI_IF for s in steps), "ui-detect", "python must gate the UI build on the ui step output")
    if key == "python":
        proof = [st for st in steps if "tests/reference/run.sh" in str(st.get("run", "")) and "LIST_ONLY" not in json.dumps(st)]
        rule(len(proof) == 1 and "if" not in proof[0], "gate-command", "python needs exactly one unconditional step that runs the proofs")
        listing = [st for st in steps if "LIST_ONLY" in json.dumps(st)]
        rule(all(st.get("id") == "ui" for st in listing) and "LIST_ONLY" not in json.dumps({k: v for k, v in job.items() if k != "steps"}),
             "gate-command", "LIST_ONLY may appear only in the ui detect step")
    for command in {"web": ("pnpm check",), "python": ("bash tests/reference/run.sh",)}.get(key, ()):
        rule(command in lines, "gate-command", f"{key}: no run line is exactly {command!r}")
    return runs


def violations(directory: Path) -> list[str]:
    """Every broken rule as "rule: detail"; empty when the workflows are safe."""
    files = sorted(p.name for p in directory.iterdir() if p.suffix in (".yml", ".yaml"))
    found = []
    if files != ["main.yml"]:
        found.append(f"single-workflow: main.yml must be the only workflow file, found {files}")
    if "main.yml" not in files:
        return found
    try:
        doc = parse_yaml(directory / "main.yml")
    except YamlError as exc:
        return [*found, f"malformed-yaml: {exc}"]
    if not isinstance(doc, dict):
        return [*found, "malformed-yaml: top level is not a mapping"]

    def rule(ok: bool, name: str, detail: str):
        if not ok:
            found.append(f"{name}: {detail}")

    rule(doc.get("on") == {"pull_request": None, "push": {"branches": ["main"]}}, "triggers",
         f"on must be pull_request (default types) and push to main only, got {doc.get('on')!r}")
    rule(doc.get("permissions") == {}, "top-permissions", f"must be an empty mapping, got {doc.get('permissions')!r}")
    jobs = doc.get("jobs")
    rule(isinstance(jobs, dict) and list(jobs) == ["web", "python", "main-gate"], "gate-job",
         f"jobs must be web, python, main-gate, got {jobs!r}")
    jobs = jobs if isinstance(jobs, dict) else {}
    runs = [run for key, job in jobs.items() for run in job_runs(key, job, rule)]
    rule(not any("${{" in run for run in runs), "expression-in-run", "a run: contains ${{; pass values through env:")
    gate = jobs.get("main-gate") if isinstance(jobs.get("main-gate"), dict) else {}
    rule(gate.get("name") == "main-gate", "gate-job", f"name must be main-gate, got {gate.get('name')!r}")
    rule(gate.get("needs") == ["web", "python"], "gate-needs", f"main-gate needs must be [web, python], got {gate.get('needs')!r}")
    rule(gate.get("if") == "always()", "gate-conditional", f"main-gate must run if: always(), got {gate.get('if')!r}")
    rule(all("if" not in j for k, j in jobs.items() if k != "main-gate" and isinstance(j, dict)), "gate-conditional",
         "only main-gate may have an if:")
    rule(gate.get("env") == GATE_ENV, "gate-results", f"main-gate env must be exactly {GATE_ENV!r}, got {gate.get('env')!r}")
    gate_steps = gate.get("steps") if isinstance(gate.get("steps"), list) else []
    rule(len(gate_steps) == 1 and isinstance(gate_steps[0], dict) and set(gate_steps[0]) == {"name", "run"}
         and str(gate_steps[0]["run"]).strip() == GATE_RUN and "defaults" not in gate and "shell" not in json.dumps(gate),
         "gate-results", "main-gate must have one plain step running exactly the pinned success check")
    python = jobs.get("python") if isinstance(jobs.get("python"), dict) else {}
    rule(isinstance(python.get("strategy"), dict) and python["strategy"].get("fail-fast") is False, "shards", "python must set fail-fast: false")
    rule(shard_problem(python) is None, "shards", shard_problem(python) or "")

    text = json.dumps(doc)
    for pattern, name, detail in (
        (r"\bsecrets\b", "secrets", "no secrets reference of any form"),
        (r"self-hosted", "self-hosted", "no self-hosted runner"),
        (r"\bhwhh/", "private-reuse", "no use of a hwhh/ repository"),
        (r"pull_request_target|workflow_run|issue_comment", "privileged-trigger", "no privileged trigger"),
    ):
        rule(re.search(pattern, text, re.IGNORECASE) is None, name, detail)
    rule(not any(isinstance(n, dict) and "continue-on-error" in n for n in _walk(doc)), "continue-on-error", "not allowed")
    return found


def _with_main(directory: Path, text: str) -> Path:
    directory.mkdir()
    (directory / "main.yml").write_text(text)
    return directory


GOOD = """name: Fixture CI

on:
  pull_request:
  push:
    branches: [main]

permissions: {}

jobs:
  web:
    name: web
    runs-on: ubuntu-24.04
    timeout-minutes: 30
    permissions:
      contents: read
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
      - name: Web gate
        run: |
          set -euo pipefail
          pnpm install --frozen-lockfile
          pnpm check
  python:
    name: python (${{ matrix.shard }})
    runs-on: ubuntu-24.04
    timeout-minutes: 45
    permissions:
      contents: read
    strategy:
      fail-fast: false
      matrix:
        shard: ["0/3", "1/3", "2/3"]
    env:
      SHARD: ${{ matrix.shard }}
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
      - id: ui
        name: Does this shard run live_ui
        run: |
          set -euo pipefail
          proofs=$(LIST_ONLY=1 bash tests/reference/run.sh)
          if grep -qx tests/reference/live_ui.py <<<"$proofs"; then
            echo needed=true >> "$GITHUB_OUTPUT"
          fi
      - name: Build the UI
        if: steps.ui.outputs.needed == 'true'
        run: pnpm build
      - name: Python gate
        run: |
          set -euo pipefail
          curl --fail --location --output uv.tar.gz https://example.test/uv.tar.gz
          bash tests/reference/run.sh
  main-gate:
    name: main-gate
    needs: [web, python]
    if: always()
    runs-on: ubuntu-24.04
    permissions: {}
    env:
      WEB: ${{ needs.web.result }}
      PYTHON: ${{ needs.python.result }}
    steps:
      - name: Every job succeeded
        run: |
          set -euo pipefail
          [[ $WEB == success && $PYTHON == success ]] || { echo "web=$WEB python=$PYTHON" >&2; exit 1; }
"""


def edit(old: str, new: str) -> str:
    """GOOD with its first `old` replaced; fails loudly if the fixture no longer contains it."""
    assert old in GOOD, f"fixture must contain {old!r}"
    return GOOD.replace(old, new, 1)


def bad_inputs() -> list[tuple[str, str, str | None]]:
    """(rule, main.yml text, extra workflow filename) for each planted fixture, all derived from GOOD."""
    set_e = "          set -euo pipefail\n"
    first = GOOD.index(set_e)
    return [
        ("unpinned-action", re.sub(r"(actions/checkout)@[0-9a-f]{40}", r"\1@v4", GOOD), None),
        ("top-permissions", edit("permissions: {}", "permissions: write-all"), None),
        ("job-permissions", edit("      contents: read", "      contents: write"), None),
        ("expression-in-run", GOOD[:first] + "          echo '${{ github.event.pull_request.title }}'\n" + GOOD[first:], None),
        ("expression-in-run", GOOD[:first] + "          echo \"${{ github.event['pull_request']['title'] }}\"\n" + GOOD[first:], None),
        ("secrets", GOOD[:first] + "          echo '${{ secrets.TOKEN }}'\n" + GOOD[first:], None),
        ("secrets", GOOD[:first] + "          echo '${{ toJSON(secrets) }}'\n" + GOOD[first:], None),
        ("secrets", edit("      - name: Web gate\n", "      - name: Web gate\n        env:\n          X: \"${{ Secrets.EXAMPLE }}\"\n"), None),
        ("self-hosted", edit("runs-on: ubuntu-24.04", "runs-on: self-hosted"), None),
        ("runner", edit("runs-on: ubuntu-24.04", "runs-on: ubuntu-latest"), None),
        ("malformed-yaml", edit("    steps:\n", "    steps:\n   - uses: x\n"), None),
        ("malformed-yaml", edit("branches: [main]", "branches: [main"), None),
        ("single-workflow", GOOD, "extra.yaml"),
        ("private-reuse", GOOD + "  other:\n    uses: hwhh/x/.github/workflows/y.yml@" + "a" * 40 + "\n", None),
        ("privileged-trigger", edit("  pull_request:\n", "  pull_request_target:\n"), None),
        ("continue-on-error", edit("    timeout-minutes: 30", "    timeout-minutes: 30\n    continue-on-error: true"), None),
        ("gate-conditional", edit("      - name: Web gate", "      - name: Web gate\n        if: always()"), None),
        ("gate-needs", edit("    needs: [web, python]", "    needs: [web]"), None),
        ("gate-conditional", edit("    if: always()\n", ""), None),
        ("gate-results", edit("needs.python.result", "needs.web.result"), None),
        ("gate-job", GOOD + "  extra:\n    runs-on: ubuntu-24.04\n    steps:\n      - run: echo\n", None),
        ("shards", edit("fail-fast: false", "fail-fast: true"), None),
        ("shards", edit('["0/3", "1/3", "2/3"]', '["0/3", "2/3"]'), None),
        ("shards", edit('["0/3", "1/3", "2/3"]', '["0/3", "0/3", "1/3", "2/3"]'), None),
        ("shards", edit("      SHARD: ${{ matrix.shard }}\n", "      SHARD: 0/3\n"), None),
        ("shards", edit('        shard: ["0/3", "1/3", "2/3"]\n', '        shard: ["0/3", "1/3", "2/3"]\n        exclude:\n          - shard: "2/3"\n'), None),
        ("shards", edit('        shard: ["0/3", "1/3", "2/3"]\n', '        shard: ["0/3", "1/3", "2/3"]\n        include:\n          - shard: "0/3"\n'), None),
        ("shards", edit("      - name: Python gate\n", "      - name: Python gate\n        env:\n          SHARD: 0/3\n"), None),
        ("shards", edit("          bash tests/reference/run.sh\n  main-gate", "          SHARD=0/3 bash tests/reference/run.sh\n  main-gate"), None),
        ("gate-results", edit("          [[ $WEB == success && $PYTHON == success ]] || { echo \"web=$WEB python=$PYTHON\" >&2; exit 1; }", "          true"), None),
        ("gate-results", edit("          [[ $WEB == success && $PYTHON == success ]] ||", "          [[ $WEB == success || $PYTHON == success ]] ||"), None),
        ("gate-conditional", edit("        if: steps.ui.outputs.needed == 'true'", "        if: always()"), None),
        ("ui-detect", edit("          if grep -qx tests/reference/live_ui.py", "          if grep -q tests/reference/live_ui.py"), None),
        ("ui-detect", edit("      - name: Build the UI\n        if: steps.ui.outputs.needed == 'true'\n", "      - name: Build the UI\n"), None),
        ("gate-conditional", edit("      - name: Python gate\n", "      - name: Python gate\n        if: steps.ui.outputs.needed == 'true'\n"), None),
        ("shards", edit('        shard: ["0/3", "1/3", "2/3"]\n', ""), None),
        ("shards", edit("      matrix:\n        shard: [\"0/3\", \"1/3\", \"2/3\"]\n", "      matrix: 3\n"), None),
        ("gate-command", edit("        run: pnpm build\n", "        run: |\n          pnpm build\n          bash tests/reference/run.sh\n")
         .replace("          bash tests/reference/run.sh\n  main-gate", "          true\n  main-gate"), None),
        ("gate-command", edit("      - name: Python gate\n", "      - name: Python gate\n        env:\n          LIST_ONLY: \"1\"\n"), None),
        ("gate-command", edit("    env:\n      SHARD:", "    env:\n      LIST_ONLY: \"1\"\n      SHARD:"), None),
        ("steps", edit("    steps:\n      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n        with:\n          persist-credentials: false\n      - name: Web gate", "    steps:\n      - name: Web gate") .replace("      - name: Web gate\n        run: |\n          set -euo pipefail\n          pnpm install --frozen-lockfile\n          pnpm check\n", ""), None),
        ("gate-command", edit("          pnpm check", "          echo pnpm check"), None),
        ("gate-command", edit("          pnpm check", "          # pnpm check"), None),
        ("gate-command", edit("          bash tests/reference/run.sh", "          echo bash tests/reference/run.sh"), None),
        ("gate-command", edit("          bash tests/reference/run.sh", "          # bash tests/reference/run.sh"), None),
    ]


def check_cases(cases: list[tuple[str, str, str | None]], tmp: Path) -> list[str]:
    failures = []
    for n, (expected, text, extra) in enumerate(cases):
        directory = _with_main(tmp / f"case{n}", text)
        if extra:
            shutil.copy(directory / "main.yml", directory / extra)
        hits = violations(directory)
        if not any(h.startswith(expected + ":") for h in hits):
            failures.append(f"fixture {n} ({expected}) not rejected for that rule: {hits}")
        else:
            print(f"rejected {expected}: {next(h for h in hits if h.startswith(expected + ':'))}")
    return failures


def gate_exit_codes() -> list[str]:
    """Run the pinned main-gate script (never workflow text) for every result pair; only success/success may exit 0."""
    problems = []
    for web, python in itertools.product(("success", "failure", "cancelled", "skipped"), repeat=2):
        done = subprocess.run(["/bin/bash", "-c", GATE_RUN], env={"PATH": "/usr/bin:/bin", "WEB": web, "PYTHON": python}, capture_output=True, check=False)
        want = 0 if (web, python) == ("success", "success") else 1
        print(f"main-gate web={web} python={python} -> exit {done.returncode}")
        if done.returncode != want:
            problems.append(f"main-gate web={web} python={python} exited {done.returncode}, want {want}")
    return problems


def main() -> int:
    with TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        failures = [f"fixture workflow: {v}" for v in violations(_with_main(tmp / "good", GOOD))]
        failures += [f"repo workflows: {v}" for v in violations(WORKFLOWS)]
        failures += gate_exit_codes()
        failures += check_cases(bad_inputs(), tmp)
    for failure in failures:
        print(f"FAIL {failure}", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
