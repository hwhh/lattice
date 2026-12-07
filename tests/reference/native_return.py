"""Prove the native sign-in returns only to the app return URL host.json sets: with it the callback redirects there, without
it the native login is refused and the web sign-in still works, and a malformed value is refused at config load."""

from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPRedirectHandler, build_opener

from pydantic import TypeAdapter, ValidationError

from http_oracle import require
from support.project_http import install_wheel
from support.api_server import FAKE_PROVIDER, OWNER, args, available_port, private_file, request, serve
from support.fake_github import NATIVE, RETURN, running_provider

from lattice.api import __main__ as api_main
from lattice.api.__main__ import StartupError, _native_return
from lattice.auth.routes import BINDING_COOKIE
from lattice.auth.store import AuthStore
from lattice.cli.host import AppReturnUrl
from lattice.domain.app_return import app_return_url
from lattice.state.database import open_db

CHALLENGE, APP_STATE = "A" * 43, "B" * 43


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args):
        return None


def authorize(location):
    """What the fake GitHub answers an authorize request: a redirect back to the callback."""
    try:
        build_opener(NoRedirect).open(location, timeout=5)
    except HTTPError as answer:
        return answer.headers["Location"]
    raise AssertionError("the fake provider did not redirect")


def prove_malformed_is_rejected_at_load(directory):
    bad = ["", "com.example.lattice", "com.example.lattice:", "com.example.lattice://oauth/callback", "com.example.lattice:/", "com.example.lattice:/a b",
           "com.example.lattice:/cb?x=1", "com.example.lattice:/cb#x", "https://evil.example/cb", "javascript:/alert", "Com.Example.lattice:/cb",
           "com.example.lattice:/cb\n", "com.example.lattice:/../cb//x", "com.example-.app:/cb", "com.example.a+pp:/cb",
           "com.example.lattice:/..", "com.example.lattice:/a/./b", "com.example.lattice:/" + "a" * 10_000]
    for value in bad:
        try:
            app_return_url(value)
        except ValueError:
            continue
        raise AssertionError(f"app_return_url accepted {value!r}")
    for value in (RETURN, "com.example.lattice:/oauth/callback"):
        require(app_return_url(value) == value, f"a good value was refused: {value}")
    config = Path(directory) / "host.json"
    for raw, ok in ((json.dumps({"nativeReturnUrl": RETURN}), RETURN), ("{}", None), ("not json", None),
                    (json.dumps({"nativeReturnUrl": "https://evil.example/cb"}), StartupError), (json.dumps({"nativeReturnUrl": 7}), StartupError)):
        config.write_text(raw)
        os.chmod(config, 0o600)
        if ok is StartupError:
            try:
                _native_return(config)
            except StartupError:
                continue
            raise AssertionError(f"the API started with {raw}")
        require(_native_return(config) == ok, f"host.json {raw!r} did not give {ok!r}")
    field = TypeAdapter(AppReturnUrl)
    require(field.validate_python(RETURN) == RETURN, "host.json refused a good nativeReturnUrl")
    try:
        field.validate_python("https://evil.example/cb")
    except ValidationError:
        pass
    else:
        raise AssertionError("host.json accepted a web nativeReturnUrl")
    print("PASS a malformed app return URL is refused at config load and an absent one reads as unset")


def start_command(scratch, provider, host_json):
    """The installed `python -m lattice.api` on a fresh private root, against the fake GitHub, with this host.json."""
    scratch.mkdir(mode=0o700)
    auth, issue, secret = scratch / "auth.sqlite", scratch / "issue.sqlite", scratch / "oauth"
    AuthStore(auth).bootstrap_owner(OWNER)
    auth.chmod(0o600)
    issue.touch(mode=0o600)
    with closing(open_db(issue)):
        pass
    private_file(secret, provider.secret.encode())
    config = private_file(scratch / "host.json", host_json)
    port = available_port()
    command = [sys.executable, "-I", "-B", "-c", FAKE_PROVIDER, provider.base, provider.base,
               *map(str, args(auth, issue, secret, port)), "--host-config", str(config)]
    return command, port


def native_login(port):
    headers, _ = request(port, "GET", f"{NATIVE}login?code_challenge={CHALLENGE}&state={APP_STATE}", 302)
    return headers


def prove_entry_point(directory):
    """`python -m lattice.api` itself reads host.json's key: remove that read and the first server answers 404 too."""
    env = {"PATH": str(Path(sys.executable).parent), "HOME": str(directory), "TMPDIR": str(directory)}
    with running_provider() as provider:
        command, port = start_command(Path(directory) / "with-key", provider, json.dumps({"nativeReturnUrl": RETURN}).encode())
        with serve(command, directory, env, port, []):
            login = native_login(port)
            binding = login["Set-Cookie"].split(";")[0].split("=", 1)[1]
            callback = urlsplit(authorize(login["Location"]))
            headers, _ = request(port, "GET", callback.path + "?" + callback.query, 303, cookies={BINDING_COOKIE: binding})
            target = urlsplit(headers["Location"])
            require(f"{target.scheme}:{target.path}" == RETURN and parse_qs(target.query)["state"] == [APP_STATE],
                    f"the server returned to {headers['Location']!r}")
        command, port = start_command(Path(directory) / "no-key", provider, b"{}")
        with serve(command, directory, env, port, []):
            request(port, "GET", f"{NATIVE}login?code_challenge={CHALLENGE}&state={APP_STATE}", 404)
            request(port, "GET", "/auth/login", 302)
        for name, raw in (("bad", json.dumps({"nativeReturnUrl": "https://evil.example/cb"}).encode()),
                          ("big", b'{"x": "' + b"a" * 70_000 + b'"}')):
            command, _ = start_command(Path(directory) / name, provider, raw)
            done = subprocess.run(command, cwd=directory, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
            require(done.returncode == 2 and b"--host-config" in done.stderr, f"a {name} host.json exited {done.returncode}: {done.stderr[-200:]!r}")
    print("PASS the real API reads nativeReturnUrl: set, native sign-in returns to it; unset, 404; malformed or oversized, exit 2")


def installed(scratch):
    require(Path(api_main.__file__).is_relative_to(sys.prefix), "the API did not import from the installed wheel")
    prove_malformed_is_rejected_at_load(scratch)
    prove_entry_point(scratch)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--installed":
        installed(Path(sys.argv[2]))
    else:
        uv = shutil.which("uv")
        require(uv is not None, "uv is required to build the wheel proof")
        with TemporaryDirectory(prefix="lattice-native-") as directory:
            scratch = Path(directory).resolve()
            python = install_wheel(uv, scratch)
            env = {"PATH": os.defpath, "HOME": directory, "TMPDIR": directory}
            subprocess.run([python, "-B", __file__, "--installed", scratch], cwd=scratch, env=env, check=True)
