"""Prove native launch options and shared routing refusals without real provider sessions."""

from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import shlex
import sys
from tempfile import TemporaryDirectory

from http_oracle import require

from support.agent_host import agent_in

from lattice.runner import policy as table
from lattice.runner.guarded import TOOLS
from lattice.runner.phase import SessionRunner, SessionSpec
from lattice.runner.rundir import Run
from lattice.runner.service import AgentCall, AgentService, NoConfiguredExecutor
from lattice.runner.session import Controller, Host
from lattice.state.database import open_db
from lattice.worker.oracle import NativeContinuation, OracleProtocolError
from lattice.worker.routing import Route
from lattice.worker.skills import require_pinned_skills

SCHEMA = {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"], "additionalProperties": False}


def build(scratch: Path, name: str) -> tuple[SessionRunner, Run]:
    """A runner over a scratch root; the binaries are any existing file, since nothing is executed."""
    root = scratch / name
    run = Run(root / "runs" / "one", root)
    for folder in (root / "state", root / "db", run.repo, run.gh):
        folder.mkdir(parents=True, exist_ok=True)
    with closing(open_db(root / "db/lattice.sqlite")) as db:
        db.execute("UPDATE executor_tiers SET enabled = 1")
        db.commit()
    binary = Path(sys.executable)
    runner = SessionRunner(root, Host(root / "home", "proof", root / "home/claude-config", ()), Controller(root / "ctl", binary, root / "ctl/gh", root / "runs", agent_in(root)),
                           binary, codex_bin=binary, antigravity_bin=binary)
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
    """Only task inputs, run-local workspaces and orchestration flags go to each CLI."""
    native_id = "01234567-89ab-7abc-8123-0123456789ab"
    brief = run.path / "brief"
    for folder in (run.pictures, run.build_git, brief):
        folder.mkdir()
    claude = {"--print", "--output-format", "--verbose", "--model", "--effort", "--max-turns", "--json-schema",
              "--no-session-persistence", "--session-id", "--resume", "--add-dir"}
    codex = {"--ephemeral", "--json", "-m", "-c", "--output-schema", "--skip-git-repo-check", "--add-dir", "--", "-"}
    agy = {"--model", "--effort", "--input-format", "--output-format", "--json-schema", "--add-dir", "--conversation"}
    (run.repo / ".agents").mkdir()
    for provider, options in (("claude", claude), ("codex", codex), ("antigravity", agy)):
        decision = runner._prompt(spec(run, provider, "read"))
        require("shell" not in decision.lower(), f"{provider} gave a tool-free decision shell instructions")
        for access in ("read", "write"):
            work = (brief, run.build_git) if access == "write" else ()
            call = spec(run, provider, access, tools=("Read",), add_dirs=(*work, run.pictures))
            fresh = NativeContinuation(native_id, False, provider)
            expected = set(work) | ({run.pictures} if provider != "codex" else set())
            turns = (None, fresh) if provider == "antigravity" else (None, fresh, replace(fresh, resume=True))
            for continuation in turns:
                schema, argv = runner.launch(replace(call, continuation=continuation))
                require(set(arg for arg in argv if arg.startswith("-")) <= options, f"unexpected {provider} options: {argv}")
                dirs = {Path(argv[i + 1]) for i, arg in enumerate(argv) if arg == "--add-dir"}
                require(dirs == expected, f"{provider} {access} workspace: {dirs}")
                if provider == "antigravity":
                    require(schema and json.loads(schema) == SCHEMA and argv[argv.index("--json-schema") + 1] == str(run.settings),
                            "Antigravity lost the schema for this call")
                    require("--conversation" not in argv and argv[0] == str(runner.antigravity_bin), "wrong Antigravity launch")
                    continue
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
    note = runner._prompt(spec(run, "antigravity", "read", tools=("Read",))).rsplit("`", 2)[1]
    require(shlex.split(note) == ["cd", str(run.repo), "&&"], "the runtime note does not quote a clone path with a space")
    print("PASS native options and schemas on reads and writes, with only task directories added")


def prove_bad_inputs(scratch, runner, run):
    brief = run.path / "brief"
    brief.rmdir()
    brief.symlink_to(scratch, target_is_directory=True)
    for provider in ("claude", "codex", "antigravity"):
        denied = spec(run, provider, "write", add_dirs=(brief,))
        refused(lambda: runner._arm(denied), "Missing or linked session workspace")
        refused(lambda: runner.launch(replace(denied, add_dirs=(scratch,))), "Unexpected session workspace")
    print("PASS a symlinked or external workspace is refused before launch")


def prove_table(runner, run):
    """Each refused pairing raises its one reason from the table, from the service and from the runner alike."""
    service = AgentService(runner)
    empty = Run(runner.root / "runs" / "empty", runner.root, True)
    empty.path.mkdir(parents=True)
    cases = (
        ("codex", "write", {}, empty, table.EMPTY_RUN),
        ("codex", "read", {"tools": ("Read",)}, empty, table.EMPTY_RUN),
        ("codex", "read", {"add_dirs": (runner.root,)}, empty, table.EMPTY_RUN),
        ("claude", "write", {}, empty, table.EMPTY_RUN),
        ("claude", "read", {"tools": ("Read",)}, empty, table.EMPTY_RUN),
        ("antigravity", "write", {}, empty, table.EMPTY_RUN),
    )
    for provider, access, fields, where, reason in cases:
        refused(lambda: runner.launch(spec(where, provider, access, **fields)), reason)
        call = AgentCall("issue", "build" if access != "read" else "plan", "medium", access, where, "p", SCHEMA,
                         required_provider=provider, **fields)
        refused(lambda: service.check(call), reason, within=True)
        refused(lambda: service.resolve_route(call), reason, within=True)
    bound = NativeContinuation("00000000-0000-4000-8000-000000000001", True, "codex")
    refused(lambda: runner.launch(spec(run, "claude", "read", continuation=bound)), table.CONTINUATION)
    # The empty-directory rule keeps allowing a tool-free read, for every provider.
    for provider in ("claude", "codex", "antigravity"):
        runner.launch(spec(empty, provider, "read"))
    read = AgentCall("issue", "plan", "medium", "read", run, "p", SCHEMA, required_provider="antigravity")
    require(service.resolve_route(read)[0].provider == "antigravity", "antigravity was not selectable for a compatible read")
    write = replace(read, role="build", access="write", tools=TOOLS)
    require(service.resolve_route(write)[0].provider == "antigravity", "antigravity was not selectable for a write")
    require(service.configured_providers("write") == ("claude", "codex", "antigravity"), "antigravity does not serve write")
    print("PASS every refused pairing raises its one reason from the table in the service and the runner; a refusal for one call keeps the provider for another")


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
    runner, run = build(scratch, "with space")
    prove_native_launch(runner, run)
    prove_bad_inputs(scratch, runner, run)
    prove_table(runner, run)
    prove_call(runner, run)


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-policy-") as directory:
        main(Path(directory).resolve())
