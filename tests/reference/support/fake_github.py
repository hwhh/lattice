"""A synthetic GitHub server for the native sign-in proof (`tests/reference/native_return.py`) and the constants it checks
the native routes against."""

from base64 import urlsafe_b64encode
from contextlib import contextmanager
from hashlib import sha256
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import secrets
from threading import Event, Thread
from urllib.parse import parse_qs, urlencode, urlsplit

from lattice.auth.github import CALLBACK_PATH

_ORIGIN = "https://lattice.test"
_CALLBACK = _ORIGIN + CALLBACK_PATH
_CLIENT = "synthetic-lattice"
_ADMITTED = 101
RETURN = "com.example.lattice:/oauth/callback"
NATIVE = "/auth/native/"
PROJECTS = "/api/projects"
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


def digest(value):
    return sha256(value.encode("ascii")).digest()


class ProofFailed(Exception):
    pass


class FakeGitHub(ThreadingHTTPServer):
    def __init__(self, callback):
        super().__init__(("127.0.0.1", 0), GitHubHandler)
        self.base = f"http://127.0.0.1:{self.server_port}"
        self.callback = callback
        self.secret = secrets.token_urlsafe(32)
        self.codes = {}
        self.tokens = {}
        self.subject = _ADMITTED
        self.token_requests = 0
        self.identity_requests = 0
        self.escape_requests = 0
        self.entered_exchange = Event()
        self.release_exchange = Event()
        self.release_exchange.set()
        self.token_redirect = False
        self.token_expiry = {}
        self.identity_failure = False
        self.failed_check = False


class GitHubHandler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def respond(self, status, body=None, location=None):
        self.send_response(status)
        if location is not None:
            self.send_header("Location", location)
        if body is not None:
            self.send_header("Content-Type", "application/json")
        self.end_headers()
        if body is not None:
            self.wfile.write(json.dumps(body).encode())

    def do_GET(self):
        request = urlsplit(self.path)
        provider = self.server
        if request.path == "/authorize":
            query = {key: values[0] for key, values in parse_qs(request.query).items()}
            if not (
                query.get("client_id") == _CLIENT and query.get("response_type") == "code"
                and query.get("redirect_uri") == provider.callback and query.get("code_challenge_method") == "S256"
                and len(query.get("code_challenge", "")) == 43 and len(query.get("state", "")) == 43
                and "scope" not in query
            ):
                provider.failed_check = True
                return self.respond(400)
            code = secrets.token_urlsafe(32)
            provider.codes[code] = (query["code_challenge"], provider.subject)
            callback = urlencode({"code": code, "state": query["state"]})
            return self.respond(302, location=f"{provider.callback}?{callback}")

        if request.path == "/user":
            provider.identity_requests += 1
            bearer = self.headers.get("Authorization", "")
            subject = provider.tokens.get(bearer.removeprefix("Bearer ")) if bearer.startswith("Bearer ") else None
            if subject is None:
                provider.failed_check = True
                return self.respond(401)
            if provider.identity_failure:
                return self.respond(503, {"detail": provider.secret})
            return self.respond(200, {"id": subject, "login": "same-display-name"})

        if request.path == "/escape":
            provider.escape_requests += 1
        return self.respond(404)

    def do_POST(self):
        provider = self.server
        if self.path == "/escape":
            provider.escape_requests += 1
            return self.respond(404)
        if self.path != "/token":
            return self.respond(404)
        provider.token_requests += 1
        data = self.rfile.read(int(self.headers["Content-Length"])).decode()
        form = {key: values[0] for key, values in parse_qs(data).items()}
        if not (
            form.get("client_id") == _CLIENT
            and compare_digest(form.get("client_secret", ""), provider.secret)
            and form.get("grant_type") == "authorization_code"
            and form.get("redirect_uri") == provider.callback
            and self.headers.get("Accept") == "application/json"
        ):
            provider.failed_check = True
            return self.respond(400)
        provider.entered_exchange.set()
        if not provider.release_exchange.wait(4):
            provider.failed_check = True
            return self.respond(500)
        code = provider.codes.pop(form.get("code"), None)
        verifier = form.get("code_verifier", "").encode()
        challenge = urlsafe_b64encode(sha256(verifier).digest()).decode().rstrip("=")
        if code is None or not compare_digest(code[0], challenge):
            return self.respond(400, {"error": "invalid_grant", "error_description": provider.secret})

        token = secrets.token_urlsafe(32)
        provider.tokens[token] = code[1]
        payload = {"access_token": token, "token_type": "bearer", "scope": ""} | provider.token_expiry
        if provider.token_redirect:
            return self.respond(307, payload, location=provider.base + "/escape")
        return self.respond(200, payload)


@contextmanager
def running_provider(*, callback=_CALLBACK):
    with FakeGitHub(callback) as provider:
        thread = Thread(target=provider.serve_forever)
        thread.start()
        try:
            yield provider
        finally:
            provider.shutdown()
            thread.join()
