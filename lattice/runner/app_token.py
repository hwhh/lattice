"""The controller's GitHub App identity: an installation token minted from the App's key and written where `gh` reads its login.

The key is `app.pem` in the key directory, the controller's gh config directory, which the owner keeps. The token goes in a
directory of its own, so minting never replaces a login the owner made. A token lasts an hour and is minted again once less than
`REMINT` of it remains, or once the App block, the key or the written login is not the one it was minted for. Nothing here prints
or returns key or token material, and no error carries it."""

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
import fcntl
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
import time

import httpx
from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import RSAKey
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, PositiveInt, ValidationError

KEY_NAME = "app.pem"
HOSTS_NAME = "hosts.yml"
EXPIRY_NAME = "app-token.json"  # beside hosts.yml: when its token ends and what it was minted for
LOCK_NAME = "app-token.lock"  # held while the token is checked, minted and written, so worker threads and commands mint one at a time
REMINT = timedelta(minutes=15)
_TIMEOUT_SECONDS = 30


class AppTokenError(Exception):
    """The key, the token directory or GitHub would not give a usable token; a message may name `app.pem`, never its content, a token or a full path."""


class GithubApp(BaseModel):
    """The `githubApp` block of host.json."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)

    appId: PositiveInt
    installationId: PositiveInt
    login: str = Field(pattern=r"^[A-Za-z0-9-]+\[bot\]$")  # the App's own login, as GitHub spells it
    # https: the signed assertion is a bearer credential. A different host only for GitHub Enterprise; plain http only on loopback, for a proof.
    apiUrl: str = Field("https://api.github.com",
                        pattern=r"^(https://[A-Za-z0-9.-]+|http://(127\.0\.0\.1|localhost|\[::1\]))(:[0-9]{1,5})?$")


class _Installation(BaseModel):
    token: str = Field(min_length=1)
    expires_at: AwareDatetime
    permissions: dict[str, str] | None = None  # what the installation may do: GitHub's answer to the mint, the effective set of the token


def _read_key(directory: Path) -> tuple[RSAKey, bytes]:
    """The private key of `app.pem` and its bytes: a regular file (a symlink is refused) of mode 0600 that is the user's own,
    holding an unencrypted RSA private key."""
    try:
        fd = os.open(directory / KEY_NAME, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        raise AppTokenError(f"{KEY_NAME}: must be a regular file, not a symlink, that you can read") from None
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
            raise AppTokenError(f"{KEY_NAME}: must be a regular file of mode 0600 owned by you")
        pem = handle.read()
    try:
        key = RSAKey.import_key(pem)
    except (ValueError, TypeError, JoseError):  # not PEM, encrypted (TypeError) or not RSA (JoseError)
        raise AppTokenError(f"{KEY_NAME}: is not a PEM RSA private key without a passphrase") from None
    if not key.is_private:
        raise AppTokenError(f"{KEY_NAME}: holds a public key, not the App's private key")
    return key, pem


def _mint(app: GithubApp, key: RSAKey) -> _Installation:
    now = int(time.time())
    assertion = jwt.encode({"alg": "RS256"}, {"iss": str(app.appId), "iat": now - 60, "exp": now + 540}, key)
    try:
        reply = httpx.post(
            f"{app.apiUrl}/app/installations/{app.installationId}/access_tokens", timeout=_TIMEOUT_SECONDS,
            headers={"Authorization": f"Bearer {assertion}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"},
        )
    except httpx.HTTPError as error:
        raise AppTokenError(f"{KEY_NAME}: GitHub's App endpoint could not be reached ({type(error).__name__})") from None
    if reply.status_code != 201:
        raise AppTokenError(f"{KEY_NAME}: GitHub answered HTTP {reply.status_code} to the App's token request")
    try:
        return _Installation.model_validate_json(reply.content)
    except ValidationError:
        raise AppTokenError(f"{KEY_NAME}: GitHub's token answer has an unexpected shape") from None


def _replace(path: Path, text: str) -> None:
    """Write `text` to a new file of mode 0600 beside `path`, then rename it over `path`: a reader sees all of one or all of the other."""
    fd, scratch = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(text)
        os.replace(scratch, path)
    except OSError:
        Path(scratch).unlink(missing_ok=True)
        raise


def _binding(app: GithubApp, pem: bytes, hosts: bytes) -> str:
    """What a token was minted for: the App block, the key and the login file written for it."""
    return hashlib.sha256(b"\0".join((app.model_dump_json().encode(), pem, hosts))).hexdigest()


def _fresh(tokens: Path, app: GithubApp, pem: bytes, now: datetime) -> bool:
    try:
        record = json.loads((tokens / EXPIRY_NAME).read_text())
        left = datetime.fromisoformat(record["expiresAt"]) - now
        hosts = (tokens / HOSTS_NAME).read_bytes()
    except (OSError, ValueError, KeyError, TypeError):  # none, or one this code did not write: mint again
        return False
    return left > REMINT and record.get("binding") == _binding(app, pem, hosts)


def _publish(tokens: Path, app: GithubApp, pem: bytes, installation: _Installation) -> None:
    """Write `installation`'s token as the App's login, replacing the one there. The caller holds the lock."""
    hosts = f"github.com:\n    user: {json.dumps(app.login)}\n    oauth_token: {json.dumps(installation.token)}\n    git_protocol: https\n"
    _replace(tokens / HOSTS_NAME, hosts)
    _replace(tokens / EXPIRY_NAME, json.dumps({"expiresAt": installation.expires_at.isoformat(), "binding": _binding(app, pem, hosts.encode())}))


@contextmanager
def _locked(tokens: Path):
    os.makedirs(tokens, mode=0o700, parent_mode=0o700, exist_ok=True)
    with open(os.open(tokens / LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o600)) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield lock


def ensure(keys: Path, tokens: Path, app: GithubApp) -> None:
    """Leave a token with more than `REMINT` left in `tokens/hosts.yml` as the App's login, from the key in `keys`. The key is
    checked every time, so a key that became a symlink or loosened its mode is refused at once, not at the next mint."""
    key, pem = _read_key(keys)
    try:
        with _locked(tokens):
            if _fresh(tokens, app, pem, datetime.now(UTC)):
                return
            _publish(tokens, app, pem, _mint(app, key))
    except OSError as error:  # a non-directory in the path, no space, no permission: no errno text, which could name a path
        raise AppTokenError(f"the token directory cannot be written ({type(error).__name__})") from None


def installation_permissions(keys: Path, tokens: Path, app: GithubApp, grant: tuple[str, str]) -> dict[str, str] | None:
    """What a token minted now for the installation may do (`None` if GitHub's answer does not say), so an owner's grant shows at once.
    A token's permissions are fixed when it is minted, so one that carries `grant` (a permission and its level) replaces the login
    `ensure` cached before the grant: the next call runs on it, not on that one for the rest of its hour."""
    key, pem = _read_key(keys)
    installation = _mint(app, key)
    if installation.permissions is not None and installation.permissions.get(grant[0]) == grant[1]:
        try:
            with _locked(tokens):
                _publish(tokens, app, pem, installation)
        except OSError as error:
            raise AppTokenError(f"the token directory cannot be written ({type(error).__name__})") from None
    return installation.permissions
