"""Builder resume: a build sent back by verify or merge resumes the builder's own
conversation in the fresh clone, instead of starting cold.

The session id is derived from the issue and the build claim that started the conversation, so it is never stored and
never read from a run result. Before each persisted launch one record `<root>/state/builder-resume/<claim id>.json`
names that origin; `state/` is denied to every session. A record is used only when it names this issue and both its
file name and its origin are this issue's own build claims; anything else is treated as absent and the build starts cold.
A resume that fails is an ordinary failed run: the next attempt's newest earlier run is no longer the send-back, so it
starts cold. The worker deletes no transcripts.

A build that stopped before its result was accepted (the worker died, a usage limit, a refused result, a question now answered)
carries on in its own files and conversation (`carry_on`; `lattice/runner/kept.py` keeps the files)."""

from collections.abc import Mapping, Sequence
from dataclasses import replace
import json
import os
from pathlib import Path
from typing import Any
import uuid

from lattice.runner.conversation import bind_builder
from lattice.runner.kept import Kept, drop, keep, move, records
from lattice.runner.rundir import Run, _git, owns_run, remove, run_at
from lattice.runner.session import Controller
from lattice.stages.outcome import Attempt
from lattice.worker.ladder import INTERRUPTED, is_rework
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


def _earlier(attempt: Attempt) -> list[Mapping[str, Any]]:
    return sorted((item for item in attempt.runs if item["id"] != attempt.claim_id), key=lambda item: item["claimedAt"])


def _stopped(earlier: Sequence[Mapping[str, Any]], claim: str) -> Mapping[str, Any] | None:
    """The run of build claim `claim`, when the ask has only been at build since: a scope, a verify or a redirect ends its work."""
    for item in reversed(earlier):
        if item["stage"] != "build":
            return None
        if item["id"] == claim:
            return item
    return None


def carry_on(root: Path, controller: Controller, attempt: Attempt, branch: str, captured: str) -> Kept | None:
    """Hand this claim the files its ask's last build left, when it stopped and the remote branch has not moved since; any other
    files kept for the ask are deleted. A conversation whose resumption failed is not resumed again: a new one takes over its files."""
    issue, earlier, carried = attempt.job.issue.id, _earlier(attempt), None
    for name, kept in records(root).items():
        if kept.issue != issue:
            continue
        run = run_at(root, controller.runs, name)
        before = _stopped(earlier, kept.claim)
        if carried or before is None or (kept.branch, kept.captured) != (branch, captured) or not owns_run(run):
            drop(root, name)
            remove(run, controller.agent)
            continue
        failed = before.get("kind") == "retry" and before.get("endReason") != INTERRUPTED
        fresh = kept.resumed and failed
        carried = replace(kept, claim=attempt.claim_id, origin=attempt.claim_id if fresh else kept.origin, resumed=not fresh)
        move(root, controller.runs, name, attempt.request_id, carried)
    return carried


def launch(
    root: Path, controller: Controller, attempt: Attempt, run: Run, branch: str, base: str, captured: str, prompt: str, carried: Kept | None, *, local: bool,
) -> tuple[Continuation | None, str]:
    """The conversation this build starts or resumes, and its prompt, with this claim's records written first."""
    directory = root / "state" / "builder-resume"
    issue = attempt.job.issue.id
    if local:
        # A provider-bound conversation would prevent quota fallback. The checkout and the claim carry the work.
        if carried is None:
            keep(root, attempt.request_id, Kept(issue, attempt.claim_id, attempt.claim_id, False, branch, base, captured))
            return None, prompt
        return None, f"Resume the interrupted work in {run.repo}. Check git status and git log for prior work.\n\n{prompt}"
    if carried is not None:
        _record(directory, attempt.claim_id, issue, carried.origin)
        key = str(uuid.uuid5(NAMESPACE, f"{issue}/{carried.origin}"))
        bind_builder(root, controller.runs, run.path, issue, key, resume=carried.resumed)
        who = ("You were stopped part way through this ask, and this is the same session. Your" if carried.resumed else
               "An earlier session was stopped part way through this ask, and you take over. Its")
        note = (f"{who} files are as they were left, now at {run.repo} on branch {branch}. Any helper or program that was running is gone. "
                "Look at `git status` and `git log` first, then carry on from there. The instructions below replace earlier ones.\n\n")
        return Continuation(key, carried.resumed), note + prompt
    origin = resumed_origin(directory, issue, _earlier(attempt))
    keep(root, attempt.request_id, Kept(issue, attempt.claim_id, origin or attempt.claim_id, origin is not None, branch, base, captured))
    _record(directory, attempt.claim_id, issue, origin or attempt.claim_id)
    key = str(uuid.uuid5(NAMESPACE, f"{issue}/{origin or attempt.claim_id}"))
    bind_builder(root, controller.runs, run.path, issue, key, resume=origin is not None)
    if origin is None:
        return Continuation(key, False), prompt
    head = _git(controller, run.repo, "rev-parse", "HEAD", git_dir=run.repo / ".git")
    note = (f"This is your own earlier session, resumed in a fresh worktree at {run.repo} on branch {branch} at {head}. "
            "What you remember about files and commits is stale: re-read them. The instructions below replace earlier ones.\n\n")
    return Continuation(key, True), note + prompt
