"""Fail-closed publication gate: prove a repo's whole history holds no private data before it goes public.

    python3 -I scripts/publish_gate.py --repo R --terms T --allow A [--expect-root SHA --expect-tree TREE]

Generic patterns live here. Owner-specific terms (names, hostnames, private repo names) live in the private file T,
one per line, outside the repo. A finding is printed as `rule<TAB>path-or-commit:<line><TAB>excerpt`; matched private
values are never printed in full. Exit 0: clean. Exit 1: findings. Exit 2: the gate could not run (bad input, git
error, corrupt object, unexpected crash), which must never read as a pass.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Iterable, NamedTuple, NoReturn

MAX_BLOB = 1 << 20
NOREPLY = "@users.noreply.github.com"
ALLOWED_EMAILS = {"noreply@anthropic.com"}  # the co-author trailer
# The one committer GitHub writes on a merge made on its site. Only its identity and email findings are waived.
WEB_COMMITTER = re.compile(r"committer GitHub <noreply@github\.com> \d+ [+-]\d{4}")
FIXTURE_DOMAIN = re.compile(r"(?:^|\.)(?:example\.(?:com|org|net)|test|example|invalid|localhost)$")
# The lookbehind lets a match start only at the head of a local-part run, so scanning a long line stays linear.
EMAIL = re.compile(r"(?<![\w.%+-])[\w.%+-]+@(?:(?:[A-Za-z0-9-]{1,63}\.){1,10}[A-Za-z]{2,63}|localhost\b)")
TOKEN = re.compile(
    r"gh[pousr]_[A-Za-z0-9]{36,}|github_pat_\w*|sk-ant-[\w-]*|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----"
)
APP_TOKEN = re.compile(r"ghs_\d+_eyJ[\w.-]{30,}")  # GitHub's App installation token since October 2026: `ghs_<app id>_<JWT>`
PRIVATE_IP = re.compile(
    r"(?<![\d.])(?:10\.\d{1,3}\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}"
    r"|192\.168\.\d{1,3}\.\d{1,3}|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3})(?!\d|\.\d)"
)
LINEAR = re.compile(r"linear\.app/", re.I)
TICKET = re.compile(r"\bHEN-\d+\b")
HOME_USER = re.compile(r"(?<=Users/)[A-Za-z0-9._-]+(?=/)|(?<=home/)[A-Za-z0-9._-]+(?=/)")
PATTERNS = (
    ("email", EMAIL),
    ("linear", LINEAR),
    ("ticket", TICKET),
    ("private-ip", PRIVATE_IP),
    ("home-path", re.compile(r"/(?:Users|home)/[A-Za-z0-9._-]+/")),
    ("token", TOKEN),
    ("token", APP_TOKEN),
)
# Every rule that can match a private value, case-insensitively: all of them mask printed text.
REDACTED = [re.compile(p.pattern, re.I) for p in (TOKEN, APP_TOKEN, EMAIL, PRIVATE_IP, TICKET, LINEAR, HOME_USER)]
SELF_HOSTED = re.compile(r"self-hosted\b|[\[\]]")
RUNS_ON = re.compile(r"runs[-_]on\b")
LIST_ITEM = re.compile(r"\s*-\s*[\"']?self-hosted\b")
IDENTITY = re.compile(r"(author|committer|tagger) (.*) <([^<>]*)> \d+ [+-]\d{4}")
TREE = re.compile(r"tree ([0-9a-f]{40,64})")
ALLOW_KEYS = {"path", "rule", "sha256", "reason"}
HEX40 = re.compile(r"[0-9a-fA-F]{40}")


class Fatal(Exception):
    """The gate could not run: exit 2."""


class Finding(NamedTuple):
    rule: str
    label: str
    line: int
    excerpt: str
    digest: str  # text findings: sha256 of the line; binary and oversized findings: sha256 of the blob


def sha256(data: bytes | str) -> str:
    return hashlib.sha256(data.encode() if isinstance(data, str) else data).hexdigest()


def mask(value: str) -> str:
    return value[:2] + "…"


def strict(data: bytes, what: str) -> str:
    """Decode exactly or fail closed: a replacement character could hide the bytes a rule must see."""
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as error:
        raise Fatal(f"{what} is not valid UTF-8") from error


def email_ok(address: str) -> bool:
    domain = address.rsplit("@", 1)[1].lower()
    return address.lower() in ALLOWED_EMAILS or domain == NOREPLY[1:] or bool(FIXTURE_DOMAIN.search(domain))


def redact(text: str, term_re: re.Pattern[str]) -> str:
    """Mask every span any text rule matches; overlapping spans merge, and a span holding a term becomes [term]."""
    spans = sorted((m.start(), m.end(), True) for m in term_re.finditer(text))
    spans += sorted((m.start(), m.end(), False) for pattern in REDACTED for m in pattern.finditer(text))
    merged: list[list] = []
    for start, end, is_term in sorted(spans):
        if merged and start < merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
            merged[-1][2] = merged[-1][2] or is_term
        else:
            merged.append([start, end, is_term])
    out, pos = [], 0
    for start, end, is_term in merged:
        out += [text[pos:start], "[term]" if is_term else mask(text[start:end])]
        pos = end
    return "".join(out) + text[pos:]


def self_hosted(line: str) -> bool:
    """A runner label: after `runs-on`, a `- self-hosted` list item, or inside `[...]`. One pass, no backtracking."""
    low = line.lower()
    if "self-hosted" not in low:
        return False
    if LIST_ITEM.match(low):
        return True
    on = RUNS_ON.search(low)
    if on and "self-hosted" in low[on.end() :]:
        return True
    inside = False
    for match in SELF_HOSTED.finditer(low):
        if match.group() in "[]":
            inside = match.group() == "["
        elif inside:
            return True
    return False


def scan_lines(label: str, lines: Iterable[str], term_re: re.Pattern[str], first: int = 1, after: int = 0) -> list[Finding]:
    """Matches ending at or before column `after` belong to a shorter path prefix and are skipped."""
    rules = (*PATTERNS, ("term", term_re))
    found = []
    for number, line in enumerate(lines, first):
        for rule, pattern in rules:
            for match in pattern.finditer(line):
                if match.end() <= after:
                    continue
                if rule == "email" and email_ok(match.group()):
                    continue
                found.append(Finding(rule, label, number, match.group(), sha256(line)))
        if self_hosted(line[after:]):
            found.append(Finding("self-hosted", label, number, "self-hosted", sha256(line)))
    return found


def git_env() -> dict[str, str]:
    """An allowlisted environment: no GIT_DIR, GIT_OBJECT_DIRECTORY, GIT_CONFIG* or other override reaches git."""
    return {
        "PATH": os.environ.get("PATH", ""), "LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
    }


def git(repo: Path, *args: str, stdin: bytes = b"") -> bytes:
    env = git_env()
    try:
        done = subprocess.run(["git", "-C", str(repo), "--no-replace-objects", "-c", "core.commitGraph=false", *args], input=stdin, capture_output=True, env=env, check=False)
    except OSError as error:
        raise Fatal("cannot run git") from error
    if done.returncode != 0:
        raise Fatal(f"git {args[0]} failed ({done.returncode})")
    return done.stdout


def read_objects(repo: Path, shas: list[str]) -> list[tuple[str, str, bytes]]:
    """Every object through `cat-file --batch`, each re-hashed so a corrupted object cannot pass as clean."""
    out = git(repo, "cat-file", "--batch", stdin="".join(f"{sha}\n" for sha in shas).encode())
    objects, pos = [], 0
    for sha in shas:
        end = out.find(b"\n", pos)
        head = out[pos:end].split() if end >= 0 else []
        if len(head) != 3 or head[0].decode() != sha:
            raise Fatal(f"cannot read object {sha[:12]}")
        kind, start = head[1], end + 1
        data = out[start : start + int(head[2])]
        pos = start + len(data) + 1
        algo = "sha1" if len(sha) == 40 else "sha256"
        if hashlib.new(algo, kind + b" %d\0" % len(data) + data).hexdigest() != sha:
            raise Fatal(f"corrupt object {sha[:12]}")
        objects.append((sha, kind.decode(), data))
    return objects


def scan_blob(data: bytes, term_re: re.Pattern[str]) -> list[Finding]:
    digest = sha256(data)
    if len(data) > MAX_BLOB:
        return [Finding("oversized", "", 0, f"{len(data)} bytes", digest)]
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return [Finding("binary", "", 0, "binary blob", digest)]
    if "\x00" in text:
        return [Finding("binary", "", 0, "binary blob", digest)]
    return scan_lines("", text.split("\n"), term_re)


def scan_message_object(sha: str, data: bytes, term_re: re.Pattern[str]) -> list[Finding]:
    """A commit or annotated tag: every header line (continuations included) and the message get the text rules."""
    head, _, message = strict(data, f"object {sha[:12]}").partition("\n\n")
    headers = head.split("\n")
    web = {number for number, line in enumerate(headers) if WEB_COMMITTER.fullmatch(line)}
    found = scan_lines(sha, message.split("\n"), term_re)
    found += [f for f in scan_lines(sha, headers, term_re, first=0) if f.rule != "email" or f.line not in web]
    for number, line in enumerate(headers):
        if line.startswith("encoding ") and line[9:].strip().lower() not in ("utf-8", "utf8"):
            raise Fatal(f"object {sha[:12]} is not UTF-8 encoded")
        line = line.removeprefix(" ")  # a mergetag header embeds the signed tag's own headers as continuation lines
        who = IDENTITY.fullmatch(line)
        if number in web or not line.startswith(("author ", "committer ", "tagger ")):
            continue
        if who is None:
            found.append(Finding("identity", sha, 0, "unparseable", sha256(line)))
        elif not who.group(3).lower().endswith(NOREPLY):
            found.append(Finding("identity", sha, 0, f"{who.group(1)} {mask(who.group(3))}", sha256(line)))
    return found


def list_tree(repo: Path, treeish: str) -> list[tuple[str, str, str]]:
    entries = []
    for record in git(repo, "ls-tree", "-r", "-t", "-z", treeish).split(b"\0"):
        if not record:
            continue
        meta, _, path = record.partition(b"\t")
        _mode, kind, sha = meta.decode().split()
        entries.append((kind, sha, strict(path, "a path")))
    return entries


def path_prefixes(path: str) -> list[str]:
    parts = path.split("/")
    return ["/".join(parts[: i + 1]) for i in range(len(parts))]


def snapshot_refs(repo: Path) -> dict[str, str]:
    """Every ref by exact name, plus the resolved HEAD, which may be detached and reach commits no ref does."""
    refs = {"HEAD": git(repo, "rev-parse", "--verify", "HEAD").decode().strip()}
    for line in git(repo, "for-each-ref", "--format=%(objectname) %(refname)").split(b"\n"):
        if line:
            sha, _, name = line.partition(b" ")
            refs[strict(name, "a ref name")] = sha.decode()
    return refs


def reachable_kinds(repo: Path, ids: list[str]) -> dict[str, str]:
    """Every object reachable from exactly these ids (commits, trees, blobs and tags) and its type."""
    listed = git(repo, "rev-list", "--objects", "--no-object-names", "--stdin", stdin="".join(f"{i}\n" for i in ids).encode())
    shas = sorted(set(listed.decode().split()) | set(ids))
    checked = git(repo, "cat-file", "--batch-check", stdin="".join(f"{sha}\n" for sha in shas).encode())
    kinds = {}
    for line in checked.decode().splitlines():
        parts = line.split()
        if len(parts) != 3:
            raise Fatal(f"cannot read object {parts[0][:12] if parts else '?'}")
        kinds[parts[0]] = parts[1]
    if len(kinds) != len(shas):
        raise Fatal("cannot classify every reachable object")
    return kinds


def peel(sha: str, kinds: dict[str, str], tags: dict[str, bytes]) -> str:
    while kinds.get(sha) == "tag":
        head = strict(tags[sha].split(b"\n", 1)[0], f"tag {sha[:12]}")
        if not head.startswith("object "):
            raise Fatal(f"malformed tag {sha[:12]}")
        sha = head[7:].strip()
    if sha not in kinds:
        raise Fatal(f"tag target {sha[:12]} is not reachable")
    return sha


def tree_paths(
    repo: Path, commits: list[str], refs: dict[str, str], kinds: dict[str, str], tags: dict[str, bytes]
) -> tuple[dict[str, set[str]], set[str]]:
    """Blob -> labels and every path prefix. A blob reachable only through a tag has no path: it is labelled by the ref."""
    blobs: dict[str, set[str]] = {}
    names: set[str] = set()
    roots = set(commits)
    for ref, sha in refs.items():
        target = peel(sha, kinds, tags)
        if kinds[target] == "blob":
            blobs.setdefault(target, set()).add(ref)
        elif kinds[target] == "tree":
            roots.add(target)
    for root in sorted(roots):
        for kind, sha, path in list_tree(repo, root):
            names.update(path_prefixes(path))
            if kind == "blob":
                blobs.setdefault(sha, set()).add(path)
    return blobs, names


def scan_history(repo: Path, term_re: re.Pattern[str]) -> tuple[list[Finding], list[str], dict[str, str]]:
    refs = snapshot_refs(repo)
    kinds = reachable_kinds(repo, sorted(set(refs.values()))) if refs else {}
    commits = sorted(sha for sha, kind in kinds.items() if kind == "commit")
    if not commits:
        raise Fatal("no commits reachable from any ref")
    found = [f for name in refs for f in scan_lines(name, [name], term_re, first=0)]
    objects = read_objects(repo, sorted(sha for sha, kind in kinds.items() if kind in ("commit", "tag", "tree")))
    for sha, kind, data in objects:
        if kind != "tree":
            found += scan_message_object(sha, data, term_re)
    tags = {sha: data for sha, kind, data in objects if kind == "tag"}
    blobs, names = tree_paths(repo, commits, refs, kinds, tags)
    for name in names:
        found += scan_lines(name, [name], term_re, first=0, after=len(name.rpartition("/")[0]))
    for sha, _kind, data in read_objects(repo, sorted(sha for sha, kind in kinds.items() if kind == "blob")):
        for hit in scan_blob(data, term_re):
            found += [hit._replace(label=label) for label in blobs.get(sha, {f"object {sha[:12]}"})]
    return found, commits, refs


def history_findings(repo: Path, commits: list[str], refs: dict[str, str], root: str, tree: str) -> list[Finding]:
    """Exactly one commit with no parent, the expected root and tree, HEAD on main, and only refs/heads/main."""
    problems = []
    names = [name for name in refs if name != "HEAD"]
    if len(commits) != 1:
        problems.append(f"{len(commits)} commits reachable, expected 1")
    if git(repo, "rev-parse", "--symbolic-full-name", "HEAD").strip() != b"refs/heads/main":
        problems.append("HEAD is not a symbolic ref to refs/heads/main")
    if names != ["refs/heads/main"]:
        problems.append(f"{len(names)} refs, expected only refs/heads/main")
    if refs.get("refs/heads/main") != root:
        problems.append("refs/heads/main is not the expected root")
    else:
        head = strict(read_objects(repo, [root])[0][2], "the root commit").partition("\n\n")[0]
        found = TREE.match(head)
        if found is None or found.group(1) != tree:
            problems.append("the root commit's tree is not the expected tree")
        if any(line.startswith("parent ") for line in head.split("\n")):
            problems.append("the root commit has a parent")
    return [Finding("history", "repo", 0, problem, sha256(problem)) for problem in problems]


def load_terms(path: Path, repo: Path) -> list[str]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise Fatal("terms file unreadable") from error
    terms = [line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    if not terms:
        raise Fatal("terms file has no terms")
    if path.resolve().is_relative_to(repo.resolve()):
        raise Fatal("terms file must live outside the repo")
    return terms


def load_allowlist(path: Path) -> set[tuple[str, str, str]]:
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as error:
        raise Fatal("allowlist unreadable") from error
    if not isinstance(entries, list):
        raise Fatal("allowlist must be a JSON list")
    allowed = set()
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict) or set(entry) != ALLOW_KEYS or not all(isinstance(v, str) for v in entry.values()):
            raise Fatal(f"allowlist entry {index} must have exactly string keys path, rule, sha256, reason")
        if not entry["reason"].strip():
            raise Fatal(f"allowlist entry {index} has no reason")
        allowed.add((entry["path"], entry["rule"], entry["sha256"]))
    return allowed


class FixedErrorParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        """argparse's own messages can echo argv, so they are never printed."""
        print("error: invalid arguments", file=sys.stderr)
        sys.exit(2)


def usage_error(message: str) -> NoReturn:
    """The gate's own validation text is static, so it is safe to print."""
    print(f"error: {message}", file=sys.stderr)
    sys.exit(2)


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = FixedErrorParser(prog="publish_gate.py", description=__doc__.splitlines()[0])
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--terms", required=True, type=Path)
    parser.add_argument("--allow", required=True, type=Path)
    parser.add_argument("--expect-root")
    parser.add_argument("--expect-tree")
    args = parser.parse_args(argv)
    if (args.expect_root is None) != (args.expect_tree is None):
        usage_error("--expect-root and --expect-tree go together")
    for flag, value in (("--expect-root", args.expect_root), ("--expect-tree", args.expect_tree)):
        if value is not None and not HEX40.fullmatch(value):
            usage_error(f"{flag} must be 40 hex characters")
    return args


def run(args: argparse.Namespace) -> int:
    repo = args.repo
    if not ((repo / ".git").exists() or ((repo / "HEAD").is_file() and (repo / "objects").is_dir())):
        raise Fatal("cannot open repository")
    if git(repo, "rev-parse", "--is-shallow-repository").strip() == b"true" or (
        Path(git(repo, "rev-parse", "--absolute-git-dir").decode().strip()) / "shallow"
    ).exists():
        raise Fatal("repository is shallow: its history is incomplete")
    if (repo / git(repo, "rev-parse", "--git-path", "info/grafts").decode().strip()).exists():
        raise Fatal("repository has a grafts file: its history is rewritten")
    terms = load_terms(args.terms, repo)
    allowed = load_allowlist(args.allow)
    term_re = re.compile("|".join(re.escape(t) for t in sorted(terms, key=len, reverse=True)), re.I)
    found, commits, refs = scan_history(repo, term_re)
    if args.expect_root:
        found += history_findings(repo, commits, refs, args.expect_root.lower(), args.expect_tree.lower())
    if snapshot_refs(repo) != refs:
        raise Fatal("refs changed during the scan")
    kept = sorted({f for f in found if f.rule == "history" or (f.label, f.rule, f.digest) not in allowed})
    for f in kept:
        label = re.sub(r"[\x00-\x1f\x7f]", "?", f.label)
        print(f"{f.rule}\t{redact(label, term_re)}:{f.line}\t{redact(f.excerpt, term_re)}")
    counts = ", ".join(f"{rule}={n}" for rule, n in sorted(Counter(f.rule for f in kept).items()))
    print(f"publish_gate: {len(kept)} findings{' (' + counts + ')' if counts else ''} over {len(commits)} commits")
    return 1 if kept else 0


def main(argv: list[str]) -> int:
    try:
        return run(parse_args(argv))
    except Fatal as error:
        print(f"error: {error}", file=sys.stderr)
        return 2


def die_on_crash(kind: type[BaseException], _value: BaseException, _tb: object) -> None:
    """An unexpected crash must exit 2, never 1 (findings) and never 0."""
    print(f"error: internal failure {kind.__name__}", file=sys.stderr)
    sys.stderr.flush()
    os._exit(2)


if __name__ == "__main__":
    sys.excepthook = die_on_crash
    sys.exit(main(sys.argv[1:]))
