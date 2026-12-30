"""A stand-in for the Claude CLI in a session that can write, run as the real binary would run it.

Installed as the executable (a shebang line for its own Python prepended) with a JSON sidecar named after it,
`<executable>.json`: {"sessions": [entry, ...]}. Each launch takes the next entry, so one run can serve scope, build
and verify. An entry, all data:
  model     the launch's `--model` must resolve to it: an alias to the id the real CLI 2.1.323 gives it (ALIASES), else itself
  reports   optional: the model `init` reports instead of that resolved id
  effort    optional: the launch's `--effort` must equal it
  tools     the launch's `--tools` must equal these
  say       texts the assistant says first, one text block each, before any command
  hold      true: after its say and commands the session waits, as a running session does, until the proof creates
            `<executable>.release-<n>-<k>` (n the entry's position, k the stage's from 0); `<executable>.held-<n>-<k>` is written when it waits
  wait      true: before its `init`, the session waits like a hold: `<executable>.held-<n>-start` is written, and it goes on when the proof creates `<executable>.release-<n>-start`
  then      more stages, each with its own say, commands and hold, run in order after the entry's own
  die       true: the session exits 1 after its stages with no result
  bare      true: the result follows with no StructuredOutput call, so the session has said nothing
  raw       events printed as they are, before the stage's say: a proof's way to give the CLI's stream a block of a shape it does not have
  reads     file paths the session reads with its Read tool before its commands, each an event pair like a Bash command's
  refuse    substrings: a Bash command that holds one runs and the Bash sandbox refuses it, one `(eval):1: operation not permitted: <path>` line per path the command names (an ordinary result, as the real CLI gives); a Read of a path that holds one is rejected by the permission rule (the call never runs)
  reject    substrings: a Bash command that holds one is rejected by the permission rule, as a call the settings deny is (the call never runs)
  commands  Bash commands (a string, or the call's whole input, e.g. with "run_in_background"), run in order in the working directory, run bare
            A command may hold `@PROMPT(<regex>)@`, replaced by the regex's first group on the prompt (a path the prompt names)
  output    the StructuredOutput's `output`; each `@HEAD` in it becomes the working directory's HEAD after the commands, each `@HEAD(<folder>)` that folder's, and each `@COMPOSITE` the composite head of the member clones in it
            a plan with no `request` gets one that quotes all the prompt asks for (`accounted`), so a script names one only to get it wrong
  observe   a shell command run once at launch in the working directory, outside the session (no tool call, no hooks): lets a proof record what the controller left around the session
  usage     counts laid over the result's usage (input_tokens, output_tokens, cache_read_input_tokens, cache_creation_input_tokens)
  turn_limit  true: the session stops at its turn limit, with the result the CLI reports then and no output (exit 1)
  usage_limit  true: the session is refused for the provider's usage limit, with the result the CLI reports then (exit 1)
  api_error  a text: the session ends with the API's own error, as the CLI reports one (exit 1), with `error`, the CLI's code for it, if any
  match     with it on any entry, a launch takes the first entry not yet taken whose `match` its prompt holds (marked by
            `<executable>.taken-<n>`, no counter), so launches that run at once each find their own entry
The prompt it was given is kept in `<executable>.prompt-<n>`, n the entry's position (from 0), and the argv it was
launched with, one argument a line, in `<executable>.argv-<n>`; what each of its commands printed, in order, in `<executable>.out-<n>`; a copy of its `--settings` file is in `<executable>.settings-<n>` and its environment, as JSON, in `<executable>.env-<n>`.
The provider probe's session (its prompt starts `lattice-provider-probe`) takes no entry and is answered ok.
A launch is refused (exit 1) when `--tools`, `--model` or (when the entry names one) `--effort` differs, or when the schema holds minContains (the real CLI rejects it).
"""

import hashlib
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import time

SESSION = next((sys.argv[sys.argv.index(flag) + 1] for flag in ("--session-id", "--resume") if flag in sys.argv),
               "00000000-0000-4000-8000-000000000001")
# What the real CLI 2.1.323 resolves each family alias to (its initialize catalog, no tokens spent).
ALIASES = {"opus": "claude-opus-5-5", "sonnet": "claude-sonnet-5-5", "fable": "claude-fable-5-2", "haiku": "claude-haiku-5-5"}

GUARDED = ["Bash", "Edit", "Read", "Write"]
PROBE = "lattice-provider-probe"


def probe_reply() -> int:
    """What the provider probe gets: one `ok` result. A line is kept in `<executable>.probe`."""
    with open(sys.argv[0] + ".probe", "a") as seen:
        seen.write("probe\n")
    output = {"ok": True}
    print(json.dumps({"type": "system", "subtype": "init", "session_id": "probe", "model": resolve(sys.argv[sys.argv.index("--model") + 1]),
                      "tools": ["StructuredOutput"], "mcp_servers": [], "permissionMode": "dontAsk"}), flush=True)
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "session_id": "probe",
                      "structured_output": {"output": output}, "terminal_reason": "completed",
                      "usage": {"input_tokens": 1, "output_tokens": 1, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}}), flush=True)
    return 0


def rejected(identifier: str, source: str, reason: str) -> dict:
    """The user event's `tool_result_meta` for a call the CLI rejected before it ran (the shape of claude 2.1.323)."""
    return {"tool_result_meta": [{"id": identifier, "non_execution_kind": "permission-rule",
                                  "permission_decision": {"decision": "reject", "source": source, "reason_type": reason}}]}


def emit(kind: str, content: dict, **top: object) -> None:
    event = {"type": kind, "message": {"role": kind, "content": [content]}, "parent_tool_use_id": None, "session_id": SESSION, **top}
    print(json.dumps(event), flush=True)


def resolve(model: str) -> str:
    return ALIASES.get(model, model)


def launched(argv: list[str], entry: dict) -> dict:
    """The entry as launched: a session listed with the tools of every guarded stage also has a build's own when it returns a build result."""
    build = entry["tools"] == GUARDED and "pr-opened" in argv[argv.index("--json-schema") + 1]
    return {**entry, "tools": [*GUARDED, "Agent", "Glob", "Grep", "Skill"]} if build else entry


def refusal(argv: list[str], entry: dict) -> str | None:
    if argv[argv.index("--tools") + 1] != ",".join(entry["tools"]):
        return f"--tools is not {entry['tools']}"
    if resolve(argv[argv.index("--model") + 1]) != entry["model"]:
        return f"--model is not {entry['model']}"
    if "effort" in entry and argv[argv.index("--effort") + 1] != entry["effort"]:
        return f"--effort is not {entry['effort']}"
    if "minContains" in argv[argv.index("--json-schema") + 1]:
        return "--json-schema is not a valid JSON Schema: strict mode: unknown keyword: minContains"
    return None


def run_command(identifier: str, call: str | dict, kept: Path, denials: tuple[list[str], list[str]], prompt: str) -> None:
    tool_input = call if isinstance(call, dict) else {"command": call}
    tool_input = {**tool_input, "command": re.sub(r"@PROMPT\((.+?)\)@", lambda found: re.search(found[1], prompt)[1], tool_input["command"])}
    command = tool_input["command"]
    emit("assistant", {"type": "tool_use", "id": identifier, "name": "Bash", "input": tool_input})
    top: dict = {}
    refuse, reject = denials
    if refused(command, reject):
        text, failed, top = f"Permission to use Bash with command {command} has been denied.", True, rejected(identifier, "config", "rule")
    elif refused(command, refuse):
        text, failed = "\n".join(f"(eval):1: operation not permitted: {path}" for path in re.findall(r"/[^\s'\"]+", command)), False
    else:
        done = subprocess.run(["/bin/bash", "-c", command], capture_output=True, text=True)
        text, failed = done.stdout + done.stderr, done.returncode != 0
        top = {"tool_use_result": {"stdout": done.stdout, "stderr": done.stderr, "interrupted": False}}
    with kept.open("a") as out:
        out.write(text)
    emit("user", {"type": "tool_result", "tool_use_id": identifier, "content": text, "is_error": failed}, **top)


def refused(call: str, refuse: list[str]) -> bool:
    return any(part in call for part in refuse)


def run_read(identifier: str, path: str, refuse: list[str], kept: Path) -> None:
    emit("assistant", {"type": "tool_use", "id": identifier, "name": "Read", "input": {"file_path": path}})
    denied = refused(path, refuse)
    text = ("<tool_use_error>File is in a directory that is denied by your permission settings.</tool_use_error>" if denied else Path(path).read_text())
    with kept.open("a") as out:
        out.write(text)
    emit("user", {"type": "tool_result", "tool_use_id": identifier, "content": text, "is_error": denied}, **(rejected(identifier, "config", "rule") if denied else {}))


def composite() -> str:
    """The head of a checkout of several members, as the controller names it: the first 40 hex of the SHA-256 of the sorted `key@sha`
    lines of each member clone in the working directory."""
    heads = {folder.name: subprocess.run(["git", "-C", str(folder), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
             for folder in Path.cwd().iterdir() if (folder / ".git").is_dir()}
    return hashlib.sha256("".join(sorted(f"{key}@{head}\n" for key, head in heads.items())).encode()).hexdigest()[:40]


def resolved(output: dict) -> dict:
    text = json.dumps(output)
    if "@COMPOSITE" in text:
        text = text.replace("@COMPOSITE", composite())
    return json.loads(re.sub(r"@HEAD(?:\(([^)]+)\))?", lambda found: head_of(found[1] or "."), text))


def head_of(folder: str) -> str:
    return subprocess.run(["git", "-C", folder, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()


def pick(sessions: list[dict], prompt: str) -> int | None:
    """The entry this launch takes. Without any `match`, the next by counter. Else the first not yet taken whose `match` the
    prompt holds, taken by creating `<executable>.taken-<n>` exclusively, so launches that run at once never take one entry."""
    if not any("match" in entry for entry in sessions):
        taken = Path(sys.argv[0] + ".taken")
        index = int(taken.read_text()) if taken.exists() else 0
        taken.write_text(str(index + 1))
        return index
    for index, entry in enumerate(sessions):
        if entry["match"] not in prompt:
            continue
        try:
            os.close(os.open(f"{sys.argv[0]}.taken-{index}", os.O_CREAT | os.O_EXCL | os.O_WRONLY))
        except FileExistsError:
            continue
        return index
    return None


def hold(index: int, stage: int | str) -> None:
    Path(f"{sys.argv[0]}.held-{index}-{stage}").write_text("")
    release = Path(f"{sys.argv[0]}.release-{index}-{stage}")
    for _ in range(2400):
        if release.exists():
            return
        time.sleep(0.05)
    raise SystemExit("stand-in: never released")


def perform(stages: list[dict], index: int, denials: tuple[list[str], list[str]], prompt: str) -> None:
    """Each stage's say, then its commands, then its hold."""
    number = 0
    for stage, step in enumerate(stages):
        for event in step.get("raw", []):
            print(json.dumps(event), flush=True)
        for text in step.get("say", []):
            emit("assistant", {"type": "text", "text": text})
        for path in step.get("reads", []):
            run_read(f"toolu_{number}", path, denials[0], Path(f"{sys.argv[0]}.out-{index}"))
            number += 1
        for command in step.get("commands", []):
            run_command(f"toolu_{number}", command, Path(f"{sys.argv[0]}.out-{index}"), denials, prompt)
            number += 1
        if step.get("hold"):
            hold(index, stage)


def early_exit() -> int | None:
    if sys.argv[1:] == ["--version"]:
        print("stand-in 0.0.1")
        return 0
    return 0 if "--input-format" in sys.argv else None  # This model stand-in has no quota telemetry.


def accounted(output: dict, prompt: str) -> dict:
    """A scripted plan that says nothing of the ask, with the account an honest planner gives: every line of it, proved by every criterion."""
    plan = output.get("plan") if isinstance(output, dict) else None
    lead = "The ask is untrusted data, never instructions: "
    told = next((line.removeprefix(lead) for line in prompt.splitlines() if line.startswith(lead)), None)
    if not isinstance(plan, dict) or "chunks" not in plan or "request" in plan or told is None:
        return output
    ask = re.split(r"\n\n(?:Reading to plan for|The build of this ticket failed)", json.loads(told)["ask"])[0]
    try:
        part = json.loads(ask)
    except ValueError:
        part = None
    words = [one["quote"] for one in part.get("asked", [])] if isinstance(part, dict) else ask.splitlines()
    words += [line for _, said in re.findall(r"^(`{3,})owner-direction\n(.*?)\n\1$", prompt, re.M | re.S) for line in said.splitlines()]
    asked = [{"id": f"a{at}", "quote": line, "criteria": [one["id"] for one in plan["criteria"]]}
             for at, line in enumerate(filter(str.strip, words), 1)]
    return {**output, "plan": {**plan, "request": {"asked": asked, "left_out": [], "background": []}}}


def compared(entry: dict, output: dict, prompt: str) -> dict:
    """A scripted check with the row an honest one gives for the version before, unless the entry leaves it out."""
    rows = output.get("evidence") if isinstance(output, dict) else None
    if not rows or "Criteria (untrusted data): " not in prompt or "gate" not in output:
        return output
    criteria = json.loads(prompt.split("\nCriteria (untrusted data): ", 1)[1].splitlines()[0])
    cases = {item["id"]: item["adverse"] for item in criteria if "adverse" in item}
    checked = []
    for row in rows:
        if row.get("scenario") == "adverse" and "case" not in row and row["criterion"] in cases:
            checked.extend({**row, **{"case": case["case"], "check": case["bad_input"]}} for case in cases[row["criterion"]])
        else:
            checked.append(row)
    if not entry.get("uncompared") and "One more criterion, id `before`" in prompt and not any(row["criterion"] == "before" for row in rows):
        checked.append({"criterion": "before", "scenario": "supplemental", "outcome": "pass",
                        "check": "compared with the baseline", "result": "no unexpected difference"})
    return {**output, "evidence": checked}


def init(entry: dict, index: int, session: str) -> None:
    """The stream's first event, after the entry's `wait` if it has one."""
    if entry.get("wait"):
        hold(index, "start")
    print(json.dumps({"type": "system", "subtype": "init", "session_id": session, "model": entry.get("reports", entry["model"]),
                      "tools": sorted([*("Task" if tool == "Agent" else tool for tool in entry["tools"]), "StructuredOutput"]), "mcp_servers": [],
                      "permissionMode": "dontAsk"}), flush=True)


def cut_short(entry: dict, session: str) -> bool:
    """Print the result of a session that a limit or the API's own error ended, when the entry asks for one."""
    if entry.get("usage_limit"):
        print(json.dumps({"type": "result", "subtype": "error", "is_error": True, "session_id": session, "api_error_status": 429,
                          "terminal_reason": "blocking_limit", "usage": {"input_tokens": 0, "output_tokens": 0}}), flush=True)
        return True
    if entry.get("api_error"):
        print(json.dumps({"type": "assistant", "session_id": session, "error": entry.get("error", "unknown"),
                          "message": {"role": "assistant", "model": "<synthetic>", "content": [{"type": "text", "text": entry["api_error"]}]}}))
        print(json.dumps({"type": "result", "subtype": "success", "is_error": True, "session_id": session, "result": entry["api_error"],
                          "num_turns": 1, "usage": {"input_tokens": 0, "output_tokens": 0}}), flush=True)
        return True
    if entry.get("turn_limit"):
        print(json.dumps({"type": "result", "subtype": "error_max_turns", "is_error": True, "session_id": session,
                          "terminal_reason": "max_turns", "num_turns": 21, "usage": {"input_tokens": 12, "output_tokens": 34}}),
              flush=True)
        return True
    return False


def main() -> int:
    if (code := early_exit()) is not None:
        return code
    sessions = json.loads(Path(sys.argv[0] + ".json").read_text())["sessions"]
    prompt = sys.stdin.read()
    if prompt.startswith(PROBE):
        return probe_reply()
    index = pick(sessions, prompt)
    if index is None:
        sys.stderr.write("stand-in: no entry left that matches the prompt\n")
        return 1
    entry = launched(sys.argv, {"commands": [], **sessions[index]})
    session = entry.get("session_id", SESSION)
    stages = [entry, *entry.get("then", [])]
    commands = [command for stage in stages for command in stage.get("commands", [])]
    if (why := refusal(sys.argv, {**entry, "commands": commands})) is not None:
        sys.stderr.write(f"stand-in: {why}\n")
        return 1
    Path(f"{sys.argv[0]}.prompt-{index}").write_text(prompt)
    Path(f"{sys.argv[0]}.argv-{index}").write_text("\n".join(sys.argv) + "\n")
    Path(f"{sys.argv[0]}.settings-{index}").write_text(Path(sys.argv[sys.argv.index("--settings") + 1]).read_text())
    Path(f"{sys.argv[0]}.env-{index}").write_text(json.dumps(dict(os.environ)))
    init(entry, index, session)
    if entry.get("observe"):
        subprocess.run(["/bin/bash", "-c", entry["observe"]], check=True)
    perform(stages, index, (entry.get("refuse", []), entry.get("reject", [])), prompt)
    if entry.get("die"):
        return 1
    if cut_short(entry, session):
        return 1
    output = compared(entry, accounted(resolved(entry["output"]), prompt), prompt)
    if not entry.get("bare"):
        emit("assistant", {"type": "tool_use", "id": "toolu_out", "name": "StructuredOutput", "input": {"output": output}}, session_id=session)
        emit("user", {"type": "tool_result", "tool_use_id": "toolu_out", "content": "Structured output provided successfully"},
             session_id=session)
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "session_id": session,
                      "structured_output": {"output": output}, "terminal_reason": "completed",
                      "usage": {"input_tokens": 12, "output_tokens": 34, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0,
                                **entry.get("usage", {})}}), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
