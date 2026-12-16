"""A stand-in for the Claude CLI: read the prompt, replay one recording, as the real binary would.

A proof installs this file as the executable (a shebang line for its own Python prepended) with a JSON sidecar named
after it: `<executable>.json`. Keys, all data, none a production path:
  recording  the file to replay to stdout            head   the commit to put where the recording cites its own
  model      the model the recording's session ran as (claude-sonnet-5-5), replaced by this one: the tier the role now routes to
  record     file to write the environment, working directory, argv, prompt, settings file and process group to,
             once planted
  plant      {"link": name, "target": path}: a symlink in the working directory, and a background process that
             ignores TERM
  write      {"file": path, "text": text}: append the text to the file, as a session writing under the host's HOME would
  lock       a directory name: made in the working directory, holding a file, then made read-only
  release    a path: after writing its record, wait (at most 60 seconds) until that path exists, then replay
  hold       true: do not finish, wait to be killed
  exit       the exit code after the replay (default 0)
  probe      "down": the provider probe's session (its prompt starts `lattice-provider-probe`) dies with no result; else it is answered ok
  usage      the usage read's get_usage response (`--input-format stream-json`); without it the read gets no reply
"""

import json
import os
from pathlib import Path
import subprocess
import sys
import time

RECORDED_MODEL = b"claude-sonnet-5-5"
RECORDED_HEAD = b"cd9daaac081274fcdce217ae3d17c7dd58713d80"
# Added by this Python (locale coercion) and by macOS to every process it starts, so not by the session's own environment.
STARTUP_ADDED = ("LC_CTYPE", "__CF_USER_TEXT_ENCODING")
IGNORE_TERM = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"

PROBE = "lattice-provider-probe"
# What the real CLI 2.1.323 resolves each family alias to; the router launches the probe at an alias.
ALIASES = {"opus": "claude-opus-5-5", "sonnet": "claude-sonnet-5-5", "fable": "claude-fable-5-2", "haiku": "claude-haiku-5-5"}


def probe_reply(down: bool) -> int:
    """What the provider probe gets: one `ok` result, or (down) a session that dies with nothing. A line is kept in `<executable>.probe`."""
    with open(sys.argv[0] + ".probe", "a") as seen:
        seen.write("probe\n")
    if down:
        return 1
    output = {"ok": True}
    model = sys.argv[sys.argv.index("--model") + 1]
    print(json.dumps({"type": "system", "subtype": "init", "session_id": "probe", "model": ALIASES.get(model, model),
                      "tools": ["StructuredOutput"], "mcp_servers": [], "permissionMode": "dontAsk"}), flush=True)
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "session_id": "probe",
                      "structured_output": {"output": output}, "terminal_reason": "completed",
                      "usage": {"input_tokens": 1, "output_tokens": 1, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}}), flush=True)
    return 0


def usage_reply(usage: dict | None) -> None:
    """Answer each control request of the usage read as the CLI does: get_usage with `usage`, any other with nothing."""
    if usage is None:
        return
    for line in sys.stdin:
        request = json.loads(line)
        body = usage if request["request"]["subtype"] == "get_usage" else {}
        print(json.dumps({"type": "control_response", "response": {
            "subtype": "success", "request_id": request["request_id"], "response": body}}), flush=True)


def plant(spec: dict) -> None:
    os.symlink(spec["target"], spec["link"])
    subprocess.Popen((sys.executable, "-c", IGNORE_TERM), stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def lock(name: str) -> None:
    os.mkdir(name)
    Path(name, "file").write_text("held")
    os.chmod(name, 0o500)


def settings_text(argv: list[str]) -> str | None:
    """The file named by --settings as it is while the session runs, or None when there is none to read."""
    try:
        return Path(argv[argv.index("--settings") + 1]).read_text()
    except (ValueError, IndexError, OSError):
        return None


def record(path: str, prompt: str) -> None:
    env = {key: value for key, value in os.environ.items() if key not in STARTUP_ADDED}
    seen = {"env": env, "cwd": os.getcwd(), "argv": sys.argv[1:], "prompt": prompt,
            "settings": settings_text(sys.argv[1:]), "pgid": os.getpgrp()}
    Path(path + ".tmp").write_text(json.dumps(seen))
    os.rename(path + ".tmp", path)


def main() -> None:
    config = json.loads(Path(sys.argv[0] + ".json").read_text())
    if "--input-format" in sys.argv:
        return usage_reply(config.get("usage"))
    prompt = sys.stdin.buffer.read().decode()
    if prompt.startswith(PROBE):
        sys.exit(probe_reply(config.get("probe") == "down"))
    if "plant" in config:
        plant(config["plant"])
    if "write" in config:
        with open(config["write"]["file"], "a") as file:
            file.write(config["write"]["text"])
    if "lock" in config:
        lock(config["lock"])
    if "record" in config:
        record(config["record"], prompt)
    if "release" in config:
        until = time.monotonic() + 60
        while not Path(config["release"]).exists() and time.monotonic() < until:
            time.sleep(0.05)
    if config.get("hold"):
        time.sleep(60)
    replay = Path(config["recording"]).read_bytes()
    replay = replay.replace(RECORDED_HEAD, config.get("head", RECORDED_HEAD.decode()).encode())
    sys.stdout.buffer.write(replay.replace(RECORDED_MODEL, config.get("model", RECORDED_MODEL.decode()).encode()))
    sys.exit(config.get("exit", 0))


if __name__ == "__main__":
    main()
