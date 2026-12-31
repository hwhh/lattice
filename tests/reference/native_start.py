"""Start an installed wheel with only one native CLI, observe the worker and refuse a missing or paused provider."""

import json
from pathlib import Path
import shutil
import stat
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from http_oracle import require
from support.api_server import api_start, available_port, get, serve
from support.project_http import install_wheel

CLI = r"""
import json
from pathlib import Path
import subprocess
import sys

name = Path(sys.argv[0]).name
if sys.argv[1:] == ["--version"]:
    print({"claude": "2.1.0 (Claude Code)", "codex": "codex-cli 0.180.0", "agy": "1.5.20"}[name])
    sys.exit()
if "--json-schema" not in sys.argv and "exec" not in sys.argv:
    sys.exit(1)  # no quota reading
assert "note.txt" in sys.stdin.read()
assert Path("note.txt").read_text() == "violet\n"
head = subprocess.check_output(["/usr/bin/git", "rev-parse", "HEAD"], text=True).strip()
answer = {"verdict": "answered", "answers": [{"index": 0, "answer": name, "evidence": ["note.txt:1@" + head]}], "findings": []}
if name == "codex":
    print(json.dumps({"type": "thread.started"}))
    print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(answer)}}))
    print(json.dumps({"type": "turn.completed"}))
elif name == "claude":
    print(json.dumps({"type": "system", "subtype": "init", "model": "claude-opus-5-5"}))
    print(json.dumps({"type": "result", "subtype": "success", "structured_output": {"output": answer}}))
else:
    schema = json.loads(Path(sys.argv[sys.argv.index("--json-schema") + 1]).read_text())
    model = sys.argv[sys.argv.index("--model") + 1]
    print(json.dumps({"event": "init", "init": {"model": model, "json_schema": schema, "tools": []}}))
    print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "json_schema": schema, "structured_output": answer}}))
"""


def prove_bad_init(run, root, tools):
    run("init", "--folder", "", code=2)
    require(not (root / "db").exists() and not (root / "repos").exists(), "empty folder registered the working directory")
    (tools / "claude").symlink_to("/usr/bin/false")
    init = ("init", "--folder", ".")
    run(*init, code=2)
    run(*init, "--provider", "antigravity", code=2)
    run(*init, "--provider", "claude", code=2)  # wrong executable


def prove_running_api(python, home, root, run):
    port = available_port()
    command, env, owner, session, _ = api_start(SimpleNamespace(path=root), home, port)
    command[0] = python
    with serve(command, home, env, port, [session]):
        get(port, owner, "/api/work?repo=notes", 404)
        for name in ("notes", "Other Notes"):
            folder = home / name
            folder.mkdir()
            repo = run("init", "--folder", folder)
            if name == "notes":  # Work can be requested without first listing projects.
                get(port, owner, f"/api/work?repo={repo}")
            projects = get(port, owner, "/api/projects")["projects"]
            require(any(p["repo"] == repo and p.get("folder") == str(folder) for p in projects), f"missing {repo}")
    print("PASS the running API sees CLI registrations on both direct work lookup and project listing")


def prove(python, scratch, provider, name):
    home = scratch / provider
    folder, root, tools = home / "My Notes", home / "data", home / "bin"
    folder.mkdir(parents=True)
    tools.mkdir()
    note = folder / "note.txt"
    note.write_text("violet\n")
    env = {"HOME": str(home), "PATH": str(tools), "TMPDIR": str(scratch)}

    def run(*args, code=0):
        done = subprocess.run([python, "-I", "-m", "lattice", "--root", root, *args],
                              cwd=folder, env=env, text=True, capture_output=True, timeout=60)
        require(done.returncode == code and "Traceback" not in done.stderr, f"{provider}: {done}")
        return done.stdout.strip()

    init = ("init", "--folder", ".")
    if name == "codex":
        run(*init, code=2)
        run("init", "--folder", "missing", code=2)
        require(not (root / "db").exists(), "invalid startup created a database")
    binary = tools / name
    binary.write_text(f"#!{python}\n" + CLI)
    binary.chmod(0o700)
    if name == "codex":
        prove_bad_init(run, root, tools)
        init += ("--provider", provider)
    repo = run(*init)
    host = root / "host.json"
    for path, mode in ((root, 0o700), (root / "runs", 0o700), (host, 0o600), (root / "db/lattice.sqlite", 0o600)):
        require(stat.S_IMODE(path.stat().st_mode) == mode, f"wrong permissions on {path}")
    require(json.loads(host.read_bytes()).keys() == {provider + "Bin", "runsDir"}, "unselected integration configured")
    require([line for line in run("provider").splitlines() if line.endswith(" on")] == [f"{provider} on"], "unexpected route enabled")
    if name == "codex":
        prove_running_api(python, home, root, run)
        custom = home / "codex"
        binary.rename(custom)
        host.write_text(json.dumps({"runsDir": str(root / "runs"), "codexBin": str(custom),
                                    "ollamaUrl": "http://127.0.0.1:1", "slots": 2}))
        run("provider", "claude", "on")
        run("provider", "ollama", "on")
        run("provider", "check", "ollama", code=2)
    before = host.read_bytes()
    require(run(*init) == repo and host.read_bytes() == before, "repeat init lost the profile or changed host settings")
    issue = run("question", "--repo", repo, "What does note.txt say?")
    require(issue in run("list") and "todo" in run("show", issue), "no pending issue")
    progress = run("worker", "--until-idle")
    shown = run("show", issue)
    require(f"done {issue} answer" in progress and f"answer: {name}" in shown and "note.txt:1@" in shown, f"{progress}: {shown}")
    require(list(folder.iterdir()) == [note] and note.read_text() == "violet\n", "worker changed the plain folder")
    run("provider", provider, "off")
    run(*init, code=2)
    run("worker", "--until-idle", code=2)
    require(f"{provider} paused" in run("provider"), "init overrode deliberate disablement")
    print(f"PASS {provider} from PATH alone, repeat init, snapshot, progress and cited result, disabled startup refused")


with TemporaryDirectory(prefix="native-start-") as work:
    scratch = Path(work).resolve()
    python = install_wheel(shutil.which("uv"), scratch)
    for provider, name in (("codex", "codex"), ("antigravity", "agy"), ("claude", "claude")):
        prove(python, scratch, provider, name)
