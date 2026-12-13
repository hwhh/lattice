"""Prove the ask page is one conversation in the built UI (`pnpm build`: out/) on the real API.

One headless Chrome tab (support/browser.py) through ui_preview's forwarder (the owner's cookie), with work, parks and replies written
through the local queue as the worker writes them.
k6: the request, the plan line, what happened, messages, a reply and an open question read top to bottom in time order in one thread, which
opens on the question; a click answers it there and the answer stays. A finished ask's answer and a backlog ask's Queue work and Close are
in the thread; the message box stays in the window while the thread scrolls; the only tabs are the work panel's. Bad input: a message
holding a script tag is text; at 375 px a 400-character reply is readable to its end above the box and nothing overflows sideways.
k7: a draft survives a reload, and an earlier slow send; a reader who scrolled up is not moved by a new row, by rows above them that go or change, nor by a long request or a pane they open, but is taken to their own
message or answer; one at the end follows. Bad input: a 503 keeps the
draft and says so; a double Enter sends once, Shift+Enter is a new line and an Enter that confirms an IME composition sends nothing.
k8: a message owed a reply says Replying…, or that the team is paused or stopped, until the reply arrives in the open page. Bad input: a
member's session sees the thread with no message box or action buttons, and its POST is a 403. Run by live_ui.py, which needs out/index.html."""

import asyncio
import json
import re
from threading import Thread
from time import sleep
from types import SimpleNamespace

from http_oracle import ROOT, require
from support import browser
from support.skill_menu import press, typed, until
from support.ui_preview import BEAT, Seeder, api, forwarder

from lattice.localqueue.queue import LOCAL_AGENT, LocalQueue
from lattice.state.queue import QueueScope
from lattice.worker.dispatcher_models import DispatcherReport

THREAD = """document.querySelector('section[aria-label="Conversation"]')"""
TEXT = f"{THREAD}?.innerText ?? ''"
BOX = """document.querySelector('textarea[aria-label="Message the team"]')"""
BUTTONS = f"[...{THREAD}.querySelectorAll('button')].map((button) => button.innerText || button.ariaLabel)"
# Whether the message box, and the last row above it, are wholly in the window.
BOX_SHOWN = f"(({{ top, bottom }}) => top >= 0 && bottom <= innerHeight)({BOX}.getBoundingClientRect())"
SETTLED = "new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(() => done(Math.round(scrollY)))))"
MARKUP = "<script>window.__ran = true</script> and <b>bold</b>"
LONG_REPLY = ("Yes. The check ran twenty thousand invoices in six seconds. " * 7)[:393].rstrip().ljust(393, ".") + " THEEND"
QUESTION = "How long should an emailed link work?"


class World:
    """One seeded folder, its worker's reports and the replies it writes."""

    def __init__(self, seed):
        self.seed, self.folder = seed, seed.project("BEACON", "Billing app")
        self.queue = LocalQueue(seed.issue_db, seed.config, QueueScope(LOCAL_AGENT, "beacon"))

    def team(self, state):
        self.queue.report(DispatcherReport(agent=LOCAL_AGENT, state=state, intervalSeconds=BEAT))

    def say(self, ask, text):
        return self.seed.call("POST", f"/api/issues/{ask['id']}/comments", 201, {"body": text, "notifyPm": True})["comment"]

    def reply(self, message, text):
        require(self.queue.reply(message["id"], text, author_role="pm") is not None, "the reply was refused")

    def sent(self, ask):
        return [comment["body"] for comment in self.seed.call("GET", f"/api/issues/{ask['id']}")["comments"] if comment["authorRole"] == "owner"]


def running(world):
    """Three parts in a row: two merged with a message and its reply between them, the third parked on a question after a message of markup."""
    seed = world.seed
    ask = seed.ask(world.folder, "Export invoices", "plan",
                   description="Let customers export their invoices from the billing page, as CSV or PDF. Email a big export instead.")
    parts = seed.publish(ask, {"a": ("Make the export", "build"), "b": ("CSV and PDF files", "build"), "c": ("Email big exports", "build")},
                         [("b", "a"), ("c", "b")], said="I split this into three parts: the export, the two file types, then email for big exports.")
    seed.ship(parts["a"], 11)
    world.reply(world.say(ask, "Will this be ok for customers with thousands of invoices?"), LONG_REPLY)
    seed.ship(parts["b"], 12)
    world.reply(world.say(ask, MARKUP), "That is only text here.")
    seed.park(parts["c"], "build", "needs-input", "One question", [
        {"q": QUESTION, "options": ["7 days", "24 hours"], "recommendation": "7 days", "blocking": True}])
    return ask


def opened(tab, ask, wanted):
    tab.go(f"http://{tab.authority}/issues/{ask['identifier']}")
    until(tab, f"({TEXT}).includes({json.dumps(wanted)})", True, f"{ask['identifier']}'s thread never showed {wanted!r}")


def settled(tab):
    return tab.call("Runtime.evaluate", expression=SETTLED, awaitPromise=True, returnByValue=True)["result"]["value"]


def size(tab, width, height=900):
    tab.call("Emulation.setDeviceMetricsOverride", width=width, height=height, deviceScaleFactor=2, mobile=width < 1024)  # a phone on its side too


def shown(words):
    """JS: whether the thread's paragraph of exactly these words is in the window, above the box."""
    return (f"(({{ top, bottom }}) => top >= 0 && bottom <= {BOX}.getBoundingClientRect().top)([...{THREAD}.querySelectorAll('p')]"
            f".findLast((p) => p.innerText === {json.dumps(words)})?.getBoundingClientRect() ?? {{ top: -1 }})")


def hold(tab, condition):
    """Hold the page's requests that meet `condition` (JS on `path` and `method`) until `window.__go()`."""
    tab.evaluate(f"""(() => {{ const send = window.fetch, held = new Promise((go) => {{ window.__go = go; }});
  window.fetch = (path, options) => {{ const method = options?.method ?? 'GET'; return {condition} ? held.then(() => send(path, options)) : send(path, options); }}; }})()""")


def in_order(tab, *wanted):
    text = tab.evaluate(TEXT)
    places = [text.find(line) for line in wanted]
    require(-1 not in places and places == sorted(places), f"not one thread in time order: {list(zip(wanted, places))} in {text!r}")


def one_thread(tab, world, ask, shoot):
    """k6 on the running ask; ends with its question answered."""
    size(tab, 1440, 700)
    opened(tab, ask, QUESTION)
    in_order(tab, "Let customers export", "I split this into three parts", "Make the export", "Will this be ok", "THEEND", "CSV and PDF files",
             MARKUP, "That is only text here.", QUESTION)
    require(tab.evaluate("window.__ran") is None, "a message's script ran")
    require(tab.evaluate("[...document.querySelectorAll('[role=tab]')].map((tab) => tab.innerText)") == ["Map", "Plan", "Evidence"], "the page has other tabs")
    until(tab, """(({ top, bottom }) => top >= 0 && bottom <= innerHeight)(document.querySelector('[data-asks]').getBoundingClientRect())""", True,
          "the page did not open on the question")
    for at in ("0", "300", "document.body.scrollHeight"):
        tab.evaluate(f"scrollTo(0, {at})")
        settled(tab)
        require(tab.evaluate(BOX_SHOWN), f"the message box left the window at scroll {at}")
    require(tab.evaluate("scrollY") > 300, "the thread did not scroll")
    for name, width, height in (("question-1440", 1440, 900), ("question-375", 375, 812)):
        size(tab, width, height)
        opened(tab, ask, QUESTION)
        settled(tab)
        shoot(tab, name)
    require(tab.evaluate("document.documentElement.scrollWidth") <= 375, "the page overflows sideways at 375 px")
    require("2 of 3 parts done. 1 waiting for you." in tab.evaluate(TEXT), "the line above the box does not say that a part waits for the owner")
    other = f"[...{THREAD}.querySelectorAll('button')].find((button) => button.innerText === 'Something else')"
    tab.evaluate(f"{other}.click()")
    until(tab, f"{other}.parentElement.parentElement.querySelector('form')?.getBoundingClientRect().bottom <= {BOX}.getBoundingClientRect().top", True,
          "the box for the owner's own answer opened under the message box")
    tab.evaluate(f"{other}.click()")
    for number in range(4):
        world.reply(world.say(ask, f"Meanwhile {number}"), LONG_REPLY)
    until(tab, f"({TEXT}).split('THEEND').length", 6, "the messages after the question never arrived")
    tab.evaluate("document.querySelector('[data-asks]').scrollIntoView()")
    settled(tab)
    tab.evaluate(f"""[...{THREAD}.querySelectorAll('button')].find((button) => button.innerText.startsWith('7 days')).click()""")
    until(tab, f"/You answered\\s+{re.escape(QUESTION)}\\s+7 days/.test({TEXT})", True, "the answer did not stay in the thread")
    until(tab, shown(QUESTION), True, "the owner's answer, with messages after its question, was not brought into view")


def readable_reply(tab, world, ask, shoot):
    """A 400-character reply as the last row at 375 px: the page opens at its end, whose last words are not under the box."""
    world.reply(world.say(ask, "And a really big one?"), LONG_REPLY)
    size(tab, 375, 812)
    opened(tab, ask, "And a really big one?")
    until(tab, f"""(() => {{ const reply = [...{THREAD}.querySelectorAll('p')].findLast((p) => p.innerText.endsWith('THEEND')), range = document.createRange();
  range.setStart(reply.firstChild, {len(LONG_REPLY)} - 6); range.setEnd(reply.firstChild, {len(LONG_REPLY)});
  const {{ left, top, width, height }} = range.getBoundingClientRect();
  return document.elementFromPoint(left + width / 2, top + height / 2) === reply; }})()""", True, "the end of a 400-character reply cannot be read at 375 px")
    require(tab.evaluate("document.documentElement.scrollWidth") <= 375, "the page overflows sideways at 375 px")
    shoot(tab, "running-375")


def following(tab, world, ask):
    """k7: at the end a new row is followed; scrolled up, the reader stays."""
    size(tab, 1440, 700)
    opened(tab, ask, "And a really big one?")
    settled(tab)
    message = world.say(ask, "First new row")
    until(tab, f"{shown('First new row')} && {shown('Replying…')}", True, "a reader at the end did not follow the new row and its Replying line")
    world.reply(message, "Its reply")
    until(tab, shown("Its reply"), True, "a reader at the end did not follow the reply")
    end = settled(tab)
    tab.evaluate("scrollBy(0, -80)")
    before = settled(tab)
    world.say(ask, "Second new row")
    until(tab, f"({TEXT}).includes('Second new row')", True, "the second row never arrived")
    require(settled(tab) == before == end - 80, f"a new row moved a reader who had scrolled up from {before} to {tab.evaluate('scrollY')}")


def turned(tab, world):
    """k7: a phone turned on its side and back leaves the reader where they were: at the end, following what comes next, or at the row they read."""
    ask = world.seed.ask(world.seed.project("CINDER", "Cinder"), "Keep the invoices", "build")
    for number in range(16):
        world.reply(world.say(ask, f"Question {number}"), LONG_REPLY)
    size(tab, 375, 812)
    opened(tab, ask, "Question 15")
    settled(tab)
    end = f"Math.round({THREAD}.getBoundingClientRect().bottom - innerHeight) || 0"  # -0 is no number to Python
    row = f"Math.round([...{THREAD}.querySelectorAll('[data-row]')].find((row) => row.innerText.includes('Question 14')).getBoundingClientRect().top)"
    for place, up in ((row, 600), (end, 0)):
        tab.evaluate(f"{THREAD}.scrollIntoView({{ block: 'end' }}); scrollBy(0, -{up})")
        settled(tab)
        before = tab.evaluate(place)
        for width, height in ((812, 375), (375, 812)):
            size(tab, width, height)
            until(tab, "innerWidth", width, "the phone did not turn")
            settled(tab)
        require(abs(tab.evaluate(place) - before) <= 2, f"turning the phone and back took a reader {up} px from the end from {before} to {tab.evaluate(place)}")
    world.say(ask, "After the turn")
    until(tab, shown("After the turn"), True, "a reader at the end did not follow the row after turning the phone")


def held(tab, world):
    """k7: rows above a reader in the middle go or change, and what they read stays where it is on screen."""
    seed = world.seed
    ask = seed.ask(seed.project("HARBOR", "Ferry times"), "Show the next ferry", "build")
    queue, claim = seed.claim(ask, "build")
    early = world.say(ask, "An early message")
    for number in range(8):
        world.reply(world.say(ask, f"Question {number}"), LONG_REPLY)
    size(tab, 1440)
    opened(tab, ask, "Question 7")
    reading = f"[...{THREAD}.querySelectorAll('p')].find((p) => p.innerText === 'Question 4')"
    until(tab, f"({TEXT}).includes('Replying…')", True, "the early message was not owed a reply")
    tab.evaluate(f"{reading}.scrollIntoView({{ block: 'center' }})")
    settled(tab)
    place = f"Math.round({reading}.getBoundingClientRect().top)"
    before = tab.evaluate(place)
    rows = f"[...{THREAD}.querySelectorAll('[data-row]')].map((row) => row.innerText)"
    require(tab.evaluate(f"{rows}[0]") == "Building", "the running build is not the first row")
    asyncio.run(queue.complete(ask["id"], claim.token, "advanced", "advanced", {"pr": 31}, next_stage="verify"))
    until(tab, f"{rows}.at(-1)", "Built", "the finished build did not move to the end")
    settled(tab)
    require(abs(tab.evaluate(place) - before) <= 1, f"a row above the reader moved away and took them from {before} to {tab.evaluate(place)}")
    world.reply(early, "A late reply")
    until(tab, f"({TEXT}).includes('Replying…')", False, "the early message's line stayed after its reply")
    settled(tab)
    require(abs(tab.evaluate(place) - before) <= 1, f"a line above the reader went away and took them from {before} to {tab.evaluate(place)}")
    for number in range(4):
        world.reply(world.say(ask, f"Then {number}"), LONG_REPLY)
    size(tab, 375, 812)
    opened(tab, ask, "Then 3")
    line = f"[...{THREAD}.querySelectorAll('a')].find((link) => link.innerText === 'Built')"
    tab.evaluate(f"{line}.scrollIntoView({{ block: 'center' }})")
    settled(tab)
    before = tab.evaluate(f"{line}.getBoundingClientRect().top")
    tab.evaluate(f"{line}.click()")
    until(tab, f"!!document.querySelector('aside') && {THREAD}.clientWidth === 0", True, "a line did not open its pane over the page at 375 px")
    sleep(5)  # one poll
    tab.evaluate("document.querySelector('aside button[aria-label=Close]').click()")
    until(tab, "!!document.querySelector('aside')", False, "the pane did not close")
    settled(tab)
    after = tab.evaluate(f"{line}.getBoundingClientRect().top")
    require(abs(after - before) <= 2, f"opening and closing a line's pane at 375 px took the reader from {before} to {after}")
    tab.evaluate("scrollTo(0, document.body.scrollHeight)")  # on to the panel under the thread
    settled(tab)
    panel = "Math.round(document.querySelector('[role=tablist]').getBoundingClientRect().top)"
    before = tab.evaluate(panel)
    world.say(ask, "While they read the panel")
    until(tab, f"({TEXT}).includes('While they read the panel')", True, "the row never arrived")
    settled(tab)
    require(abs(tab.evaluate(panel) - before) <= 2, f"a new row moved the panel a reader had in view from {before} to {tab.evaluate(panel)}")


def arriving(tab, world):
    """k7: a question's answer arrives for a reader at the end of a thread taller than the window: they follow it, and what comes after."""
    seed = world.seed
    ask = seed.ask(world.folder, "How do refunds work?", "answer")
    queue, claim = seed.claim(ask, "answer")
    for number in range(6):
        world.reply(world.say(ask, f"Question {number}"), LONG_REPLY)
    size(tab, 1440)
    opened(tab, ask, "Question 5")
    require(settled(tab) > 0, "the thread is not taller than the window")
    hold(tab, "path.endsWith('/runs')")
    asyncio.run(queue.complete(ask["id"], claim.token, "done", "done", {"verdict": "answered", "answers": [{"answer": LONG_REPLY, "evidence": ["src/refunds.ts:1"]}]}))
    until(tab, f"({TEXT}).includes('Loading answer…')", True, "the finished question is not loading its answer")
    settled(tab)
    tab.evaluate("window.__go()")
    until(tab, f"({TEXT}).includes('src/refunds.ts:1')", True, "the answer never arrived")
    until(tab, f"document.querySelector('section[aria-label=Answer]').getBoundingClientRect().bottom <= {BOX}.getBoundingClientRect().top", True,
          "a reader at the end did not follow the answer")
    world.say(ask, "After the answer")
    until(tab, shown("After the answer"), True, "a reader at the end did not follow the row after the answer")


def opened_up(tab, world):
    """k7: a long request opened with Show more stays where the reader opened it, through the next polls."""
    ask = world.seed.ask(world.folder, "Keep the totals", "build", description="Every step of the billing page keeps the same totals. " * 40)
    more = f"[...{THREAD}.querySelectorAll('button')].find((button) => button.innerText === 'Show more').click()"
    opened(tab, ask, "Show more")
    tab.evaluate(browser.CLASSIC)
    settled(tab)
    require(tab.evaluate("document.documentElement.scrollHeight <= innerHeight"), "the closed request does not fit the window")
    tab.evaluate(more)
    sleep(0.5)
    require(tab.evaluate("[document.documentElement.scrollHeight > innerHeight, scrollY]") == [True, 0],
            f"opening a request that outgrows the window took the reader to {tab.evaluate('scrollY')} as the scrollbar came")
    for number in range(3):
        world.reply(world.say(ask, f"Question {number}"), LONG_REPLY)
    opened(tab, ask, "Question 2")
    tab.evaluate("scrollTo(0, 0)")
    settled(tab)
    tab.evaluate(more)
    sleep(5)  # the page polls every 4 s
    require(tab.evaluate("scrollY") == 0, f"opening a long request took the reader to {tab.evaluate('scrollY')} at the next poll")


def sending(tab, world, ask, proxy):
    """k7: the draft through a reload and a 503, then one message for a double Enter."""
    box = f"{BOX}?.value"
    typed(tab, "Put the button")
    press(tab, "Enter", modifiers=8)
    tab.call("Input.insertText", text="at the top")
    draft = "Put the button\nat the top"
    until(tab, box, draft, "Shift+Enter did not add a line")
    before = world.sent(ask)
    opened(tab, ask, "Second new row")
    until(tab, box, draft, "the draft did not survive a reload")
    tab.evaluate(f"{BOX}.focus(); {BOX}.dispatchEvent(new KeyboardEvent('keydown', {{ key: 'Enter', isComposing: true, bubbles: true }}))")
    sleep(0.5)
    posts = "performance.getEntriesByType('resource').filter((entry) => entry.name.endsWith('/comments')).length"
    require(tab.evaluate(posts) == 0, "an Enter that confirms an IME composition sent the message")
    proxy.options.failing = ("POST", re.compile(r"/comments$"))
    press(tab, "Enter")
    until(tab, f"({TEXT}).includes('Preview fault: this call fails')", True, "a refused message said nothing")
    require(tab.evaluate(posts) == 1, "the refused message was not one POST")
    require(tab.evaluate(box) == draft and world.sent(ask) == before, "a 503 lost the draft or stored a message")
    proxy.options.failing = None
    tab.evaluate("scrollTo(0, 100)")
    require(settled(tab) == 100, "the thread did not scroll up before the message was sent")
    press(tab, "Enter")
    press(tab, "Enter")
    until(tab, box, "", "a sent message stayed in the box")
    sleep(0.5)
    until(tab, shown(draft), True, "the owner's own message, sent while scrolled up, was not brought into view")
    require(world.sent(ask) == [*before, draft], f"a double Enter sent {world.sent(ask)[len(before):]!r}")
    hold(tab, "method === 'GET'")
    typed(tab, "By the button")
    tab.evaluate("(() => { const send = document.querySelector('[aria-label=Send]'); send.focus(); send.click(); })()")
    until(tab, f"[{box}, document.activeElement === {BOX}]", ["", True], "Send took the focus from the box, or a saved message waited for the next read to leave it")
    typed(tab, "Typed right after")
    require(tab.evaluate(box) == "Typed right after", "what the owner typed once the message was saved was dropped")
    press(tab, "Enter")
    until(tab, box, "", "the second message waited for the next read")
    require(world.sent(ask)[-2:] == ["By the button", "Typed right after"], f"two messages in a row sent {world.sent(ask)[-2:]!r}")
    tab.evaluate("window.__go()")
    until(tab, f"({TEXT}).includes('By the button')", True, "the message sent with the button never arrived")
    proxy.options.failing = ("GET", re.compile(r"/api/issues/[^/]+$"))
    until(tab, f"({TEXT}).includes('Couldn’t load the messages.') && ({TEXT}).includes('By the button')", True, "a failed refresh of the messages said nothing", 30)
    proxy.options.failing = None
    until(tab, f"({TEXT}).includes('Couldn’t load the messages.')", False, "the failure stayed after the messages were read again")


def unread(tab, world, proxy):
    """Bad input for k6: the messages never load. The rest of the thread stays through the polls, with what the owner is typing in it."""
    ask = world.seed.ask(world.seed.project("ATLAS", "Paint shop"), "Pick a colour", "build")
    world.seed.park(ask, "build", "needs-input", "One question", [{"q": "Blue or red?", "options": ["Blue", "Red"], "recommendation": "Blue", "blocking": True}])
    proxy.options.failing = ("GET", re.compile(r"/api/issues/[^/]+$"))
    opened(tab, ask, "Blue or red?")
    tab.evaluate(f"[...{THREAD}.querySelectorAll('button')].find((button) => button.innerText === 'Something else').click()")
    own = "document.querySelector('textarea[aria-label=\"Your own answer\"]')"
    tab.evaluate(f"{own}.focus()")
    tab.call("Input.insertText", text="Green, please")
    sleep(14)  # the read's own retries take 7 s, and the next poll comes 4 s later
    require(tab.evaluate(f"[{own}?.value, ({TEXT}).includes('Couldn’t load the messages.')]") == ["Green, please", True],
            f"a poll of messages that never loaded took the thread away: {tab.evaluate(TEXT)!r}")
    proxy.options.failing = None


def slow_send(tab):
    """k7: the owner sends, leaves, comes back and writes something else before the message is saved: what they wrote since stays."""
    box = f"{BOX}?.value"
    hold(tab, "path.endsWith('/comments')")
    typed(tab, "Sent slowly")
    press(tab, "Enter")
    tab.evaluate("[...document.querySelectorAll('a')].find((link) => link.innerText === 'New ask').click()")
    until(tab, f"!!{BOX}", False, "New ask did not leave the page")
    tab.evaluate("history.back()")
    until(tab, box, "Sent slowly", "the draft of a message still on its way was not kept")
    tab.evaluate(f"{BOX}.focus(); {BOX}.select()")
    tab.call("Input.insertText", text="Written since")
    tab.evaluate("window.__go()")
    until(tab, f"({TEXT}).includes('Sent slowly')", True, "the slow message never arrived")
    sleep(0.5)
    require(tab.evaluate(box) == "Written since", f"a slow send left {tab.evaluate(box)!r} of what was written since")


def owed(tab, world, ask, proxy, shoot):
    """k8: the line under an owed message by what the team does, the reply in the open page, then a member's view."""
    for state, line in (("running", "Replying…"), ("paused", "The team is paused."), ("stopped", "The team is stopped.")):
        world.team(state)
        until(tab, f"({TEXT}).includes({json.dumps(line)})", True, f"an owed message did not say {line!r} while the team was {state}")
    world.team("running")
    until(tab, f"({TEXT}).includes('Replying…')", True, "the line did not come back once the team ran")
    size(tab, 1440)
    settled(tab)
    shoot(tab, "running-1440")
    while (message := world.queue.owed_message(["BEACON"])) is not None:
        world.reply(message, "Noted, and nothing changed yet.")
    until(tab, f"[({TEXT}).includes('Noted, and nothing'), ({TEXT}).includes('Replying…')]", [True, False], "the reply did not take the line's place")
    proxy.session, owner = proxy.member, proxy.session
    opened(tab, ask, "Noted, and nothing")
    sleep(0.5)
    require(tab.evaluate(f"[!!{BOX}, {BUTTONS}]") == [False, []], f"a member was offered {tab.evaluate(BUTTONS)!r}")
    done = tab.call("Runtime.evaluate", awaitPromise=True, returnByValue=True, expression=f"""fetch('/api/issues/{ask["identifier"]}/comments',
  {{ method: 'POST', headers: {{ 'content-type': 'application/json' }}, body: '{{"body":"hi"}}' }}).then((answer) => answer.status)""")
    require(done["result"]["value"] == 403, f"a member's message got {done['result']['value']}")
    return owner


def other_asks(tab, world, proxy, owner, shoot):
    """k6: a backlog ask's buttons (none for a member), then finished questions' answers (no Fix it for a member) and a finished change, each in its thread."""
    seed = world.seed
    saved = seed.ask(world.folder, "Add a dark theme", "build", status="backlog")
    opened(tab, saved, "Add a dark theme")
    sleep(0.5)
    require(tab.evaluate(BUTTONS) == [], "a member was offered the backlog buttons")
    long = seed.ask(world.folder, "How does billing work?", "answer")
    seed.finish(long, "answer", {"verdict": "answered", "answers": [{"answer": LONG_REPLY * 8, "evidence": ["src/billing.ts:1"]}]})
    opened(tab, long, "src/billing.ts:1")
    settled(tab)
    require(tab.evaluate(BUTTONS) == [], f"a member was offered {tab.evaluate(BUTTONS)!r} on a finished question")
    top = tab.evaluate("document.querySelector('section[aria-label=Answer]').getBoundingClientRect().top")
    require(60 < top < 120, f"a long answer opened with its start at {top}")
    proxy.session = owner
    finished = seed.ask(world.folder, "Which cache does the sidebar read?", "answer")
    seed.finish(finished, "answer", {"verdict": "answered", "answers": [{
        "answer": "The sidebar reads one shared list of asks, refreshed every few seconds.", "evidence": ["src/lib/api.ts:146"]}]})
    tax = seed.project("SHIPYARD", "Tax")  # its own folder: the answered question's part is claimable in the first
    changed = seed.ask(tax, "Fix the tax rounding", "build")
    seed.ship(changed, 21, said=("I fixed the rounding.", "Every invoice now adds up to the cent, and I checked it on the billing page."))
    for width, height in ((1440, 900), (375, 812)):
        size(tab, width, height)
        opened(tab, finished, "The sidebar reads one shared list")
        shoot(tab, f"answered-{width}")
        opened(tab, changed, "Every invoice now adds up")
        shoot(tab, f"finished-{width}")
        opened(tab, saved, "Queue work")
        require([name for name in tab.evaluate(BUTTONS) if name != "Send"] == ["Queue work", "Close"], "the backlog buttons are not in the thread")
        shoot(tab, f"backlog-{width}")
    tab.evaluate(f"[...{THREAD}.querySelectorAll('button')].find((button) => button.innerText === 'Queue work').click()")
    until(tab, f"({TEXT}).includes('Queue work')", False, "Queue work stayed after it was used")
    require(seed.call("GET", f"/api/issues/{saved['id']}")["issue"]["status"] == "todo", "Queue work did not queue the ask")


def proof(scratch, binary, shoot=lambda tab, name: None):
    with api(scratch, ROOT / "out") as (port, session, member, db):
        world = World(Seeder(port, session, db))
        world.team("running")
        ask = running(world)
        proxy = forwarder(port, session, SimpleNamespace(failing=None, refuse_answers=None, delay_answers=0, no_session=False))
        proxy.member = member
        Thread(target=proxy.serve_forever, daemon=True).start()
        try:
            with browser.launched(binary) as chrome:
                tab = chrome.open()
                tab.authority = proxy.authority
                one_thread(tab, world, ask, shoot)
                readable_reply(tab, world, ask, shoot)
                held(tab, world)
                turned(tab, world)
                arriving(tab, world)
                unread(tab, world, proxy)
                opened_up(tab, world)
                following(tab, world, ask)
                sending(tab, world, ask, proxy)
                slow_send(tab)
                owner = owed(tab, world, ask, proxy, shoot)
                other_asks(tab, world, proxy, owner, shoot)
        finally:
            proxy.shutdown()
            proxy.server_close()
    print("PASS k6 the request, plan, parts, messages, reply and question read in time order in one thread with no tab of its own and the box in view; "
          "the question was answered in it, a finished question's answer and the backlog buttons are in it; markup stayed text and a "
          "400-character reply was readable to its end at 375 px")
    print("PASS k7 the draft survived a reload and a 503, a double Enter sent once, a new row moved only the reader who was at the end, rows that went or changed above a "
          "reader did not move them, and the owner's own message and answer came into view")
    print("PASS k8 an owed message said Replying…, then paused, then stopped, until its reply came; a member saw no message box or action buttons and its POST was a 403")
