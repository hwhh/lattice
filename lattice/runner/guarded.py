"""The tools a session that can write is given, and the result schemas of the stages that write."""

import json
from pathlib import Path

from lattice.worker.skills import SKILLS

TOOLS = ("Bash", "Edit", "Read", "Write")
# A build also has Claude Code's helpers (Agent), its built-in skills and its search tools.
BUILD_TOOLS = (*TOOLS, "Agent", "Glob", "Grep", "Skill")


SCHEMAS = {"build": SKILLS / "schemas/build-result.json", "verify": SKILLS / "stage/verify-result.json"}


def transport_schema(path: Path) -> dict:
    """A CLI rejects minContains, and Antigravity's RE2 rejects the evidence `path` pattern's lookaheads, so the transport copy
    drops the `discovered` count caps and that pattern; the controller keeps its own (`discovery_inputs._path` for the path rule)."""
    schema = json.loads(path.read_text())
    discovered = schema["properties"]["discovered"]
    discovered.pop("allOf")
    discovered["items"]["properties"]["evidence"]["items"]["properties"]["path"].pop("pattern")
    return schema
