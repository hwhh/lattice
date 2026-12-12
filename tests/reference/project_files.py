"""Prove the project file form through the real commands: an old-form file is refused naming the file and what to do, a project of
two members that cannot deliver is initialised and served for read-only work, a folder of members takes an override block, a bad file anywhere in the root stops `init` before it writes, and the API names a
project by its file's stem.

No model runs; the commands that start a worker only reach an idle queue."""

from contextlib import closing
from datetime import UTC, datetime
import json
import re
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import sleep, time
from pathlib import Path

from http_oracle import require
from lattice.eval.any_repo import measure
from lattice.eval.evidence import TIME_FORMAT
from lattice.cli.worker import RESTART_EXIT
from lattice.worker.project import project_named
from lattice.auth.store import AuthStore
from support.api_server import api_start, available_port, get, request, serve
from support.worker_world import PROFILE, Root, World, git, project_file, require_exit


def write(root, name, data):
    path = root.path / "repos" / f"{name}.json"
    path.write_text(data if isinstance(data, str) else json.dumps(data))
    path.chmod(0o600)
    return path


def keys(root):
    with closing(sqlite3.connect((root.path / "db/lattice.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
        return [key for (key,) in db.execute("SELECT key FROM projects ORDER BY key")]


def rows(root):
    with closing(sqlite3.connect((root.path / "db/lattice.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute("SELECT key, id, name FROM projects ORDER BY key").fetchall()


def duo(members=None):
    two = {name: {"github": f"example-owner/{name}", "baseBranch": "main"} for name in ("alpha", "beta")}  # what a member the worker never serves needs
    return {"project": "DUO", "branchPrefix": "work/", "members": two if members is None else members}


DOCS = Path(__file__).resolve().parents[2] / "docs/python-mvp.md"


def docs_example():
    """The project file the operator page's folder-project example gives."""
    return json.loads(re.search(r"```json\n(.*?)\n```", DOCS.read_text().split("### Serving a folder project", 1)[1], re.DOTALL).group(1))


def prove_docs_example(world):
    root = Root(world, "docs-example", kind=None)
    example = docs_example()
    write(root, "duo", example)
    result = root.run("init", "--repo", "duo")
    require_exit(result, 0, "init of the docs example")
    written = [f"{key}  {member['github']}  {member['baseBranch']}  can deliver: yes" for key, member in example["members"].items()]
    require(result.stdout.splitlines() == written, f"init reported {result.stdout!r}, not each member as written: {written}")
    # Bad input: a member's override missing mainJob is named by init and not served.
    short = {key: value for key, value in example["members"]["web"].items() if key != "mainJob"}
    write(root, "duo", {**example, "members": {**example["members"], "web": short}})
    result = root.run("init", "--repo", "duo")
    require_exit(result, 0, "init of the example without mainJob")
    require(result.stdout.splitlines()[1] == "web  example-owner/web  main  can deliver: no (missing mainJob)", f"init reported {result.stdout!r}")
    print("PASS the operator page's folder-project example is initialised with each member reported as written, and without a member's mainJob "
          "init reports it as can deliver: no (missing mainJob)")


def prove_old_form(world):
    root = Root(world, "old-form", kind=None)
    lattice = root.path / "repos/lattice.json"
    old = write(root, "lattice", {**PROFILE, "branchPrefix": "work/", "project": "LAT"})
    for argv in (("worker", "--until-idle"), ("worker", "--repo", "lattice", "--until-idle"), ("init", "--repo", "lattice")):
        result = root.run(*argv)
        require_exit(result, 2, f"old form, {argv[0]}")
        require(str(lattice) in result.stderr and "members.<key>" in result.stderr, f"{argv[0]}: the refusal did not name the file and the move: {result.stderr!r}")
    require(root.claims() == [], "an old-form file still claimed work")
    # Bad input: a file that has its members but also a repo field at the top.
    write(root, "lattice", {**project_file(), "gateCheck": "ci / gate"})
    result = root.run("worker", "--until-idle")
    require_exit(result, 2, "a top-level gateCheck")
    require(str(old) in result.stderr and "gateCheck" in result.stderr, f"the stray field was not named: {result.stderr!r}")
    write(root, "lattice", project_file())
    require_exit(root.run("worker", "--until-idle"), 0, "the project form")
    print("PASS an old-form file is refused by init and by the worker with and without --repo, naming the file and the move, and claims nothing")


def prove_two_members(world):
    root = Root(world, "two-members", kind=None)
    write(root, "duo", duo())
    require_exit(root.run("init", "--repo", "duo"), 0, "init of two members")
    require(keys(root) == ["DUO", "LAT"], f"init filed {keys(root)}")
    for argv in (("worker", "--repo", "duo", "--until-idle"), ("worker", "--until-idle")):
        result = root.run(*argv)
        require_exit(result, 0, "the worker with a project of two members that cannot deliver")
        require("not served" not in result.stderr, f"the project was refused as not served: {result.stderr!r}")
    port = available_port()
    command, env, owner, session = api_start(root, world.scratch, port)
    with serve(command, world.scratch, env, port, [session]):
        projects = {project["key"]: project["repo"] for project in get(port, owner, "/api/projects")["projects"]}
    require(projects == {"LAT": "lattice", "DUO": "duo"}, f"the API named the projects {projects}")
    # Bad input: no member, and a member key outside the name rule.
    for members, named in (({}, "members"), ({"Alpha": PROFILE}, "members.Alpha")):
        write(root, "duo", duo(members))
        result = root.run("init", "--repo", "duo")
        require_exit(result, 2, f"members {named}")
        require(named in result.stderr, f"{named} was not named: {result.stderr!r}")
    print("PASS a project of two members holding only github and baseBranch is initialised and served by the worker with and without "
          "--repo, and the API maps its key to the file stem")


def tree(root):
    """Everything under the root but the database: a clone, a run dir or a state file a command left would show."""
    return sorted(str(path.relative_to(root.path)) for path in root.path.rglob("*") if path.parts[-2:-1] != ("db",))


def prove_one_repo_commands(world):
    """Two members that can both deliver: each command that works on one repo refuses, naming the project, before it makes a clone, a row or a run dir."""
    root = Root(world, "one-repo", kind=None)
    both = {name: {**PROFILE, "github": f"example-owner/{name}"} for name in ("alpha", "beta")}
    write(root, "duo", duo(both))
    require_exit(root.run("init", "--repo", "duo"), 0, "init of two members that can deliver")
    before = (tree(root), rows(root))
    commands = (("plan", "--repo", "duo", "Do it"), ("eval", "reset", "--repo", "duo"), ("eval", "check", "--repo", "duo"),
                ("audit", "LAT-1", "--repo", "duo"), ("onboard", "--repo", "duo", "--passing-pr", "1", "--break-pr", "2"))
    for argv in commands:
        result = root.run(*argv)
        require_exit(result, 2, " ".join(argv))
        require("project duo needs one member that can deliver for this command" in result.stderr and "2 members (alpha, beta); this command works on one repo" in result.stderr,
                f"{argv[0]}: the project and its members were not named: {result.stderr!r}")
        require((tree(root), rows(root)) == before, f"{argv[0]} left something behind: {set(tree(root)) ^ set(before[0])}")
    print("PASS plan, eval reset and check, audit and onboard refuse a project of two members, naming it, and leave no clone, row or run dir")


def prove_undeliverable(world):
    """A one-member project may leave out the delivery settings: `init` lists it as unable to deliver and the worker serves it for
    read-only work; its top-level askTokenBudget is the project's own."""
    root = Root(world, "undeliverable", kind=None)
    bare = {key: value for key, value in PROFILE.items() if key not in ("installCmd", "gateCheck")}
    write(root, "bare", {**project_file({**bare, "github": "example-owner/bare"}, key="BARE", name="bare"), "askTokenBudget": 5000})
    require(project_named("bare", root.path / "repos").ask_token_budget == 5000, "the file's askTokenBudget did not reach the project")
    result = root.run("init", "--repo", "bare")
    require_exit(result, 0, "init of a member that cannot deliver")
    require(result.stdout == f"bare  example-owner/bare  {PROFILE['baseBranch']}  can deliver: no (missing installCmd, gateCheck)\n", f"init listed {result.stdout!r}")
    require(keys(root) == ["BARE", "LAT"], f"init filed {keys(root)}")
    for argv in (("worker", "--repo", "bare", "--until-idle"), ("worker", "--until-idle")):
        result = root.run(*argv)
        require_exit(result, 0, "the worker with a member that cannot deliver")
        require("not served" not in result.stderr, f"the project was refused as not served: {result.stderr!r}")
    require_exit(root.run("init", "--repo", "lattice"), 0, "init of the complete project beside it")
    # Bad input: a delivery setting that is set but wrong is still refused, naming the field.
    for field, value in (("gateCheck", ""), ("pathPrepend", "/usr/bin")):
        write(root, "bare", project_file({**bare, "github": "example-owner/bare", field: value}, key="BARE", name="bare"))
        for argv in (("init", "--repo", "bare"), ("worker", "--until-idle")):
            result = root.run(*argv)
            require_exit(result, 2, f"{argv[0]} with {field} {value!r}")
            require(f"members.bare.{field}" in result.stderr, f"{field} was not named: {result.stderr!r}")
    # A Homebrew keg path holds '@'; a relative path or one with ':' is still refused.
    full = {**PROFILE, "github": "example-owner/bare"}
    write(root, "bare", project_file({**full, "pathPrepend": ["/opt/homebrew/opt/node@24/bin", "/opt/homebrew/opt/python@3.13/libexec/bin"]}, key="BARE", name="bare"))
    require_exit(root.run("init", "--repo", "bare"), 0, "init with Homebrew keg paths in pathPrepend")
    for bad in ("bin/node@24", "/opt/a:/opt/b@1"):
        write(root, "bare", project_file({**full, "pathPrepend": [bad]}, key="BARE", name="bare"))
        result = root.run("init", "--repo", "bare")
        require_exit(result, 2, f"init with pathPrepend entry {bad!r}")
        require("members.bare.pathPrepend.0" in result.stderr, f"pathPrepend.0 was not named: {result.stderr!r}")
    print("PASS a one-member project without delivery settings is initialised as can-deliver-no listing each, served by the worker with and "
          "without --repo, carries its file's askTokenBudget, and a wrong setting is still refused naming the field")


def prove_bad_files(world):
    """Each file refuses `init --repo duo` before it writes a row; without it the same root initialises."""
    def one_team(root):
        return ["1team", "[a-z][a-z0-9-]{0,31}"], write(root, "1team", project_file(key="TEAM", name="team")).unlink

    def not_json(root):
        write(root, "duo", "{")
        return ["duo.json", "not valid JSON"], lambda: write(root, "duo", duo())

    def repeated(root):
        other = write(root, "other", project_file({**PROFILE, "github": "example-owner/alpha"}, key="OTH", name="other"))
        return ["other.json", "duo.json"], other.unlink

    def same_folder(root):
        """One local folder in two files, spelled in two letter cases; two folders of one name, and a folder with nothing but its path, are no clash."""
        write(root, "one", project_file({"local": "/x/one/app"}, key="ONE", name="app"))
        write(root, "two", project_file({"local": "/x/two/App", "baseBranch": "main"}, key="TWO", name="app"))
        three = write(root, "three", project_file({"local": "/X/one/APP"}, key="THREE", name="app"))
        return ["three.json", "one.json", "/X/one/APP"], three.unlink

    def no_base(root):
        """Only a local folder may leave out its base branch, and one it states is checked."""
        write(root, "one", project_file({"local": "/x/one/app", "baseBranch": None}, key="ONE", name="app"))
        write(root, "two", project_file({"github": "example-owner/two"}, key="TWO", name="two"))
        named = ["members.two.baseBranch"]
        require("members.app.baseBranch" in root.run("init", "--repo", "duo").stderr, "a null baseBranch was not named")
        (root.path / "repos/one.json").unlink()
        return named, (root.path / "repos/two.json").unlink

    for case in (one_team, not_json, repeated, same_folder, no_base):
        root = Root(world, case.__name__, kind=None)
        write(root, "duo", duo())
        named, repair = case(root)
        result = root.run("init", "--repo", "duo")
        require_exit(result, 2, case.__name__)
        require(all(text in result.stderr for text in named), f"{case.__name__}: {named} not all in {result.stderr!r}")
        require(keys(root) == ["LAT"], f"{case.__name__}: a row was written: {keys(root)}")
        repair()
        require_exit(root.run("init", "--repo", "duo"), 0, f"{case.__name__} without the file")
    print("PASS a bad name, a file that is not JSON, a repo or a local folder repeated across files and a missing or null baseBranch each refuse "
          "init naming the cause, with no row written; two local folders of one name load")


def prove_naming(world):
    """`init` names the project from the file's `name`, lists each member with whether the worker can deliver to it, and renames the
    row in place: the id and the issues under it stay."""
    root = Root(world, "naming")  # files LAT-1
    database = root.path / "db/lattice.sqlite"
    write(root, "duo", {**duo(), "name": "Duo Team"})
    result = root.run("init", "--repo", "duo")
    require_exit(result, 0, "init of a named project")
    delivery = "installCmd, gateCheck, mainWorkflow, mainJob, pathPrepend"
    expected = [f"{key}  example-owner/{key}  main  can deliver: no (missing {delivery})" for key in ("alpha", "beta")]
    require(result.stdout.splitlines() == expected, f"init listed {result.stdout!r}")
    require(dict((key, name) for key, _, name in rows(root)) == {"DUO": "Duo Team", "LAT": "lattice"}, f"names: {rows(root)}")

    result = root.run("init", "--repo", "lattice")
    require(result.stdout == f"lattice  {PROFILE['github']}  {PROFILE['baseBranch']}  can deliver: yes\n", f"init listed {result.stdout!r}")
    before, database_before = rows(root), database.read_bytes()
    require_exit(root.run("init", "--repo", "duo"), 0, "init with the name unchanged")
    require(database.read_bytes() == database_before, "init with the name unchanged changed the database")

    write(root, "lattice", {**project_file(), "name": "  Lattice Core "})
    require_exit(root.run("init", "--repo", "lattice"), 0, "init with a new name")
    after = rows(root)
    require(after[1] == (before[1][0], before[1][1], "Lattice Core") and after[0] == before[0], f"the row was not renamed in place: {before} -> {after}")
    require(root.run("show", root.identifier).stdout.startswith("status:"), "LAT-1 no longer resolves")
    # Without a name the file leaves the project's name alone.
    write(root, "lattice", project_file())
    require_exit(root.run("init", "--repo", "lattice"), 0, "init without a name")
    require(rows(root) == after, "a file with no name changed the project's name")
    # Bad input: a name that is empty, blank, over 100 characters or not text refuses init naming `name`, and the row stays.
    for bad in ("", "   ", "x" * 101, 7, None):
        write(root, "lattice", {**project_file(), "name": bad})
        result = root.run("init", "--repo", "lattice")
        require_exit(result, 2, f"name {bad!r}")
        require("name" in result.stderr and rows(root) == after, f"name {bad!r}: {result.stderr!r} {rows(root)}")
    print("PASS init lists each member with can-deliver, names the project from `name`, renames it in place keeping its id and LAT-1, "
          "leaves an unchanged name's database as it was, and refuses a bad name")


def prove_discovery(world):
    """`paths` names the members: each work tree under it, read from its `.git` files with no git on the PATH; a token in an origin
    never reaches an output or the root."""
    root = Root(world, "discovery", kind=None)
    require(shutil.which("git", path=root.env()["PATH"]) is None, "git is on the proof's PATH")
    fixture = world.scratch / "fixture"
    fixture.mkdir()
    for name in ("Alpha", "BetaApp", "gamma"):
        git(world.home, world.scratch, "clone", str(world.origin), str(fixture / name))
        git(world.home, fixture / name, "config", "remote.origin.url", f"https://github.com/example-owner/{name}.git")
    (fixture / "linked").mkdir()
    (fixture / "linked/.git").write_text("gitdir: /nonexistent\n")
    beta = {"project": "BET", "name": "Beta", "paths": [str(fixture)], "branchPrefix": "work/"}
    write(root, "beta", beta)
    delivery = "installCmd, gateCheck, mainWorkflow, mainJob, pathPrepend"
    result = root.run("init", "--repo", "beta")
    require_exit(result, 0, "init of discovered members")
    expected = [f"{name.lower()}  example-owner/{name}  main  can deliver: no (missing {delivery})" for name in ("Alpha", "BetaApp", "gamma")]
    require(sorted(result.stdout.splitlines()) == expected, f"init listed {result.stdout!r}")
    require(dict((key, name) for key, _, name in rows(root))["BET"] == "Beta", f"names: {rows(root)}")
    # A paths entry that is itself a work tree is one member.
    write(root, "beta", {**beta, "paths": [str(fixture / "gamma")]})
    result = root.run("init", "--repo", "beta")
    require_exit(result, 0, "init of a work tree")
    require(result.stdout.splitlines() == [expected[2]], f"init listed {result.stdout!r}")
    # A token in the origin loads, and is kept nowhere.
    secret = "s3cr3t-token-value"
    git(world.home, fixture / "Alpha", "config", "remote.origin.url", f"https://x-access-token:{secret}@github.com/example-owner/Alpha.git")
    write(root, "beta", beta)
    result = root.run("init", "--repo", "beta")
    require_exit(result, 0, "init with a token in an origin")
    require(sorted(result.stdout.splitlines()) == expected, f"init listed {result.stdout!r}")
    # Bad input: a folder with no work tree, and a token in an origin that is not github.com, refuse naming the cause and no URL.
    before = rows(root)
    elsewhere = world.scratch / "empty"
    elsewhere.mkdir()
    write(root, "beta", {**beta, "paths": [str(elsewhere)]})
    result = root.run("init", "--repo", "beta")
    require_exit(result, 2, "a paths entry with no work tree")
    require("paths.0" in result.stderr, f"paths.0 was not named: {result.stderr!r}")
    git(world.home, fixture / "Alpha", "config", "remote.origin.url", f"https://x-access-token:{secret}@gitlab.example/example-owner/Alpha.git")
    write(root, "beta", beta)
    result = root.run("init", "--repo", "beta")
    require_exit(result, 0, "a token in an origin that is not github.com")
    require(str(fixture / "Alpha") in result.stderr and "remote.origin.url" in result.stderr, f"the folder and key were not named: {result.stderr!r}")
    require(sorted(result.stdout.splitlines()) == expected[1:], f"the rest did not load: {result.stdout!r}")
    require(rows(root) == before, "a refused file changed the projects")
    for path in [root.path, *root.path.rglob("*")]:
        require(path.is_dir() or secret.encode() not in path.read_bytes(), f"the token is in {path}")
    require(secret not in result.stdout + result.stderr, "the token was printed")
    require("gitlab" not in result.stderr, f"the URL was printed: {result.stderr!r}")
    print("PASS paths finds each work tree's members with no git on the PATH, from the origin and refs/remotes/origin/HEAD; a token in an origin "
          "is accepted and never kept; a folder with no work tree is refused, and a non-github.com origin is left out naming the cause while the rest load")


def prove_ask_token_budget(world):
    """`askTokenBudget` stands at the top of the file: it passes `init`, reaches the served member's profile, and is refused as a
    member's key; a bad value is refused naming it and the file."""
    root = Root(world, "budget", kind=None)
    path = write(root, "lattice", {**project_file(), "askTokenBudget": 5000})
    require_exit(root.run("init", "--repo", "lattice"), 0, "init with a top-level askTokenBudget")
    require(project_named("lattice", root.path / "repos").profile.ask_token_budget == 5000, "the budget did not reach the profile")
    write(root, "lattice", project_file({**PROFILE, "askTokenBudget": 5000}))
    result = root.run("init", "--repo", "lattice")
    require_exit(result, 2, "a member's askTokenBudget")
    require("members.lattice.askTokenBudget: unknown key" in result.stderr, f"the member's key was not refused as unknown: {result.stderr!r}")
    # Bad input: a value that is not an integer of 1 or more.
    for bad in (0, True, 1.5, "5000"):
        write(root, "lattice", {**project_file(), "askTokenBudget": bad})
        result = root.run("init", "--repo", "lattice")
        require_exit(result, 2, f"askTokenBudget {bad!r}")
        require("askTokenBudget" in result.stderr and str(path) in result.stderr, f"askTokenBudget {bad!r}: {result.stderr!r}")
    print("PASS a top-level askTokenBudget passes init and reaches the served profile; a member's is refused as an unknown key and a bad value is refused naming it")


def prove_paths_unserved(world):
    """A `paths` project that finds one work tree, with no override for it, is served for read-only work."""
    root = Root(world, "paths-unserved", kind=None)
    tree = world.scratch / "single"
    git(world.home, world.scratch, "clone", str(world.origin), str(tree))
    git(world.home, tree, "config", "remote.origin.url", "https://github.com/example-owner/single.git")
    write(root, "solo", {"project": "SOLO", "paths": [str(tree)], "branchPrefix": "work/"})
    require_exit(root.run("init", "--repo", "solo"), 0, "init of one work tree under paths")
    for argv in (("worker", "--repo", "solo", "--until-idle"), ("worker", "--until-idle")):
        result = root.run(*argv)
        require_exit(result, 0, "the worker with one work tree under paths")
        require("not served" not in result.stderr, f"the project was refused as not served: {result.stderr!r}")
    print("PASS a paths project that finds one work tree, with no delivery settings, is served by the worker with and without --repo")


def prove_left_out(world, root, fixture, duo_file, result):
    """What `init` printed for the fixture, `result`: each child left out on a line of its own with its reason."""
    require(all(line.startswith("left out: ") for line in result.stderr.splitlines()), f"a left-out folder name split or forged a line: {result.stderr!r}")
    reasons = {line.split(": ")[1].removeprefix(f"{fixture}/"): line for line in result.stderr.splitlines()}
    require(sorted(reasons) == ["My_Repo", "badhead", "elsewhere", "line forged", "members.ghost", "members.owned", "noorigin", "plain", "selfhead"],
            f"init left out {result.stderr!r}")
    require("another project file" in result.stderr and "gitlab" not in result.stderr, f"the reasons are wrong: {result.stderr!r}")
    require("no origin remote" in reasons["noorigin"] and "github.com URL" in reasons["elsewhere"], f"noorigin and elsewhere read alike: {result.stderr!r}")
    require("member key" in reasons["My_Repo"] and "a..b" not in reasons["badhead"] and "origin/HEAD" in reasons["badhead"] and "baseBranch" in reasons["selfhead"], f"the reasons are wrong: {result.stderr!r}")
    # A checkout with a bad identity found after a valid one of the same key is left out; two valid ones are still refused.
    second = world.scratch / "catalog-second"
    git(world.home, world.scratch, "clone", str(world.origin), str(second / "App"))
    git(world.home, second / "App", "config", "remote.origin.url", "https://gitlab.example/example-owner/x.git")
    write(root, "duo", {**duo_file, "paths": [str(fixture), str(second)]})
    result = root.run("init", "--repo", "duo")
    require_exit(result, 0, "a bad checkout of a key a valid one holds")
    require(f"left out: {second}/App: " in result.stderr, f"the second App was not left out: {result.stderr!r}")
    git(world.home, second / "App", "config", "remote.origin.url", "https://github.com/example-owner/second.git")
    (second / "App/.git/refs/remotes/origin").mkdir(parents=True, exist_ok=True)
    (second / "App/.git/refs/remotes/origin/HEAD").write_text("ref: refs/remotes/origin/main\n")
    result = root.run("init", "--repo", "duo")
    require_exit(result, 2, "two valid checkouts of one key")
    require("second member with the key app" in result.stderr, f"the collision was not named: {result.stderr!r}")


FAKE_GITHUB = """#!{python}
import json, sys
from pathlib import Path
state = json.loads(Path(sys.argv[0] + ".json").read_text())
argv = sys.argv[1:]
with open(state["calls"], "a") as log:
    log.write(" ".join(argv) + "\\n")
if argv == ["auth", "git-credential", "get"]:
    print("username=fake\\npassword=fake-stand-in-credential")
elif argv[:2] == ["api", "graphql"] and "viewer" in " ".join(argv):
    print("controller-bot")
elif argv[0] == "pr":
    pull = state["pulls"][argv[2]]
    print(json.dumps({{"state": "OPEN", "headRefName": "work", "headRefOid": pull["head"], "baseRefName": "main", "author": {{"login": "worker-bot"}},
                      "isCrossRepository": False, "mergeCommit": None}}))
elif argv[1].endswith("/check-runs?filter=latest&per_page=100"):
    head = argv[1].split("/")[4]
    runs = next(pull["runs"] for pull in state["pulls"].values() if pull["head"] == head)
    print(json.dumps({{"check_runs": [{{"name": name, "status": "completed", "conclusion": conclusion, "head_sha": head}} for name, conclusion in runs.items()]}}))
elif argv[1].endswith("/statuses?per_page=100"):
    print("[]")
elif argv[:3] == ["api", argv[1], "--jq"]:
    print("true")
else:
    sys.exit("unsupported " + " ".join(argv))
"""


def prove_onboard_member(world, root):
    """`onboard --member app` reads the CI of that member's repo only: its passing PR's checks and its break PR's failing gate."""
    gh = world.host / "ci-gh"
    calls, state = world.scratch / "ci-calls", Path(f"{gh}.json")
    gh.write_text(FAKE_GITHUB.format(python=sys.executable))
    gh.chmod(0o700)
    host = json.loads((root.path / "host.json").read_text())
    (root.path / "host.json").write_text(json.dumps({**host, "ghBin": str(gh)}))
    green = {PROFILE["gateCheck"]: "success", PROFILE["reviewerCheck"]: "success"}
    pulls = {"1": {"head": "a" * 40, "runs": green}, "2": {"head": "b" * 40, "runs": {PROFILE["gateCheck"]: "failure"}}}
    state.write_text(json.dumps({"calls": str(calls), "pulls": pulls}))
    check = ("onboard", "--repo", "duo", "--passing-pr", "1", "--break-pr", "2")
    result = root.run(*check, "--member", "app")
    require_exit(result, 0, "onboard of a member whose CI is right")
    require(f"{PROFILE['gateCheck']} is green on PR #1 and red on PR #2" in result.stdout, f"onboard said {result.stdout!r}")
    seen = {part.split("/commits/")[0].removeprefix("repos/") for line in calls.read_text().splitlines() for part in line.split() if part.startswith("repos/")}
    seen |= {line.split()[line.split().index("--repo") + 1] for line in calls.read_text().splitlines() if "--repo" in line.split()}
    require(seen == {"example-owner/lattice"}, f"the calls went to {seen}")
    pulls["2"]["runs"] = green  # the break PR's gate is green: the planted break is not caught
    state.write_text(json.dumps({"calls": str(calls), "pulls": pulls}))
    result = root.run(*check, "--member", "app")
    require_exit(result, 2, "onboard of a member whose break PR is green")
    require("PR #2" in result.stderr and "ended success, not failure" in result.stderr, f"the green break PR was not refused: {result.stderr!r}")
    for member, named in (("beta", "cannot deliver (missing installCmd"), ("nope", "no member nope")):
        result = root.run(*check, "--member", member)
        require_exit(result, 2, f"onboard --member {member}")
        require(named in result.stderr, f"{named} not in {result.stderr!r}")


def prove_taken_member(world):
    """A project file that names a member takes it from a `paths` project. The worker serves both files, the paths project for read-only
    work on what is left; one whose every child another file names is refused by name, and does not stop the worker."""
    root = Root(world, "taken", kind=None)
    fixture = world.scratch / "taken-fixture"
    fixture.mkdir()
    for name in ("alpha", "beta"):
        git(world.home, world.scratch, "clone", str(world.origin), str(fixture / name))
        git(world.home, fixture / name, "config", "remote.origin.url", f"https://github.com/example-owner/{name}.git")
    delivery = {field: value for field, value in PROFILE.items() if field not in ("github", "baseBranch")}
    write(root, "disc", {"project": "DISC", "paths": [str(fixture)], "branchPrefix": "work/", "members": {"alpha": delivery}})
    write(root, "mine", project_file({**PROFILE, "github": "example-owner/alpha"}, key="MINE", name="alpha"))
    result = root.run("init", "--repo", "disc")
    require_exit(result, 0, "init of the paths project that lost its member")
    require("another project file" in result.stderr and result.stdout.splitlines() == ["beta  example-owner/beta  main  can deliver: no (missing installCmd, gateCheck, mainWorkflow, mainJob, pathPrepend)"],
            f"init printed {result.stdout!r} and {result.stderr!r}")
    for argv in (("worker", "--until-idle"), ("worker", "--repo", "disc", "--until-idle")):
        result = root.run(*argv)
        require_exit(result, 0, "the worker beside a paths project that lost a member")
        require("not served" not in result.stderr, f"the project was refused as not served: {result.stderr!r}")
    # Bad input: a paths project whose only child another file names has no member left, so `init` refuses it naming its file, and the worker says so and serves the rest.
    shutil.rmtree(fixture / "beta")
    for argv, code, name in ((("init", "--repo", "disc"), 2, "disc.json"), (("worker", "--until-idle"), 0, "project disc")):
        result = root.run(*argv)
        require_exit(result, code, f"{argv[0]} on a paths project with no member left")
        require(name in result.stderr and "no member is left" in result.stderr and "members.alpha" in result.stderr, f"{argv[0]}: the empty project was not named: {result.stderr!r}")
    print("PASS a project file naming a member takes it from a paths project, which the worker serves with and without --repo on what is left; "
          "one left with no member is refused by init naming its file and said by the worker, which serves the rest")


def prove_taken_member_left_one(world):
    """When another project file takes one of two members that can deliver, the member left is what a command on one repo works on:
    audit gets past the one-repo check and stops later, at the issue it does not know (exit 2)."""
    root = Root(world, "taken-one", kind=None)
    fixture = world.scratch / "taken-one-fixture"
    fixture.mkdir()
    for name in ("alpha", "beta"):
        git(world.home, world.scratch, "clone", str(world.origin), str(fixture / name))
        git(world.home, fixture / name, "config", "remote.origin.url", f"https://github.com/example-owner/{name}.git")
    delivery = {field: value for field, value in PROFILE.items() if field not in ("github", "baseBranch")}
    write(root, "disc", {"project": "DISC", "paths": [str(fixture)], "branchPrefix": "work/", "members": {"alpha": delivery, "beta": delivery}})
    write(root, "mine", project_file({**PROFILE, "github": "example-owner/alpha"}, key="MINE", name="alpha"))
    result = root.run("init", "--repo", "disc")
    require_exit(result, 0, "init of the paths project left with one member")
    result = root.run("audit", "--repo", "disc", "DISC-1")
    require_exit(result, 2, "audit of the paths project left with one member")
    require("Issue DISC-1 not found" in result.stderr, f"audit stopped on {result.stderr!r}, not at the issue it does not know")
    print("PASS a paths project left with one member that can deliver, after another file took the other, is what a command on one repo works on")


def prove_reviewer_optional(world):
    """A member with no `reviewerCheck` delivers, is onboarded on its gate check alone and counted by the Any repo gate with an empty reviewerCheck; one that sets
    a bad `reviewerCheck`, or `hostedReviewRepoId` without it, is refused naming the field."""
    root = Root(world, "no-reviewer", kind=None)
    (root.path / "repos/lattice.json").unlink()  # its member would own the origin `app` has
    bare = {field: value for field, value in PROFILE.items() if field != "reviewerCheck"}
    gate = PROFILE["gateCheck"]
    write(root, "app", project_file(bare, key="APP", name="app"))
    result = root.run("init", "--repo", "app")
    require_exit(result, 0, "init of a member with no reviewerCheck")
    require(result.stdout == f"app  {PROFILE['github']}  main  can deliver: yes\n", f"init listed {result.stdout!r}")
    for name, extra in (("hosted", {"hostedReviewRepoId": 414}), ("empty", {"reviewerCheck": ""}), ("lines", {"reviewerCheck": "a\nb"})):
        write(root, "app", project_file({**bare, **extra}, key="APP", name="app"))
        result = root.run("init", "--repo", "app")
        require_exit(result, 2, f"init with a bad reviewer setting: {name}")
        require("members.app.reviewerCheck" in result.stderr, f"{name}: reviewerCheck was not named: {result.stderr!r}")
    write(root, "app", project_file({**bare, "reviewerCheck": "ci / review", "hostedReviewRepoId": 414}, key="APP", name="app"))
    require_exit(root.run("init", "--repo", "app"), 0, "init of a member with a reviewer and a hosted review")
    write(root, "app", project_file(bare, key="APP", name="app"))
    gh = world.host / "no-reviewer-gh"
    calls, state = world.scratch / "no-reviewer-calls", Path(f"{gh}.json")
    gh.write_text(FAKE_GITHUB.format(python=sys.executable))
    gh.chmod(0o700)
    host = json.loads((root.path / "host.json").read_text())
    (root.path / "host.json").write_text(json.dumps({**host, "ghBin": str(gh)}))
    pulls = {"1": {"head": "a" * 40, "runs": {gate: "success"}}, "2": {"head": "b" * 40, "runs": {gate: "failure"}}}
    state.write_text(json.dumps({"calls": str(calls), "pulls": pulls}))
    check = ("onboard", "--repo", "app", "--passing-pr", "1", "--break-pr", "2")
    require_exit(root.run(*check), 0, "onboard of a member with no reviewerCheck")
    (record,) = (root.path / "eval/evidence/any-repo").glob("onboard-app-*.json")
    contract = json.loads(record.read_text())["contract"]
    require(contract == {"github": PROFILE["github"], "baseBranch": "main", "gateCheck": gate, "reviewerCheck": ""}, f"the onboard record holds {contract}")
    row = {"id": "a1", "kind": "change", "verdict": "pass", "repo": "app", "contract": contract, "merged": True}
    sleep(1.1)  # the run starts after the onboarding, and not in the future
    ran = {"started": datetime.now(UTC).strftime(TIME_FORMAT), "asks": [row]}
    word, detail = measure(root.path, ran)
    require(word == "no evidence" and detail.startswith(f"1 of 2 distinct repos qualify ({PROFILE['github']})"), f"measure said {word}: {detail}")
    for bad in (None, gate):  # a stored record whose reviewerCheck is not the effective (empty) one is no evidence
        word, detail = measure(root.path, {**ran, "asks": [{**row, "contract": {**contract, "reviewerCheck": bad}}]})
        require(word == "no evidence" and "qualify" not in detail, f"a stored reviewerCheck {bad!r} was accepted: {word}: {detail}")
    # Bad input, after the measure (a later refusal is the newest record): the gate run missing on the passing PR is refused naming it.
    pulls["1"]["runs"] = {}  # the gate check is missing on the passing PR: refused naming it
    state.write_text(json.dumps({"calls": str(calls), "pulls": pulls}))
    result = root.run(*check)
    require_exit(result, 2, "onboard with no gate run on the passing PR")
    require(gate in result.stderr, f"the missing gate check was not named: {result.stderr!r}")
    print("PASS a member with no reviewerCheck is initialised as can deliver, onboarded on its gate check alone (the record holds an empty reviewerCheck), and "
          "counted by the Any repo gate; hostedReviewRepoId without it, an empty one and a two-line one are refused naming reviewerCheck")


def prove_catalog(world):
    """`paths` beside a `members` override block: init lists every member found with whether it can deliver and says on stderr which
    child it left out and why, and `onboard --member` reads the CI of one member."""
    root = Root(world, "catalog", kind=None)
    (root.path / "repos/lattice.json").unlink()  # its member would own the origin the folder `app` has
    fixture = world.scratch / "catalog-fixture"
    fixture.mkdir()
    for name, origin in (("app", "example-owner/lattice"), ("beta", "example-owner/beta"), ("owned", "example-owner/owned"),
                         ("noorigin", None), ("elsewhere", "gitlab.example/example-owner/x")):
        git(world.home, world.scratch, "clone", str(world.origin), str(fixture / name))
        if origin is None:
            git(world.home, fixture / name, "remote", "remove", "origin")
        else:
            git(world.home, fixture / name, "config", "remote.origin.url", f"https://{origin if '.' in origin.split('/')[0] else 'github.com/' + origin}.git")
    (fixture / "plain").mkdir()
    (fixture / "line\nforged: yes").mkdir()  # a folder name is one line only once it is printed
    git(world.home, world.scratch, "clone", str(world.origin), str(fixture / "My_Repo"))  # a valid checkout whose folder is no member key
    # Each origin/HEAD passes the discovery pattern but names no branch git would accept.
    for name, head in (("badhead", "a..b"), ("selfhead", "HEAD")):
        git(world.home, world.scratch, "clone", str(world.origin), str(fixture / name))
        git(world.home, fixture / name, "config", "remote.origin.url", f"https://github.com/example-owner/{name}.git")
        (fixture / name / ".git/refs/remotes/origin").mkdir(parents=True, exist_ok=True)
        (fixture / name / ".git/refs/remotes/origin/HEAD").write_text(f"ref: refs/remotes/origin/{head}\n")
    delivery = {key: value for key, value in PROFILE.items() if key not in ("github", "baseBranch")}
    duo_file = {"project": "DUO", "branchPrefix": "work/", "paths": [str(fixture)], "members": {"app": delivery, "ghost": delivery}}
    write(root, "duo", duo_file)
    write(root, "elsewhere", project_file({**PROFILE, "github": "example-owner/owned"}, key="OWN", name="owned"))
    result = root.run("init", "--repo", "duo")
    require_exit(result, 0, "init of paths with members")
    require(result.stdout.splitlines() == [
        "app  example-owner/lattice  main  can deliver: yes",
        "beta  example-owner/beta  main  can deliver: no (missing installCmd, gateCheck, mainWorkflow, mainJob, pathPrepend)",
    ], f"init listed {result.stdout!r}")
    prove_left_out(world, root, fixture, duo_file, result)
    write(root, "duo", duo_file)
    # Bad input: an override that leaves out one delivery field cannot deliver, naming it.
    short = {key: value for key, value in delivery.items() if key != "mainJob"}
    write(root, "duo", {**duo_file, "members": {"app": short}})
    require(root.run("init", "--repo", "duo").stdout.splitlines()[0] == "app  example-owner/lattice  main  can deliver: no (missing mainJob)",
            "an override without mainJob was not named")
    write(root, "duo", duo_file)
    # The worker serves its one member that can deliver.
    served = root.run("worker", "--repo", "duo", "--until-idle")
    require((served.returncode, served.stdout) == (0, "idle\n"), f"the worker did not serve the one member that can deliver: {served.stdout!r} {served.stderr!r}")
    # Bad input: an override that sets what discovery decides is refused naming the field; a key that is no name is refused.
    for field, value in (("github", "example-owner/x"), ("baseBranch", "main"), ("local", "/x/app")):
        write(root, "duo", {**duo_file, "members": {"app": {**delivery, field: value}}})
        result = root.run("init", "--repo", "duo")
        require_exit(result, 2, f"override {field}")
        require(f"members.app.{field}" in result.stderr, f"{field} was not named: {result.stderr!r}")
    write(root, "duo", {**duo_file, "members": {"app": {**delivery, "gateCheck": ""}}})
    result = root.run("init", "--repo", "duo")
    require_exit(result, 2, "an override with a bad value")
    require("members.app.gateCheck" in result.stderr, f"gateCheck was not named: {result.stderr!r}")
    write(root, "duo", duo_file)
    prove_onboard_member(world, root)
    # Bad input: a local member in a project of several cannot deliver; a project of one local member can.
    local = {"local": "/x/one@2/app", "baseBranch": "main", "installCmd": "true", "gateCmd": "true", "pathPrepend": []}
    write(root, "duo", {**duo(), "members": {"app": local, "web": {**PROFILE, "github": "example-owner/web"}}})
    result = root.run("init", "--repo", "duo")
    require_exit(result, 0, "init of a local member beside a hosted one")
    require(result.stdout.splitlines() == ["app  /x/one@2/app  main  can deliver: no (local member in a multi-member project)",
                                           "web  example-owner/web  main  can deliver: yes"], f"init listed {result.stdout!r}")
    write(root, "duo", {**duo(), "members": {"app": local}})
    require(root.run("init", "--repo", "duo").stdout == "app  /x/one@2/app  main  can deliver: yes\n", "a one-member local project changed")
    print("PASS paths with members lists each member with can-deliver and names each child, override key and member it left out; an override "
          "of github, baseBranch or local is refused naming the field; onboard --member reads that member; a local member beside others cannot deliver")


def prove_restart_on_new_profile(world, root, folder):
    """A worker serving every profile goes on while `repos/` is as it loaded it, and once a profile file appears it finishes the step it
    is on and exits RESTART_EXIT, which the service relaunches."""
    worker = subprocess.Popen(root.command("worker", "--service"), cwd=world.scratch, env=root.env(), stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        # Two idle ticks, a wait between them: nothing changed, so it is still serving.
        ticks = [worker.stdout.readline().strip() for _ in range(2)]
        require(ticks == ["idle", "idle"] and worker.poll() is None, f"the worker did not idle on an unchanged repos/: {ticks} {worker.poll()}")
        # Bad input: a hand edit that is no JSON does not restart it into a relaunch loop; it goes on serving.
        write(root, "bad", "{not json")
        ticks = [worker.stdout.readline().strip() for _ in range(3)]
        require(ticks == ["idle"] * 3 and worker.poll() is None, f"the worker did not keep serving after a bad profile: {ticks} {worker.poll()}")
        other = world.scratch / "folder-new"
        git(world.home, world.scratch, "clone", str(world.origin), str(other))
        git(world.home, other, "config", "remote.origin.url", "https://github.com/example-owner/other.git")
        # A valid profile that does not load yet, as `_write` leaves it for a moment: two names for one file. Once the spare name goes,
        # its size and mtime stay the same, and the worker still notices that it loads now.
        spare, named = root.path / "repos/.spare.tmp", root.path / "repos/.named.tmp"
        spare.touch(0o600)
        spare.write_text(json.dumps({"project": "OTH", "branchPrefix": "lattice", "paths": [str(other)]}))
        named.hardlink_to(spare)
        named.replace(root.path / "repos/bad.json")
        ticks = [worker.stdout.readline().strip() for _ in range(3)]
        require(ticks == ["idle"] * 3 and worker.poll() is None, f"the worker did not keep serving on a half-made profile: {ticks} {worker.poll()}")
        spare.unlink()
        code = worker.wait(timeout=30)
        require(code == RESTART_EXIT, f"the worker exited {code} after a new profile appeared, not {RESTART_EXIT}")
        errors = [line for line in worker.stderr.read().splitlines() if line.startswith("error:")]
        require(len(errors) == 2 and all("bad.json" in line for line in errors), f"the bad profiles were reported {errors}")
    finally:
        worker.kill()
        worker.wait()
        worker.stdout.close()
        worker.stderr.close()
        for name in ("bad.json", ".spare.tmp", ".named.tmp"):
            (root.path / "repos" / name).unlink(missing_ok=True)


def prove_folder_refusals(root, post, profiles, good, member, bare, local):
    """What the API refuses leaves no file and no row."""
    before = profiles()
    # Bad input: a member, another origin, a relative path, a key in use, a folder in or around the root, a lone surrogate no file name can hold.
    post(good, 403, member)
    post(good, 403, origin="https://elsewhere.test")
    post({**good, "path": "notes"}, 400)
    post({**good, "key": "LAT"}, 409)
    post({**good, "path": str(root.path / "repos")}, 400)
    post({**good, "path": str(root.path.parent)}, 400)
    post({**good, "path": "/\ud800"}, 400)
    post({**good, "path": "/\udc80"}, 400)
    post({**good, "path": "/\udc80/x"}, 400)
    # A link beside the Lattice root, outside it, that leads into it.
    link = root.path.with_name(f"{root.path.name}-link")
    link.symlink_to(root.path / "repos")
    try:
        post({**good, "path": str(link)}, 400)
        # `..` after a link is the parent of where the link leads, the root here, not the folder the text names.
        post({**good, "path": f"{link}/../{Path(good['path']).relative_to(root.path.parent)}"}, 422)
    finally:
        link.unlink()
    # A path through a missing folder or a file names no folder, though the folder around it is a good one.
    for inner in ("missing/..", ".git/config/../.."):
        post({**good, "path": f"{good['path']}/{inner}"}, 422)
    # The project's file name is taken by a link that leads nowhere: refused, and the link stands.
    taken = root.path / "repos/my-notes.json"
    taken.symlink_to(root.path / "nowhere.json")
    try:
        post(good, 409)
        require(taken.is_symlink(), "the add replaced a link")
    finally:
        taken.unlink()
    shouted = root.path.with_name(root.path.name.upper())
    if shouted.exists() and shouted.samefile(root.path):  # a case-insensitive volume spells the root another way
        post({**good, "path": str(shouted)}, 400)
        post({**good, "path": str(shouted / "repos")}, 400)
    require(profiles() == before and keys(root) == ["LAT"], f"a refused request left {profiles()} {keys(root)}")
    # A folder with no work tree: refused with the loader's words. A work tree that is no GitHub clone: with the reason discovery gives.
    refused = post({**good, "path": str(bare)}, 422)["error"]["message"]
    require("no work tree" in refused and str(bare) in refused, f"the refusal was {refused!r}")
    refused = post({**good, "path": str(local)}, 422)["error"]["message"]
    require("no origin remote" in refused and str(local) in refused, f"the refusal was {refused!r}")
    # A folder whose profile the loader refuses once it is written (another profile does not load): no file and no row, so the retry is not a conflict.
    # Undoing it needs no second write: one that fails, as on a database grown busy, would leave the row.
    write(root, "bad", "{not json")
    with closing(sqlite3.connect(root.path / "db/lattice.sqlite", isolation_level=None)) as db:
        db.execute("CREATE TRIGGER no_undo BEFORE DELETE ON projects BEGIN SELECT RAISE(ABORT, 'busy'); END")
        try:
            post(good, 422)
        finally:
            db.execute("DROP TRIGGER no_undo")
            (root.path / "repos/bad.json").unlink()
    # A busy database: 503 before any file is written, so the retry is not a conflict.
    with closing(sqlite3.connect(root.path / "db/lattice.sqlite", isolation_level=None)) as busy:
        busy.execute("BEGIN IMMEDIATE")
        post(good, 503)
    require(profiles() == before and keys(root) == ["LAT"], f"a refusal left {profiles()} {keys(root)}")


def prove_add_folder(world):
    """The API adds a local folder as a project: a profile file the loader accepts, a row, and the repo map, so the list groups it at once;
    a folder that is no work tree leaves nothing behind; the owner on the same origin alone may, and a bad path, key or folder is refused."""
    root = Root(world, "add-folder", kind=None)
    folder = world.scratch / "folder-add" / "notes"
    git(world.home, world.scratch, "clone", str(world.origin), str(folder))
    git(world.home, folder, "config", "remote.origin.url", "https://github.com/example-owner/notes.git")
    bare = world.scratch / "folder-bare"
    bare.mkdir()
    local = world.scratch / "folder-local"
    local.mkdir()
    git(world.home, local, "init", "-q")
    git(world.home, local, "commit", "-q", "--allow-empty", "-m", "c")
    port = available_port()
    command, env, owner, session = api_start(root, world.scratch, port)
    store = AuthStore(world.scratch / f"auth-{port}" / "auth.sqlite")
    require(store.admit_member(session, "202", clock=time) is not None, "admit a member")
    cookie = next(iter(owner["cookies"]))
    member = {**owner, "cookies": {cookie: store.create_session(202, now=int(time()), ttl=900)}}
    origin = "https://" + owner["host"]

    def post(body, expected, who=owner, *, origin=origin):
        _, raw = request(port, "POST", "/api/projects/folders", expected, host=who["host"], cookies=who["cookies"], origin=origin, body=body)
        return json.loads(raw)

    def profiles():
        return sorted(path.name for path in (root.path / "repos").iterdir())

    good = {"path": str(folder), "name": "My Notes", "key": "NOTE"}
    with serve(command, world.scratch, env, port, [session]):
        before = profiles()
        request(port, "POST", "/api/projects/folders", 401, host=owner["host"], origin=origin, body=good)  # signed out
        prove_folder_refusals(root, post, profiles, good, member, bare, local)
        # A work tree, the lock released: the retry makes the profile, the row and the grouping.
        created = post(good, 201)["project"]
        require(created["key"] == "NOTE" and created["name"] == "My Notes", f"created {created}")
        file = root.path / "repos/my-notes.json"
        require(file.stat().st_mode & 0o777 == 0o600, "the profile is not 0600")
        shape = {"project": "NOTE", "branchPrefix": "lattice", "paths": [str(folder)], "name": "My Notes"}
        require(json.loads(file.read_text()) == shape, f"the profile is {file.read_text()!r}")
        require(project_named("my-notes", root.path / "repos").title == "My Notes", "the loader does not read the profile")
        projects = {project["key"]: project["repo"] for project in get(port, owner, "/api/projects")["projects"]}
        require(projects == {"LAT": "lattice", "NOTE": "my-notes"}, f"the API named the projects {projects}")
        require(profiles() == sorted([*before, "my-notes.json"]), f"the repos folder holds {profiles()}")
        # The same key, and the same name under another key, are refused and the first project stands.
        post(good, 409)
        post({**good, "key": "NOTE2"}, 409)
        require(profiles() == sorted([*before, "my-notes.json"]) and keys(root) == ["LAT", "NOTE"], "a refusal changed the projects")
    prove_restart_on_new_profile(world, root, folder)
    print("PASS the API adds a folder as a project: 0600 profile the loader reads, a row, grouped under its file's name at once; a folder "
          "with no work tree or no GitHub origin is refused with the loader's words, and a busy database answers 503, each leaving nothing; "
          "a worker serving every profile restarts when a profile appears; a member, another origin, a relative path, a lone surrogate, a used key or name and a path in or around the root, spelled as it is or in "
          "another case, are refused")


def main():
    with TemporaryDirectory() as raw:
        world = World(Path(raw).resolve())
        prove_old_form(world)
        prove_two_members(world)
        prove_one_repo_commands(world)
        prove_docs_example(world)
        prove_undeliverable(world)
        prove_bad_files(world)
        prove_naming(world)
        prove_discovery(world)
        prove_ask_token_budget(world)
        prove_paths_unserved(world)
        prove_taken_member(world)
        prove_taken_member_left_one(world)
        prove_catalog(world)
        prove_reviewer_optional(world)
        prove_add_folder(world)


if __name__ == "__main__":
    main()
