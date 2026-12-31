"""Prove native launch options, the Antigravity policy and shared routing refusals without real provider sessions."""

from contextlib import closing
from dataclasses import replace
import json
import os
from pathlib import Path
import shlex
import sys
from tempfile import TemporaryDirectory, gettempdir

from http_oracle import require

from support.agent_host import agent_in

from lattice.runner import antigravity
from lattice.runner import policy as table
from lattice.runner.guarded import TOOLS
from lattice.runner.phase import SessionRunner, SessionSpec
from lattice.runner.rundir import Run
from lattice.runner.service import AgentCall, AgentService, NoConfiguredExecutor
from lattice.runner.session import Controller, Host
from lattice.state.database import open_db
from lattice.worker.oracle import ORACLE_TOOLS, Continuation, NativeContinuation, OracleProtocolError
from lattice.worker.routing import Route
from lattice.worker.scope import SCOPE_TOOLS
from lattice.worker.skills import require_pinned_skills

SCHEMA = {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"], "additionalProperties": False}


def agy_stub(path: Path, version: str, code: int = 0) -> Path:
    """An `agy` that only reports its version (the real CLI prints it bare: `1.5.20`), the one thing the runner runs before launch."""
    path.write_text(f"#!/bin/sh\nprintf '{version}\\n'\nexit {code}\n")
    path.chmod(0o755)
    return path


def build(scratch: Path, name: str, **host) -> tuple[SessionRunner, Run]:
    """A runner over a scratch root; the binaries are any existing file, since nothing is executed (bar `agy --version`)."""
    root = scratch / name
    run = Run(root / "runs" / "one", root)
    for folder in (root / "state", root / "db", run.repo, run.gh):
        folder.mkdir(parents=True, exist_ok=True)
    with closing(open_db(root / "db/lattice.sqlite")) as db:
        db.execute("UPDATE executor_tiers SET enabled = 1")
        db.commit()
    binary = Path(sys.executable)
    runner = SessionRunner(root, Host(root / "home", "proof", root / "home/claude-config", ()), Controller(root / "ctl", binary, root / "ctl/gh", root / "runs", agent_in(root)),
                           binary, codex_bin=binary, antigravity_bin=agy_stub(root / "agy", antigravity.PROVEN_VERSION),
                           sandbox_exec=binary, **host)
    return runner, run


def spec(run, provider, access, **fields) -> SessionSpec:
    return SessionSpec(run, "prompt", SCHEMA, fields.pop("tools", ()), Route(provider, "model", "medium"), 5, 60_000, access, **fields)


def refused(call, reason: str, *, within: bool = False) -> None:
    """`within`: the service words its refusal around the table's reason."""
    try:
        call()
    except (OracleProtocolError, NoConfiguredExecutor) as error:
        require(reason in str(error) if within else str(error) == reason, f"refused with {error!s}, not the table's {reason!r}")
        return
    raise AssertionError(f"was not refused with {reason!r}")


def prove_native_launch(runner, run):
    """Only task inputs, run-local workspaces and orchestration flags go to either CLI."""
    native_id = "01234567-89ab-7abc-8123-0123456789ab"
    brief = run.path / "brief"
    for folder in (run.pictures, run.build_git, brief):
        folder.mkdir()
    claude = {"--print", "--output-format", "--verbose", "--model", "--effort", "--max-turns", "--json-schema",
              "--no-session-persistence", "--session-id", "--resume", "--add-dir"}
    codex = {"--ephemeral", "--json", "-m", "-c", "--output-schema", "--skip-git-repo-check", "--add-dir", "--", "-"}
    for provider, options in (("claude", claude), ("codex", codex)):
        decision = runner._prompt(spec(run, provider, "read"))
        require("shell" not in decision.lower(), f"{provider} gave a tool-free decision shell instructions")
        for access in ("read", "write"):
            work = (brief, run.build_git) if access == "write" else ()
            call = spec(run, provider, access, tools=("Read",), add_dirs=(*work, run.pictures))
            fresh = NativeContinuation(native_id, False, provider)
            expected = set(work) | ({run.pictures} if provider == "claude" else set())
            for continuation in (None, fresh, replace(fresh, resume=True)):
                schema, argv = runner.launch(replace(call, continuation=continuation))
                require(set(arg for arg in argv if arg.startswith("-")) <= options, f"unexpected {provider} options: {argv}")
                dirs = {Path(argv[i + 1]) for i, arg in enumerate(argv) if arg == "--add-dir"}
                require(dirs == expected, f"{provider} {access} workspace: {dirs}")
                if provider == "claude":
                    require(schema is None and json.loads(argv[argv.index("--json-schema") + 1])["required"] == ["output"],
                            "Claude needs the inline result schema only")
                    continue
                require(argv.count("-c") == 1 and argv[argv.index("-c") + 1] == 'model_reasoning_effort="medium"',
                        f"Codex configuration overrides: {argv}")
                require(schema and json.loads(schema)["required"] == ["a"] and argv[argv.index("--output-schema") + 1] == str(run.settings),
                        "Codex lost the schema for this call")
                require(("--ephemeral" in argv) == (continuation is None), "wrong Codex persistence")
                if continuation and continuation.resume:
                    require(argv[-2:] == (native_id, "-") and argv.index("resume") == 2 + 2 * len(work), "wrong Codex resume target")
    print("PASS native options and schemas on ordinary, fresh and resumed reads and writes, with only task directories added")


def prove_bad_inputs(scratch, runner, run):
    brief = run.path / "brief"
    brief.rmdir()
    brief.symlink_to(scratch, target_is_directory=True)
    for provider in ("claude", "codex"):
        denied = spec(run, provider, "write", add_dirs=(brief,))
        refused(lambda: runner._arm(denied), "Missing or linked session workspace")
        refused(lambda: runner.launch(replace(denied, add_dirs=(scratch,))), "Unexpected session workspace")
    print("PASS a symlinked or external workspace is refused before launch")


def prove_table(scratch, runner, run):
    """Each refused pairing raises its one reason from the table, from the service and from the runner alike."""
    service = AgentService(runner)
    agents, agents_run = build(scratch, "agents")
    (agents_run.repo / ".agents").mkdir()
    empty = Run(runner.root / "runs" / "empty", runner.root, True)
    empty.path.mkdir(parents=True)
    agy_cont = NativeContinuation("00000000-0000-4000-8000-000000000002", False, "antigravity", "00000000-0000-4000-8000-000000000003")
    cases = (
        ("antigravity", "write", {}, agents_run, table.CLONE_CONFIG),
        ("antigravity", "read", {"tools": ("Read",)}, agents_run, table.CLONE_CONFIG),
        ("antigravity", "read", {"add_dirs": (runner.root,)}, agents_run, table.CLONE_CONFIG),
        ("codex", "write", {}, empty, table.EMPTY_RUN),
        ("codex", "read", {"tools": ("Read",)}, empty, table.EMPTY_RUN),
        ("codex", "read", {"add_dirs": (runner.root,)}, empty, table.EMPTY_RUN),
        ("claude", "write", {}, empty, table.EMPTY_RUN),
        ("claude", "read", {"tools": ("Read",)}, empty, table.EMPTY_RUN),
        ("antigravity", "write", {}, empty, table.EMPTY_RUN),
    )
    for provider, access, fields, where, reason in cases:
        owner = agents if where is agents_run else runner
        refused(lambda: owner.launch(spec(where, provider, access, **fields)), reason)
        call = AgentCall("issue", "build" if access != "read" else "plan", "medium", access, where, "p", SCHEMA,
                         required_provider=provider, **fields)
        refused(lambda: AgentService(owner).check(call), reason, within=True)
        refused(lambda: AgentService(owner).resolve_route(call), reason, within=True)
    bound = NativeContinuation("00000000-0000-4000-8000-000000000001", True, "codex")
    refused(lambda: runner.launch(spec(run, "claude", "read", continuation=bound)), table.CONTINUATION)
    for access, fields in (("write", {}), ("read", {"tools": ("Read",)})):
        runner.launch(spec(run, "antigravity", access, continuation=agy_cont, **fields))
        refused(lambda: runner.launch(spec(run, "antigravity", access, continuation=replace(agy_cont, resume=True), **fields)),
                table.ANTIGRAVITY_CONTINUATION)
    # Old tool-free bindings, which predate the tool authority field, remain resumable.
    runner.launch(spec(run, "antigravity", "read", continuation=agy_cont))
    runner.launch(spec(run, "antigravity", "read", continuation=replace(agy_cont, resume=True)))
    first = AgentCall("issue", "plan", "medium", "read", run, "p", SCHEMA, required_provider="antigravity",
                      continuation=Continuation("first-turn", False))
    require(service.resolve_route(first)[0].provider == "antigravity", "a tool-free Antigravity conversation was refused")
    # The empty-directory rule keeps allowing a tool-free read, for every provider.
    for provider in ("claude", "codex", "antigravity"):
        runner.launch(spec(empty, provider, "read"))
    # A provider refused for one call stays selectable for a compatible one in the same service.
    read = AgentCall("issue", "plan", "medium", "read", run, "p", SCHEMA, required_provider="antigravity")
    require(service.resolve_route(read)[0].provider == "antigravity", "antigravity was not selectable for a compatible read")
    refused(lambda: service.resolve_route(replace(read, run=agents_run, tools=("Read",))), table.CLONE_CONFIG, within=True)
    require(service.resolve_route(read)[0].provider == "antigravity", "a refused call took antigravity out of the service")
    write = replace(read, role="build", access="write", tools=TOOLS)
    require(service.resolve_route(write)[0].provider == "antigravity", "antigravity was not selectable for a write")
    require(service.configured_providers("write") == ("claude", "codex", "antigravity"), "antigravity does not serve write")
    print("PASS every refused pairing raises its one reason from the table in the service and the runner; a refusal for one call keeps the provider for another")


def agy_settings(argv) -> dict:
    return json.loads(argv[argv.index("--settings") + 1])


def real(*paths) -> list[str]:
    return list(dict.fromkeys(str(Path(path).resolve()) for path in paths))


def agy_rules(runner, run, access: str, tools: tuple[str, ...], extra: Path) -> None:
    """One access level and tool grant of an Antigravity tool session's argv and settings."""
    temp = Path(gettempdir())
    call = spec(run, "antigravity", access, tools=tools, add_dirs=(extra, run.pictures))
    policy = runner.policy(call)
    _, argv = runner.launch(call)
    settings = agy_settings(argv)
    allow, deny = settings["permissions"]["allow"], settings["permissions"]["deny"]
    require(argv[0] == str(runner.antigravity_bin) and ("--sandbox" in argv) == (access == "read") and argv[argv.index("--agent") + 1] == "lattice-tools", f"{access}: argv is {argv}")
    require(argv.count("--add-dir") == 2 and str(extra) in argv and str(run.pictures) in argv, f"{access}: added folders are not passed: {argv}")
    require((settings["toolPermission"], settings["agentMode"], settings["allowNonWorkspaceAccess"]) == ("proceed-in-sandbox", "", False), f"{access}: mode is {settings}")
    # Without --sandbox the CLI refuses every command not allowed, so only a write session allows them.
    require((access == "write") == ("command(*)" in allow), f"{access}: the command allow is wrong: {allow}")
    require(not any(rule.startswith(("read_url(", "mcp(")) for rule in allow), f"{access} allows a URL or an MCP server: {allow}")
    require("mcp(*)" in deny, f"{access} does not deny MCP")
    writes = [rule for rule in allow if rule.startswith("write_file(")]
    require(writes == [f"write_file({path})" for path in real(*policy.write)], f"{access} write allows are {writes}")
    require((access == "write") == (f"write_file({run.cache.resolve()})" in writes) and f"write_file({run.pictures.resolve()})" not in writes, f"{access}: pictures or cache allowed wrongly")
    no_write = [*real(*map(Path, ("/tmp", "/private/tmp", "/var/tmp", "/private/var/tmp")), temp, run.path / "tmp", run.pictures),
                *(real(run.repo) if access == "read" else [])]
    for path in no_write:
        require(f"write_file({path})" in deny, f"{access} does not deny writing {path}")
    require((f"write_file({run.repo.resolve()})" in deny) == (access == "read"), f"{access}: the checkout's write deny is wrong")
    for path in (*policy.hidden_files, *policy.hidden_dirs):
        for tool in ("read_file", "write_file"):
            require(f"{tool}({path.resolve()})" in deny, f"{access} does not deny {tool} on {path}")
    for path in real(runner.host.home / ".gemini", runner.controller.home, runner.host.home / antigravity.ANTIGRAVITY_PROFILE / antigravity.ANTIGRAVITY_LOGIN,
                     run.path / "tmp"):
        require(f"read_file({path})" in deny, f"{access} does not deny reading {path}")


def agy_agents(runner, run) -> None:
    """The agent file of each tool session, and what a tool-free one keeps."""
    # Without the shell the agent has no run_command and no command policy; the tool list never has search_web. A read call that may
    # search gets what one with Bash gets: the CLI offers Gemini 4 models no search tool but the shell.
    for access, tools, listed, absent in (("read", ("Read",), antigravity.agent_tools("read", ("Read",)), ("run_command", "write_to_file")),
                                           ("read", SCOPE_TOOLS, antigravity.agent_tools("read", ("Read", "Bash")), ("search_web",)),
                                           ("write", TOOLS, antigravity.agent_tools("write", TOOLS), ("search_web",)),
                                           ("write", ("Read", "Edit"), antigravity.agent_tools("write", ("Read", "Edit")), ("run_command", "search_web"))):
        call = spec(run, "antigravity", access, tools=tools)
        env: dict[str, str] = {}
        runner._arm(call)
        stream = runner._stream(call, env)
        home = Path(env["HOME"])
        agent = (home / ".gemini/config/agents/lattice-tools.md").read_text()
        require(f"tools: [{', '.join(listed)}]" in agent and not any(name in agent for name in absent), f"{access} {tools}: agent is {agent}")
        require(("run_command" in agent) == ('commandExecutionPolicy: "off"' not in agent), f"{access} {tools}: command policy is {agent}")
        require(("write_to_file" in agent) == (access == "write"), f"{access}: writing tools wrong: {agent}")
        require(not (home / ".gemini/config/hooks.json").exists() and not (home / ".gemini/antigravity-cli/settings.json").exists(), "a tool session carries tool-free hooks or settings")
        require(env["TMPDIR"] == str(run.cache if access == "write" else run.path / "tmp"), f"{access} TMPDIR is {env['TMPDIR']}")
        require(stream._tools is True, "a tool session got a tool-free stream")
    # The tool-free session keeps its read agent, hook and deny-all settings, and its seatbelt.
    free = spec(run, "antigravity", "read")
    _, argv = runner.launch(free)
    env = {}
    runner._arm(free)
    home = Path(runner._stream(free, env) and env["HOME"])
    require("--sandbox" not in argv and "lattice-read" in argv and argv[0] == str(runner.sandbox_exec), f"tool-free argv changed: {argv}")
    require((home / ".gemini/config/hooks.json").exists() and (home / ".gemini/config/agents/lattice-read.md").exists(), "tool-free lost its hook or agent")
    # A tool prompt names the clone, a tool-free one is untouched.
    require(f"cd {run.repo} &&" in runner._prompt(spec(run, "antigravity", "write")) and runner._prompt(free) == "prompt", "the runtime note is wrong")


def prove_agy_settings(scratch):
    """An Antigravity tool session runs the CLI on its own sandbox with the one policy: sandboxed commands only, writes allowed to exactly
    the policy's folders, every held path, temp folder, the pictures and (at read) the checkout denied."""
    runner, run = build(scratch, "agy")
    extra = run.path / "brief"
    extra.mkdir()
    run.pictures.mkdir()
    # A search-only read call (scope, plan, answer) gets the shell too, so it keeps every rule one with Bash has.
    for access, tools in (("read", TOOLS), ("read", SCOPE_TOOLS), ("read", ORACLE_TOOLS), ("write", TOOLS)):
        agy_rules(runner, run, access, tools, extra)
    agy_agents(runner, run)
    spaced, spaced_run = build(scratch, "with space")
    note = spaced._prompt(spec(spaced_run, "antigravity", "write")).rsplit("`", 2)[1]
    require(shlex.split(note)[:2] == ["cd", str(spaced_run.repo)], f"the runtime note does not quote a clone path with a space: {note}")
    print("PASS an Antigravity tool session runs on its own sandbox with only sandboxed commands, writes allowed to exactly the policy's folders, "
          "every held path and temp folder denied and a lattice-tools agent without search_web; tool-free is unchanged")


def prove_clone_config(scratch):
    """Only Antigravity rejects project configuration, and only in the roots it loads."""
    runner, run = build(scratch, "config")
    member = run.repo / "member"
    (member / ".git").mkdir(parents=True)
    added = run.path / "brief"
    (added / ".agents").mkdir(parents=True)
    refused(lambda: runner.launch(spec(run, "antigravity", "write", add_dirs=(added,))), table.CLONE_CONFIG)
    (added / ".agents").rmdir()
    # Antigravity loads hooks from the clone root and each added folder only, never from a member checkout (spike A10a).
    (member / ".agents").mkdir()
    runner.launch(spec(run, "antigravity", "read", tools=("Read",), add_dirs=(added,)))
    call = AgentCall("issue", "plan", "medium", "read", run, "p", SCHEMA, tools=("Read",), required_provider="antigravity")
    require(AgentService(runner).resolve_route(call)[0].provider == "antigravity", "a member's .agents refused an Antigravity read")
    # A dangling link is config too.
    (run.repo / ".agents").symlink_to(run.path / "nowhere")
    refused(lambda: runner.launch(spec(run, "antigravity", "read", tools=("Read",))), table.CLONE_CONFIG)
    runner.launch(spec(run, "antigravity", "read"))
    print("PASS Antigravity refuses hooks in the clone or added folder, and allows member checkouts and tool-free reads")


def prove_agy_version(scratch):
    """A tool session needs the proven CLI version, read once per binary and mtime; tool-free serves on any version."""
    runner, run = build(scratch, "version")
    binary = runner.antigravity_bin
    service = AgentService(runner)
    write = AgentCall("issue", "build", "medium", "write", run, "p", SCHEMA, tools=TOOLS, required_provider="antigravity")
    read = AgentCall("issue", "plan", "medium", "read", run, "p", SCHEMA, required_provider="antigravity")
    require(service.resolve_route(write)[0].provider == "antigravity", "the proven version was refused")
    for bad, code in (("1.5.21", 0), ("11.5.20", 0), ("1.5.200", 0), ("", 0), ("1.5.20-beta.1", 0), ("agy 1.5.20", 0),
                      ("1.5.21 (previous release 1.5.20)", 0), ("1.5.20", 1), ("1.5.20\\377", 0)):  # the last is not UTF-8
        agy_stub(binary, bad, code)
        os.utime(binary, ns=(os.stat(binary).st_mtime_ns + 10**9,) * 2)
        refused(lambda: runner.launch(spec(run, "antigravity", "write", tools=TOOLS)), antigravity.ANTIGRAVITY_VERSION)
        refused(lambda: runner.launch(spec(run, "antigravity", "read", tools=("Read",))), antigravity.ANTIGRAVITY_VERSION)
        refused(lambda: service.resolve_route(write), antigravity.ANTIGRAVITY_VERSION, within=True)
        require(service.configured_providers("write") == ("claude", "codex"), f"version {bad!r} (exit {code}) still serves write")
        runner.launch(spec(run, "antigravity", "read"))
        require(service.resolve_route(read)[0].provider == "antigravity", f"version {bad!r} (exit {code}) refused a tool-free read")
    agy_stub(binary, antigravity.PROVEN_VERSION)
    os.utime(binary, ns=(os.stat(binary).st_mtime_ns + 5 * 10**9,) * 2)
    require(service.resolve_route(write)[0].provider == "antigravity", "the version was not read again after the binary changed")
    print("PASS a tool session needs exactly the proven Antigravity version and a clean exit, re-read when the binary changes; a tool-free session serves on any")


def prove_call(runner, run):
    """Access is a Lattice decision. Native tool names are not."""
    base = ("issue", "build", "medium", "write", run, "p", SCHEMA)
    for access in ("admin", "", "Write"):
        try:
            AgentCall(*base[:3], access, *base[4:])
        except OracleProtocolError:
            continue
        raise AssertionError(f"access {access!r} was accepted")
    AgentCall(*base, tools=("mcp__local__inspect",))
    print("PASS unknown access is refused and native tools need no Lattice registration")


def main(scratch: Path):
    require_pinned_skills()
    runner, run = build(scratch, "main")
    prove_native_launch(runner, run)
    prove_bad_inputs(scratch, runner, run)
    prove_table(scratch, runner, run)
    prove_agy_settings(scratch)
    prove_clone_config(scratch)
    prove_agy_version(scratch)
    prove_call(runner, run)


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-policy-") as directory:
        main(Path(directory).resolve())
