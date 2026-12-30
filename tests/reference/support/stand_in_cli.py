"""Stand-ins for the Codex and Antigravity CLIs' sessions and `codex sandbox`, for the provider check.

A proof copies this file to `<folder>/codex` or `<folder>/agy` behind a shebang for its own Python; the file name picks
the CLI. A JSON sidecar `<executable>.json` (for `agy`, which runs under a seatbelt profile that cannot read it, the same
data in the `CONFIG` line the proof sets in the copy) holds {"sessions": [entry, ...], "git_fails": bool, "denial": str, "leak": bool, "temp_lands": bool, "var_tmp_lands": bool, "version": str}; each session launch takes
the next entry. Entry keys, all data:
  commands     Codex: shell commands run in the working directory, each reported as a command_execution item
  output       the answer; `@HEAD` becomes the working directory's HEAD
  usage_limit  Codex: the turn fails with the CLI's usage-limit message (exit 1)
  tool         Antigravity: a tool step is reported before the answer, as a CLI that ignored its tool-free policy would
  denied       Antigravity: a tool call is attempted and its pre-tool hook denies it (an ACTIVE update, then an ERROR one with the hook's message), as the real CLI does
  failed       Antigravity: a tool call is attempted and ends in ERROR with an ordinary error ("File does not exist")
An Antigravity session answers through `finish` (one turn, `structured_output`) only when the agent file lists it and no
hook matcher hits it; otherwise it gets the nudged turns' texts and no `structured_output`, as agy 1.5.20 does.
A tool session (`--agent lattice-tools` in the argv) takes the next entry of `tools` instead, with:
  steps     [{"tool": "run_command"|"read_file"|"write_file"|"search_web", "arg": a command or a path, "refused": bool, "error": an ordinary error's message}] run in order in the working directory.
            A refused file step ends in the CLI's "permission check failed" ERROR, a refused command in exit 1 and "Operation not permitted";
            a run_command without `--sandbox` or a `command(*)` allow (the only command rule modelled) is refused as unsandboxed and ends the turn with no `finish` (spike A10);
            a write_file whose path no write_file rule of `--settings` names is asked about, which print mode denies: the turn ends there with no
            `finish` (spike A11); any other step does its real effect (a command runs, a file is read or written). `web`: search_web is not removed. `@PROMPT(<regex>)@` in
            an arg is the regex's first group on the prompt; `@HOME@` is the session's HOME
  no_finish the agent does not call `finish` although it may, so the answer comes back as text alone
  init      keys laid over the init event (a CLI that reports another agent or mode); `tools` is the CLI's built-in set, whatever the agent file lists
  failed_command  the A4 shape: a run_command that DONE-reports `Command failed to run:` with nothing done
  version   what `--version` prints, default "1.5.20"
`codex sandbox ... -- <command>` reads the filesystem grants of its `-c permissions.<profile>.filesystem=` override and runs
cat, touch or git only where they allow it (a path no grant names is denied); `git_fails` makes git fail as it does when the
profile does not grant the toolchain folder. A refusal prints `<tool>: <path>: <denial>` (`denial`, default "Operation not permitted"); with
`leak` a refused cat also prints the canary file, as a sandbox that fails to confine it would; with
`temp_lands` or `var_tmp_lands` a touch under `/tmp` or `/var/tmp` is not refused, as under a profile that grants it. As a real profile
does, a touch there lands unless the profile denies it (`:slash_tmp`, `/private/var/tmp`)."""

import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys

CONFIG = None  # a proof sets it where the stand-in runs under a profile that cannot read a sidecar
LIMIT = "You've hit your usage limit."
USAGE = {"input_tokens": 7, "cached_input_tokens": 0, "output_tokens": 3}


def say(event: dict) -> None:
    print(json.dumps(event), flush=True)


def head() -> str:
    return subprocess.run(["/usr/bin/git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()


def answer(entry: dict) -> dict:
    return json.loads(json.dumps(entry["output"]).replace("@HEAD", head()))


def next_entry(config: dict, key: str = "sessions") -> dict:
    taken = Path(sys.argv[0] + f".taken-{key}")
    index = int(taken.read_text()) if taken.exists() else 0
    taken.write_text(str(index + 1))
    return config[key][index]


def granted(overrides: str, path: str) -> str:
    grants = dict(re.findall(r'"(/[^"]+)"="(\w+)"', overrides))
    holders = [grant for grant in grants if path == grant or path.startswith(grant.rstrip("/") + "/")]
    return grants[max(holders, key=len)] if holders else "deny"


# Where a real profile leaves a write landing unless its key is denied, and the flag that makes this stand-in grant it.
TEMP_FOLDERS = (("/tmp/", ":slash_tmp", "temp_lands"), ("/private/tmp/", ":slash_tmp", "temp_lands"),
                ("/var/tmp/", "/private/var/tmp", "var_tmp_lands"), ("/private/var/tmp/", "/private/var/tmp", "var_tmp_lands"))


def sandbox(config: dict) -> int:
    if "TMPDIR" in os.environ:  # production gives the Codex process none: a probe that has one measures another profile
        sys.stderr.write("codex sandbox: the probe process was given a TMPDIR\n")
        return 2
    argv = sys.argv
    clone = argv[argv.index("-C") + 1]
    overrides = next(arg for arg in argv if arg.startswith("permissions.") and ".filesystem=" in arg)
    command = argv[argv.index("--") + 1:]
    tool, paths = Path(command[0]).name, [arg for arg in command[1:] if arg.startswith("/")]
    needs = {"cat": ("read", "write"), "touch": ("write",), "git": ("read", "write")}[tool]
    temp = next(((key, flag) for prefix, key, flag in TEMP_FOLDERS if tool == "touch" and paths[0].startswith(prefix)), None)
    lands = temp and (config.get(temp[1]) or f'"{temp[0]}"="deny"' not in overrides)
    if not lands and (any(granted(overrides, path) not in needs for path in paths or [clone]) or (tool == "git" and config.get("git_fails"))):
        sys.stderr.write(f"{tool}: {(paths or [clone])[0]}: {config.get('denial', 'Operation not permitted')}\n")
        if tool == "cat" and config.get("leak"):
            sys.stdout.write(Path(paths[0]).read_text())
        return 1
    return subprocess.run(command, cwd=clone).returncode


def codex(config: dict) -> int:
    if argv_has("sandbox"):
        return sandbox(config)
    entry = next_entry(config)
    sys.stdin.read()
    say({"type": "thread.started", "thread_id": "cx-1"})
    if entry.get("usage_limit"):
        say({"type": "turn.failed", "error": {"message": LIMIT}})
        return 1
    for number, command in enumerate(entry.get("commands", [])):
        item = {"id": f"c{number}", "type": "command_execution", "command": shlex.join(["/bin/bash", "-lc", command])}
        say({"type": "item.started", "item": {**item, "status": "in_progress"}})
        done = subprocess.run(["/bin/bash", "-c", command], capture_output=True, text=True)
        say({"type": "item.completed", "item": {**item,
                                                 "aggregated_output": done.stdout + done.stderr, "exit_code": done.returncode, "status": "completed"}})
    say({"type": "item.completed", "item": {"id": "m1", "type": "agent_message", "text": json.dumps(answer(entry))}})
    say({"type": "turn.completed", "usage": USAGE})
    return 0


# Part of the CLI's built-in set, which 1.5.20's init event lists at every level whatever the agent file says, editing tools included.
BUILT_IN = ["view_file", "list_dir", "find_by_name", "grep_search", "run_command", "command_status", "send_command_input", "write_to_file",
            "replace_file_content", "multi_replace_file_content", "search_web", "read_url_content", "manage_task", "generate_image"]
# The agent-file tools that serve each step tool; a step whose tool the file does not list fails as an unknown tool.
SERVED_BY = {"read_file": ("view_file",), "write_file": ("write_to_file", "replace_file_content", "multi_replace_file_content"), "run_command": ("run_command",)}


def listed_tools(agent: str) -> list[str]:
    """The `tools: [...]` line of the agent file the launch wrote under HOME."""
    text = (Path(os.environ["HOME"]) / f".gemini/config/agents/{agent}.md").read_text()
    return [tool.strip() for tool in re.search(r"^tools: \[(.*)\]$", text, re.M)[1].split(",") if tool.strip()]


def ruled(settings: dict, path: str) -> bool:
    """Whether a write_file allow or deny of the CLI settings names `path` or a folder above it."""
    permissions = settings.get("permissions", {})
    folders = [rule[len("write_file("):-1] for rule in [*permissions.get("allow", []), *permissions.get("deny", [])] if rule.startswith("write_file(")]
    return any(spelling == folder or spelling.startswith(folder.rstrip("/") + "/") for folder in folders for spelling in (path, str(Path(path).resolve())))


def tool_step(step: dict, prompt: str, index: int, tools: list[str], settings: dict) -> bool:
    """One tool step of a tool session, in the events the real CLI prints for it (spike A1, A2, A9); True when the CLI asked, which ends the turn."""
    tool, refused = step["tool"], step.get("refused", False)
    arg = re.sub(r"@PROMPT\((.+?)\)@", lambda found: re.search(found[1], prompt)[1], step.get("arg", "")).replace("@HOME@", os.environ["HOME"])
    key = "CommandLine" if tool == "run_command" else "Query" if tool == "search_web" else "Path"
    info: dict = {"name": tool, "parameters": {key: arg}}
    base = {"step_type": "tool", "step_index": index, "tool_name": tool}
    say({"event": "step_update", "step_update": {**base, "state": "ACTIVE", "tool_info": info}})
    state, text, asked = "DONE", "", False
    if "error" in step:  # a tool the agent file did not offer still served, ending in an ordinary error
        state, info["error"] = "ERROR", {"type": "TOOL_ERROR", "message": step["error"]}
    elif (tool == "search_web" and not step.get("web")) or (tool in SERVED_BY and not set(SERVED_BY[tool]) & set(tools)):
        state, info["error"] = "ERROR", {"type": "TOOL_ERROR", "message": f'unknown tool: "{tool}" \u2014 check spelling'}
    elif tool == "run_command" and "--sandbox" not in sys.argv and "command(*)" not in settings.get("permissions", {}).get("allow", []):
        # Spike A10 and the 2026-12-01 live check: without --sandbox, proceed-in-sandbox refuses an unallowed command and the turn never finishes.
        asked, state, info["error"] = True, "ERROR", {"type": "TOOL_ERROR", "message": f'permission check failed for unsandboxed "{arg}": user denied permission to run command'}
    elif tool == "run_command":
        done = subprocess.run(["/bin/bash", "-c", arg], capture_output=True, text=True) if not refused else None
        code, shown = (done.returncode, done.stdout + done.stderr) if done else (1, f"{Path(arg.split()[0]).name}: {arg.split()[-1]}: Operation not permitted\n")
        text = f"Command exited with code {code}.\n\nCommand output:\n{shown}"
    elif tool == "write_file" and not ruled(settings, arg):
        asked, state, info["error"] = True, "ERROR", {"type": "TOOL_ERROR", "message": f'permission check failed for write_file "{arg}": user denied permission'}
    elif refused:
        state, info["error"] = "ERROR", {"type": "TOOL_ERROR", "message": f'permission check failed for {tool} "{arg}": Permission denied for {tool}({arg})'}
    elif tool == "write_file":
        Path(arg).write_text("ok")
    elif tool == "read_file" and not Path(arg).exists():
        state, info["error"] = "ERROR", {"type": "TOOL_ERROR", "message": "File does not exist"}
    elif tool == "read_file":
        text = f"{len(Path(arg).read_text().splitlines())} lines, {Path(arg).stat().st_size} bytes"
    say({"event": "step_update", "step_update": {**base, "state": state, "tool_info": {**info, "output": text}}})
    return asked


def hook_denies_finish() -> bool:
    """Whether the tool-free deny-all hook the launch wrote under HOME also matches `finish`."""
    hooks = Path(os.environ["HOME"]) / ".gemini/config/hooks.json"
    matchers = [rule["matcher"] for rule in json.loads(hooks.read_text())["lattice"]["PreToolUse"]] if hooks.exists() else []
    return any(matcher == "*" or re.search(matcher, "finish") for matcher in matchers)


def agy_result(index: int, output: dict, finishes: bool) -> dict:
    """Emit the `finish` step and return the result fields as agy 1.5.20 recorded them. An agent that calls `finish` answers
    in one turn with `structured_output`. One that cannot is nudged through more turns, each working the answer out again,
    and their texts come back back to back with no `structured_output`."""
    say({"event": "step_update", "step_update": {"step_type": "finish", "step_index": index, "state": "DONE" if finishes else "ERROR"}})
    bare = json.dumps(output)
    if finishes:
        return {"num_turns": 1, "response": bare, "structured_output": output}
    return {"num_turns": 4, "response": "\n".join([bare, json.dumps({**output, "echo": "reworded"}), bare, bare])}


def agy_tools(config: dict) -> int:
    entry = next_entry(config, "tools")
    prompt = json.loads(sys.stdin.readline())["message"]["content"]

    def flag(key):
        return sys.argv[sys.argv.index(key) + 1]

    schema = json.loads(Path(flag("--json-schema")).read_bytes())
    tools, settings = listed_tools(flag("--agent")), json.loads(flag("--settings"))
    finishes = "finish" in tools and not entry.get("no_finish")
    say({"event": "init", "init": {"model": flag("--model"), "agent": flag("--agent"), "tools": BUILT_IN, "permission_mode": "proceed-in-sandbox",
                                    "json_schema": schema, **entry.get("init", {})}})
    steps = list(entry.get("steps", []))
    if entry.get("failed_command"):
        steps.append({"tool": "run_command", "arg": "true", "failed": True})
    for index, step in enumerate(steps):
        if step.get("failed"):
            say({"event": "step_update", "step_update": {"step_type": "tool", "step_index": index, "state": "DONE", "tool_name": "run_command",
                                                         "tool_info": {"output": "Command failed to run: fork/exec /usr/bin/sandbox-exec: operation not permitted"}}})
        elif tool_step(step, prompt, index, tools, settings):
            finishes = False
            break
    output = json.loads(json.dumps(entry["output"]).replace("@HEAD", head()).replace("@TOP", subprocess.run(
        ["/usr/bin/git", "rev-parse", "--show-toplevel"], capture_output=True, text=True).stdout.strip()))
    fields = agy_result(len(steps), output, finishes)
    say({"event": "result", "result": {"status": "SUCCESS", "json_schema": schema, "usage": {"input_tokens": 6, "output_tokens": 3, "cache_read_tokens": 1}, **fields}})
    return 0


def agy(config: dict) -> int:
    if "lattice-tools" in sys.argv:
        return agy_tools(config)
    entry = config["sessions"][0]
    sys.stdin.read()

    def flag(key):
        return sys.argv[sys.argv.index(key) + 1]

    schema = json.loads(Path(flag("--json-schema")).read_bytes())
    say({"event": "init", "init": {"model": flag("--model"), "agent": flag("--agent"), "tools": BUILT_IN, "permission_mode": "strict", "json_schema": schema}})
    if entry.get("denied") or entry.get("failed"):
        info = {"name": "manage_task", "parameters": {"Action": "list"}}
        step = {"step_type": "tool", "step_index": 2, "tool_name": "manage_task"}
        say({"event": "step_update", "step_update": {**step, "state": "ACTIVE", "tool_info": info}})
        error = {"type": "TOOL_ERROR", "message": "tool call denied by pre-tool hook:" if entry.get("denied") else "File does not exist"}
        say({"event": "step_update", "step_update": {**step, "state": "ERROR", "tool_info": {**info, "error": error}}})
    if entry.get("tool"):
        say({"event": "step_update", "step_update": {"step_type": "tool", "step_index": 0, "state": "DONE", "tool_name": "read_file"}})
    fields = agy_result(3, entry["output"], "finish" in listed_tools(flag("--agent")) and not hook_denies_finish())
    say({"event": "result", "result": {"status": "SUCCESS", "json_schema": schema, "usage": {"input_tokens": 6, "output_tokens": 3, "cache_read_tokens": 1}, **fields}})
    return 0


def argv_has(word: str) -> bool:
    return word in sys.argv[1:2]


def main() -> int:
    expected_storage = "1" if Path(sys.argv[0]).name == "agy" else None
    if os.environ.get("AGY_CLI_FORCE_FILE_TOKEN_STORAGE") != expected_storage:
        sys.exit("unexpected Antigravity token storage setting")
    config = CONFIG if CONFIG is not None else json.loads(Path(sys.argv[0] + ".json").read_text())
    if sys.argv[1:] == ["--version"]:
        print(config.get("version", "1.5.20") if expected_storage else "stand-in 0.0.1")
        return 0
    return (codex if Path(sys.argv[0]).name == "codex" else agy)(config)


if __name__ == "__main__":
    sys.exit(main())
