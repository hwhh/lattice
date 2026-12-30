"""Start the installed private API on loopback or behind its dedicated HTTPS ingress."""

import argparse
from contextlib import closing
from ipaddress import IPv4Address, IPv6Address
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
from typing import NoReturn
from urllib.parse import urlsplit

from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send
import uvicorn

from ..auth.github import CALLBACK_PATH, GitHubOAuth
from ..auth.store import AuthStore, AuthStoreRejected
from ..domain.app_return import app_return_url
from ..state.migrations import MIGRATIONS
from ..state.projects import PROJECT_LOOKUP
from ..state.queue import DEFAULT_REPO
from ..worker.profile import ProfileError
from ..worker.project import Project, load_projects
from .app import create_app
from .local import LocalOwner
from .private_file import PrivateFileError, read_private_file, require_private_file

_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
# Match JavaScript's trim, including BOM.
_JS_SPACE = "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff"
_MAX_SECRET_BYTES = 4096
_HOST_LIMIT = 64 * 1024


class StartupError(ValueError):
    """Safe startup diagnostic without a configuration value."""


def _canonical_origin(value: str) -> str:
    try:
        parts = urlsplit(value)
        host = parts.hostname or ""
        port = parts.port
        if parts.netloc.startswith("["):
            if "%" in host:
                raise ValueError
            authority = f"[{IPv6Address(host).compressed}]"
        else:
            labels = host.split(".")
            if len(host) > 253 or not all(_DNS_LABEL.fullmatch(label) for label in labels):
                raise ValueError
            # A numeric last label invokes browser IPv4 parsing, including hex.
            if re.fullmatch(r"(?:[0-9]+|0x[0-9a-f]*)", labels[-1]):
                host = str(IPv4Address(host))
            authority = host
        if port not in (None, 443):
            if port == 0:
                raise ValueError
            authority += f":{port}"
        if value == f"https://{authority}":
            return authority
    except ValueError:
        pass
    raise StartupError("--public-origin must be a canonical HTTPS origin")


def _projects(repos_dir: Path | None) -> list[Project]:
    """The projects that have a file; a ProfileError carries the field."""
    if repos_dir is None:
        return []
    if not repos_dir.is_absolute() or not repos_dir.is_dir() or not os.access(repos_dir, os.R_OK | os.X_OK):
        raise StartupError("--repos-dir must be an absolute readable directory")
    try:
        return load_projects(repos_dir)
    except ProfileError as error:
        raise StartupError(str(error)) from None


def _raise(error: OSError) -> NoReturn:
    raise error


def _ui_dir(path: Path | None) -> Path | None:
    """Whoever can write the export can run script on the signed-in origin."""
    if path is None:
        return None
    message = (
        "--ui-dir must be an absolute directory containing index.html, listable, with it and everything in it "
        "owned by you and not group- or world-writable, and every folder above it owned by you or root "
        "and not group- or world-writable unless sticky"
    )
    if not path.is_absolute() or not (path / "index.html").is_file():
        raise StartupError(message)
    export = path.resolve()
    uid = os.geteuid()
    try:
        # Walk does not follow symlinks, and a link's own mode means nothing.
        entries = [export, *(root / name for root, dirs, files in export.walk(on_error=_raise) for name in (*dirs, *files))]
        infos = [info for info in (entry.lstat() for entry in entries) if not stat.S_ISLNK(info.st_mode)]
        above = [folder.stat() for folder in export.parents]
    except OSError:
        raise StartupError(message) from None
    if any(info.st_uid != uid or info.st_mode & 0o022 for info in infos) or any(
        info.st_uid not in (0, uid) or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX) for info in above
    ):
        raise StartupError(message)
    return export


def _private_db(path: Path, label: str) -> tuple[Path, os.stat_result]:
    try:
        info = path.lstat()
        require_private_file(info, label)
        if info.st_mode & 0o600 != 0o600:
            raise StartupError(f"{label} must be readable and writable by the owner")
        return path.resolve(strict=True), info
    except OSError:
        raise StartupError(f"{label} could not be opened") from None


def _host_config(path: Path | None) -> Path | None:
    """Re-checked on every read too: the file names the executables the connections probe runs."""
    if path is None:
        return None
    label = "--host-config"
    if not path.is_absolute():
        raise StartupError(f"{label} must be an absolute path")
    try:
        require_private_file(path.lstat(), label)
    except OSError:
        raise StartupError(f"{label} could not be opened") from None
    return path


def _native_return(path: Path | None) -> str | None:
    """host.json's `nativeReturnUrl`. Absent, or a host.json the connections card already reports as unreadable JSON, native sign-in is refused."""
    if path is None:
        return None
    raw = read_private_file(path, "--host-config", _HOST_LIMIT)
    if len(raw) > _HOST_LIMIT:
        raise StartupError("--host-config must be at most 65536 bytes")
    try:
        settings = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    value = settings.get("nativeReturnUrl") if isinstance(settings, dict) else None
    try:
        return None if value is None else app_return_url(value)
    except (ValueError, TypeError):
        raise StartupError("--host-config: nativeReturnUrl: must be a reverse-DNS scheme, then :/, then a path") from None


def _read_secret(path: Path) -> str:
    label = "--github-client-secret-file"
    raw = read_private_file(path, label, _MAX_SECRET_BYTES)
    if len(raw) > _MAX_SECRET_BYTES or not re.fullmatch(rb"[!-~]+(?:\r?\n)?", raw):
        raise StartupError(f"{label} must contain one nonempty ASCII token in a file of at most 4096 bytes")
    return raw.rstrip(b"\r\n").decode("ascii")


def _open_issue_db(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, autocommit=True, timeout=5)
    try:
        db.execute("PRAGMA foreign_keys = ON")
    except sqlite3.Error:
        db.close()
        raise
    return db


def _check_issue_db(path: Path) -> None:
    try:
        with closing(_open_issue_db(path)) as db:
            if db.execute("PRAGMA user_version").fetchone() != (len(MIGRATIONS),):
                raise StartupError(f"--issue-db must have Lattice schema version {len(MIGRATIONS)}")
            db.execute(PROJECT_LOOKUP, (None, None))
            db.execute("SELECT id, project_id, parent_id, stage FROM issues LIMIT 0")
            db.execute("SELECT issue_id, depends_on_id FROM dependencies LIMIT 0")
            db.execute("SELECT issue_id, lease_expires_at FROM claims LIMIT 0")
            db.execute("SELECT seq, type, payload FROM outbox LIMIT 0")
            db.execute("SELECT title, description FROM issues_fts LIMIT 0")
    except sqlite3.Error:
        raise StartupError("--issue-db does not contain a readable Lattice issue schema") from None


def _exact_host(app: ASGIApp, authority: str) -> ASGIApp:
    expected = [authority.encode("ascii")]

    async def guarded(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and [value for key, value in scope["headers"] if key == b"host"] != expected:
            await Response("Invalid host header", status_code=400, headers={"Cache-Control": "no-store"})(
                scope, receive, send,
            )
            return
        await app(scope, receive, send)

    return guarded


def _access(
    args: argparse.Namespace, issues: Path, issue_info: os.stat_result, ui_dir: Path | None,
) -> tuple[AuthStore | LocalOwner, GitHubOAuth | None, str]:
    remote = (args.public_origin, args.github_client_id, args.github_client_secret_file, args.auth_db)
    if args.local_launch is not None:
        if any(value is not None for value in remote):
            raise StartupError("--local-launch cannot be combined with GitHub or ingress settings")
        if ui_dir and args.local_launch.resolve().is_relative_to(ui_dir):
            raise StartupError("--local-launch must be outside --ui-dir")
        local = LocalOwner(args.local_launch, issues, int(args.port))
        return local, None, local.authority

    if None in remote:
        raise StartupError("supply --auth-db, --public-origin, --github-client-id and --github-client-secret-file or --local-launch")
    authority = _canonical_origin(args.public_origin)
    if not re.fullmatch(r"[!-~]+", args.github_client_id):
        raise StartupError("--github-client-id must be a nonempty ASCII token")
    secret = _read_secret(args.github_client_secret_file)
    auth_path, auth_info = _private_db(args.auth_db, "--auth-db")
    if os.path.samestat(auth_info, issue_info):
        raise StartupError("--auth-db and --issue-db must be distinct files")
    store = AuthStore(auth_path)
    github = GitHubOAuth(args.github_client_id, secret, args.public_origin + CALLBACK_PATH)
    try:
        store.check_ready()
    except (AuthStoreRejected, OSError, sqlite3.Error):
        raise StartupError("--auth-db must contain a compatible Lattice auth schema with an enabled owner") from None
    return store, github, authority


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m lattice.api", allow_abbrev=False)
    parser.add_argument("--local-launch", type=Path, help="write a private HTML file for local owner access instead of OAuth")
    parser.add_argument("--auth-db", type=Path, help="existing private auth database")
    parser.add_argument("--issue-db", required=True, type=Path, help="existing private current-schema issue database")
    parser.add_argument("--public-origin", help="canonical HTTPS origin of the dedicated ingress")
    parser.add_argument("--github-client-id", help="public GitHub OAuth client ID")
    parser.add_argument("--github-client-secret-file", type=Path, help="owner-private OAuth secret file")
    parser.add_argument("--repos-dir", type=Path, help="absolute directory of repository profile JSON files")
    parser.add_argument("--ui-dir", type=Path, help="absolute directory of the UI's static export (pnpm build: out/)")
    parser.add_argument("--host-config", type=Path, help="absolute owner-private host.json naming the provider CLIs")
    parser.add_argument("--port", required=True, help="local TCP port on 127.0.0.1")
    args, extra = parser.parse_known_args()
    if extra:
        parser.error("unrecognized arguments")

    try:
        if os.environ.get("LATTICE_PROJECT_REPOS", "").strip(_JS_SPACE):
            raise StartupError("LATTICE_PROJECT_REPOS is no longer read; map projects with --repos-dir profiles")
        if not re.fullmatch(r"[0-9]{1,5}", args.port) or not 1 <= int(args.port) <= 65535:
            raise StartupError("--port must be an integer from 1 to 65535")
        projects = _projects(args.repos_dir)
        ui_dir = _ui_dir(args.ui_dir)
        host_config = _host_config(args.host_config)
        issue_path, issue_info = _private_db(args.issue_db, "--issue-db")
        _check_issue_db(issue_path)
        store, github, authority = _access(args, issue_path, issue_info, ui_dir)
        app = create_app(
            store, github, open_issue_db=lambda: _open_issue_db(issue_path),
            default_repo=DEFAULT_REPO, projects=projects, ui_dir=ui_dir, host_config=host_config,
            app_return=_native_return(host_config) if github is not None else None, repos_dir=args.repos_dir,
        )
    except (StartupError, PrivateFileError) as error:
        parser.error(str(error))

    config = uvicorn.Config(
        _exact_host(app, authority), host="127.0.0.1", port=int(args.port),
        workers=1, http="h11", ws="none", proxy_headers=False, access_log=False,
    )
    server = uvicorn.Server(config)
    if isinstance(store, LocalOwner):
        try:
            with store.publish(config.port) as listener:
                print(f"Local Lattice listening on {store.origin}", file=sys.stderr, flush=True)
                server.run(sockets=[listener])
        except PrivateFileError as error:
            parser.error(str(error))
    else:
        server.run()
    if not server.started:
        raise SystemExit(3)


if __name__ == "__main__":
    main()
