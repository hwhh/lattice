"""Prove the checkout's tree passes the publication gate as a one-commit snapshot, through the real gate CLI.

The snapshot is built from HEAD's tree only (`git archive`), so it works in CI where the checkout is shallow and holds no
credentials. Its tree id must equal the one read from the checkout's objects, so `export-ignore` cannot drop a file unseen. A second snapshot with a ticket id added must fail with rule `ticket`, so a passing run is not vacuous.
"""

import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from http_oracle import OracleFailure, require

ROOT = Path(__file__).resolve().parents[2]
GATE = ROOT / "scripts/publish_gate.py"
ALLOW = ROOT / "tests/reference/publish_gate_allowlist.json"
NOREPLY = "publish-proof@users.noreply.github.com"


def git_env(home):
    """Only what git needs, never the caller's environment (GIT_INDEX_FILE, GIT_DIR, config overrides)."""
    return {
        "PATH": os.environ["PATH"], "LC_ALL": "C", "HOME": str(home), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0", "GIT_AUTHOR_NAME": "proof", "GIT_AUTHOR_EMAIL": NOREPLY, "GIT_COMMITTER_NAME": "proof", "GIT_COMMITTER_EMAIL": NOREPLY,
    }


def run(args, cwd, home, stdin=None):
    """Every git call ignores replacement refs, so the proof reads the objects HEAD records."""
    command = [args[0], "--no-replace-objects", *args[1:]] if args[0] == "git" else args
    done = subprocess.run(command, cwd=cwd, input=stdin, capture_output=True, check=False, env=git_env(home), timeout=300)
    require(done.returncode == 0, f"{args[0]} {args[1]} failed ({done.returncode}): {done.stderr.decode()[:300]}")
    return done.stdout.decode().strip() if stdin is None else done.stdout


def expected_tree(base, source):
    """The tree HEAD records, read from the checkout's objects, so no attribute can drop a file from it."""
    return run(["git", "-C", str(source), "rev-parse", "HEAD^{tree}"], base, base)


def snapshot(base, name, extra=None, source=ROOT):
    """A one-commit repo on main holding `source` HEAD's tree, plus any `extra` files; returns (repo, commit, tree)."""
    repo = base / name
    repo.mkdir()
    archive = run(["git", "-C", str(source), "archive", "--format=tar", "HEAD"], base, base, stdin=b"")
    run(["tar", "-x", "-C", str(repo)], base, base, stdin=archive)
    for path, content in (extra or {}).items():
        (repo / path).write_text(content)
    run(["git", "init", "-q", "-b", "main"], repo, base)
    run(["git", "add", "-A", "-f"], repo, base)
    tree = run(["git", "write-tree"], repo, base)
    commit = run(["git", "commit-tree", tree, "-m", "snapshot"], repo, base)
    run(["git", "update-ref", "refs/heads/main", commit], repo, base)
    return repo, commit, tree


def clean_snapshot(base, name, source=ROOT):
    """The snapshot of `source` with nothing added; its tree must be exactly the expected one, so `export-ignore` cannot drop a file unseen."""
    repo, commit, tree = snapshot(base, name, source=source)
    wanted = expected_tree(base, source)
    require(tree == wanted, f"the snapshot's tree {tree} differs from the checkout's expected tree {wanted}: a file was dropped or rewritten")
    return repo, commit, tree


def gate(base, repo, commit, tree):
    terms = base / "terms.txt"
    terms.write_text("zq-" + "unused\n")  # built at runtime so no file holds the term
    return subprocess.run(
        [sys.executable, "-I", str(GATE), "--repo", str(repo), "--terms", str(terms), "--allow", str(ALLOW),
         "--expect-root", commit, "--expect-tree", tree],
        capture_output=True, text=True, check=False, env=git_env(base), timeout=300,
    )


def prove_caller_index_untouched(base):
    """A caller's GIT_INDEX_FILE never reaches the proof's git calls."""
    sentinel = base / "caller.index"
    sentinel.write_bytes(b"caller's index\n")
    os.environ["GIT_INDEX_FILE"] = str(sentinel)
    try:
        clean_snapshot(base, "caller-env")
    finally:
        del os.environ["GIT_INDEX_FILE"]
    require(sentinel.read_bytes() == b"caller's index\n", "the proof overwrote the caller's GIT_INDEX_FILE")


def prove_dropped_file_is_caught(base):
    """A tracked file with `export-ignore` is left out of `git archive`; the tree check must refuse that snapshot."""
    ticket = "HEN" + "-1"  # built at runtime so this file holds no literal ticket id
    scratch = base / "scratch-source"
    scratch.mkdir()
    (scratch / "hidden.md").write_text(f"see {ticket}\n")
    (scratch / ".gitattributes").write_text("hidden.md export-ignore\n")
    run(["git", "init", "-q", "-b", "main"], scratch, base)
    run(["git", "add", "-A"], scratch, base)
    run(["git", "commit", "-q", "-m", "scratch"], scratch, base)
    try:
        clean_snapshot(base, "dropped", source=scratch)
    except OracleFailure as failure:
        require("differs from the checkout's expected tree" in str(failure), f"the snapshot failed for another reason: {failure}")
        return
    raise OracleFailure("a file hidden by export-ignore went unnoticed")


def prove_replace_ref_is_ignored(base):
    """A `refs/replace/<HEAD>` pointing at a clean commit must not change the tree the proof checks."""
    ticket = "HEN" + "-1"
    scratch = base / "scratch-replaced"
    scratch.mkdir()
    (scratch / "note.md").write_text(f"see {ticket}\n")
    run(["git", "init", "-q", "-b", "main"], scratch, base)
    run(["git", "add", "-A"], scratch, base)
    run(["git", "commit", "-q", "-m", "scratch"], scratch, base)
    head = run(["git", "rev-parse", "HEAD"], scratch, base)
    clean = run(["git", "commit-tree", run(["git", "hash-object", "-t", "tree", "-w", "--stdin"], scratch, base, stdin=b"").decode().strip(), "-m", "clean"], scratch, base)
    run(["git", "replace", head, clean], scratch, base)
    done = gate(base, *clean_snapshot(base, "replaced", source=scratch))
    require(done.returncode == 1 and any(line.startswith("ticket\tnote.md:1") for line in done.stdout.splitlines()),
            f"a replacement ref hid the ticket from the proof: {done.returncode} {done.stdout}{done.stderr}")


def main():
    with TemporaryDirectory() as tmp:
        base = Path(tmp)
        prove_caller_index_untouched(base)
        prove_dropped_file_is_caught(base)
        prove_replace_ref_is_ignored(base)
        done = gate(base, *clean_snapshot(base, "clean"))
        require(done.returncode == 0, f"the HEAD tree must pass the publication gate:\n{done.stdout}{done.stderr}")
        ticket = "HEN" + "-1"
        done = gate(base, *snapshot(base, "dirty", {"added-note.md": f"see {ticket}\n"}))
        require(done.returncode == 1, f"a ticket id must fail the gate with exit 1, got {done.returncode}: {done.stdout}{done.stderr}")
        require(any(line.startswith("ticket\tadded-note.md:1") for line in done.stdout.splitlines()), f"expected a ticket finding: {done.stdout}")
    print("publish tree proof passed")


if __name__ == "__main__":
    main()
