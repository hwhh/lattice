"""Drive an installed headless Chrome or Chromium from the standard library: Chrome DevTools Protocol over `--remote-debugging-pipe`.

Chrome reads NUL-terminated JSON commands from its fd 3 and writes replies and events to its fd 4. LATTICE_BROWSER names the
binary; else the first standard install path that exists. A missing browser is an exit 1, never a skip."""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import select
import shutil
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic

MAC = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
NAMES = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser")


# A layout-taking scrollbar on the document, as on Windows, Linux or a Mac with a mouse: the app's thin scrollbars overlay in
# headless Chrome on a Mac, and the standard properties outrank ::-webkit-scrollbar, so both are reset on the document.
CLASSIC = """document.head.insertAdjacentHTML('beforeend', `<style id="classic">html { scrollbar-width: auto !important;
  scrollbar-color: auto !important } ::-webkit-scrollbar { width: 15px }</style>`)"""


def find():
    """The browser binary, or SystemExit (exit 1) naming what was looked for."""
    named = os.environ.get("LATTICE_BROWSER")
    if named:
        if not os.access(named, os.X_OK) or not Path(named).is_file():
            raise SystemExit(f"LATTICE_BROWSER names {named}, which is not an executable file")
        return named
    found = next((path for path in (MAC, *map(shutil.which, NAMES)) if path and os.access(path, os.X_OK)), None)
    if found is None:
        raise SystemExit(f"no Chrome or Chromium found at {MAC} or on PATH as {', '.join(NAMES)}; set LATTICE_BROWSER")
    return found


class Tab:
    def __init__(self, browser, session):
        self.browser, self.session, self.navigated = browser, session, 0

    def call(self, method, **params):
        return self.browser.call(method, params, self)

    def go(self, url):
        self.call("Page.navigate", url=url)
        self.browser.wait_for("Page.loadEventFired")

    def evaluate(self, expression):
        done = self.call("Runtime.evaluate", expression=expression, returnByValue=True)
        if "exceptionDetails" in done:
            raise RuntimeError(f"the page threw: {done['exceptionDetails']}")
        return done["result"].get("value")

    def text(self):
        return self.evaluate("document.body.innerText")

    def navigations(self):
        """Main-frame navigations so far; the round trip first reads every event Chrome sent before it."""
        self.evaluate("1")
        return self.navigated


class Browser:
    def __init__(self, binary, profile):
        # Lifted off fd 3 and 4 so the child's dup2 below never overwrites one of them.
        to_chrome, self.commands = (fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 5) for fd in os.pipe())
        self.events, from_chrome = (fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 5) for fd in os.pipe())

        def wire():
            os.dup2(to_chrome, 3)
            os.dup2(from_chrome, 4)

        self.process = subprocess.Popen(
            # --no-sandbox: CI containers deny the user namespaces Chrome's sandbox needs; the test only loads its own local preview.
            [binary, "--headless=new", "--remote-debugging-pipe", f"--user-data-dir={profile}", "--no-first-run",
             "--no-default-browser-check", "--disable-gpu", "--use-mock-keychain", "--no-sandbox", "about:blank"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, pass_fds=(3, 4), preexec_fn=wire,
            # Chrome puts its singleton socket under TMPDIR and aborts past the 107-byte socket path limit, as under CI's temp dir.
            env={**os.environ, "TMPDIR": str(profile)})
        os.close(to_chrome)
        os.close(from_chrome)
        self.buffer, self.next, self.tab = b"", 0, None

    def send(self, method, params, tab=None):
        self.next += 1
        message = {"id": self.next, "method": method, "params": params, **({"sessionId": tab.session} if tab else {})}
        os.write(self.commands, json.dumps(message).encode() + b"\0")
        return self.next

    def read(self, seconds=30):
        """The next message from Chrome; navigations are counted as they pass."""
        end = monotonic() + seconds
        while b"\0" not in self.buffer:
            if not select.select([self.events], [], [], max(end - monotonic(), 0))[0]:
                raise TimeoutError("Chrome sent nothing")
            data = os.read(self.events, 65536)
            if not data:
                raise ConnectionError("Chrome closed its pipe")
            self.buffer += data
        raw, _, self.buffer = self.buffer.partition(b"\0")
        message = json.loads(raw)
        if message.get("method") == "Page.frameNavigated" and "parentId" not in message["params"]["frame"] and self.tab:
            self.tab.navigated += 1
        return message

    def call(self, method, params=None, tab=None):
        wanted = self.send(method, params or {}, tab)
        while (message := self.read()).get("id") != wanted:
            pass
        if "error" in message:
            raise RuntimeError(f"{method}: {message['error']}")
        return message["result"]

    def wait_for(self, method):
        while self.read().get("method") != method:
            pass

    def open(self):
        """A new tab with page events on."""
        target = self.call("Target.createTarget", {"url": "about:blank"})["targetId"]
        attached = self.call("Target.attachToTarget", {"targetId": target, "flatten": True})
        self.tab = Tab(self, attached["sessionId"])
        self.tab.call("Page.enable")
        return self.tab

    def close(self):
        try:
            self.call("Browser.close")
        except (ConnectionError, TimeoutError):
            pass
        finally:
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=10)
            os.close(self.commands)
            os.close(self.events)


@contextmanager
def launched(binary):
    """A headless browser on a temporary profile, closed (and the profile removed) on the way out."""
    with TemporaryDirectory(prefix="lattice-browser-", dir="/tmp") as profile:
        browser = Browser(binary, profile)
        try:
            yield browser
        finally:
            browser.close()
