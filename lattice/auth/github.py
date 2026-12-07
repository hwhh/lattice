"""GitHub OAuth protocol calls with fixed, trusted endpoints."""

from dataclasses import dataclass, field
import re
from urllib.parse import urlencode, urlsplit

from authlib.integrations.base_client.errors import OAuthError
from authlib.integrations.requests_client import OAuth2Session
from authlib.oauth2.rfc6749.errors import OAuth2Error
from requests import RequestException, Response

CALLBACK_PATH = "/auth/github/callback"
_TIMEOUT = 5
_BEARER_TOKEN = re.compile(r"[A-Za-z0-9._~+/-]+={0,2}")


class GitHubCallbackRejected(Exception):
    """The authorization callback or token grant was refused."""


class GitHubUnavailable(Exception):
    """The provider could not return a usable identity."""


def _endpoint(url: str):
    parts = urlsplit(url)
    secure = parts.scheme == "https" or (parts.scheme == "http" and parts.hostname == "127.0.0.1")
    if (
        not secure or not parts.hostname or parts.username is not None
        or "?" in url or "#" in url
        or url != f"{parts.scheme}://{parts.netloc}{parts.path}"
    ):
        raise ValueError("invalid GitHub OAuth endpoint")
    return parts


def _token_response(response: Response) -> Response:
    if len(response.content) > 64 * 1024 or not (response.status_code == 200 or 400 <= response.status_code < 500):
        raise GitHubUnavailable
    payload = response.json()
    if not isinstance(payload, dict):
        raise GitHubUnavailable
    if response.status_code != 200:
        # Authlib interprets a provider's OAuth error document, including invalid_grant.
        if not isinstance(payload.get("error"), str):
            raise GitHubUnavailable
        return response

    # Authlib can treat some explicit invalid expiry values as if there were no expiry.
    for key in ("expires_in", "expires_at"):
        if key not in payload:
            continue
        value = payload[key]
        if isinstance(value, str) and value.isascii() and value.isdecimal():
            value = int(value)
        if type(value) is not int or value <= 0:
            raise GitHubUnavailable
    return response


@dataclass(frozen=True)
class GitHubOAuth:
    client_id: str
    client_secret: str = field(repr=False)
    callback_url: str
    authorize_url: str = "https://github.com/login/oauth/authorize"
    token_url: str = "https://github.com/login/oauth/access_token"
    identity_url: str = "https://api.github.com/user"
    origin: str = field(init=False)

    def __post_init__(self):
        callback = _endpoint(self.callback_url)
        if callback.path != CALLBACK_PATH:
            raise ValueError("invalid GitHub OAuth callback path")
        object.__setattr__(self, "origin", f"{callback.scheme}://{callback.netloc}")
        for url in (self.authorize_url, self.token_url, self.identity_url):
            _endpoint(url)

    def _client(self, state: str) -> OAuth2Session:
        client = OAuth2Session(
            self.client_id,
            self.client_secret,
            state=state,
            redirect_uri=self.callback_url,
            code_challenge_method="S256",
            token_endpoint_auth_method="client_secret_post",
            default_timeout=_TIMEOUT,
        )
        client.trust_env = False
        return client

    def authorize(self, state: str, verifier: str, *, native: bool = False) -> str:
        options = {"prompt": "select_account"} if native else {}
        with self._client(state) as client:
            url, _ = client.create_authorization_url(self.authorize_url, state=state, code_verifier=verifier, **options)
        return url

    def identify(self, *, code: str, state: str, verifier: str) -> int:
        query = urlencode({"code": code, "state": state})
        with self._client(state) as client:
            client.register_compliance_hook("access_token_response", _token_response)
            try:
                token = client.fetch_token(
                    self.token_url,
                    authorization_response=f"{self.callback_url}?{query}",
                    code_verifier=verifier,
                    allow_redirects=False,
                )
            except (OAuth2Error, OAuthError):
                raise GitHubCallbackRejected from None
            except (RequestException, ValueError, TypeError, OverflowError, RecursionError):
                # Authlib parses provider JSON and converts optional expiry fields.
                raise GitHubUnavailable from None

            access = token.get("access_token")
            token_type = token.get("token_type")
            if (
                not isinstance(access, str) or not 1 <= len(access) <= 2048
                or _BEARER_TOKEN.fullmatch(access) is None
                or not isinstance(token_type, str) or token_type.lower() != "bearer"
            ):
                raise GitHubUnavailable

            try:
                with client.get(
                    self.identity_url, headers={"Accept": "application/vnd.github+json"},
                    allow_redirects=False,
                ) as profile:
                    if profile.status_code != 200 or len(profile.content) > 64 * 1024:
                        raise GitHubUnavailable
                    identity = profile.json()
            except (OAuthError, RequestException, ValueError, RecursionError):
                raise GitHubUnavailable from None

        github_id = identity.get("id") if isinstance(identity, dict) else None
        if type(github_id) is not int or not 0 < github_id < 2**63:
            raise GitHubUnavailable
        return github_id
