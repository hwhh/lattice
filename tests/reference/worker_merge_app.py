"""Prove GitHub App token minting, caching, refusal, refresh failure, concurrency and BLOCKED-PR merging from an installed wheel."""

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from http_oracle import require
from joserfc.jwk import RSAKey
from support.fake_app import FakeApp
from support.park import set_gh
from support.project_http import install_wheel
from support.worker_world import PROFILE, require_exit
from worker_build import branch_head
from worker_merge import APP, GREEN, case, ended, gh, merged

from lattice.cli import worker as cli_worker
from lattice.runner.app_token import GithubApp, ensure

SCRIPT = Path(__file__).resolve()
GATE_RULES = [{"type": "update", "ruleset_id": 2}, {"type": "non_fast_forward", "ruleset_id": 2}, {"type": "deletion", "ruleset_id": 2},
              {"type": "pull_request", "ruleset_id": 2,
               "parameters": {"required_approving_review_count": 0, "require_code_owner_review": False, "require_last_push_approval": False,
                              "required_review_thread_resolution": False, "dismiss_stale_reviews_on_push": False}},
              {"type": "required_status_checks", "ruleset_id": 1,
               "parameters": {"strict_required_status_checks_policy": False,
                              "required_status_checks": [{"context": PROFILE["gateCheck"], "integration_id": 15368}]}}]
BLOCKED = {"rules": GATE_RULES, "merge_states": ["BLOCKED"], "restricted": True}
OWNER_LOGIN = 'github.com:\n    user: "controller-bot"\n    oauth_token: "owner-made"\n'  # a login the owner made in the controller gh dir


def app_case(scratch, name, merge=BLOCKED, **app):
    world, root = case(scratch, name, merge=merge)
    return world, root, root.enable_app(**app)


def waits(root, world, name):
    """Run the worker until pr-ready has read the PR twice, then stop it: no merge call was made and no retry, so pr-ready waited."""
    printed = world.scratch / f"{name}.out"
    with printed.open("w") as out:
        worker = subprocess.Popen(root.command("worker", "--repo", "lattice"), cwd=world.scratch, env=root.env(), stdin=subprocess.DEVNULL, stdout=out)
    try:
        until = monotonic() + 90
        while gh(world).get("ready_runs", 0) < 2:
            require(monotonic() < until and worker.poll() is None, f"{name}: pr-ready did not wait")
            sleep(0.2)
    finally:
        worker.terminate()
        worker.wait(timeout=10)
    require("merges" not in gh(world) and "attempts" not in gh(world), f"{name}: a BLOCKED PR that pr-ready cannot clear reached a merge call")
    require("retry" not in printed.read_text(), f"{name}: pr-ready failed rather than waited: {printed.read_text()}")


def prove_app_merge(scratch):
    """As the App every PR reads BLOCKED (restrict-updates): the worker mints its token from app.pem, which the stand-in endpoint
    verifies against the matching public key, into a hosts.yml of its own at 0600 (the owner's login beside app.pem is left
    alone), and merges with `--admin` pinned to the head as the App; a token with 10 minutes left is minted again before the next
    call, and so is one whose hosts.yml changed or whose key did; a BLOCKED PR is not merged when its gate check is not green at
    the head, its base has a rule or a rule field pr-ready cannot prove met, no restrict-updates rule, classic protection, or a
    rules or branch read that fails."""
    world, root, app = app_case(scratch, "app-merged", expires_in=(600, 3600))
    owner = world.host / "controller-gh/hosts.yml"
    owner.write_text(OWNER_LOGIN)
    try:
        result = root.worker()
        require_exit(result, 0, "app-merged")
        require(result.stdout == ended(root, "done"), f"app-merged: the worker printed {result.stdout!r}")
        merged(world, root, branch_head(world), admin=True)
        state = gh(world)
        hosts = root.app_hosts
        require(len(app.requests) == 2 and all(request["ok"] for request in app.requests) and app.minted == ["ghs_fake_1", "ghs_fake_2"],
                f"app-merged: the endpoint saw {app.requests}: a token with 10 minutes left must be minted again, a fresh one not")
        require(state["merged_by"] == [[APP, "ghs_fake_2"]] and all(status["creator"] == {"login": APP} for status in state["statuses"]),
                f"app-merged: merged by {state['merged_by']}, statuses {state['statuses']}")
        require(hosts.stat().st_mode & 0o777 == 0o600 and APP in hosts.read_text() and "ghs_fake_2" in hosts.read_text(), "app-merged: hosts.yml is not the App's, at 0600")
        require(owner.read_text() == OWNER_LOGIN, "app-merged: minting replaced the owner's login in the controller gh dir")
        root.require_clean("app-merged")
        # The cached expiry holds only for the login and key it was minted for.
        hosts.write_text(hosts.read_text().replace("ghs_fake_2", "ghs_changed"))
        require_exit(root.worker(), 0, "app-relogged")
        require(app.minted[-1] == "ghs_fake_3" and "ghs_fake_3" in hosts.read_text(), f"app-relogged: a changed hosts.yml was kept: {app.requests}")
        (world.host / "controller-gh/app.pem").write_bytes(RSAKey.generate_key(2048).as_pem(private=True))
        result = root.worker()
        require(result.returncode == 2 and "HTTP 401" in result.stderr and not app.requests[-1]["ok"],
                f"app-rekeyed: a changed key did not mint again: {result.returncode} {result.stderr} {app.requests}")
    finally:
        app.close()
    pull_request = next(rule for rule in GATE_RULES if rule["type"] == "pull_request")
    last_push = {**pull_request, "parameters": {**pull_request["parameters"], "require_last_push_approval": True}}
    no_checks = {"type": "required_status_checks", "ruleset_id": 4, "parameters": {"strict_required_status_checks_policy": False, "required_status_checks": []}}
    squash_excluded = {**pull_request, "parameters": {**pull_request["parameters"], "allowed_merge_methods": ["merge"]}}
    squash_malformed = {**pull_request, "parameters": {**pull_request["parameters"], "allowed_merge_methods": ["squash", False]}}
    unpinned_false = {"type": "required_status_checks", "ruleset_id": 1, "parameters": {
        "strict_required_status_checks_policy": False, "required_status_checks": [{"context": PROFILE["gateCheck"], "integration_id": False}]}}
    gate_checks = next(rule for rule in GATE_RULES if rule["type"] == "required_status_checks")
    other_rules = [rule for rule in GATE_RULES if rule is not pull_request and rule is not gate_checks]
    # Each differs from the merged case by one fact: pr-ready reads the PR twice (so it waited, not parked) and nothing is merged.
    for name, knobs in (("app-unknown-rule", {"rules": [*GATE_RULES, {"type": "workflows", "ruleset_id": 3}]}),
                        ("app-last-push-approval", {"rules": [rule if rule is not pull_request else last_push for rule in GATE_RULES]}),
                        ("app-empty-check-list", {"rules": [*GATE_RULES, no_checks]}),
                        ("app-no-restrict-updates", {"rules": [rule for rule in GATE_RULES if rule["type"] != "update"]}),
                        ("app-merge-methods-exclude-squash", {"rules": [*other_rules, squash_excluded, gate_checks]}),
                        ("app-merge-methods-malformed", {"rules": [*other_rules, squash_malformed, gate_checks]}),
                        ("app-check-integration-false", {"rules": [*other_rules, pull_request, unpinned_false]}),
                        ("app-protected", {"protection": True}),
                        ("app-rules-read-fails", {"ready_rules_fail": True}),
                        ("app-branch-read-fails", {"branch_fail": True}),
                        ("app-check-missing", {"checks": [PROFILE["reviewerCheck"]]})):
        world, root, app = app_case(scratch, name, merge={**BLOCKED, "checks": GREEN})
        try:
            require(root.ticks(3)[-1] == f"advance {root.identifier} verify", f"{name}: verify did not finish")
            set_gh(world, **knobs)
            waits(root, world, name)
        finally:
            app.close()
        root.require_clean(name)
    print("PASS as the App, the worker mints its token from app.pem (the endpoint verified the RS256 signature) into its own hosts.yml "
          "at 0600, leaving the owner's login alone, re-mints a token with 10 minutes left, a changed hosts.yml or a changed key, and merges a "
          "BLOCKED PR with --admin pinned to the head as hwhh-lattice[bot], the evidence status made by it; a BLOCKED PR with an unknown "
          "rule, a last-push approval, an empty check list, no restrict-updates rule, classic protection, a failed rules or branch read or "
          "no green gate check waits unmerged")


def _pem(key, encryption=serialization.NoEncryption()):
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, encryption)


def prove_app_refused(scratch):
    """A key the worker cannot use is refused at start naming app.pem, with no claim and no call to GitHub for it."""
    other = RSAKey.generate_key(2048)
    encrypted = _pem(other.private_key, serialization.BestAvailableEncryption(b"passphrase"))
    cases = (("app-symlink", {}, "symlink"), ("app-loose-mode", {"mode": 0o644}, "mode 0600"),
             ("app-malformed", {"key_pem": b"-----BEGIN RSA PRIVATE KEY-----\nnot a key\n-----END RSA PRIVATE KEY-----\n"}, "not a PEM"),
             ("app-encrypted", {"key_pem": encrypted}, "not a PEM"), ("app-ec-key", {"key_pem": _pem(ec.generate_private_key(ec.SECP256R1()))}, "not a PEM"),
             ("app-rejected", {"serves": other}, "HTTP 401"))
    for name, knobs, words in cases:
        world, root = case(scratch, name, merge=BLOCKED)
        app = root.enable_app(**knobs)
        try:
            if name == "app-symlink":
                pem = world.host / "controller-gh/app.pem"
                real = world.host / "real.pem"
                pem.rename(real)
                pem.symlink_to(real)
            result = root.worker()
            require(result.returncode == 2 and "app.pem" in result.stderr and words in result.stderr and "Traceback" not in result.stderr,
                    f"{name}: {result.returncode} {result.stderr}")
            require(root.claims() == [] and "merges" not in gh(world) and not root.app_hosts.exists(),
                    f"{name}: claims {root.claims()}, or a token was written")
            require(all(not request["ok"] for request in app.requests) and len(app.requests) == int(name == "app-rejected"), f"{name}: the endpoint saw {app.requests}")
        finally:
            app.close()
        root.require_clean(name)
    print("PASS a worker whose app.pem is a symlink, has mode 0644, is not a PEM key, is passphrase-encrypted, is an EC key, or is a key "
          "the App endpoint rejects is refused at start naming app.pem, with no claim, no token written and no merge")


def prove_app_cache_blocked(scratch):
    """A regular file where the token directory must go is a refusal at start, not a traceback: no claim, no merge."""
    name = "app-cache-blocked"
    world, root = case(scratch, name, merge=BLOCKED)
    app = root.enable_app()
    try:
        (root.state / "controller-home").mkdir(parents=True, exist_ok=True)
        (root.state / "controller-home/app-gh").write_text("in the way")
        result = root.worker()
        require(result.returncode == 2 and "githubApp" in result.stderr and "token directory cannot be written" in result.stderr
                and "Traceback" not in result.stderr and "ghs_" not in result.stdout + result.stderr, f"{name}: {result.returncode} {result.stdout} {result.stderr}")
        require(root.claims() == [] and "merges" not in gh(world) and app.minted == [], f"{name}: claims {root.claims()}, minted {app.minted}")
    finally:
        app.close()
    print("PASS a token directory path held by a regular file is refused at start as a githubApp error, with no traceback, claim or merge")


def prove_app_refresh_fails(scratch):
    """The App endpoint answers the worker's start, then is down: each later refresh fails as a command that cannot run, which the
    worker meets as any infra failure, not a crash."""
    name = "app-refresh-fails"
    world, root, app = app_case(scratch, name, expires_in=(600,), fail_after=1)
    try:
        result = root.worker()
    finally:
        app.close()
    require(result.returncode == 3 and "HTTP 502" in result.stdout and "Traceback" not in result.stderr
            and root.journal().get("pauseReason") == "infra-streak" and app.minted == ["ghs_fake_1"],
            f"{name}: {result.returncode} {result.stdout} {result.stderr} {root.journal()} {app.minted}")
    print("PASS a token refresh the App endpoint fails meets the worker as an infra failure: three retries, then an infra-streak "
          "pause, no traceback")


def prove_app_concurrent(scratch):
    """Worker threads asking for the App's token at once share one mint: no partial file, no lost rename, one token."""
    key = RSAKey.generate_key(2048)
    app = FakeApp(key.as_pem(private=False).decode(), 5973442, 77)
    keys, tokens = scratch / "concurrent-keys", scratch / "concurrent-home/app-gh"
    keys.mkdir(mode=0o700)
    (keys / "app.pem").write_bytes(key.as_pem(private=True))
    (keys / "app.pem").chmod(0o600)
    block = GithubApp(appId=5973442, installationId=77, login=APP, apiUrl=app.url)
    try:
        with ThreadPoolExecutor(8) as pool:
            for future in [pool.submit(ensure, keys, tokens, block) for _ in range(24)]:
                future.result()
    finally:
        app.close()
    hosts = (tokens / "hosts.yml").read_text()
    require(app.minted == ["ghs_fake_1"] and '"ghs_fake_1"' in hosts and hosts.endswith("git_protocol: https\n")
            and sorted(path.name for path in tokens.iterdir()) == ["app-token.json", "app-token.lock", "hosts.yml"],
            f"concurrent: minted {app.minted}, left {sorted(path.name for path in tokens.iterdir())}")
    print("PASS 24 concurrent token requests from 8 threads mint once and leave one whole hosts.yml and no scratch file")


def installed(scratch):
    require(Path(cli_worker.__file__).is_relative_to(sys.prefix), "not the installed wheel")
    for prove in (prove_app_merge, prove_app_refused, prove_app_cache_blocked, prove_app_refresh_fails, prove_app_concurrent):
        prove(scratch)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--installed":
        installed(Path(sys.argv[2]))
    else:
        uv = shutil.which("uv")
        require(uv is not None, "uv is required to build the wheel proof")
        with TemporaryDirectory(prefix="lattice-merge-app-") as directory:
            scratch = Path(directory).resolve()
            python = install_wheel(uv, scratch)
            env = {"PATH": os.defpath, "HOME": directory, "TMPDIR": directory}
            subprocess.run([python, "-B", SCRIPT, "--installed", scratch], cwd=scratch, env=env, check=True)
