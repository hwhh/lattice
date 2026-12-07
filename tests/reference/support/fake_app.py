"""A stand-in for GitHub's App endpoint, a local server answering `POST /app/installations/<id>/access_tokens`: it verifies the
Bearer JWT (RS256, signed by the private key matching the public key it was given, issued by the App id, not expired) and
answers 201 with a numbered token and its expiry, or 401. Each request is recorded in `requests` ({"ok", "claims"}).
`expires_in` is the lifetime of each token it mints in turn, in seconds, the last one repeating; after `fail_after` tokens it
answers every request 502, as GitHub's endpoint down. `permissions` is what each token's answer says the installation may do (an owner's grant is
`app.permissions = {...}`), read when the token is minted."""

from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from time import time

from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import RSAKey


class FakeApp:
    def __init__(self, public_pem: str, app_id: int, installation_id: int, expires_in=(3600,), fail_after=None, permissions=None):
        self.permissions = {"contents": "write"} if permissions is None else permissions
        self.requests: list[dict] = []
        self.minted: list[str] = []
        outer = self
        key = RSAKey.import_key(public_pem)

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                claims = None
                try:
                    bearer = self.headers.get("Authorization", "").removeprefix("Bearer ")
                    token = jwt.decode(bearer, key, algorithms=["RS256"])
                    claims = token.claims
                    ok = (self.path == f"/app/installations/{installation_id}/access_tokens" and claims["iss"] == str(app_id)
                          and claims["exp"] > time() > claims["iat"])
                except (JoseError, KeyError, ValueError):
                    ok = False
                outer.requests.append({"ok": ok, "claims": claims})
                if not ok:
                    return self.reply(401, {"message": "A JSON web token could not be decoded"})
                if fail_after is not None and len(outer.minted) >= fail_after:
                    return self.reply(502, {"message": "Server Error"})
                token = f"ghs_fake_{len(outer.minted) + 1}" + ("_w" if outer.permissions.get("workflows") == "write" else "")  # a token's rights are fixed at its mint
                lifetime = expires_in[min(len(outer.minted), len(expires_in) - 1)]
                outer.minted.append(token)
                expires = (datetime.now(UTC) + timedelta(seconds=lifetime)).strftime("%Y-%m-%dT%H:%M:%SZ")
                self.reply(201, {"token": token, "expires_at": expires, "permissions": outer.permissions})

            def reply(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()
