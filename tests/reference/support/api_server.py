"""Plumbing for the proofs that run `python -m lattice.api`: the command line, an owner session, a loopback port and a
request helper."""

from contextlib import closing, contextmanager
import http.client
import json
import os
from pathlib import Path
import select
import socket
import sys
from tempfile import mkdtemp
from time import monotonic, time

from http_oracle import LOOPBACK, require
from support.project_http import running

from lattice.auth.routes import SESSION_COOKIE
from lattice.auth.store import AuthStore

ORIGIN = "https://lattice.test"
HOST = "lattice.test"
CLIENT = "synthetic-lattice"
OWNER = 101


INSTALLED = """
from pathlib import Path
from shutil import which
import sys
import sysconfig

from lattice.api import __main__ as api

installed = Path(sysconfig.get_path("purelib")).resolve()
assert installed.is_relative_to(Path(sys.prefix).resolve())
assert Path(api.__file__).resolve().is_relative_to(installed)
assert which("node") is None
assert sys.version_info[:3] == (3, 15, 2)
github = api.GitHubOAuth("synthetic", "synthetic", "https://lattice.test/auth/github/callback")
assert github.authorize_url == "https://github.com/login/oauth/authorize"
assert github.token_url == "https://github.com/login/oauth/access_token"
assert github.identity_url == "https://api.github.com/user"
"""

FAKE_PROVIDER = INSTALLED + """
from functools import partial
from lattice.auth.github import GitHubOAuth

base, authorize_base = sys.argv[1:3]
del sys.argv[1:3]
api.GitHubOAuth = partial(
    GitHubOAuth, authorize_url=authorize_base + "/authorize", token_url=base + "/token",
    identity_url=base + "/user",
)
api.main()
"""


def args(auth, issue, secret_file, port, *, origin=ORIGIN, repos_dir=None, host_config=None):
    return [
        "--auth-db", auth, "--issue-db", issue, "--public-origin", origin,
        "--github-client-id", CLIENT, "--github-client-secret-file", secret_file, "--port", str(port),
        *(("--repos-dir", repos_dir) if repos_dir is not None else ()),
        *(("--host-config", host_config) if host_config is not None else ()),
    ]


def write_profiles(folder, projects):
    """Write one minimal valid 0600 project file per project key, named for its repo, and return the directory."""
    repos = folder / "repos"
    repos.mkdir(mode=0o700, exist_ok=True)
    for key, repo in projects.items():
        member = {
            "github": f"example-owner/{repo}", "baseBranch": "main", "installCmd": "true", "gateCheck": "ci / gate",
            "reviewerCheck": "ci / review", "mainWorkflow": ".github/workflows/main.yml", "mainJob": "main", "pathPrepend": [],
        }
        private_file(repos / f"{repo}.json", json.dumps({"project": key, "branchPrefix": "work/", "members": {repo: member}}).encode())
    return repos


def available_port():
    with socket.create_server((LOOPBACK, 0)) as listener:
        return listener.getsockname()[1]


@contextmanager
def serve(command, cwd, env, port, canaries):
    marker = f"Uvicorn running on http://{LOOPBACK}:{port} ".encode()
    with running(command, cwd, env) as server:
        log = bytearray()
        deadline = monotonic() + 15
        while marker not in log and len(log) < 65536:
            remaining = deadline - monotonic()
            if remaining <= 0 or not select.select([server.stdout], [], [], remaining)[0]:
                break
            data = os.read(server.stdout.fileno(), 4096)
            if not data:
                break
            log.extend(data)
        require(marker in log, "installed command did not announce the explicit loopback port")
        yield
        server.terminate()
        rest, _ = server.communicate(timeout=8)
        log.extend(rest)
        require(b"Finished server process" in log, "installed server did not shut down gracefully")
        require(all(canary.encode() not in log for canary in canaries), "startup or request logs exposed a canary")


def request(port, method, path, expected, *, host=HOST, cookies=None, origin=None, body=None, extra=(), timeout=8):
    with closing(http.client.HTTPConnection(LOOPBACK, port, timeout=timeout)) as conn:
        conn.putrequest(method, path, skip_host=True)
        for authority in (host,) if isinstance(host, str) else host:
            conn.putheader("Host", authority)
        for key, value in extra:
            conn.putheader(key, value)
        if cookies:
            conn.putheader("Cookie", "; ".join(f"{name}={value}" for name, value in cookies.items()))
        if origin:
            conn.putheader("Origin", origin)
        if body is not None:
            if not isinstance(body, bytes):
                body = json.dumps(body).encode()
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders(body)
        with conn.getresponse() as response:
            raw = response.read(65537)
            require(len(raw) <= 65536, "response exceeded the proof limit")
            require(response.status == expected, f"{method} expected HTTP {expected}, got {response.status}")
            return response.headers, raw


def private_file(path, raw):
    path.touch(mode=0o600, exist_ok=False)
    path.write_bytes(raw)
    return path


def api_start(root, scratch, port, *, host=False):
    """The API's command on this root's two paths, with the auth database and OAuth secret apart in a private folder. With `host` it is given the
    root's host.json, as opening a folder needs, and the owner's HOME."""
    folder = Path(mkdtemp(prefix="auth-", dir=scratch))  # not named for the port: the system can give a proof one port twice
    store = AuthStore(folder / "auth.sqlite")
    require(store.bootstrap_owner(OWNER) is not None, "create owner fixture")
    session = store.create_session(OWNER, now=int(time()), ttl=900)
    require(session is not None, "create owner session")
    (folder / "oauth").touch(mode=0o600)
    (folder / "oauth").write_text("synthetic-oauth")
    authority = f"{LOOPBACK}:{port}"
    command = [sys.executable, "-I", "-B", "-m", "lattice.api", *map(str, args(
        folder / "auth.sqlite", root.path / "db/lattice.sqlite", folder / "oauth", port,
        origin="https://" + authority, repos_dir=root.path / "repos", host_config=root.path / "host.json" if host else None))]
    if host:
        (root.path / "host.json").chmod(0o600)
    env = {"PATH": str(Path(sys.executable).parent), "HOME": str(root.world.home if host else scratch), "TMPDIR": str(scratch)}
    return command, env, {"host": authority, "cookies": {SESSION_COOKIE: session}}, session, store


def get(port, owner, path, expected=200, signed_in=True):
    cookies = owner["cookies"] if signed_in else None
    return json.loads(request(port, "GET", path, expected, host=owner["host"], cookies=cookies)[1])
