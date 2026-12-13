"""Prove `lattice onboard --repo <project>` with no pull request, through the real command: it prints every fact about the member's repo
with its owner steps and exits 0 only when none is missing; a repo with no CI gets the generic owner steps; the self-hosted labels
the base workflows use and the registered runner count are information only, never a reason to exit 1.

Only `gh` is a stand-in: a script that answers the reads from a state file the proof writes."""

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from http_oracle import require
from support.worker_world import PROFILE, Root, World, project_file, require_exit

FAKE_GH = """#!{python}
import json, sys
from pathlib import Path
state = json.loads(Path(sys.argv[0] + ".json").read_text())
argv = sys.argv[1:]
def fail(text="HTTP 404: Not Found"):
    print(text, file=sys.stderr)
    sys.exit(1)
if state.get("unreadable"):
    fail()
call = " ".join(argv)
if argv[:2] == ["api", "-i"]:
    print("HTTP/2 200\\nX-OAuth-Scopes: " + state["scopes"] + "\\n\\n{{}}")
elif "/rules/branches/" in call:
    if state.get("rules_fail"):
        fail("HTTP 502: Bad Gateway")
    print("123" if state["ruleset"] else "")
elif "/actions/runners" in call:
    if state["runners"] is None:
        fail("HTTP 403: Must have admin rights to Repository")
    print(state["runners"])
elif "/actions/workflows/" in call and "/runs?" in call:
    print(json.dumps({{"workflow_runs": [{{"id": 1, "status": "completed", "conclusion": "failure" if state["main_green"] == "red" else "success", "html_url": "https://x/runs/1"}}] if state["main_green"] else []}}))
elif "/actions/runs/1/jobs" in call:
    print(json.dumps([{{"jobs": [{{"name": "{job}", "conclusion": "success"}}]}}]))
elif "/commits/" in call:
    print("a" * 40)
elif "contents/.github/workflows/" in call and "Accept" in call:
    name = argv[-1].split("?")[0].rsplit("/", 1)[1]
    print(state["workflows"][name])
elif "contents/.github/workflows?" in call:
    print("\\n".join(state["workflows"]))
elif "/contents/" in call:
    if state.get("ci_fail"):
        fail("HTTP 502: Bad Gateway")
    if not state["ci"]:
        fail()
    print("file")
else:
    fail("unexpected " + call)
"""
SELF_HOSTED = {
    "pr.yml": "jobs:\n  gate:\n    runs-on: [self-hosted, ci-fresh]\n  review:\n    runs-on: ubuntu-latest\n",
    "release.yml": "jobs:\n  deploy:\n    runs-on:\n      - self-hosted  # the pool\n      - ci-fresh-vm\n",
}
YAML_FORMS = {
    "mapping.yml": "jobs:\n  a:\n    runs-on:\n      group: pool\n      labels: [self-hosted, ci-mapped]\n",
    "quoted.yml": "jobs:\n  a:\n    \"runs-on\": 'self-hosted'\n  b:\n    runs-on: [\n      self-hosted,\n      ci-multiline,\n    ]\n",
    "matrix.yml": "jobs:\n  a:\n    runs-on: ${{ matrix.os }}\n  b:\n    runs-on: [self-hosted, \"${{ inputs.pool }}\"]\n",
    "script.yml": "jobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n      - run: |\n          echo\n          runs-on: [self-hosted, ci-lookalike]\n",
}
WELL = {"ci": True, "ruleset": True, "main_green": True, "scopes": "repo, workflow", "workflows": {"pr.yml": "jobs:\n  gate:\n    runs-on: ubuntu-latest\n"}, "runners": 0}


def onboard(root, state, *argv):
    Path(f"{root.world.host}/onboard-gh.json").write_text(json.dumps({**WELL, **state}))
    return root.run("onboard", "--repo", "lattice", *argv)


def prove_facts(world):
    root = Root(world, "facts", kind=None)
    gh = world.host / "onboard-gh"
    gh.write_text(FAKE_GH.format(python=sys.executable, job=PROFILE["mainJob"]))
    gh.chmod(0o700)
    host = json.loads((root.path / "host.json").read_text())
    (root.path / "host.json").write_text(json.dumps({**host, "ghBin": str(gh)}))

    result = onboard(root, {})
    require_exit(result, 0, "onboard of a repo with every fact present")
    require(result.stdout.splitlines()[1:5] == ["ci: present", "ruleset: present", "main-green: present", "workflow-push: present"]
            and result.stdout.endswith("all facts present\n") and "step" not in result.stdout and "  1." not in result.stdout, f"onboard said {result.stdout!r}")

    result = onboard(root, {"ci": False, "ruleset": False})
    require_exit(result, 1, "onboard of a repo with no CI")
    for wanted in ("ci: missing", f"add a gate workflow on a GitHub-hosted runner whose job is `{PROFILE['gateCheck']}`",
                   f"create a ruleset on `main` requiring the check `{PROFILE['gateCheck']}` and `evidence/verified`", f"green run of `{PROFILE['mainJob']}`", "ruleset: missing", "main-green: not applicable (no CI)", "missing: ci, ruleset\n"):
        require(wanted in result.stdout, f"{wanted!r} not in {result.stdout!r}")
    result = onboard(root, {"ci": False}, "--stack", "expo-yarn")
    require_exit(result, 1, "onboard of a repo with no CI and a stack")
    require(", for a project on expo-yarn, and merge it by hand" in result.stdout, f"the stack was ignored: {result.stdout!r}")

    result = onboard(root, {"main_green": False})
    require_exit(result, 1, "onboard of a repo whose main run has not finished")
    require("main-green: missing" in result.stdout and "failed" not in result.stdout, f"a pending main run was told as failed: {result.stdout!r}")
    result = onboard(root, {"main_green": "red"})
    require_exit(result, 1, "onboard of a repo whose main run is red")
    require("main-green: failed\n  1. the run https://x/runs/1 finished and is not green: re-run it, or land the fix outside Lattice" in result.stdout
            and "missing: main-green\n" in result.stdout, f"a red main was not told with its step: {result.stdout!r}")

    result = onboard(root, {"rules_fail": True, "scopes": "repo"})
    require_exit(result, 1, "onboard with an unreadable ruleset and no workflow scope")
    require("ruleset: could not read" in result.stdout and "workflow-push: missing" in result.stdout and "missing: ruleset, workflow-push" in result.stdout,
            f"an unread or missing fact passed: {result.stdout!r}")

    result = onboard(root, {"workflows": SELF_HOSTED, "runners": 0})
    require_exit(result, 0, "onboard of a repo with self-hosted labels and no registered runner")
    require("self-hosted runs-on labels (information only): ci-fresh, ci-fresh-vm, self-hosted\n" in result.stdout
            and "registered runners (information only): 0 (a just-in-time pool registers none until a job runs)" in result.stdout
            and result.stdout.endswith("all facts present\n"), f"the runner facts blocked or were misread: {result.stdout!r}")
    result = onboard(root, {"workflows": SELF_HOSTED, "runners": None})
    require_exit(result, 0, "onboard with an unreadable runner list")
    require("registered runners (information only): unknown\n" in result.stdout, f"the unreadable list was not unknown: {result.stdout!r}")
    result = onboard(root, {"workflows": YAML_FORMS})
    require_exit(result, 0, "onboard of a repo whose workflows write runs-on in other YAML forms")
    require("self-hosted runs-on labels (information only): ci-mapped, ci-multiline, expression (not resolved), self-hosted\n" in result.stdout,
            f"a runs-on form was misread: {result.stdout!r}")
    result = onboard(root, {"workflows": {"broken.yml": "jobs: [unclosed\n"}})
    require_exit(result, 0, "onboard of a repo with a workflow that is not YAML")
    require("self-hosted runs-on labels (information only): unknown\n" in result.stdout, f"an unparseable workflow was not unknown: {result.stdout!r}")
    result = onboard(root, {"ci_fail": True})
    require_exit(result, 1, "onboard with only the workflow-file read failing")
    require("ci: could not read" in result.stdout and "ruleset: present" in result.stdout and "main-green: could not read" in result.stdout
            and "registered runners (information only): 0" in result.stdout and "missing: ci, main-green" in result.stdout, f"the other facts were lost: {result.stdout!r}")
    print("PASS onboard with no pull request prints every fact with its steps, exits 0 only when none is missing, gives a repo with no CI generic "
          "steps, and reports self-hosted labels and the runner count without blocking")
    return root


def prove_refusals(world, root):
    result = onboard(root, {"unreadable": True})
    require_exit(result, 2, "onboard of a repo that cannot be read")
    require("example-owner/lattice" in result.stderr and result.stdout == "",
            f"the unreadable repo was not refused alone: {result.stdout!r} {result.stderr!r}")
    result = onboard(root, {}, "--stack", "not a label")
    require_exit(result, 2, "onboard with a malformed stack")
    require("letters, digits" in result.stderr and not result.stdout, f"the malformed stack was not refused: {result.stderr!r}")
    result = onboard(root, {}, "--stack", "java-gradle", "--passing-pr", "1", "--break-pr", "2")
    require_exit(result, 2, "onboard with a stack and pull requests")
    duo = Root(world, "facts-duo", kind=None)
    (duo.path / "host.json").write_text((root.path / "host.json").read_text())
    members = {name: {**PROFILE, "github": f"example-owner/{name}"} for name in ("alpha", "beta")}
    (duo.path / "repos/duo.json").write_text(json.dumps({**project_file(), "project": "DUO", "members": members}))
    (duo.path / "repos/duo.json").chmod(0o600)
    (duo.path / "repos/lattice.json").unlink()
    require_exit(duo.run("init", "--repo", "duo"), 0, "init of the duo project")
    result = duo.run("onboard", "--repo", "duo")
    require_exit(result, 2, "onboard of a project of two members with none named")
    require("alpha, beta" in result.stderr and not result.stdout, f"the members were not listed: {result.stderr!r}")
    result = duo.run("onboard", "--repo", "duo", "--member", "beta")
    require_exit(result, 0, "onboard of the named member")
    require(result.stdout.startswith("example-owner/beta (main)\n"), f"the named member was not read: {result.stdout!r}")
    print("PASS an unreadable repo is refused naming it with no facts printed, an unknown stack and a stack beside pull requests are refused, "
          "and a project of several members is refused listing them until one is named")


def prove_greenfield(world, root):
    """A member with only `github` and `baseBranch` has nothing the worker delivers with, which is what onboarding is for."""
    bare = Root(world, "facts-bare", kind=None)
    (bare.path / "host.json").write_text((root.path / "host.json").read_text())
    member = {"github": PROFILE["github"], "baseBranch": "main"}
    (bare.path / "repos/lattice.json").write_text(json.dumps(project_file(member)))
    (bare.path / "repos/lattice.json").chmod(0o600)

    def run(state, *argv):
        Path(f"{world.host}/onboard-gh.json").write_text(json.dumps({**WELL, **state}))
        return bare.run("onboard", "--repo", "lattice", *argv)

    result = run({"unreadable": True})
    require_exit(result, 2, "onboard of an identity-only member whose repo cannot be read")
    require("example-owner/lattice" in result.stderr and result.stdout == "", f"the unreadable repo got a partial report: {result.stdout!r} {result.stderr!r}")

    result = run({"ci": False, "workflows": {}})
    require_exit(result, 1, "onboard of a member with only github and baseBranch and a repo with no workflows")
    require(result.stdout.startswith("example-owner/lattice (main)\nci: missing\n") and "add a gate workflow on a GitHub-hosted runner" in result.stdout and "ruleset: present" in result.stdout
            and "main-green: not applicable (no CI)" in result.stdout and "workflow-push: present" in result.stdout
            and "delivery-settings: missing\n  1. missing installCmd, gateCheck, mainWorkflow, mainJob, pathPrepend; set them in the project file" in result.stdout
            and "missing: ci, delivery-settings\n" in result.stdout, f"the bare member got no report: {result.stdout!r} {result.stderr!r}")

    result = run({"ci": False})  # the repo has a workflow (pr.yml), only the project file does not name it
    require_exit(result, 1, "onboard of a member that does not name the workflow its repo has")
    require("bootstrap" not in result.stdout and "Shipyard" not in result.stdout and "preset" not in result.stdout and "set `mainWorkflow`/`mainJob` to your gate workflow" in result.stdout,
            f"a repo with workflows was told to bootstrap CI: {result.stdout!r}")

    result = run({"ci": False}, "--passing-pr", "1", "--break-pr", "2")
    require_exit(result, 2, "the two-PR contract of a member that cannot deliver")
    print("PASS an identity-only member is refused when its repo cannot be read, gets the generic steps only when the repo has no workflow, and is told its missing delivery settings")


def prove_reviewer_step(world, root):
    """A profile naming a reviewerCheck gets a step to report it on PR heads; one without gets none."""
    result = onboard(root, {"ci": False})
    require_exit(result, 1, "onboard of a repo with no CI and a reviewerCheck")
    require(f"make a check run named `{PROFILE['reviewerCheck']}` report on pull request heads" in result.stdout, f"the reviewer step is missing: {result.stdout!r}")
    plain = Root(world, "facts-plain", kind=None)
    (plain.path / "host.json").write_text((root.path / "host.json").read_text())
    member = {key: value for key, value in PROFILE.items() if key != "reviewerCheck"}
    (plain.path / "repos/lattice.json").write_text(json.dumps(project_file(member)))
    (plain.path / "repos/lattice.json").chmod(0o600)
    Path(f"{world.host}/onboard-gh.json").write_text(json.dumps({**WELL, "ci": False}))
    result = plain.run("onboard", "--repo", "lattice")
    require_exit(result, 1, "onboard of a repo with no CI and no reviewerCheck")
    require("add a gate workflow" in result.stdout and "check run named" not in result.stdout, f"a reviewer step appeared with no reviewerCheck: {result.stdout!r}")
    print("PASS a reviewerCheck adds an owner step naming it, and no reviewerCheck adds none")


def prove_partly_configured(world, root):
    partly = Root(world, "facts-partly", kind=None)
    (partly.path / "host.json").write_text((root.path / "host.json").read_text())
    member = {key: value for key, value in PROFILE.items() if key not in ("installCmd", "pathPrepend")}
    (partly.path / "repos/lattice.json").write_text(json.dumps(project_file(member)))
    (partly.path / "repos/lattice.json").chmod(0o600)
    Path(f"{world.host}/onboard-gh.json").write_text(json.dumps(WELL))
    result = partly.run("onboard", "--repo", "lattice")
    require_exit(result, 1, "onboard of a member missing installCmd and pathPrepend")
    require("ci: present" in result.stdout and "delivery-settings: missing\n  1. missing installCmd, pathPrepend; set them in the project file" in result.stdout
            and "missing: delivery-settings\n" in result.stdout and "all facts present" not in result.stdout, f"the missing settings passed: {result.stdout!r}")
    print("PASS a member missing delivery settings is not reported as all facts present")


def prove_workflow_reading(root):
    """A workflow that cannot be read as YAML never aborts the report, and a label is printed as one line of plain text."""
    dated = {"dated.yml": "on: push\nreleased: 2024-13-45\njobs:\n  a:\n    runs-on: [self-hosted, on, ci-date]\n"}
    result = onboard(root, {"workflows": dated})
    require_exit(result, 0, "onboard of a repo whose workflow has an out-of-range date and an `on` label")
    require("self-hosted runs-on labels (information only): ci-date, on, self-hosted\n" in result.stdout, f"the date or `on` was misread: {result.stdout!r}")
    result = onboard(root, {"workflows": {"deep.yml": "jobs: " + "[" * 5000 + "]" * 5000 + "\n"}})
    require_exit(result, 0, "onboard of a repo whose workflow nests too deep to parse")
    require("self-hosted runs-on labels (information only): unknown\n" in result.stdout and "registered runners (information only): 0" in result.stdout
            and result.stdout.endswith("all facts present\n"), f"the deep workflow aborted or hid the report: {result.stdout!r}")
    result = onboard(root, {"workflows": {"label.yml": 'jobs:\n  a:\n    runs-on: [self-hosted, "x\\ny\\e[31mred"]\n'}})
    require_exit(result, 0, "onboard of a repo whose label holds a line break and an escape")
    require("\x1b" not in result.stdout and "self-hosted, x\\ny\\x1b[31mred\n" in result.stdout, f"a label reached the terminal raw: {result.stdout!r}")
    print("PASS an unparseable workflow is unknown without aborting the report, `on` stays a label, and a label is printed escaped on one line")


def main():
    with TemporaryDirectory() as raw:
        world = World(Path(raw).resolve())
        root = prove_facts(world)
        prove_refusals(world, root)
        prove_greenfield(world, root)
        prove_reviewer_step(world, root)
        prove_partly_configured(world, root)
        prove_workflow_reading(root)


if __name__ == "__main__":
    main()
