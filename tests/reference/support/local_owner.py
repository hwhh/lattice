"""A private file admits one local owner, with no OAuth or forwarder, on the installed API and exported UI."""

from base64 import b64decode
from contextlib import closing
import json
import os
import re
import subprocess
import sys

from http_oracle import ROOT, require
from support import browser
from support.api_server import available_port, request, serve
from support.skill_menu import typed
from support.ui_preview import private_copy
from support.ui_served import press, until, viewport

from lattice.state.database import open_db


def open_tab(tab, launch, port, host, log_checks):
    require(launch.stat().st_mode & 0o777 == 0o600, "private launch file")
    key = re.search(r'name="key" value="([\w-]+)"', launch.read_text())[1]
    log_checks.append(key)
    form = f"key={key}".encode()
    request(port, "POST", "/auth/local", 403, host=host, origin="https://other.test", body=form)
    tab.go(launch.as_uri())
    until(tab, 'location.href === "http://' + host + '/" && !!document.querySelector("textarea")', True, "open local UI")
    require(key not in launch.read_text(), "rotate the launch file")
    request(port, "POST", "/auth/local", 403, host=host, origin="null", body=form)
    cookie, = tab.call("Network.getCookies")["cookies"]
    require(cookie["httpOnly"] and cookie["sameSite"] == "Strict", "local cookie policy")
    proof = tab.evaluate('sessionStorage.getItem("lattice-local")')
    log_checks.extend((cookie["value"], proof))
    cookies = {cookie["name"]: cookie["value"]}
    extra = (("X-Lattice-Local", proof),)
    request(port, "GET", "/api/projects", 401, host=host, cookies=cookies)
    request(port, "GET", "/api/projects", 401, host=host, extra=extra)
    return dict(host=host, cookies=cookies, extra=extra)


def file_and_reload(tab, root, origin, issues, account):
    tab.go(origin + "/")
    typed(tab, "Summarize this folder")
    gif = root / "sample.gif"
    gif.write_bytes(b64decode("R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw=="))
    document = tab.call("DOM.getDocument")["root"]["nodeId"]
    node = tab.call("DOM.querySelector", nodeId=document, selector="input[type=file]")["nodeId"]
    tab.call("DOM.setFileInputFiles", files=[str(gif)], nodeId=node)
    until(tab, """!!document.querySelector('button[aria-label="Send"]:enabled')""", True, "ready to send")
    press(tab, 'button[aria-label="Send"]')
    until(tab, "location.pathname.startsWith('/issues/')", True, "opened filed issue")
    tab.go(tab.evaluate("location.href"))
    until(tab, "document.body.innerText.includes('Summarize this folder')", True, "issue after reload")
    until(tab, """!!document.querySelector('button[aria-label="More"]')""", True, "ask actions")
    press(tab, 'button[aria-label="More"]')
    picture = """[...document.querySelectorAll('[role="menuitem"]')].find(item => item.textContent.includes("picture"))"""
    until(tab, f"!!{picture}", True, "picture action")
    tab.evaluate(f"{picture}.click()")
    until(tab, """document.querySelector('img[alt="sample.gif"]')?.naturalWidth""", 1, "owner can see the picture")
    with closing(open_db(issues)) as db:
        require(db.execute("SELECT count(*) FROM issues").fetchone() == (1,), "filed exactly one issue")
        require(db.execute("SELECT owner FROM issue_submissions").fetchall() == [(account["ownerId"],)], "owner keyed submission")


def proof(root, binary):
    port = available_port()
    host = f"127.0.0.1:{port}"
    origin = "http://" + host
    issues = root / "issues.db"
    open_db(issues).close()
    issues.chmod(0o600)
    launch = root / "open.html"
    env = {"HOME": str(root), "PATH": os.defpath}
    base = [sys.executable, "-I", "-m", "lattice.api", "--issue-db", issues, "--port", str(port)]
    local = ["--local-launch", launch]
    for flags in ([], local):
        bad = subprocess.run([*base, *flags, "--github-client-id", "partial"], env=env, cwd=root, capture_output=True, timeout=10)
        require(bad.returncode == 2 and not launch.exists(), "refuse partial OAuth and mixed local/remote settings")

    command = [*base, *local, "--ui-dir", private_copy(ROOT / "out", root)]
    log_checks = []
    with browser.launched(binary) as chrome:
        tab = chrome.open()
        viewport(tab, 1280)
        with serve(command, root, env, port, log_checks):
            request(port, "GET", "/", 303, host=host)
            request(port, "GET", "/auth/session", 401, host=host)
            request(port, "GET", "/auth/session", 400, host="other.test")
            request(port, "GET", "/auth/native/login", 404, host=host)
            original = launch.read_bytes()
            for duplicate in (command, [*command, "--port", str(available_port())]):
                refused = subprocess.run(duplicate, env=env, cwd=root, capture_output=True, timeout=10)
                require(refused.returncode == 2 and launch.read_bytes() == original, "duplicate preserves active launch")
            auth = open_tab(tab, launch, port, host, log_checks)
            account = json.loads(request(port, "GET", "/auth/session", 200, **auth)[1])
            require(account["role"] == "owner" and account["local"], "local owner session")
            project = {"key": "APP", "name": "App"}
            request(port, "POST", "/api/projects", 403, **auth, origin="http://localhost", body=project)
            request(port, "POST", "/api/projects", 201, **auth, origin=origin, body=project)
            file_and_reload(tab, root, origin, issues, account)
        with serve(command, root, env, port, log_checks):
            request(port, "GET", "/auth/session", 401, **auth)
            auth = open_tab(tab, launch, port, host, log_checks)
            require(json.loads(request(port, "GET", "/auth/session", 200, **auth)[1]) == account, "stable owner across restart")
            press(tab, 'button[aria-label="Settings"]')
            until(tab, "document.body.innerText.includes('Signed in locally')", True, "local owner settings")
            require("People" not in tab.text().splitlines(), "no remote membership controls")
            request(port, "POST", "/auth/logout", 204, **auth, origin=origin)
            request(port, "GET", "/api/projects", 401, **auth)
    print("PASS private local launch, owner reload and filing, replay, port isolation, host, origin, restart, logout")
