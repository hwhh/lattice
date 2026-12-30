"""A lost issue POST is recoverable after restart. Concurrent sends commit one complete ask per owner submission."""

import asyncio
import base64
from contextlib import closing
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from boundary_refusal import NOW, ORIGIN, OWNER_ID, asgi

from lattice.api.app import create_app
from lattice.api.http import MAX_BODY_BYTES, MAX_SUBMISSION_BYTES, SUBMISSION_OWNER
from lattice.auth.github import GitHubOAuth
from lattice.auth.routes import SESSION_COOKIE
from lattice.auth.store import AuthStore
from lattice.state.attachments import MAX_BYTES, MAX_PER_ISSUE
from lattice.state.database import open_db


def credentials(store):
    account = store.bootstrap_owner(OWNER_ID)
    session = store.create_session(OWNER_ID, now=int(NOW), ttl=3600)
    browser = (("origin", ORIGIN), ("cookie", f"{SESSION_COOKIE}={session}"))
    header = (SUBMISSION_OWNER.lower(), f"github:{account.github_id}")
    grant = store.create_native_grant(OWNER_ID, "challenge", now=int(NOW), ttl=60)
    token, _ = store.redeem_native_grant(grant, "challenge", clock=lambda: NOW, ttl=60)
    native = (("origin", ORIGIN), ("authorization", f"Bearer {token}"))
    return browser, native, header


async def check_access(app, store, browser, keyed, body):
    for headers, limit in ((browser, MAX_BODY_BYTES), (keyed, MAX_SUBMISSION_BYTES)):
        status, _ = await asgi(app, "/api/issues", method="POST", headers=(*headers, ("content-length", str(limit + 1))), frames=())
        assert status == 413
    short = store.create_session(OWNER_ID, now=int(NOW), ttl=60)

    def interrupted():
        yield b" ", True
        store.revoke_session(short)
        yield json.dumps(body).encode(), False

    headers = (("origin", ORIGIN), ("cookie", f"{SESSION_COOKIE}={short}"), keyed[-1])
    status, _ = await asgi(app, "/api/issues", method="POST", headers=headers, frames=interrupted())
    assert status == 401


async def prove(root):
    store = AuthStore(root / "auth.db")
    browser, native, header = credentials(store)
    keyed = (*browser, header)
    issues = root / "issues.db"

    def start():
        return create_app(
            store, GitHubOAuth("synthetic-app", "synthetic-oauth", ORIGIN + "/auth/github/callback"),
            open_issue_db=lambda: open_db(issues), default_repo="lattice", clock=lambda: NOW,
        )

    async def send(body, expected=201, *, headers=keyed, path="/api/issues", method="POST"):
        status, raw = await asgi(app, path, method=method, headers=headers, frames=((json.dumps(body).encode(), False),))
        assert status == expected, (status, expected, path)
        return json.loads(raw) if raw else None

    app = start()
    project = (await send({"key": "APP", "name": "App"}, headers=browser, path="/api/projects"))["project"]
    words = {"projectId": project["id"], "title": "Title", "description": "Do this", "stage": "plan"}
    photo = {"name": "a.gif", "contentType": "image/gif", "data": base64.b64encode(b"GIF89a").decode()}
    pictures = [photo, photo | {"name": "b.gif"}]
    body = words | {"submissionId": "first", "pictures": pictures}
    large = photo | {"data": base64.b64encode(b"GIF89a".ljust(MAX_BYTES, b"x")).decode()}
    await send(body, 401, headers=(*native, header))
    await send(body, 400, headers=native)
    await send(body, 403, headers=(*browser, (header[0], "another")))
    await send(words, 400)
    await send(body | {"submissionId": " "}, 400)
    await send(body | {"pictures": [photo] * (MAX_PER_ISSUE + 1)}, 400)
    for invalid in ({"data": "!"}, {"contentType": "image/png"}, {"data": large["data"] + "YQ=="}):
        await send(body | {"pictures": [photo, photo | invalid]}, 400)
    await check_access(app, store, browser, keyed, body)
    with closing(open_db(issues)) as db:
        assert all(db.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,) for table in ("issues", "attachments", "issue_submissions"))

    await send(body)  # no reply retained by the caller
    app = start()
    issue = (await send(body | {"title": " Title "}))["issue"]
    assert issue["number"] == 1 and issue["status"] == "todo"
    ref = f"/api/issues/{issue['id']}"
    await send({"description": "edited"}, 200, method="PATCH", path=ref, headers=browser)
    assert (await send(body))["issue"]["description"] == "edited"
    for change in ({"description": "other"}, {"pictures": pictures[::-1]}, {"pictures": [large, pictures[1]]}):
        await send(body | change, 409)
    repeated = await asyncio.gather(*(send(body | {"submissionId": "second"}) for _ in range(4)))
    other, = {reply["issue"]["id"] for reply in repeated}
    assert other != issue["id"]
    with closing(open_db(issues)) as db:
        assert db.execute("SELECT count(*) FROM issues").fetchone() == (2,)
        for target in (issue["id"], other):
            assert db.execute("SELECT name, data FROM attachments WHERE issue_id = ? ORDER BY rowid", (target,)).fetchall() == [
                ("a.gif", b"GIF89a"), ("b.gif", b"GIF89a"),
            ]
    await send({}, 204, method="DELETE", path=ref, headers=browser)
    await send(body, 404)
    print("PASS lost response, restart, edits, concurrent retries, changed payload, deletion and independent identical submissions")

    ids = {(await send(words, headers=headers))["issue"]["id"] for headers in (browser, native)}
    assert len(ids) == 2
    maximum = await send(body | {"submissionId": "maximum", "pictures": [large] * MAX_PER_ISSUE})
    with closing(open_db(issues)) as db:
        assert db.execute("SELECT SUM(size) FROM attachments WHERE issue_id = ?", (maximum["issue"]["id"],)).fetchone() == (MAX_BYTES * MAX_PER_ISSUE,)
    print("PASS owner checks, unkeyed browser and native sends, invalid pictures write nothing, ordinary and expanded limits, maximum pictures")


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        asyncio.run(prove(Path(directory)))
