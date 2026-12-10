"""HTTP and installed-wheel helpers for the project API proofs."""

from contextlib import closing, contextmanager
import http.client
import json
import os
import re
import select
import sqlite3
import subprocess
import sys
import time

from http_oracle import LOOPBACK, ROOT, OracleFailure, require
from support.wheel import fixture_wheel


def install_wheel(uv, scratch):
    env = {"PATH": os.defpath, "HOME": str(scratch), "TMPDIR": str(scratch)}
    for setting in ("UV_OFFLINE", "UV_CACHE_DIR"):
        if setting in os.environ:
            env[setting] = os.environ[setting]
    requirements = scratch / "requirements.txt"
    venv = scratch / "candidate"
    python = venv / "bin/python"

    def run(*args):
        subprocess.run(
            [uv, "--no-config", *args], cwd=ROOT, env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, check=True,
        )

    wheel = fixture_wheel(run, scratch)
    run("export", "--locked", "--no-dev", "--no-emit-project", "--python", sys.executable, "--output-file", requirements)
    run("venv", "--python", sys.executable, venv)
    run("pip", "install", "--compile-bytecode", "--python", python, "--require-hashes", "--only-binary", ":all:", "-r", requirements)
    run("pip", "install", "--compile-bytecode", "--python", python, "--no-deps", "--link-mode", "copy", wheel)
    return python


def claim_cases(cases, scratch):
    """Run the cases no sibling process has claimed yet: a case is claimed by creating its numbered directory, so processes
    started with the same scratch split the list between them, each case once, in order."""
    claims = scratch / "claims"
    claims.mkdir(exist_ok=True)
    for number, case in enumerate(cases):
        try:
            (claims / str(number)).mkdir()
        except FileExistsError:
            continue
        case(scratch)


def run_installed(python, script, scratch, env, parts):
    """Run `script --installed SCRATCH` in `parts` processes at once; fails if any of them fails."""
    children = [subprocess.Popen([python, "-B", script, "--installed", scratch], cwd=scratch, env=env) for _ in range(parts)]
    codes = [child.wait() for child in children]
    if any(codes):
        raise subprocess.CalledProcessError(max(codes), [str(script), "--installed"])


@contextmanager
def running(command, cwd, env):
    with subprocess.Popen(
        command, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    ) as server:
        try:
            yield server
        finally:
            if server.poll() is None:
                server.terminate()
                try:
                    server.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait(timeout=5)


def candidate_port(output):
    deadline = time.monotonic() + 15
    startup = bytearray()
    while len(startup) < 64 * 1024:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not select.select([output], [], [], remaining)[0]:
            break
        chunk = os.read(output.fileno(), 4096)
        if not chunk:
            break
        startup.extend(chunk)
        match = re.search(rb"Uvicorn running on http://127\.0\.0\.1:(\d{1,5}) ", startup)
        if match:
            return int(match[1])
    raise OracleFailure("Installed wheel did not announce a ready loopback port")


def request(port, method, path, body=None, token=None):
    headers = {}
    if body is not None:
        body = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    if token is not None:
        headers["Authorization"] = "Bearer " + token
    with closing(http.client.HTTPConnection(LOOPBACK, port, timeout=8)) as conn:
        conn.request(method, path, body, headers)
        with conn.getresponse() as response:
            raw = response.read(1024 * 1024 + 1)
            require(len(raw) <= 1024 * 1024, "HTTP response exceeded 1 MiB")
            return response.status, response.getheader("Content-Type"), raw


def backup(source, snapshot):
    with (
        closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as original,
        closing(sqlite3.connect(snapshot)) as copy,
    ):
        original.backup(copy)
        require(copy.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",), "normalize only the backup")
