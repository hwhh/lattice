"""Prove the publication gate fails closed on real git fixture repos, through its real CLI.

Every case builds a scratch repository with `git init`, runs `python3 -I scripts/publish_gate.py` as a subprocess and
checks the exit code and that no private term or token ever appears in full in its output.
"""

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import zlib

from http_oracle import require

GATE = Path(__file__).resolve().parents[2] / "scripts/publish_gate.py"
NOREPLY = "dev@users.noreply.github.com"
TERMS = ["zq-private-host", "zq-secret-name"]
TOKEN = "gh" + "p_" + "A" * 36  # synthesized so this file holds no literal token
GIT_ENV = {
    **os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_TERMINAL_PROMPT": "0",
}
APP_TOKEN = "gh" + "s_1234567_" + ".".join(("eyJhbGciOi", "eyJpc3MiOi", "s-i_g" * 60))
SECRETS = [*TERMS, TOKEN, APP_TOKEN]


def git(repo, *args, env=None):
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=False, env={**GIT_ENV, **(env or {})})
    require(done.returncode == 0, f"git {args[0]} failed: {done.stderr}")
    return done.stdout.strip()


def commit(repo, files, message="init", author=NOREPLY, committer=NOREPLY):
    for name, content in files.items():
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content if isinstance(content, bytes) else content.encode())
    git(repo, "add", "-A")
    env = {
        "GIT_AUTHOR_NAME": "Dev", "GIT_AUTHOR_EMAIL": author, "GIT_COMMITTER_NAME": "Dev", "GIT_COMMITTER_EMAIL": committer,
    }
    git(repo, "commit", "-q", "--allow-empty", "-m", message, env=env)


def fixture(root, name, files, **kwargs):
    repo = root / name
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    commit(repo, files, **kwargs)
    return repo


def gate(root, repo, *extra, terms="\n".join(["# private", "", *TERMS]), allow="[]", env=None, secrets=(), where="."):
    (root / where).mkdir(exist_ok=True)
    terms_file, allow_file = root / where / "terms.txt", root / "allow.json"
    if terms is not None:
        terms_file.write_text(terms)
    elif terms_file.exists():
        terms_file.unlink()
    allow_file.write_text(allow)
    done = subprocess.run(
        [sys.executable, "-I", str(GATE), "--repo", str(repo), "--terms", str(terms_file), "--allow", str(allow_file), *extra],
        capture_output=True, text=True, check=False, env={**GIT_ENV, **(env or {})}, timeout=120,
    )
    leaked = [s for s in (*SECRETS, *secrets) if s.lower() in (done.stdout + done.stderr).lower()]
    require(not leaked, f"gate printed a private value in full ({len(leaked)} of them) for {repo.name}")
    return done


def finding(done, rule, path_part):
    return any(line.startswith(f"{rule}\t") and path_part in line.split("\t")[1] for line in done.stdout.splitlines())


def check_clean(root):
    repo = fixture(root, "clean", {"README.md": "Hello, see /Users/<you>/ and $HOME and a@example.com.\n"},
                   message="Add readme\n\nCo-Authored-By: Claude <noreply@anthropic.com>")
    done = gate(root, repo)
    require(done.returncode == 0, f"clean fixture must pass: {done.stdout}{done.stderr}")


def check_findings(root):
    cases = [
        ("email", {"notes.txt": "mail alice@gmail.com\n"}, {}, "email", "notes.txt:1"),
        ("author", {"a.txt": "ok\n"}, {"author": "alice@gmail.com"}, "identity", ""),
        ("committer", {"a.txt": "ok\n"}, {"committer": "alice@gmail.com"}, "identity", ""),
        ("message-term", {"a.txt": "ok\n"}, {"message": "deploy to zq-private-host"}, "term", ""),
        ("linear", {"a.md": "see https://linear.app/team/issue/X\n"}, {}, "linear", "a.md:1"),
        ("ticket", {"a.md": "fixes HEN-12\n"}, {}, "ticket", "a.md:1"),
        ("self-hosted", {"ci.yml": "jobs:\n  b:\n    runs-on: [self-hosted]\n"}, {}, "self-hosted", "ci.yml:3"),
        ("ip", {"a.cfg": "host=10.1.2.3\n"}, {}, "private-ip", "a.cfg:1"),
        ("home", {"a.sh": "cd /Users/alice/x\n"}, {}, "home-path", "a.sh:1"),
        ("token", {"a.env": f"T={TOKEN}\n"}, {}, "token", "a.env:1"),
        ("App token", {"a.env": f"T={APP_TOKEN}\n"}, {}, "token", "a.env:1"),
        ("term-content", {"a.txt": "x\nuse zq-private-host here\n"}, {}, "term", "a.txt:2"),
        ("term-filename", {"zq-private-host.txt": "x\n"}, {}, "term", "[term].txt"),
        ("term-dirname", {"zq-secret-name/a.txt": "x\n"}, {}, "term", "[term]:0"),
        ("term-empty-file", {"zq-private-host.md": ""}, {}, "term", "[term].md"),
    ]
    for name, files, kwargs, rule, path_part in cases:
        repo = fixture(root, name, files, **kwargs)
        done = gate(root, repo)
        require(done.returncode == 1, f"{name} must exit 1, got {done.returncode}: {done.stdout}{done.stderr}")
        require(finding(done, rule, path_part), f"{name} must report rule {rule} at {path_part!r}: {done.stdout}")


def check_exit_two(root):
    repo = fixture(root, "ok", {"a.txt": "fine\n"})
    cases = {
        "missing terms": (repo, {"terms": None}),
        "empty terms": (repo, {"terms": "# only a comment\n\n"}),
        "nonexistent repo": (root / "nope", {}),
        "malformed allowlist": (repo, {"allow": "[{"}),
        "allowlist not a list": (repo, {"allow": "{}"}),
        "allowlist without reason": (repo, {"allow": json.dumps([{"path": "a", "rule": "email", "sha256": "0", "reason": " "}])}),
        "allowlist missing key": (repo, {"allow": json.dumps([{"path": "a", "rule": "email", "sha256": "0"}])}),
    }
    for name, (target, options) in cases.items():
        done = gate(root, target, **options)
        require(done.returncode == 2, f"{name} must exit 2, got {done.returncode}: {done.stdout}{done.stderr}")
    named = gate(root, repo, allow=json.dumps([{"path": "a", "rule": "email", "sha256": "0", "reason": ""}]))
    require("entry 0" in named.stderr, f"the bad allowlist entry must be named: {named.stderr}")

    corrupt = fixture(root, "corrupt", {"a.txt": "fine\n"})
    blob = git(corrupt, "rev-parse", "HEAD:a.txt")
    loose = corrupt / ".git/objects" / blob[:2] / blob[2:]
    loose.chmod(0o644)
    loose.write_bytes(b"not a zlib stream")
    done = gate(root, corrupt)
    require(done.returncode == 2, f"a corrupt object must exit 2, got {done.returncode}: {done.stdout}{done.stderr}")


def check_allowlist(root):
    blob = bytes(range(256))
    repo = fixture(root, "binary", {"b.bin": blob})
    done = gate(root, repo)
    require(done.returncode == 1 and finding(done, "binary", "b.bin"), f"a binary blob is a finding: {done.stdout}")
    entry = {"path": "b.bin", "rule": "binary", "sha256": hashlib.sha256(blob).hexdigest(), "reason": "fixture image"}
    allow = json.dumps([entry])
    done = gate(root, repo, allow=allow)
    require(done.returncode == 0, f"its exact digest must clear it: {done.stdout}{done.stderr}")
    commit(repo, {"b.bin": blob + b"\x00more"}, message="change blob")
    done = gate(root, repo, allow=allow)
    require(done.returncode == 1 and finding(done, "binary", "b.bin"), f"a changed binary blob is a finding again (binary and oversized findings are bound to the blob digest): {done.stdout}")

    big = fixture(root, "big", {"big.txt": "a" * (1 << 20) + "b"})
    done = gate(root, big)
    require(finding(done, "oversized", "big.txt"), f"an oversized blob is a finding: {done.stdout}")

    line = "mail alice@gmail.com"
    text = fixture(root, "text", {"n.txt": line + "\n"})
    entry = {"path": "n.txt", "rule": "email", "sha256": hashlib.sha256(line.encode()).hexdigest(), "reason": "fixture"}
    done = gate(root, text, allow=json.dumps([entry]))
    require(done.returncode == 0, f"a text finding is bound to its line digest, not the blob: {done.stdout}{done.stderr}")
    done = gate(root, text, allow=json.dumps([{**entry, "rule": "ticket"}]))
    require(done.returncode == 1, "an allowlist entry for another rule must not clear it")


def check_expect(root):
    repo = fixture(root, "single", {"a.txt": "fine\n"})
    sha, tree = git(repo, "rev-parse", "HEAD"), git(repo, "rev-parse", "HEAD^{tree}")
    expect = ("--expect-root", sha, "--expect-tree", tree)
    done = gate(root, repo, *expect)
    require(done.returncode == 0, f"a one-commit main repo must pass: {done.stdout}{done.stderr}")

    done = gate(root, repo, "--expect-root", sha, "--expect-tree", "0" * 40)
    require(done.returncode == 1 and finding(done, "history", "repo"), f"a wrong tree must fail: {done.stdout}")

    git(repo, "tag", "v1")
    done = gate(root, repo, *expect)
    require(done.returncode == 1 and "refs, expected only" in done.stdout, f"an extra tag must fail: {done.stdout}")
    git(repo, "tag", "-d", "v1")

    git(repo, "branch", "other")
    done = gate(root, repo, *expect)
    require(done.returncode == 1 and finding(done, "history", "repo"), f"a second branch must fail: {done.stdout}")
    git(repo, "branch", "-D", "other")

    commit(repo, {"b.txt": "more\n"}, message="second")
    done = gate(root, repo, *expect)
    require(done.returncode == 1 and "2 commits reachable" in done.stdout, f"a two-commit history must fail: {done.stdout}")

    for args, cause in (
        (("--expect-root", "abc", "--expect-tree", tree), "--expect-root must be 40 hex characters"),
        (("--expect-root", sha, "--expect-tree", "xyz"), "--expect-tree must be 40 hex characters"),
        (("--expect-root", sha), "--expect-root and --expect-tree go together"),
    ):
        done = gate(root, repo, *args)
        require(done.returncode == 2 and f"error: {cause}" in done.stderr, f"{args} must exit 2 naming {cause!r}: {done.returncode} {done.stderr}")


def check_unreachable_objects(root):
    """Objects reachable only through a tag, never through a commit tree, are still scanned."""
    repo = fixture(root, "tagblob", {"a.txt": "fine\n"})
    blob = subprocess.run(["git", "-C", str(repo), "hash-object", "-w", "--stdin"], input="use zq-secret-name here\n",
                          capture_output=True, text=True, check=True, env=GIT_ENV).stdout.strip()
    git(repo, "tag", "private-blob", blob)
    done = gate(root, repo)
    require(done.returncode == 1 and finding(done, "term", "refs/tags/private-blob"),
            f"a lightweight tag at a private blob must be scanned: {done.stdout}{done.stderr}")


def check_nested_tag(root):
    nested = fixture(root, "nested", {"a.txt": "fine\n"})
    env = {"GIT_COMMITTER_NAME": "Dev", "GIT_COMMITTER_EMAIL": NOREPLY}
    git(nested, "tag", "-a", "inner", "-m", "deploy to zq-private-host", env=env)
    git(nested, "tag", "-a", "outer", "-m", "clean", "inner", env=env)
    git(nested, "tag", "-d", "inner")
    done = gate(root, nested)
    require(done.returncode == 1 and finding(done, "term", ""), f"a nested annotated tag must be scanned: {done.stdout}{done.stderr}")


def check_shallow(root):
    origin = fixture(root, "origin", {"a.txt": "fine\n"})
    commit(origin, {"b.txt": "more\n"}, message="second")
    shallow = root / "shallow"
    subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{origin}", str(shallow)], check=True, env=GIT_ENV)
    done = gate(root, shallow)
    require(done.returncode == 2, f"a shallow clone must exit 2, got {done.returncode}: {done.stdout}{done.stderr}")


def check_root_parent(root):
    # No realistic fixture has a missing parent: rev-list refuses it first. Hand-build the commit and call the check.
    repo = fixture(root, "orphan", {"a.txt": "fine\n"})
    tree = git(repo, "rev-parse", "HEAD^{tree}")
    body = f"tree {tree}\nparent {'1' * 40}\nauthor Dev <{NOREPLY}> 1 +0000\ncommitter Dev <{NOREPLY}> 1 +0000\n\nx\n"
    sha = subprocess.run(["git", "-C", str(repo), "hash-object", "-t", "commit", "-w", "--literally", "--stdin"], input=body,
                         capture_output=True, text=True, check=True, env=GIT_ENV).stdout.strip()
    spec = importlib.util.spec_from_file_location("publish_gate_under_test", GATE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    problems = module.history_findings(repo, [sha], {"refs/heads/main": sha}, sha, tree)
    require(any("parent" in p.excerpt for p in problems), f"a root commit with a parent header must be a history finding: {problems}")


def check_label_redaction(root):
    secrets = ["alice.private@gmail.com", "zqalice", "gmail.com", "10.1.2.3", "HEN-77", "linear.app/zq-x"]
    repo = fixture(root, "labels", {"alice.private@gmail.com.txt": "x\n", "zq-secret-name@gmail.com.txt": "x\n",
                                    "10.1.2.3.txt": "x\n", "HEN-77/f.txt": "x\n"})
    git(repo, "branch", "zq-private-host-branch")
    git(repo, "branch", "home/zqalice/HEN-12")
    git(repo, "branch", "linear.app/zq-x")
    done = gate(root, repo, secrets=secrets)
    require(done.returncode == 1 and finding(done, "email", "al…"), f"the email path is still reported: {done.stdout}")
    require(finding(done, "term", "[term]"), f"the branch term is still reported: {done.stdout}")
    require(finding(done, "ticket", "refs/heads/home"), f"the home-user ref is still reported: {done.stdout}")
    require(finding(done, "private-ip", "10…"), f"the ip path is still reported: {done.stdout}")
    require(finding(done, "ticket", "HE…"), f"the ticket directory is still reported: {done.stdout}")
    require(finding(done, "linear", "refs/heads/li…"), f"the linear branch is still reported: {done.stdout}")


def check_git_env(root):
    dirty = fixture(root, "dirty", {"a.txt": "use zq-private-host\n"})
    clean = fixture(root, "cleanrepo", {"a.txt": "fine\n"})
    done = gate(root, clean, env={"GIT_DIR": str(dirty / ".git")})
    require(done.returncode == 0, f"GIT_DIR must not redirect the scan to another repo: {done.stdout}{done.stderr}")


def check_path_spanning_terms(root):
    repo = fixture(root, "span", {"zq-org/zq-repo/readme": "x\n"})
    done = gate(root, repo, terms="zq-org/zq-repo")
    hits = [line for line in done.stdout.splitlines() if line.startswith("term\t")]
    require(done.returncode == 1 and len(hits) == 1, f"a term spanning path components is one finding: {done.stdout}")


def check_self_hosted_forms(root):
    forms = {
        "key": "ci_runs_on: self-hosted\n",
        "dquote": "jobs:\n  b:\n    runs-on:\n      - \"self-hosted\"\n",
        "squote": "runs-on:\n  - 'self-hosted'\n",
        "inline": "labels: [self-hosted, linux]\n",
    }
    for name, text in forms.items():
        repo = fixture(root, f"sh-{name}", {"ci.yml": text})
        done = gate(root, repo)
        require(done.returncode == 1 and finding(done, "self-hosted", "ci.yml"), f"self-hosted form {name} must be flagged: {done.stdout}")


def check_history_not_allowlistable(root):
    repo = fixture(root, "hist", {"a.txt": "fine\n"})
    sha = git(repo, "rev-parse", "HEAD")
    problem = "the root commit's tree is not the expected tree"
    entry = {"path": "repo", "rule": "history", "sha256": hashlib.sha256(problem.encode()).hexdigest(), "reason": "attempt"}
    done = gate(root, repo, "--expect-root", sha, "--expect-tree", "0" * 40, allow=json.dumps([entry]))
    require(done.returncode == 1 and finding(done, "history", "repo"), f"a history finding must not be allowlistable: {done.stdout}")


IDENT = f"Dev <{NOREPLY}> 1 +0000"


def put(repo, kind, body):
    done = subprocess.run(["git", "-C", str(repo), "hash-object", "-t", kind, "-w", "--literally", "--stdin"], input=body,
                          capture_output=True, check=True, env=GIT_ENV)
    return done.stdout.decode().strip()


def exits_two(root, repo, name, *extra):
    done = gate(root, repo, *extra)
    require(done.returncode == 2, f"{name} must exit 2, got {done.returncode}: {done.stdout}{done.stderr}")
    return done


def check_grafts(root):
    repo = fixture(root, "grafts", {"a.txt": "fine\n"})
    commit(repo, {"b.txt": "more\n"}, message="second")
    (repo / ".git/info").mkdir(exist_ok=True)
    (repo / ".git/info/grafts").write_text(git(repo, "rev-parse", "HEAD") + "\n")
    exits_two(root, repo, "a repo with a grafts file")


def check_header_text(root):
    repo = fixture(root, "tagname", {"a.txt": "fine\n"})
    head = git(repo, "rev-parse", "HEAD")
    tag = put(repo, "tag", f"object {head}\ntype commit\ntag zq-private-host\ntagger {IDENT}\n\nclean\n".encode())
    git(repo, "update-ref", "refs/tags/clean", tag)
    done = gate(root, repo)
    require(done.returncode == 1 and finding(done, "term", ""), f"a term in a tag's `tag` header must be found: {done.stdout}{done.stderr}")

    repo = fixture(root, "mergetag", {"a.txt": "fine\n"})
    head, tree = git(repo, "rev-parse", "HEAD"), git(repo, "rev-parse", "HEAD^{tree}")
    body = (f"tree {tree}\nparent {head}\nauthor {IDENT}\ncommitter {IDENT}\nmergetag object {head}\n type commit\n"
            f" tag zq-private-host\n tagger {IDENT}\n \n clean\n\nmsg\n")
    git(repo, "update-ref", "refs/heads/main", put(repo, "commit", body.encode()))
    done = gate(root, repo)
    require(done.returncode == 1 and finding(done, "term", ""), f"a term in a mergetag block must be found: {done.stdout}{done.stderr}")

    repo = fixture(root, "mergetag-id", {"a.txt": "fine\n"})
    head, tree = git(repo, "rev-parse", "HEAD"), git(repo, "rev-parse", "HEAD^{tree}")
    body = (f"tree {tree}\nparent {head}\nauthor {IDENT}\ncommitter {IDENT}\nmergetag object {head}\n type commit\n"
            f" tag clean\n tagger Ops <ops@buildbox> 1 +0000\n \n clean\n\nmsg\n")
    git(repo, "update-ref", "refs/heads/main", put(repo, "commit", body.encode()))
    done = gate(root, repo, secrets=["ops@buildbox"])
    require(done.returncode == 1 and finding(done, "identity", ""), f"a mergetag tagger identity must be checked: {done.stdout}{done.stderr}")


def check_ref_bytes(root):
    repo = fixture(root, "refbytes", {"a.txt": "fine\n"})
    head = git(repo, "rev-parse", "HEAD")
    (repo / ".git/packed-refs").write_bytes(b"# pack-refs with: peeled fully-peeled \n" + head.encode() + b" refs/heads/b\xffd\n")
    exits_two(root, repo, "a non-UTF-8 ref name")


def check_detached_head(root):
    repo = fixture(root, "detached", {"a.txt": "fine\n"})
    sha, tree = git(repo, "rev-parse", "HEAD"), git(repo, "rev-parse", "HEAD^{tree}")
    git(repo, "checkout", "-q", "--detach")
    commit(repo, {"b.txt": "use zq-private-host\n"}, message="private")
    done = gate(root, repo)
    require(done.returncode == 1 and finding(done, "term", "b.txt"), f"a commit reachable only from a detached HEAD must be scanned: {done.stdout}{done.stderr}")
    done = gate(root, repo, "--expect-root", sha, "--expect-tree", tree)
    require(done.returncode == 1 and finding(done, "history", "repo"), f"a detached HEAD must fail --expect-root: {done.stdout}{done.stderr}")


def check_path_bytes(root):
    repo = fixture(root, "badpath", {"a.txt": "fine\n"})
    blob = git(repo, "rev-parse", "HEAD:a.txt")
    index = f"100644 blob {blob}\ta.txt\n100644 blob {blob}\tb\xe9.txt\n".encode("latin-1")
    subprocess.run(["git", "-C", str(repo), "update-index", "--index-info"], input=index, check=True, env=GIT_ENV)
    tree = git(repo, "write-tree")
    head = git(repo, "rev-parse", "HEAD")
    new = put(repo, "commit", f"tree {tree}\nparent {head}\nauthor {IDENT}\ncommitter {IDENT}\n\nx\n".encode())
    git(repo, "update-ref", "refs/heads/main", new)
    exits_two(root, repo, "a non-UTF-8 path that shares a blob with a clean one")


def check_encodings(root):
    repo = fixture(root, "latin1", {"a.txt": "fine\n"})
    tree = git(repo, "rev-parse", "HEAD^{tree}")
    head = f"tree {tree}\nauthor {IDENT}\ncommitter {IDENT}\n"
    declared = put(repo, "commit", (head + "encoding ISO-8859-1\n\ncaf\xe9\n").encode("latin-1"))
    git(repo, "update-ref", "refs/heads/main", declared)
    exits_two(root, repo, "an ISO-8859-1 commit")
    undeclared = put(repo, "commit", (head + "\ncaf\xe9\n").encode("latin-1"))
    git(repo, "update-ref", "refs/heads/main", undeclared)
    exits_two(root, repo, "a non-UTF-8 commit with no encoding header")


def check_corrupt_tree(root):
    repo = fixture(root, "badtree", {"a.txt": "fine\n"})
    tree = git(repo, "rev-parse", "HEAD^{tree}")
    raw = subprocess.run(["git", "-C", str(repo), "cat-file", "tree", tree], capture_output=True, check=True, env=GIT_ENV).stdout
    forged = raw.replace(b"a.txt", b"b.txt")
    loose = repo / ".git/objects" / tree[:2] / tree[2:]
    loose.chmod(0o644)
    loose.write_bytes(zlib.compress(b"tree %d\0" % len(forged) + forged))
    exits_two(root, repo, "a tree whose bytes do not match its hash")


def check_error_text(root):
    secret = "zq-secret-dir"
    gone = gate(root, root / secret / "nope", secrets=[secret])
    require(gone.returncode == 2 and "cannot open repository" in gone.stderr, f"a missing repo is a fixed error: {gone.stderr}")
    repo = fixture(root, "ok", {"a.txt": "fine\n"})
    missing = gate(root, repo, terms=None, where=secret, secrets=[secret])
    require(missing.returncode == 2 and "terms file unreadable" in missing.stderr, f"a missing terms file is a fixed error: {missing.stderr}")


def check_email_speed(root):
    line = "a" * (512 * 1024)
    for name, text, code in (("plain", line, 0), ("tail", line + "@gmail.com", 1), ("brackets", "[" * (512 * 1024), 0)):
        repo = fixture(root, f"long-{name}", {"a.txt": text + "\n"})
        start = time.monotonic()
        done = gate(root, repo)
        elapsed = time.monotonic() - start
        require(elapsed < 2 and done.returncode == code, f"a 512 KiB line ({name}) must exit {code} in under 2s: {done.returncode} in {elapsed:.1f}s")
        require(code == 0 or finding(done, "email", "a.txt:1"), f"the trailing email must still be reported: {done.stdout}")


def check_short_term(root):
    repo = fixture(root, "shortterm", {"zj.txt": "has zj inside\n"}, message="about zj")
    done = gate(root, repo, terms="zj", secrets=["zj"])
    require(done.returncode == 1 and finding(done, "term", "[term].txt"), f"a 2-character term is replaced by [term]: {done.stdout}")


def check_web_merge_committer(root):
    """A merge made on GitHub's site has this one committer: only its identity and email findings are waived, and only there."""
    web = "GitHub <noreply@github.com>"
    cases = [("merged", IDENT, f"{web} 1 +0000", None, None), ("as-author", f"{web} 1 +0000", IDENT, None, "identity"),
             ("other-name", IDENT, "Dev <noreply@github.com> 1 +0000", None, "identity"),
             ("term-in-header", IDENT, f"{web} 1234567890 +0000", "1234567890", "term")]
    for name, author, committer, term, rule in cases:
        repo = fixture(root, name, {"a.txt": "fine\n"})
        tree, head = git(repo, "rev-parse", "HEAD^{tree}"), git(repo, "rev-parse", "HEAD")
        new = put(repo, "commit", f"tree {tree}\nparent {head}\nauthor {author}\ncommitter {committer}\n\nx\n".encode())
        git(repo, "update-ref", "refs/heads/main", new)
        done = gate(root, repo, **({"terms": term, "secrets": [term]} if term else {}))
        require(done.returncode == (1 if rule else 0) and (rule is None or finding(done, rule, "")),
                f"web-merge committer case {name} must report {rule}: {done.stdout}{done.stderr}")
    done = gate(root, fixture(root, "in-text", {"a.txt": "mail noreply@github.com-ops\n"}))
    require(done.returncode == 1 and finding(done, "email", "a.txt:1"), f"the address in a file must stay a finding: {done.stdout}{done.stderr}")


def main():
    with TemporaryDirectory() as scratch:
        root = Path(scratch)
        for check in (check_clean, check_findings, check_exit_two, check_allowlist, check_expect,
                      check_unreachable_objects, check_nested_tag, check_shallow, check_root_parent, check_label_redaction, check_git_env,
                      check_path_spanning_terms, check_self_hosted_forms, check_history_not_allowlistable,
                      check_grafts, check_header_text, check_ref_bytes, check_detached_head, check_path_bytes, check_encodings, check_corrupt_tree,
                      check_error_text, check_email_speed, check_short_term, check_web_merge_committer):
            case = root / check.__name__
            case.mkdir()
            check(case)
    print("PASS publish gate: clean, 14 finding kinds, 7 exit-2 inputs, allowlist digests, history expectations, tag-only objects, shallow repos, label redaction, git env isolation, path-spanning terms, self-hosted forms, un-allowlistable history, grafts, header text, ref bytes, detached HEAD, strict path bytes, encodings, corrupt trees, fixed error text, linear email matching, short terms, the web-merge committer; no private value printed")


main()
