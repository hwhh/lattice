"""Prove the packages that call the runner (stages, team, dispatch, cli, api, domain, gate) do not know which provider they
talk to: their source holds no provider name, no adapter import and no native CLI argument, bar two files allowed by name.
The native arguments are every quoted `--flag` in the adapters' own source, less the few other tools share. The scan reads the text, comments and docstrings
included, but a flag outside quotes goes unmatched (generic flags such as --json appear in help text). A copy of the build
stage with a provider branch and a native resume flag added is refused with both lines named."""

from pathlib import Path
import re

from http_oracle import require

ROOT = Path(__file__).resolve().parents[2]
PACKAGES = ("stages", "team", "dispatch", "cli", "api", "domain", "gate")
# Each file the scan skips, and why it may name a provider.
ALLOWED = {
    "lattice/cli/host.py": "host.json's own key names (claudeBin, codexBin, antigravityBin, claudeConfigDir)",
    "lattice/api/connections.py": "the connections page signs the owner in to each provider by name",
}
NAMES = re.compile(r"claude|codex|antigravity|\bagy\b|anthropic|openai|gemini|\bgpt-", re.IGNORECASE)
ADAPTERS = ("claude", "codex", "antigravity", "phase")
QUOTED_FLAG = re.compile(r"""["'](--[a-z][a-z0-9-]*)["']""")


SHARED = frozenset({"--json", "--version"})  # a flag that other tools Lattice calls (gh, the design engine) also take


def native_flags() -> frozenset[str]:
    """Every quoted `--flag` string literal the adapters send to a CLI."""
    found = (flag for name in ADAPTERS for flag in QUOTED_FLAG.findall((ROOT / "lattice/runner" / f"{name}.py").read_text()))
    return frozenset(found) - SHARED


FLAGS = native_flags()
QUOTED = re.compile("|".join(f"[\"']{re.escape(flag)}(?![a-z0-9-])" for flag in sorted(FLAGS)))


def hits(path: str, text: str) -> list[str]:
    """`path:line: text` for each line that names a provider or builds a native argument."""
    return [f"{path}:{number}: {line.strip()}" for number, line in enumerate(text.splitlines(), 1)
            if NAMES.search(line) or QUOTED.search(line)]


def scan(sources: dict[str, str]) -> list[str]:
    return [hit for path, text in sources.items() if path not in ALLOWED for hit in hits(path, text)]


def sources() -> dict[str, str]:
    files = (path for package in PACKAGES for path in (ROOT / "lattice" / package).rglob("*.py"))
    return {str(path.relative_to(ROOT)): path.read_text() for path in files}


def prove_tree() -> None:
    require({"--resume", "--session-id", "--json-schema", "--output-schema"} <= FLAGS, f"the adapters' flags were not derived: {sorted(FLAGS)}")
    found = sources()
    require(len(found) > 50, f"the scan read {len(found)} files")
    for path, reason in ALLOWED.items():
        require(path in found and hits(path, found[path]), f"{path} is allowed ({reason}) but names no provider: drop it from ALLOWED")
    seen = scan(found)
    require(not seen, "code outside lattice/runner knows its provider:\n" + "\n".join(seen))


def prove_injected() -> None:
    """The build stage with a branch on a provider and a native resume flag added: both lines are named."""
    path = "lattice/stages/build.py"
    clean = (ROOT / path).read_text()
    require(not hits(path, clean), "the build stage is not clean to begin with")
    branch, flag = 'if provider == "codex":', 'argv = ("--resume", sid)'
    bad = f"{clean}\n{branch}\n    pass\n{flag}\n"
    lines = bad.splitlines()
    wanted = {f"{path}:{lines.index(branch) + 1}: {branch}", f"{path}:{lines.index(flag) + 1}: {flag}"}
    named = set(hits(path, bad))
    require(named == wanted, f"the injected lines were not both named, and only them: {sorted(named)}")
    require(len(scan({path: bad})) == 2, "the scan did not refuse the injected build stage")
    shared = f'{clean}\nargs = ("gh", "pr", "view", "--json", fields)\n'
    require(not hits(path, shared), "a flag gh also takes was named as native")
    require(hits(path, f'{shared}argv = ("--resume", sid)\n') == [f'{path}:{len(shared.splitlines()) + 1}: argv = ("--resume", sid)'],
            "--resume was not named beside a shared flag")
    for flag in ("--max-turns", "--ephemeral", "--output-format"):
        extra = f'{clean}\nargv = ("{flag}", path)\n'
        require(len(hits(path, extra)) == 1 and hits(path, extra)[0].startswith(f"{path}:{len(extra.splitlines())}:"),
                f"{flag} was not named by line")
    for line in ('argv = (f"--resume={sid}",)', 'argv = ("--output-schema=" + path,)'):
        extra = f"{clean}\n{line}\n"
        require(hits(path, extra) == [f"{path}:{len(extra.splitlines())}: {line}"], f"{line!r} was not named by line")
    for line in ("from lattice.runner.claude import PROVIDER", "from lattice.runner.antigravity import x", "model.startswith('claude-opus-')",
                 "args = ['--output-schema', s]", "args = ['--json-schema', s]", "# the Gemini route"):
        require(hits("x.py", line), f"{line!r} was not named")


prove_tree()
prove_injected()
print("PASS no provider name, adapter import or native CLI argument appears in stages, team, dispatch, cli, api, domain or gate "
      "(comments included) beyond the two files allowed by name; a build stage with a provider branch and a native resume flag "
      "added is refused with both lines named")
