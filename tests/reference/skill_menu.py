"""Prove the composer's '/' skill menu and the ask page's skill label in the built UI (`pnpm build`: out/) on the real API.

k10: one headless Chrome tab (support/browser.py) through ui_preview's forwarder (the owner's cookie). '/' at the start of an empty
composer opens a listbox of the five modes; '/de' then Enter shows a removable Debug pill, and Send creates an issue whose
executionSettings is {"skill": "debug"}. Once its plan run records the forced route, its ask page says "Debug · chosen by you", still
after a PATCH replaces the issue's executionSettings. An unforced ask whose plan run picked refactor says "Refactor · picked by
Lattice". Bad input: '/' typed mid-text opens no menu; '/xyz' then Enter picks nothing, and Send files '/xyz…' as literal text with no
executionSettings and no label. No out/index.html exits 1."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from time import sleep, time
from types import SimpleNamespace

from http_oracle import ROOT, require
from support import browser
from support.ui_preview import Seeder, api, forwarder

OPTIONS = SimpleNamespace(failing=None, refuse_answers=None, delay_answers=0, no_session=False)
OPTIONS_TEXT = """[...document.querySelectorAll('[role="listbox"][aria-label="Skills"] [role="option"]')].map((o) => o.innerText.split("\\n")[0])"""
TEXT = "document.querySelector('textarea').value"
PILL = "document.querySelector('button[aria-label=\"Remove skill Debug\"]') !== null"
KEYS = {"Enter": 13, "Escape": 27, "ArrowDown": 40}


def until(tab, expression, wanted, what, seconds=15):
    end = time() + seconds
    while (found := tab.evaluate(expression)) != wanted:
        require(time() < end, f"{what}: {found!r}")
        sleep(0.1)


def press(tab, key, modifiers=0):
    """A real key press on the focused element; an Enter nobody handles types a newline, as in a browser."""
    code = KEYS[key]
    text = {"text": "\r"} if key == "Enter" and not modifiers else {}
    tab.call("Input.dispatchKeyEvent", type="keyDown", key=key, code=key, windowsVirtualKeyCode=code, modifiers=modifiers, **text)
    tab.call("Input.dispatchKeyEvent", type="keyUp", key=key, code=key, windowsVirtualKeyCode=code, modifiers=modifiers)


def typed(tab, text):
    """The composer's text replaced by `text`, typed as a user would."""
    tab.evaluate("document.querySelector('textarea').focus()")
    tab.call("Input.dispatchKeyEvent", type="keyDown", key="a", code="KeyA", commands=["selectAll"])
    tab.call("Input.dispatchKeyEvent", type="keyUp", key="a", code="KeyA")
    tab.call("Input.insertText", text=text)


def composer(tab):
    tab.go(f"http://{tab.authority}/")
    until(tab, "!!document.querySelector('textarea') && !!document.querySelector('button[aria-label^=\"Project: B\"]')", True,
          "the composer never loaded its project")


def sent(tab, seed):
    """Send, then the issue the page opened, as the API reads it back."""
    until(tab, "(() => { const send = document.querySelector('button[aria-label=\"Send\"]'); send?.click(); return !!send && !send.disabled; })()",
          True, "Send was not enabled")
    until(tab, "location.pathname.startsWith('/issues/')", True, "Send did not open the new ask")
    return seed.call("GET", f"/api/issues/{tab.evaluate('location.pathname').rsplit('/', 1)[1]}")["issue"]


def label(tab, issue, wanted):
    tab.go(f"http://{tab.authority}/issues/{issue['identifier']}")
    until(tab, f"document.body.innerText.includes({json.dumps(issue['title'])})", True, f"{issue['identifier']}'s page never loaded")
    if wanted:
        until(tab, f"document.body.innerText.includes({json.dumps(wanted)})", True, f"{issue['identifier']}'s page never said {wanted!r}")
        return
    sleep(0.5)
    text = tab.text()
    require("chosen by you" not in text and "picked by Lattice" not in text, f"{issue['identifier']} has a skill label: {text!r}")


def literal_ask(tab, seed, shoot):
    """The five modes on '/'; Escape closes them; '/' mid-text and an unmatched /word open nothing: the /word is filed as literal text."""
    composer(tab)
    typed(tab, "/")
    until(tab, OPTIONS_TEXT, ["Debug", "Refactor", "Tests", "Answer", "Audit"], "'/' did not list exactly the five modes")
    shoot(tab, "menu-open")
    press(tab, "Escape")
    until(tab, OPTIONS_TEXT, [], "Escape did not close the menu")
    typed(tab, "Fix the export /de")
    sleep(0.3)
    require(tab.evaluate(OPTIONS_TEXT) == [], "'/' typed mid-text opened the menu")
    typed(tab, "/xyz")
    until(tab, TEXT, "/xyz", "the composer did not hold /xyz")
    require(tab.evaluate(OPTIONS_TEXT) == [], "'/xyz' matched a skill")
    press(tab, "Enter")
    tab.call("Input.insertText", text="stays literal")
    until(tab, TEXT, "/xyz\nstays literal", "Enter on an unmatched /word did not stay literal text")
    require(not tab.evaluate(PILL), "an unmatched /word made a pill")
    literal = sent(tab, seed)
    require(literal["description"] == "/xyz\nstays literal" and not literal.get("executionSettings"),
            f"the literal ask was filed as {literal['description']!r} with settings {literal.get('executionSettings')!r}")
    return literal


def forced_ask(tab, seed, shoot):
    """'/de' then Enter: a Debug pill, and the ask filed with the skill forced."""
    composer(tab)
    typed(tab, "/de")
    until(tab, OPTIONS_TEXT, ["Debug"], "'/de' did not filter to Debug")
    press(tab, "Enter")
    until(tab, f"[{PILL}, {TEXT}]", [True, ""], "Enter did not pick Debug as a pill and clear the token")
    tab.call("Input.insertText", text="The export crashes on empty rows.")
    shoot(tab, "pill")
    forced = sent(tab, seed)
    require(forced["executionSettings"] == {"skill": "debug"}, f"the forced ask's settings are {forced['executionSettings']!r}")
    return forced


def proof(scratch, binary, shoot=lambda tab, name: None):
    with api(scratch, ROOT / "out") as (port, session, _, db):
        seed = Seeder(port, session, db)
        beacon = seed.project("BEACON", "Beacon")
        picked = seed.ask(beacon, "Tidy the parser", "plan")
        seed.publish(picked, {"p1": ("Split the parser module", "build")}, shown={"skill": "refactor", "skillForced": False})
        proxy = forwarder(port, session, OPTIONS)
        Thread(target=proxy.serve_forever, daemon=True).start()
        try:
            with browser.launched(binary) as chrome:
                tab = chrome.open()
                tab.authority = proxy.authority
                tab.call("Emulation.setDeviceMetricsOverride", width=1280, height=820, deviceScaleFactor=2, mobile=False)
                literal = literal_ask(tab, seed, shoot)
                seed.advance(literal, "plan", "build", {"scope": {"goal": "Answer it"}})  # routed with no skill recorded
                forced = forced_ask(tab, seed, shoot)
                seed.advance(forced, "plan", "build", {"scope": {"goal": "Fix the crash"}, "skill": "debug", "skillForced": True})
                seed.call("PATCH", f"/api/issues/{forced['id']}", body={"executionSettings": {"maxBlocks": 3}})
                require(seed.call("GET", f"/api/issues/{forced['id']}")["issue"]["executionSettings"] == {"maxBlocks": 3, "skill": "debug"},
                        "the PATCH dropped the forced skill")
                label(tab, forced, "Debug · chosen by you")
                shoot(tab, "label-chosen")
                label(tab, picked, "Refactor · picked by Lattice")
                shoot(tab, "label-picked")
                label(tab, literal, None)
        finally:
            proxy.shutdown()
            proxy.server_close()
    print("PASS '/' opened the five modes (no Plan & build); '/de' then Enter made a Debug pill and Send filed executionSettings {\"skill\": \"debug\"}; "
          "its page said 'Debug · chosen by you' after a PATCH replaced its settings; a picked refactor said 'Refactor · picked by Lattice'")
    print("PASS '/' mid-text opened nothing; '/xyz' then Enter picked nothing and was filed as literal text with no settings and no label")


if __name__ == "__main__":
    binary = browser.find()
    if not (ROOT / "out/index.html").is_file():
        raise SystemExit("no built UI at out/index.html: run pnpm build first")
    with TemporaryDirectory(prefix="lattice-skill-menu-") as directory:
        proof(Path(directory).resolve(), binary)
