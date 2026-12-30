"""Stand-in for Codex sessions and `codex sandbox`, for the provider check.

A JSON sidecar `<executable>.json` holds a sessions list and sandbox options. Entry keys:
  commands     Codex: shell commands run in the working directory, each reported as a command_execution item
  output       the answer; `@HEAD` becomes the working directory's HEAD
  usage_limit  Codex: the turn fails with the CLI's usage-limit message (exit 1)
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
    if sys.argv[1:2] == ["sandbox"]:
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


def main() -> int:
    if sys.argv[1:] == ["--version"]:
        print("stand-in 0.0.1")
        return 0
    return codex(json.loads(Path(sys.argv[0] + ".json").read_text()))


if __name__ == "__main__":
    sys.exit(main())
