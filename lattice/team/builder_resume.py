"""Builder resume for GitHub-backed builds: a build sent back by verify or merge resumes the builder's own
conversation in the fresh clone, instead of starting cold.

The session id is derived from the issue and the build claim that started the conversation, so it is never stored and
never read from a run result. Before each persisted launch one record `<root>/state/builder-resume/<claim id>.json`
names that origin; `state/` is denied to every session. A record is used only when it names this issue and both its
file name and its origin are this issue's own build claims; anything else is treated as absent and the build starts cold.
A resume that fails is an ordinary failed run: the next attempt's newest earlier run is no longer the send-back, so it
starts cold. The worker deletes no transcripts."""

from collections.abc import Mapping, Sequence
import json
import os
from pathlib import Path
from typing import Any
import uuid

from lattice.runner.conversation import bind_builder
from lattice.runner.rundir import Run, _git
from lattice.runner.session import Controller
from lattice.stages.outcome import Attempt
from lattice.worker.ladder import is_rework
from lattice.worker.oracle import Continuation

NAMESPACE = uuid.UUID("5f0c2a54-3b0e-4f43-9a38-0b6f1d3c7a11")


def _read(directory: Path, claim: str, issue: str, builds: set[str]) -> str | None:
    """The origin the record of build claim `claim` names, when the record is valid."""
    try:
        record = json.loads((directory / f"{claim}.json").read_text())
    except (OSError, ValueError):
        return None
    if not (isinstance(record, dict) and set(record) == {"issue", "origin"} and record["issue"] == issue):
        return None
    origin = record["origin"]
    return origin if isinstance(origin, str) and origin in builds else None


def resumed_origin(directory: Path, issue: str, runs: Sequence[Mapping[str, Any]]) -> str | None:
    """The origin of the conversation to resume, when the newest earlier run is the send-back and the build before it
    has a valid record; else None."""
    if not runs or not is_rework(runs[-1]):
        return None
    builds = {run["id"] for run in runs if run["stage"] == "build"}
    before = next((run for run in reversed(runs[:-1]) if run["stage"] == "build"), None)
    return None if before is None else _read(directory, before["id"], issue, builds)


def _record(directory: Path, claim: str, issue: str, origin: str) -> None:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = directory / f"{claim}.json.tmp"
    temp.write_text(json.dumps({"issue": issue, "origin": origin}))
    os.replace(temp, directory / f"{claim}.json")


def launch(root: Path, controller: Controller, attempt: Attempt, run: Run, branch: str, prompt: str) -> tuple[Continuation, str]:
    """The conversation this build starts or resumes, and its prompt, with this claim's record written first."""
    directory = root / "state" / "builder-resume"
    issue = attempt.job.issue.id
    earlier = sorted((item for item in attempt.runs if item["id"] != attempt.claim_id), key=lambda item: item["claimedAt"])
    origin = resumed_origin(directory, issue, earlier)
    _record(directory, attempt.claim_id, issue, origin or attempt.claim_id)
    key = str(uuid.uuid5(NAMESPACE, f"{issue}/{origin or attempt.claim_id}"))
    bind_builder(root, controller.runs, run.path, issue, key, resume=origin is not None)
    if origin is None:
        return Continuation(key, False), prompt
    head = _git(controller, run.repo, "rev-parse", "HEAD", git_dir=run.repo / ".git")
    note = (f"This is your own earlier session, resumed in a fresh worktree at {run.repo} on branch {branch} at {head}. "
            "What you remember about files and commits is stale: re-read them. The instructions below replace earlier ones.\n\n")
    return Continuation(key, True), note + prompt
