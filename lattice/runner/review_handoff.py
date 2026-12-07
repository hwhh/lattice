"""Deliver the controller's accepted leaf to one explicitly enrolled private GitHub repository."""

from dataclasses import dataclass
from datetime import datetime
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import subprocess
from tempfile import TemporaryDirectory

from pydantic import BaseModel, Field, ValidationError

from lattice.state.assignments import LeafAssignment
from lattice.worker.profile import RepoProfile, _owner_path

from .github import GithubError, _gh, _parse, _sha
from .rundir import in_history, refresh_clone, regular_file, _git
from .app_token import AppTokenError
from .session import Controller, controller_env

_MARKER = "<!-- lattice-review-assignment:v1 -->"
_NAMESPACE = "lattice-pr-review-v1"
_LIMIT = 65_536
_ARMOR = re.compile(r"-----BEGIN SSH SIGNATURE-----\n(?:[A-Za-z0-9+/=]+\n)+-----END SSH SIGNATURE-----\n?")


@dataclass(frozen=True)
class ReviewReceipt:
    digest: str
    submitted_at: str


class _Repository(BaseModel, strict=True):
    id: int = Field(gt=0)
    full_name: str
    private: bool


class _Ref(BaseModel, strict=True):
    repo: _Repository
    sha: str
    ref: str


class _Target(BaseModel, strict=True):
    number: int
    state: str
    head: _Ref
    base: _Ref


class _Review(BaseModel, strict=True):
    body: str
    commit_id: str
    state: str
    submitted_at: str


def review_target(controller: Controller, profile: RepoProfile, number: int, head: str) -> _Target:
    """Check the live private audience and exact pull request before a hosted-review action."""
    # Repositories with "internal" visibility can also have private=true. Require the explicit audience.
    repo = _gh(controller, "api", f"repositories/{profile.hosted_review_repo_id}", "--hostname", "github.com", "--jq", 'select(.visibility == "private")')
    enrolled = _parse(_Repository, repo, "private enrolled repository")
    reply = _gh(controller, "api", f"repos/{profile.github}/pulls/{number}", "--hostname", "github.com")
    target = _parse(_Target, reply, "review target")
    if (not enrolled.private or enrolled.id != profile.hosted_review_repo_id or enrolled.full_name.casefold() != profile.github.casefold()
            or target.base.repo != enrolled or target.head.repo != enrolled or target.base.ref != profile.base_branch
            or target.number != number or target.state != "open" or target.head.sha != _sha(head)):
        raise GithubError("hosted review target does not match the enrolled private repository, PR, base and head")
    return target


class _Criterion(BaseModel, extra="forbid", strict=True):
    id: str
    check: str
    fails_at_base: str
    bad_input: str
    runtime: bool


class _Brief(BaseModel, extra="forbid", strict=True):
    demo: str
    files: list[str] = Field(min_length=1)
    criteria: list[_Criterion] = Field(min_length=1)
    gate_cmd: str


def _chunk(source: LeafAssignment) -> dict:
    if not source.published:
        return {"title": source.title, **{k: source.scope[k] for k in ("goal", "done_when", "scope", "out_of_scope")}}
    try:
        brief = _Brief.model_validate_json(source.description)
    except ValidationError:
        raise GithubError("controller has no complete accepted chunk for hosted review") from None
    chunk = {"title": source.title, **brief.model_dump()}
    if exclusions := source.scope["out_of_scope"]:
        chunk["out_of_scope"] = exclusions
    return chunk


def _checked_goal(root: Path, controller: Controller, profile: RepoProfile, source: LeafAssignment, base: str) -> dict:
    goal = source.goal
    if (not goal or goal.get("available") is not True or not _owner_path(goal.get("path"))
            or not isinstance(goal.get("commit"), str) or not re.fullmatch(r"[0-9a-f]{40}", goal["commit"])):
        raise GithubError("hosted review needs an available, pinned project goal")
    commit, path = goal["commit"], goal["path"]
    clone = refresh_clone(root, controller, profile.origin)
    if not in_history(clone, controller, _sha(base), commit) or not regular_file(clone, controller, commit, path):
        raise GithubError("hosted review goal is not a regular file in the target base history")
    ref = f"{commit}:{path}"
    if int(_git(controller, clone, "cat-file", "-s", ref, git_dir=clone)) > _LIMIT:
        raise GithubError("hosted review goal exceeds 65536 bytes")
    # cat-file reads this exact, now size-bounded blob, without trim, decoding replacement or working-tree filters.
    data = _command(controller, ["/usr/bin/git", f"--git-dir={clone}", "cat-file", "blob", ref])
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise GithubError("hosted review goal is not UTF-8") from None
    if not text.strip() or "\0" in text:
        raise GithubError("hosted review goal needs readable text")
    return {"path": path, "commit": commit, "available": True}


def _run(controller: Controller, argv: list[str], data: bytes) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(argv, cwd=controller.home, env=controller_env(controller), input=data, capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired, AppTokenError):
        raise GithubError("hosted review could not read or sign its packet") from None


def _command(controller: Controller, argv: list[str], data: bytes = b"") -> bytes:
    result = _run(controller, argv, data)
    if result.returncode:
        raise GithubError("hosted review could not read or sign its packet")
    return result.stdout


def _existing(controller: Controller, endpoint: str, head: str, signed: bytes, folder: Path, key: Path) -> _Review | None:
    # Stream only the reserved envelopes for this exact commit, across every page. gh has a bounded output cap.
    query = (f'.[] | select(.state == "COMMENTED" and .commit_id == "{head}" '
             f'and (.body // "" | startswith("{_MARKER}\\n"))) | {{body,commit_id,state,submitted_at}} | @json')
    matches = _gh(controller, "api", endpoint + "?per_page=100", "--hostname", "github.com", "--paginate", "--jq", query)
    prefix = _MARKER + "\n" + signed.decode("ascii")
    for line in matches.split("\n"):
        if not line:
            continue
        review = _parse(_Review, line, "review history")
        if not review.body.startswith(prefix) or not _ARMOR.fullmatch(review.body[len(prefix):]):
            continue
        public = _command(controller, ["/usr/bin/ssh-keygen", "-y", "-P", "", "-f", str(key)])
        signers = folder / "signers"
        signers.write_bytes(b"controller " + public)
        signature = folder / "candidate.sig"
        signature.write_text(review.body[len(prefix):], encoding="utf-8")
        # A copied unsigned or damaged packet does not establish delivery. ECDSA can sign the same text differently.
        checked = _run(controller, ["/usr/bin/ssh-keygen", "-Y", "verify", "-I", "controller", "-n", _NAMESPACE,
                                    "-f", str(signers), "-s", str(signature)], signed)
        if checked.returncode == 0:
            return review
    return None


def _receipt(review: _Review, signed: bytes) -> ReviewReceipt:
    try:
        stamp = datetime.fromisoformat(review.submitted_at)
    except ValueError:
        raise GithubError("hosted review has no submission timestamp") from None
    if stamp.tzinfo is None:
        raise GithubError("hosted review has no submission timezone")
    return ReviewReceipt(sha256(signed).hexdigest(), review.submitted_at)


def _deliver(root: Path, controller: Controller, profile: RepoProfile, source: LeafAssignment, number: int, head: str,
             key: Path, folder: Path) -> ReviewReceipt:
    target = review_target(controller, profile, number, head)
    goal = _checked_goal(root, controller, profile, source, target.base.sha)
    packet = {"repository": target.base.repo.full_name, "repository_id": target.base.repo.id, "pr": number, "head": head,
              "base_ref": target.base.ref, "revision": source.id, "task": source.filed, "chunk": _chunk(source), "north_star": goal}
    signed = (json.dumps(packet, ensure_ascii=True, separators=(",", ":")) + "\n").encode("ascii")
    if len(signed) > _LIMIT:
        raise GithubError("hosted review assignment exceeds GitHub's 65536-character limit")
    endpoint = f"repos/{profile.github}/pulls/{number}/reviews"
    if existing := _existing(controller, endpoint, head, signed, folder, key):
        return _receipt(existing, signed)
    signature = _command(controller, ["/usr/bin/ssh-keygen", "-Y", "sign", "-f", str(key), "-n", _NAMESPACE], signed).decode("ascii")
    body = _MARKER + "\n" + signed.decode("ascii") + signature
    if len(body) > _LIMIT:
        raise GithubError("signed hosted review assignment exceeds GitHub's 65536-character limit")
    request = folder / "review.json"
    request.write_text(json.dumps({"event": "COMMENT", "commit_id": head, "body": body}), encoding="ascii")
    # Recheck after Git reads and pagination, immediately before sending any private project text.
    if review_target(controller, profile, number, head) != target:
        raise GithubError("hosted review target changed before submission")
    try:
        reply = _gh(controller, "api", endpoint, "--hostname", "github.com", "--method", "POST", "--input", str(request))
    except GithubError:
        raise GithubError("GitHub did not confirm hosted review delivery") from None
    posted = _parse(_Review, reply, "review delivery")
    if (posted.state, posted.commit_id, posted.body) != ("COMMENTED", head, body):
        raise GithubError("GitHub did not return the exact submitted hosted review")
    return _receipt(posted, signed)


def publish_handoff(root: Path, controller: Controller, profile: RepoProfile, assignment: LeafAssignment | None,
                    number: int, head: str) -> ReviewReceipt | None:
    if profile.hosted_review_repo_id is None:
        return None
    if assignment is None or assignment.filed is None:
        raise GithubError("hosted review needs a current controller assignment with one original filing")
    key = root / "repos/.review-signing-key"
    try:
        info = key.lstat()
    except OSError:
        raise GithubError("hosted review controller signer is unavailable") from None
    if info.st_uid != os.getuid() or info.st_mode != stat.S_IFREG | 0o600 or info.st_nlink != 1:
        raise GithubError("hosted review signer must be a controller-owned, single-link mode 0600 regular file")
    # The controller-private signing key serializes a retry with another slot doing the same read/POST.
    with key.open("rb") as lock, TemporaryDirectory(dir=key.parent) as directory:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _deliver(root, controller, profile, assignment, number, head, key, Path(directory))
