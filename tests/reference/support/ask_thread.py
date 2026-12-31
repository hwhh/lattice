"""Prove the ask page is one conversation in the built UI (`pnpm build`: out/) on the real API.

One headless Chrome tab (support/browser.py) through ui_preview's forwarder (the owner's cookie), with work, parks and replies written
through the local queue as the worker writes them.
k6: the request, messages and replies, then one checklist card (the plan's words, a row per part) and last an open question read top to bottom in
one thread, which opens on the question with the work panel closed; a click answers it there and the answer stays as one folded line. A finished ask's answer and a backlog ask's Queue work and Close are
in the thread, the answer's markdown drawn (bad input: its script and image show as text and never run); the message box stays in the window while the thread scrolls; the only tabs are the work panel's. Bad input: a message
holding a script tag is text; at 375 px a 400-character reply is readable to its end above the box and nothing overflows sideways.
k7: a draft survives a reload, and an earlier slow send leaves what was written since; a reader who scrolled up is not moved by a new row, by rows above them that go or change, nor by a long request or a pane they open, but is taken to their own
message or answer; one at the end follows, all of an answer whose code is drawn later, and reads a long answer from its start, while one in the panel under it stays. Bad input: a 503 keeps the
draft and says so; a double Enter sends once, Shift+Enter is a new line and an Enter that confirms an IME composition sends nothing.
k1: a split ask's card lists its parts in the Map's order with their state, a sent-back part's reason and no event line for anything a row shows,
a part that merges ticks in the open page, a row opens its part, an unsplit change lists its stages and 60 parts fold to "31 done" and "27 to go".
k2: while a build runs the line above the box names its newest step and the time since the claim, and opens to the recent steps. Bad input: an
unrecorded step, a 503 on the transcript, a member and a team that stopped reporting show stage and time only or nothing; a group's live check is named.
k3: an answered question is one line, a done ask is its request, one "of work" line (the parts' time too) and its result, and an ask that finishes
while it is read keeps its rows where they are. Bad input: a done question ask has no fold.
Kept: a press made while the browser says it is offline is sent; New ask's words, a question's picks and words and a Try again note survive
another ask and a reload, show on no other ask and go once sent or answered; a tab's cached page and a second tab change no other tab's box, and a
slow send leaves the box and is recoverable if it fails; New ask names what it does not attach. Bad input: a file that is no
picture and a ninth picture; a Stop pressed after the ask finished is refused and says so; a queued ask under a usage hold says so.
k8: a message owed a reply says Replying…, or that the team is paused or stopped, until the reply arrives in the open page. Bad input: a
member's session sees the thread with no message box and no button that changes anything, and its POST is a 403. Run by live_ui.py, which needs out/index.html."""

import asyncio
from contextlib import closing
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from threading import Thread
from time import sleep
from types import SimpleNamespace

from http_oracle import ROOT, OracleFailure, require
from support import browser
from support.api_server import OWNER, request
from support.skill_menu import press, typed, until
from support.ui_preview import BEAT, PROOF, Seeder, api, builds, forwarder, plan_fence
from worker_verify import finding, report

from lattice.api.http import SUBMISSION_OWNER
from lattice.localqueue.queue import LOCAL_AGENT, LocalQueue
from lattice.state.database import open_db
from lattice.state.queue import QueueScope
from lattice.worker.dispatcher_models import DispatcherReport

THREAD = """document.querySelector('section[aria-label="Conversation"]')"""
TEXT = f"{THREAD}?.innerText ?? ''"
BOX = """document.querySelector('textarea[aria-label="Message the team"]')"""
BUTTONS = f"[...{THREAD}.querySelectorAll('button')].map((button) => button.innerText || button.ariaLabel)"
# The buttons that do something: a fold or a line that only opens and closes says whether it is open.
ACTIONS = f"[...{THREAD}.querySelectorAll('button:not([aria-expanded])')].map((button) => button.innerText || button.ariaLabel)"
CARD = f"{THREAD}.querySelector('section[aria-label=Checklist]')"
CARD_TEXT = f"({CARD}?.innerText ?? '')"
# The card's rows as lines, and the kinds of the thread's rows in order.
LISTED = f"[...{CARD}.querySelectorAll(':scope > ul > li')].map((item) => item.innerText.split('\\n').filter(Boolean).join(' · '))"
KINDS = f"[...{THREAD}.querySelectorAll('[data-row]')].map((row) => row.dataset.row)"
# What a done ask's proof says, line by line, without its marks.
ENDING = f"[...{THREAD}.querySelector('section[aria-label=Proof]').innerText.split('\\n')].map((text) => text.trim()).filter((text) => text && text !== '?')"
LINE = f"{THREAD}.querySelector('button[aria-controls=recent-steps]')"
# The seconds the line says its stage has run.
SECONDS = f"((m) => m ? (+m[1] || 0) * 60 + +m[2] : -1)({LINE}?.innerText.match(/ for (?:(\\d+)m )?(\\d+)s/))"
# Whether the message box, and the last row above it, are wholly in the window.
BOX_SHOWN = f"(({{ top, bottom }}) => top >= 0 && bottom <= innerHeight)({BOX}.getBoundingClientRect())"
SETTLED = "new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(() => done(Math.round(scrollY)))))"
MARKUP = "<script>window.__ran = true</script> and <b>bold</b>"
LONG_REPLY = ("Yes. The check ran twenty thousand invoices in six seconds. " * 7)[:393].rstrip().ljust(393, ".") + " THEEND"
MARKED = ("### The total\n\nIt is **one sum**, read from `total.ts`:\n\n- the rows\n- the tax\n\n"
          "<script>window.__ran = 1</script><img src=\"x\" onerror=\"window.__ran = 1\">\n\nIt returns Promise<void>.")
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

    def reply(self, message, text, part=None):
        require(self.queue.reply(message["id"], text, author_role="pm", part=part) is not None, "the reply was refused")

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


def scrolled(tab, to):
    """Scroll as a reader does, and again when the page put them back: a render between a scroll and its event keeps the place before it (`useFollow`)."""
    for _ in range(3):
        at = tab.evaluate(f"{to}; Math.round(scrollY)")
        if settled(tab) == at:
            return
    require(False, f"the page put the reader back after each of 3 scrolls: {to}")


def size(tab, width, height=900):
    tab.call("Emulation.setDeviceMetricsOverride", width=width, height=height, deviceScaleFactor=2, mobile=width < 1024)  # a phone on its side too


def shown(words, tag="p"):
    """JS: whether the thread's paragraph (or `tag`) of exactly these words is in the window, above the box."""
    return (f"(({{ top, bottom }}) => top >= 0 && bottom <= {BOX}.getBoundingClientRect().top)([...{THREAD}.querySelectorAll('{tag}')]"
            f".findLast((p) => p.innerText === {json.dumps(words)})?.getBoundingClientRect() ?? {{ top: -1 }})")


def hold(tab, condition):
    """Hold the page's requests that meet `condition` (JS on `path` and `method`) until `window.__go()`. Next fetches its pages by URL object: a condition
    that threw on one would make Next load a new document."""
    tab.evaluate(f"""(() => {{ const send = window.fetch, held = new Promise((go) => {{ window.__go = go; }});
  window.fetch = (to, options) => {{ const path = String(to), method = options?.method ?? 'GET'; return {condition} ? held.then(() => send(to, options)) : send(to, options); }}; }})()""")


def in_order(tab, *wanted):
    text = tab.evaluate(TEXT)
    places = [text.find(line) for line in wanted]
    require(-1 not in places and places == sorted(places), f"not one thread in time order: {list(zip(wanted, places))} in {text!r}")


def one_thread(tab, world, ask, shoot):
    """k6 on the running ask; ends with its question answered."""
    size(tab, 1440, 700)
    opened(tab, ask, QUESTION)
    in_order(tab, "Let customers export", "Will this be ok", "THEEND", MARKUP, "That is only text here.", "I split this into three parts", "Make the export",
             "CSV and PDF files", "Email big exports", QUESTION)
    require(tab.evaluate(KINDS)[-2:] == ["checklist", "question"], f"the question is not the last row, below the card: {tab.evaluate(KINDS)}")
    require(tab.evaluate("window.__ran") is None, "a message's script ran")
    until(tab, """(({ top, bottom }) => top >= 0 && bottom <= innerHeight)(document.querySelector('[data-asks]').getBoundingClientRect())""", True,
          "the page did not open on the question")
    require(tab.evaluate("!document.querySelector('[role=tab]')"), "the work panel was open at first")
    tab.evaluate("[...document.querySelectorAll('button')].find((button) => button.innerText === 'Show the work').click()")
    until(tab, "[...document.querySelectorAll('[role=tab]')].map((tab) => tab.innerText)", ["Map", "Plan", "Evidence"], "the page has other tabs")
    tab.evaluate("document.querySelector('button[aria-label=Hide]').click()")
    for at in ("0", "300", "document.body.scrollHeight"):
        scrolled(tab, f"scrollTo(0, {at})")
        require(tab.evaluate(BOX_SHOWN), f"the message box left the window at scroll {at}")
    require(tab.evaluate("scrollY") > 300, "the thread did not scroll")
    for name, width, height in (("question-1440", 1440, 900), ("question-375", 375, 812)):
        size(tab, width, height)
        opened(tab, ask, QUESTION)
        settled(tab)
        shoot(tab, name)
    require(tab.evaluate("document.documentElement.scrollWidth") <= 375, "the page overflows sideways at 375 px")
    require("2 of 3 parts done" not in tab.evaluate(TEXT), "the line above the box repeats what the question above it says")
    other = f"[...{THREAD}.querySelectorAll('button')].find((button) => button.innerText === 'Something else')"
    tab.evaluate(f"{other}.click()")
    until(tab, f"{other}.parentElement.parentElement.querySelector('form')?.getBoundingClientRect().bottom <= {BOX}.getBoundingClientRect().top", True,
          "the box for the owner's own answer opened under the message box")
    tab.evaluate(f"{other}.click()")
    for number in range(4):
        world.reply(world.say(ask, f"Meanwhile {number}"), LONG_REPLY)
    until(tab, f"({TEXT}).split('THEEND').length", 6, "the messages after the question never arrived")
    scrolled(tab, "document.querySelector('[data-asks]').scrollIntoView()")
    tab.evaluate(f"""[...{THREAD}.querySelectorAll('button')].find((button) => button.innerText.startsWith('7 days')).click()""")
    until(tab, shown("You chose 7 days", "button"), True, "the owner's answer, with messages after its question, was not brought into view as one line")
    require(QUESTION not in tab.evaluate(TEXT), "an answered question was not folded")
    line = f"Math.round([...{THREAD}.querySelectorAll('button')].find((button) => button.innerText === 'You chose 7 days').getBoundingClientRect().top)"
    before = tab.evaluate(line)
    tab.evaluate(f"[...{THREAD}.querySelectorAll('button')].find((button) => button.innerText === 'You chose 7 days').click()")
    until(tab, f"/You answered\\s+{re.escape(QUESTION)}\\s+7 days/.test({TEXT})", True, "the answer did not open to its question")
    settled(tab)
    require(abs(tab.evaluate(line) - before) <= 1, f"opening an answered question took its line from {before} to {tab.evaluate(line)}")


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
    scrolled(tab, "scrollBy(0, -80)")
    before = settled(tab)
    world.say(ask, "Second new row")
    until(tab, f"({TEXT}).includes('Second new row')", True, "the second row never arrived")
    require(settled(tab) == before == end - 80, f"a new row moved a reader who had scrolled up from {before} to {tab.evaluate('scrollY')}")


def turned(tab, world):
    """k7: a phone turned on its side and back leaves the reader where they were: at the end, following what comes next, or at the row they read.
    From many places: which row holds still depends on how the text wraps, so one place may pass by luck."""
    cinder = world.seed.project("CINDER", "Cinder")
    grown(tab, world, cinder)
    ask = world.seed.ask(cinder, "Keep the invoices", "build")
    for number in range(16):
        world.reply(world.say(ask, f"Question {number}"), LONG_REPLY)
    size(tab, 375, 812)
    opened(tab, ask, "Question 15")
    settled(tab)
    end = f"Math.round({THREAD}.getBoundingClientRect().bottom - innerHeight) || 0"  # -0 is no number to Python
    row = f"Math.round([...{THREAD}.querySelectorAll('[data-row]')].find((row) => row.innerText.includes('Question 14')).getBoundingClientRect().top)"
    for place, up in [*((row, up) for up in range(60, 780, 90)), (end, 0)]:
        scrolled(tab, f"{THREAD}.scrollIntoView({{ block: 'end' }}); scrollBy(0, -{up})")
        before = tab.evaluate(place)
        for width, height in ((812, 375), (375, 812)):
            size(tab, width, height)
            until(tab, "innerWidth", width, "the phone did not turn")
            settled(tab)
        require(abs(tab.evaluate(place) - before) <= 2, f"turning the phone and back took a reader {up} px from the end from {before} to {tab.evaluate(place)}")
    world.say(ask, "After the turn")
    until(tab, shown("After the turn"), True, "a reader at the end did not follow the row after turning the phone")


def grown(tab, world, project):
    """k7: a reply that pushes the card and the question down, before a turn or a wider page or between a turn and the turn back: the reader's message stays
    where it is."""
    ask = world.seed.ask(project, "Move the invoices", "plan")
    parts = world.seed.publish(ask, builds(*(f"Part {number}" for number in range(1, 8))))
    world.seed.park(parts["p1"], "build", "needs-input", "One question", [{"q": QUESTION, "options": ["7 days", "24 hours"], "recommendation": "7 days", "blocking": True}])
    for number in range(3):
        world.reply(world.say(ask, f"Earlier {number}"), LONG_REPLY)
    phone, side = (375, 812), (812, 375)
    for first, second, between in ((phone, side, False), ((1000, 800), (1440, 800), False), (side, phone, True)):
        width = first[0]
        size(tab, *first)
        opened(tab, ask, QUESTION)
        words = f"How far is it at {width}?"
        typed(tab, words)
        press(tab, "Enter")
        until(tab, shown(words), True, "the owner's message did not come into view")
        if between:
            size(tab, *second)
            until(tab, "innerWidth", second[0], "the page did not take its new width")
            settled(tab)
        world.reply(next(comment for comment in world.seed.call("GET", f"/api/issues/{ask['id']}")["comments"] if comment["body"] == words), f"At {width}. " + LONG_REPLY * 3)
        until(tab, f"({TEXT}).includes('At {width}. ')", True, "the reply never arrived")
        settled(tab)
        top = f"Math.round([...{THREAD}.querySelectorAll('p')].find((p) => p.innerText === {json.dumps(words)}).getBoundingClientRect().top)"
        before = tab.evaluate(top)
        last = first if between else second
        size(tab, *last)
        until(tab, "innerWidth", last[0], "the page did not take its new width")
        settled(tab)
        require(abs(tab.evaluate(top) - before) <= 2, f"a new width ({last[0]}) after a reply took the reader's message from {before} to {tab.evaluate(top)}")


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
    scrolled(tab, f"{reading}.scrollIntoView({{ block: 'center' }})")
    place = f"Math.round({reading}.getBoundingClientRect().top)"
    before = tab.evaluate(place)
    require("building" in tab.evaluate(CARD_TEXT), "the card does not say that the build runs")
    asyncio.run(queue.complete(ask["id"], claim.token, "advanced", "advanced", {"pr": 31}, next_stage="verify"))
    until(tab, f"{CARD_TEXT}.includes('building')", False, "the finished build did not tick in the card")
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
    line = f"[...{THREAD}.querySelectorAll('a')].find((link) => link.innerText.startsWith('Build'))"
    scrolled(tab, f"{line}.scrollIntoView({{ block: 'center' }})")
    before = tab.evaluate(f"{line}.getBoundingClientRect().top")
    tab.evaluate(f"{line}.click()")
    until(tab, f"!!document.querySelector('aside') && {THREAD}.clientWidth === 0", True, "a line did not open its pane over the page at 375 px")
    sleep(5)  # one poll
    tab.evaluate("document.querySelector('aside button[aria-label=Close]').click()")
    until(tab, "!!document.querySelector('aside')", False, "the pane did not close")
    settled(tab)
    after = tab.evaluate(f"{line}.getBoundingClientRect().top")
    require(abs(after - before) <= 2, f"opening and closing a line's pane at 375 px took the reader from {before} to {after}")
    tab.evaluate("document.querySelector('button[aria-label=\"Show the work\"]').click()")  # the panel starts closed
    until(tab, "!!document.querySelector('[role=tablist]')", True, "the icon button did not open the work panel at 375 px")
    scrolled(tab, "scrollTo(0, document.body.scrollHeight)")  # on to the panel under the thread
    panel = "Math.round(document.querySelector('[role=tablist]').getBoundingClientRect().top)"
    before = tab.evaluate(panel)
    world.say(ask, "While they read the panel")
    until(tab, f"({TEXT}).includes('While they read the panel')", True, "the row never arrived")
    settled(tab)
    require(abs(tab.evaluate(panel) - before) <= 2, f"a new row moved the panel a reader had in view from {before} to {tab.evaluate(panel)}")


# Where the reader is, for a failure to say: the scroll, how far the thread's end is past the window's, and the last rows' kind, top and height.
WHERE = f"""(() => ({{ y: scrollY, past: Math.round({THREAD}.getBoundingClientRect().bottom - innerHeight),
  rows: [...{THREAD}.querySelectorAll('[data-row]')].slice(-4).map((row) => [row.dataset.row, Math.round(row.getBoundingClientRect().top), Math.round(row.getBoundingClientRect().height)]) }}))()"""
ANSWER_TOP = "document.querySelector('section[aria-label=Answer]').getBoundingClientRect().top"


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
    until(tab, f"({TEXT}).includes('1 source')", True, "the answer never arrived")
    until(tab, f"document.querySelector('section[aria-label=Answer]').getBoundingClientRect().bottom <= {BOX}.getBoundingClientRect().top", True,
          "a reader at the end did not follow the answer")
    world.say(ask, "After the answer")
    until(tab, shown("After the answer"), True, "a reader at the end did not follow the row after the answer")
    long = seed.ask(world.folder, "How do refunds work at year end?", "answer")
    queue, claim = seed.claim(long, "answer")
    opened(tab, long, "How do refunds work at year end?")
    settled(tab)
    asyncio.run(queue.complete(long["id"], claim.token, "done", "done", {"verdict": "answered", "answers": [{"answer": LONG_REPLY * 8, "evidence": ["src/refunds.ts:2"]}]}))
    until(tab, f"({TEXT}).includes('1 source')", True, "the long answer never arrived")
    settled(tab)
    top = tab.evaluate(ANSWER_TOP)
    require(60 < top < 120, f"a long answer arrived with its start at {top}")
    scrolled(tab, "window.scrollTo(0, document.documentElement.scrollHeight)")
    world.say(long, "After the long answer")
    try:
        until(tab, shown("After the long answer"), True, "the row after a long answer")
    except OracleFailure:
        require(False, f"a reader at the end of a long answer did not follow the next row: {tab.evaluate(WHERE)!r}")


def drawn_late(tab, world):
    """k7: an answer whose code block is drawn a frame after it is seen whole by a reader at the end; one in the panel stacked under the thread stays."""
    seed = world.seed
    size(tab, 1440)
    # A code block is drawn a frame after its answer: a reader at the end sees all of it, or its start where it no longer fits.
    for width, height, lines in ((1440, 900, 12), (375, 812, 20)):  # 12 just fit with the follow-up card, until its Edit form opens
        code = "It is one loop:\n\n```ts\n" + "".join(f"total += rows[{i}].amount;\n" for i in range(lines)) + "```\n\nThat is all."
        coded = seed.ask(world.folder, f"How is the refund total summed at {width}?", "answer")
        queue, claim = seed.claim(coded, "answer")
        for number in range(3):
            world.reply(world.say(coded, f"Sum {number}"), LONG_REPLY)
        size(tab, width, height)
        opened(tab, coded, "Sum 2")
        require(settled(tab) > 0, "the thread is not taller than the window")
        result = {"verdict": "answered", "answers": [{"answer": code, "evidence": ["src/refunds.ts:3"]}],
                  **({"followup": "Sum refunds in integer cents."} if width == 1440 else {})}
        asyncio.run(queue.complete(coded["id"], claim.token, "done", "done", result))
        until(tab, f"({TEXT}).includes('1 source')", True, "the answer with code never arrived")
        place = (f"document.querySelector('section[aria-label=Answer]').getBoundingClientRect().bottom <= {BOX}.getBoundingClientRect().top"
                 if width == 1440 else "(({ top }) => top > 60 && top < 120)(document.querySelector('section[aria-label=Answer]').getBoundingClientRect())")
        until(tab, place, True, f"a reader at the end did not see an answer whose code was drawn after it, at {width} px")
        if width == 1440:  # its Edit follow-up form grows the answer past the window, by the reader's doing: they stay at the end, with the form
            tab.evaluate(f"[...{THREAD}.querySelectorAll('button')].find((button) => button.innerText === 'Edit').click()")
            until(tab, "!!document.querySelector('form[aria-label=\"Edit follow-up\"]')", True, "the Edit follow-up form did not open")
            settled(tab)
            require(abs(tab.evaluate(WHERE)["past"]) < 8, f"opening Edit follow-up took a reader from the end of the answer: {tab.evaluate(WHERE)!r}")
    # A reader below the thread, in the panel stacked under it on a phone, stays there.
    paneled = seed.ask(world.folder, "Which refunds are late?", "answer")
    queue, claim = seed.claim(paneled, "answer")
    world.reply(world.say(paneled, "Question"), LONG_REPLY)
    size(tab, 375, 812)
    opened(tab, paneled, "THEEND")
    tab.evaluate("[...document.querySelectorAll('button')].find((button) => button.ariaLabel === 'Show the work').click()")
    until(tab, "!!document.querySelector('[role=tablist]')", True, "the work panel did not open")
    scrolled(tab, "window.scrollTo(0, document.documentElement.scrollHeight)")
    tabs = "document.querySelector('[role=tablist]').getBoundingClientRect().top"
    before = tab.evaluate(tabs)
    asyncio.run(queue.complete(paneled["id"], claim.token, "done", "done", {"verdict": "answered", "answers": [{"answer": f"{LONG_REPLY * 8}\n\n{code}", "evidence": ["src/refunds.ts:4"]}]}))
    until(tab, f"({TEXT}).includes('1 source')", True, "the answer under the panel never arrived")
    settled(tab)
    require(abs(tab.evaluate(tabs) - before) <= 2, f"a long answer took a reader in the work panel from {before} to {tab.evaluate(tabs)}")
    # A phone turned and back keeps a reader at the start of an answer with code blocks: they scroll inside it, never widening the page.
    turning = seed.ask(world.folder, "Which refunds are summed twice?", "answer")
    queue, claim = seed.claim(turning, "answer")
    world.reply(world.say(turning, "Twice?"), LONG_REPLY)
    opened(tab, turning, "THEEND")
    settled(tab)
    block = "```ts\n" + "".join(f"total += rows[{i}].amount; // the refund of row {i}, once\n" for i in range(20)) + "```\n\n"
    asyncio.run(queue.complete(turning["id"], claim.token, "done", "done", {"verdict": "answered", "answers": [{"answer": "Then:\n\n" + block * 4, "evidence": ["src/refunds.ts:5"]}]}))
    until(tab, f"({TEXT}).includes('1 source')", True, "the answer with code blocks never arrived")
    settled(tab)
    for width, height in ((812, 375), (375, 812)):
        size(tab, width, height)
        until(tab, "innerWidth", width, f"the page is wider than a phone turned to {width} px")
        settled(tab)
    top = tab.evaluate(ANSWER_TOP)
    require(60 < top < 120, f"a phone turned and back left an answer with code at {top}: {tab.evaluate(WHERE)!r}")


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
    scrolled(tab, "scrollTo(0, 0)")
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
    scrolled(tab, "scrollTo(0, 100)")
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
    other = f"[...{THREAD}.querySelectorAll('button')].find((button) => button.innerText === 'Something else')"
    until(tab, f"!!{other}", True, "the question's buttons never came")  # they wait for the read that says who is looking
    tab.evaluate(f"{other}.click()")
    own = "document.querySelector('textarea[aria-label=\"Your own answer\"]')"
    tab.evaluate(f"{own}.focus()")
    tab.call("Input.insertText", text="Green, please")
    sleep(14)  # the read's own retries take 7 s, and the next poll comes 4 s later
    require(tab.evaluate(f"[{own}?.value, ({TEXT}).includes('Couldn’t load the messages.')]") == ["Green, please", True],
            f"a poll of messages that never loaded took the thread away: {tab.evaluate(TEXT)!r}")
    proxy.options.failing = None


def new_ask_link(tab, ask):
    """New ask opened in a new tab (its address, not a click) starts in the folder the page is about, on a page loaded by its own address.
    Bad input: an address that is not a readable folder key gives the plain home page."""
    size(tab, 1440, 700)
    for path, wanted in ((f"/issues/{ask['identifier']}", "/projects/BEACON"), ("/projects/BEACON", "/projects/BEACON"), ("/projects/%E0%A4%A", "/")):
        tab.go(f"http://{tab.authority}{path}")
        until(tab, "document.querySelector('nav[aria-label=Workspace]')?.innerText.includes('Billing app')", True, f"the sidebar never loaded at {path}")
        until(tab, "[...document.querySelectorAll('a')].find((link) => link.innerText === 'New ask').getAttribute('href')", wanted, f"New ask's address at {path}", 5)


def sent_late(tab, ask):
    """k7: a message is brought into view as it shows, not when the slowest view has been read again (the owner may have scrolled away by then),
    and one that shows while the thread is behind a pane is brought into view once the pane closes."""
    size(tab, 1440, 700)
    opened(tab, ask, "Replying…")
    scrolled(tab, "scrollTo(0, 100)")
    hold(tab, "method === 'GET' && !/\\/api\\/issues\\/[^/?]+$/.test(path)")
    words = "Sent before the other reads came back"
    typed(tab, words)
    press(tab, "Enter")
    until(tab, shown(words), True, "a message that arrived before the other reads finished was not brought into view")
    scrolled(tab, "scrollTo(0, 0)")
    tab.evaluate("window.__go()")
    sleep(1)
    require(settled(tab) == 0, f"a read that came late took the reader from the top to {tab.evaluate('scrollY')}")
    size(tab, 375, 480)  # short, so that the end of the page does not show the message by luck
    opened(tab, ask, "Replying…")
    hold(tab, "method === 'GET' && /\\/api\\/issues\\/[^/?]+$/.test(path)")
    behind = "Sent while a part was open"
    typed(tab, behind)
    scrolled(tab, "scrollTo(0, 0)")
    press(tab, "Enter")
    tab.evaluate(f"[...{CARD}.querySelectorAll('a')].find((link) => link.innerText.startsWith('Make the export')).click()")
    until(tab, f"!!document.querySelector('aside') && {THREAD}.clientWidth === 0", True, "a part did not open its pane over the page at 375 px")
    tab.evaluate("window.__go()")
    sleep(1)
    tab.evaluate("document.querySelector('aside button[aria-label=Close]').click()")
    until(tab, f"!document.querySelector('aside') && {THREAD}.clientWidth > 0", True, "the pane did not close")
    until(tab, shown(behind), True, "a message that showed behind a pane was not brought into view as the pane closed", 2)
    size(tab, 1440, 700)
    opened(tab, ask, "Replying…")  # the sidebar does not come back by itself


def slow_send(tab):
    """k7: the owner sends, leaves, comes back and writes something else before the message is saved: what they wrote since stays."""
    box = f"{BOX}?.value"
    hold(tab, "path.endsWith('/comments')")
    typed(tab, "Sent slowly")
    press(tab, "Enter")
    tab.evaluate("[...document.querySelectorAll('a')].find((link) => link.innerText === 'New ask').click()")
    until(tab, f"!!{BOX}", False, "New ask did not leave the page")
    tab.evaluate("history.back()")
    until(tab, box, "", "a message still on its way was offered to send again")
    tab.evaluate(f"{BOX}.focus()")
    tab.call("Input.insertText", text="Written since")
    require(tab.evaluate(box) == "Written since", f"the box took {tab.evaluate(box)!r} while the message was on its way")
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
    require(tab.evaluate(f"[!!{BOX}, {ACTIONS}]") == [False, []], f"a member was offered {tab.evaluate(ACTIONS)!r}")
    done = tab.call("Runtime.evaluate", awaitPromise=True, returnByValue=True, expression=f"""fetch('/api/issues/{ask["identifier"]}/comments',
  {{ method: 'POST', headers: {{ 'content-type': 'application/json' }}, body: '{{"body":"hi"}}' }}).then((answer) => answer.status)""")
    require(done["result"]["value"] == 403, f"a member's message got {done['result']['value']}")
    return owner


def held_asks(tab, world, running_ask):
    """k8: no Replying… under a message on an ask that is paused, has a paused ask above it, or is stopped, though the team runs; it is back after a resume.
    Bad input: a stage paused in Settings holds no ask, so its message still says Replying…, or that the team is paused when every stage is."""
    seed, replying = world.seed, f"({TEXT}).includes('Replying…')"
    world.team("running")
    ask = seed.ask(world.folder, "Hold the replies", "plan")
    world.say(ask, "Are you there?")
    opened(tab, ask, "Are you there?")
    until(tab, replying, True, "a message on a running ask was not owed a reply")
    seed.call("PATCH", "/api/stages", 200, {"stage": "plan", "paused": True})
    opened(tab, ask, "Are you there?")
    sleep(1)
    require(tab.evaluate(replying), "a paused stage took the Replying… line from a running ask's message")
    seed.call("PATCH", "/api/stages", 200, {"paused": True})
    until(tab, f"({TEXT}).includes('The team is paused. Resume it in Settings.')", True, "a message did not say the team is paused with every stage paused")
    seed.call("PATCH", "/api/stages", 200, {"paused": False})
    until(tab, replying, True, "the line did not come back once the stages ran")
    inner = seed.ask(world.folder, "A part to hold", "build", status="backlog", parentId=ask["id"])
    seed.call("PATCH", f"/api/issues/{ask['id']}", 200, {"paused": True})
    until(tab, replying, False, "a paused ask's message still said Replying…")
    world.say(ask, "Sent while paused")
    opened(tab, ask, "Sent while paused")
    require(not tab.evaluate(replying), "a message sent while paused said Replying…")
    world.say(inner, "And you, part?")
    opened(tab, inner, "And you, part?")
    sleep(1)
    require(not tab.evaluate(replying), "a message on a part of a paused ask said Replying…")
    seed.call("PATCH", f"/api/issues/{ask['id']}", 200, {"paused": False})
    opened(tab, inner, "And you, part?")
    until(tab, replying, True, "a resumed ask's message did not say Replying… again")
    seed.call("PATCH", f"/api/issues/{ask['id']}", 200, {"status": "canceled"})
    until(tab, replying, False, "a stopped ask's message still said Replying…")
    world.say(ask, "Sent after the stop")
    opened(tab, ask, "Sent after the stop")
    require(not tab.evaluate(replying), "a message sent after the stop said Replying…")
    opened(tab, running_ask, "Will this be ok")  # the next proof reads this ask's page


def other_asks(tab, world, proxy, owner, shoot):
    """k6: a backlog ask's buttons (none for a member), then finished questions' answers (no follow-up card when none recommended) and a finished change, each in its thread."""
    seed = world.seed
    saved = seed.ask(world.folder, "Add a dark theme", "build", status="backlog")
    opened(tab, saved, "Add a dark theme")
    sleep(0.5)
    require(tab.evaluate(BUTTONS) == [], "a member was offered the backlog buttons")
    long = seed.ask(world.folder, "How does billing work?", "answer")
    seed.finish(long, "answer", {"verdict": "answered", "answers": [{"answer": LONG_REPLY * 8, "evidence": ["src/billing.ts:1"]}]})
    opened(tab, long, "1 source")
    settled(tab)
    require("src/billing.ts:1" not in tab.evaluate(TEXT), "sources were not collapsed by default")
    require(tab.evaluate(ACTIONS) == [], f"a member was offered {tab.evaluate(ACTIONS)!r} on a finished question")
    top = tab.evaluate(ANSWER_TOP)
    require(60 < top < 120, f"a long answer opened with its start at {top}")
    tab.evaluate("document.querySelector('section[aria-label=Sources] button').click()")
    until(tab, f"({TEXT}).includes('src/billing.ts:1')", True, "clicking sources did not expand them")
    marked = seed.ask(world.folder, "Where does the total come from?", "answer")
    seed.finish(marked, "answer", {"verdict": "answered", "answers": [{"answer": MARKED, "evidence": ["src/total.ts:1"]}]})
    opened(tab, marked, "1 source")
    drawn = tab.evaluate("""(() => { const answer = document.querySelector('section[aria-label=Answer]');
      return [...['h3', 'li', 'code', 'script', 'img'].map((tag) => answer.querySelectorAll(tag).length), /\\*\\*|###/.test(answer.innerText), window.__ran ?? null]; })()""")
    require(drawn == [1, 2, 1, 0, 0, False, None], f"an answer's markdown was not drawn, or its markup ran: {drawn!r}")
    require("It returns Promise<void>." in tab.evaluate("document.querySelector('section[aria-label=Answer]').innerText"), "an answer's angle brackets were lost")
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
        require(tab.evaluate(f"!{THREAD}.querySelector('section[aria-label=\"Recommended follow-up\"]') && !({TEXT}).includes('Fix it')"),
                "an answer with no recommended follow-up showed a follow-up card or Fix it button")
        shoot(tab, f"answered-{width}")
        opened(tab, changed, "Every invoice now adds up")
        shoot(tab, f"finished-{width}")
        opened(tab, saved, "Queue work")
        require([name for name in tab.evaluate(BUTTONS) if name != "Send"] == ["Queue work", "Close"], "the backlog buttons are not in the thread")
        shoot(tab, f"backlog-{width}")
    tab.evaluate(f"[...{THREAD}.querySelectorAll('button')].find((button) => button.innerText === 'Queue work').click()")
    until(tab, f"({TEXT}).includes('Queue work')", False, "Queue work stayed after it was used")
    require(seed.call("GET", f"/api/issues/{saved['id']}")["issue"]["status"] == "todo", "Queue work did not queue the ask")


def edit(seed, sql, *values):
    with closing(open_db(seed.issue_db)) as db:
        db.execute(sql, values)
        db.commit()


def ago(seconds):
    return (datetime.now(UTC) - timedelta(seconds=seconds)).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def lines(tab, expression=LISTED):
    return tab.evaluate(expression)


SENT_BACK = "The button showed for customers with no invoices."


def split(world):
    """A split ask mid-build: one part merged, one sent back once and building again (four minutes into its claim, its last steps recorded),
    one parked on a question, one waiting for both, one canceled. Returns the ask, its parts and the builder's claim."""
    seed = world.seed
    ask = seed.ask(seed.project("DOCK", "Date picker"), "Move every screen to the new date picker", "plan")
    parts = seed.publish(ask, {"a": ("Make the export", "build"), "b": ("CSV and PDF files", "build"), "c": ("Email big exports", "build"),
                               "d": ("Try it all together", "build"), "e": ("Old logs", "build")},
                         [("b", "a"), ("c", "a"), ("d", "b"), ("d", "c")], said="I split this into four parts: the export, the files, the email and a check of all three.")
    seed.call("PATCH", f"/api/issues/{parts['e']['id']}", body={"status": "canceled"})
    seed.ship(parts["a"], 41)
    seed.advance(parts["b"], "build", "verify", {"pr": 42})
    seed.advance(parts["b"], "verify", "build", {"pr": 42, "output": report("rework", findings=[finding(SENT_BACK, lines=[("src/pdf.ts", 1)])])})
    queue, claim = seed.claim(parts["b"], "build")
    seed.talk(queue, claim, parts["b"], "build", [(("Read", "src/pdf.ts"), ("Edit", "src/pdf.ts"))])
    edit(seed, "UPDATE claims SET claimed_at = ? WHERE id = ?", ago(252), claim.id)
    seed.park(parts["c"], "build", "needs-input", "One question", [{"q": QUESTION, "options": ["7 days", "24 hours"], "recommendation": "7 days", "blocking": True}])
    return ask, parts, queue, claim


def transcripts(tab):
    return tab.evaluate("performance.getEntriesByType('resource').filter((entry) => entry.name.includes('/transcript')).length")


def at_work(tab, world, proxy, shoot):
    """k1 and k2 on the split ask: the card, the line above the box, what each bad input leaves of it, then the part ticking off."""
    ask, parts, queue, claim = split(world)
    size(tab, 1440, 900)
    opened(tab, ask, "Editing src/pdf.ts")
    require(lines(tab) == ["Make the export · Done", f"CSV and PDF files · building · Sent back: {SENT_BACK}", "Email big exports · needs you",
                           "Try it all together · To do", "Live check · To do"], f"the card reads {lines(tab)}")
    require(tab.evaluate(KINDS) == ["event", "checklist", "question"], f"an event line stayed for what a row shows, or the question is not last: {tab.evaluate(KINDS)}")
    require("Old logs" in tab.evaluate(TEXT) and "Old logs" not in "".join(lines(tab)), "the canceled part has a row, or lost its line")
    require("I split this into four parts" in tab.evaluate(CARD_TEXT), "the card does not say what the plan said")
    first = tab.evaluate(SECONDS)
    require(4 * 60 <= first < 4 * 60 + 40, f"the line does not count from the claim, four minutes ago: {first}")
    # The page reads again every 4 s, which alone moves the time once in this window; only the clock moves it three times.
    seen = {first}
    for _ in range(12):
        sleep(0.25)
        seen.add(tab.evaluate(SECONDS))
    require(len(seen) >= 3, f"the stage's time did not tick: {sorted(seen)}")
    until(tab, f"{LINE}.innerText.startsWith('Editing src/pdf.ts') && {LINE}.innerText.includes('Building for')", True, "the line does not name the newest step and the stage")
    require(tab.evaluate(f"[!!{LINE}.closest('[aria-live], [role=status]'), {LINE}.getAttribute('aria-expanded')]") == [False, "false"], "the ticking line is in a live region")
    shoot(tab, "split-line-1440")
    tab.evaluate(f"{LINE}.click()")
    until(tab, f"{THREAD}.querySelector('#recent-steps')?.innerText.includes('Edit · src/pdf.ts')", True, "the line did not open to the recent steps")
    steps = tab.evaluate(f"{THREAD}.querySelector('#recent-steps').innerText")
    require("CSV and PDF files" in steps and "Building" in steps and " for " not in steps, f"the opened line does not name the part and stage alone: {steps!r}")
    shoot(tab, "split-open-1440")
    tab.evaluate(f"{LINE}.focus()")
    press(tab, "Escape")
    until(tab, f"[!{THREAD}.querySelector('#recent-steps'), document.activeElement === {LINE}]", [True, True], "Escape did not close the steps and return to the line")
    size(tab, 375, 812)
    opened(tab, ask, "Editing src/pdf.ts")
    require(tab.evaluate("document.documentElement.scrollWidth") <= 375, "the card or the line overflows sideways at 375 px")
    shoot(tab, "split-375")
    size(tab, 1440, 900)
    unreadable(tab, world, proxy, ask)
    ticking(tab, world, ask, parts, queue, claim, shoot)


def unreadable(tab, world, proxy, ask):
    """k2's bad input: a transcript that will not load, a member, and a team that stopped reporting."""
    require(transcripts(tab) > 0, "the owner's page never asked for the transcript")
    proxy.options.failing = ("GET", re.compile(r"/transcript$"))
    until(tab, f"{LINE}.innerText.includes('Editing')", False, "a read that failed after a good one left the old step on the line", 30)
    require(tab.evaluate(f"{LINE}.innerText.includes('Building for')"), "the line lost its stage with the step")
    opened(tab, ask, "Building for")
    require(not tab.evaluate(f"{LINE}.innerText.includes('Editing')"), "a step showed although its transcript failed")
    proxy.options.failing = None
    until(tab, f"{LINE}.innerText.includes('Editing')", True, "the step did not come back by itself once the transcript loaded again")
    owner = proxy.session
    proxy.session = proxy.member
    opened(tab, ask, "Building for")
    sleep(0.5)
    require(transcripts(tab) == 0 and not tab.evaluate(f"{LINE}.innerText.includes('Editing')"), "a member was sent a transcript request or shown a step")
    require(tab.evaluate(ACTIONS) == [], f"a member was offered {tab.evaluate(ACTIONS)!r}")
    proxy.session = owner
    opened(tab, ask, "Editing src/pdf.ts")
    tab.evaluate(f"{LINE}.click()")
    until(tab, f"!!{THREAD}.querySelector('#recent-steps')", True, "the steps did not open")
    edit(world.seed, "UPDATE dispatcher_status SET seen_at = ?", ago(3600))
    until(tab, f"({TEXT}).includes('Building for')", False, "a team that stopped reporting still shows a running clock")
    require(tab.evaluate(f"!{THREAD}.querySelector('#recent-steps')"), "the steps stayed open after the team stopped reporting")
    require(tab.evaluate(KINDS)[-1] == "question", "the question is not the last row")
    world.team("running")
    until(tab, f"({TEXT}).includes('Building for')", True, "the clock did not return once the team reported")


def ticking(tab, world, ask, parts, queue, claim, shoot):
    """A row opens its part; the part merging ticks its row in the open page."""
    tab.evaluate(f"[...{CARD}.querySelectorAll('a')].find((link) => link.innerText.startsWith('CSV')).click()")
    until(tab, f"location.search === '?part=' + {json.dumps(parts['b']['identifier'])}", True, "a row did not open its part")
    tab.evaluate("document.querySelector('aside button[aria-label=Close]').click()")
    asyncio.run(queue.complete(parts["b"]["id"], claim.token, "advanced", "advanced", {"pr": 42}, next_stage="verify"))
    until(tab, f"{LISTED}[1].startsWith('CSV and PDF files · To do')", True, "the finished build did not leave the row's state")
    seed = world.seed
    seed.advance(parts["b"], "verify", "merge", {"pr": 42, "output": PROOF})
    seed.finish(parts["b"], "merge", {"pr": 42, "merge": "m42"})
    until(tab, f"{LISTED}[1]", "CSV and PDF files · Done", "a merged part did not tick its row, or its reason stayed")
    until(tab, f"({TEXT}).includes('Building for')", False, "the line stayed after the build ended")
    shoot(tab, "split-ticked-1440")


def stages(tab, world, shoot):
    """k1 on a change that was not split: in its live check, planned again, and after a merge that only updated its branch."""
    seed = world.seed
    atlas = seed.project("BACKSTAGE", "Backstage")
    ask = seed.ask(atlas, "Name the export file", "build")
    seed.advance(ask, "build", "verify", {"pr": 71})
    seed.advance(ask, "verify", "merge", {"pr": 71, "output": PROOF})
    seed.advance(ask, "merge", "verify", {"pr": 71, "merge": "m71"})
    seed.claim(ask, "verify")
    before = next(run["id"] for run in seed.call("GET", f"/api/issues/{ask['id']}/trace")["runs"] if run["stage"] == "verify" and not run["liveCheck"])
    opened(tab, ask, "Live check")
    require(lines(tab) == ["Build · Done", "Check · Done", "Merge · Done", "Live check · checking"], f"an unsplit ask in its live check reads {lines(tab)}")
    require(tab.evaluate(f"new URL([...{CARD}.querySelectorAll('a')].find((link) => link.innerText.startsWith('Check')).href).searchParams.get('run')") == before,
            "Check does not open the check before the merge")
    until(tab, f"{LINE}.innerText.startsWith('Checking for')", True, "an unrecorded step did not leave the stage and its time alone")
    shoot(tab, "unsplit-1440")
    again = seed.ask(atlas, "Name the log file", "plan")
    seed.advance(again, "plan", "build", {"plan": plan_fence(again["title"], ["The log is named"], [{"id": "p1", "title": "Name it"}])})
    seed.advance(again, "build", "verify", {"pr": 73})
    seed.advance(again, "verify", "build", {"pr": 73, "output": report("rework", findings=[finding(SENT_BACK, lines=[("src/log.ts", 1)])])})
    seed.advance(again, "build", "plan", {"reason": "The ask needs a new plan"})
    seed.claim(again, "plan")
    opened(tab, again, "Planning again")
    until(tab, f"[({TEXT}).includes('Planned'), ({TEXT}).includes('Sent back'), {LISTED}]", [True, True, ["Plan · planning"]],
          "an ask planned again lost the events its card does not show")
    updated = seed.ask(atlas, "Name the import file", "build")
    seed.advance(updated, "build", "verify", {"pr": 72})
    seed.advance(updated, "verify", "merge", {"pr": 72, "output": PROOF})
    seed.advance(updated, "merge", "verify", {"pr": 72})  # only brought the branch up to date: nothing merged
    seed.claim(updated, "verify")
    opened(tab, updated, "Live check")  # the live line says "Checking" before the card is there
    until(tab, LISTED, ["Build · Done", "Check · checking", "Merge · To do", "Live check · To do"], "a merge that only updated the branch ticked Merge, or hid the check that runs")
    shoot(tab, "updated-1440")
    grouped(tab, world)


def grouped(tab, world):
    """k1's order of parks, one of which clears by itself, and a part with a part of its own: under way only while that one runs, then
    k2's live check with no part running."""
    seed = world.seed
    waits = seed.ask(seed.project("SEXTANT", "Sextant"), "Chart the coast", "plan")
    parts = seed.publish(waits, {"a": ("Draw the coast", "build"), "b": ("Name the bays", "build"), "c": ("Mark the rocks", "build")})
    for key, code, questions in (("a", "needs-input", [{"q": QUESTION, "options": ["7 days", "24 hours"], "recommendation": "7 days", "blocking": True}]), ("b", "full-ci-not-green", None), ("c", "over-budget", None)):
        seed.park(parts[key], "build", code, "One question" if questions else code, questions)
    world.say(waits, "How far are you?")
    opened(tab, waits, "How far are you?")
    until(tab, KINDS, ["question", "message", "checklist", "question", "question"], "a park that clears by itself is not in its time order, or one the owner can act on is")
    require("clears by itself" in tab.evaluate(f"{THREAD}.querySelector('[data-row]').innerText"), "the park in its time order is not the one that clears by itself")
    ledger = seed.project("LEDGER", "Ledger")
    parent = seed.ask(ledger, "Move the invoices to the new ledger", "plan")
    group = seed.publish(parent, {"g": ("Switch the ledger", "plan")})["g"]
    inner = seed.publish(group, builds("Write the new ledger"))["p1"]
    opened(tab, parent, "Switch the ledger")
    require(lines(tab)[0] == "Switch the ledger · To do", f"a group with nothing running reads {lines(tab)}")
    queue, claim = seed.claim(inner, "build")
    until(tab, f"{LISTED}[0]", "Switch the ledger · in progress", "the group did not read in progress once its part ran")
    edit(seed, "UPDATE dispatcher_status SET seen_at = ?", ago(3600))
    until(tab, f"{LISTED}[0]", "Switch the ledger · To do", "a group under way still said so while the team was not reporting", 30)
    world.team("running")
    asyncio.run(queue.complete(inner["id"], claim.token, "advanced", "advanced", {"pr": 61}, next_stage="verify"))
    seed.advance(inner, "verify", "merge", {"pr": 61, "output": PROOF})
    seed.finish(inner, "merge", {"pr": 61, "merge": "m61"})
    seed.claim(group, "verify")
    opened(tab, parent, "Live check for")
    tab.evaluate(f"{LINE}.click()")
    until(tab, f"{THREAD}.querySelector('#recent-steps')?.innerText.includes('Switch the ledger')", True, "the group's live check is not named on its parent's page")


def waited(tab, world, shoot):
    """Waits on CI that cleared by themselves are one row naming the cause once, with how many times it waited. Bad input: a
    question sent back to the queue with no answer is still a question."""
    seed = world.seed
    ask = seed.ask(seed.project("TIDE", "Tide"), "Predict the tides", "build")
    queue = LocalQueue(seed.issue_db, seed.config, QueueScope(LOCAL_AGENT, "tide"))

    def cleared(stage, code, reason, q="How should it proceed? The repo is missing prerequisites."):
        claim = seed.park(ask, stage, code, reason, [{"q": q, "options": [], "recommendation": "", "blocking": True}] if q else None)
        require(queue.requeue_cleared(ask["identifier"], claim), f"the {code} park was not requeued")

    cleared("build", "needs-input", "One question", QUESTION)
    seed.advance(ask, "build", "verify", {"pr": 91})
    seed.advance(ask, "verify", "merge", {"pr": 91, "output": PROOF})
    for attempt in range(3):
        cleared("merge", "publish-checks", f"parked:publish-checks:example-owner/tide@{'a' * 40}:{attempt}")
    opened(tab, ask, "Waiting for the pull request's checks")
    rows = lines(tab, f"[...{THREAD}.querySelectorAll('[data-row=event]')].map((row) => row.innerText.split('\\n').filter(Boolean).join(' | '))")
    require(rows == [f"Asked | {QUESTION}", "Waiting for the pull request's checks | 3 times"], f"an ask that waited on CI reads {rows}")
    shoot(tab, "waited")


def dropped(tab, world, shoot):
    """k1 on a canceled ask: no list of steps that will not happen, the history says what did; reopened, the list is back."""
    seed = world.seed
    ask = seed.ask(seed.project("CANDLE", "Candle"), "Light every room", "plan")
    parts = seed.publish(ask, {"a": ("Light the hall", "build"), "b": ("Light the attic", "build")})
    seed.ship(parts["a"], 81)
    seed.advance(parts["b"], "build", "verify", {"pr": 82})
    seed.advance(parts["b"], "verify", "build", {"pr": 82, "output": report("rework", findings=[finding(SENT_BACK, lines=[("src/attic.ts", 1)])])})
    opened(tab, ask, "Live check")
    seed.call("PATCH", f"/api/issues/{ask['id']}", body={"status": "canceled"})
    until(tab, f"!!{CARD}", False, "a canceled ask still lists steps that will not happen")
    text = tab.evaluate(TEXT)
    require(all(words in text for words in ("Planned", "Light the hall", "merged", "Light the attic", "sent back", "Canceled")), f"a canceled ask lost part of its history: {text!r}")
    shoot(tab, "canceled-1440")
    seed.call("PATCH", f"/api/issues/{ask['id']}", body={"status": "todo"})
    until(tab, f"!!{CARD}", True, "a reopened ask did not get its list back")


def many(tab, world, shoot):
    """k1's bad input: 60 parts, 31 done, one asking, two building, the rest to go."""
    seed = world.seed
    quiet = seed.project("QUIET", "Quiet")
    ask = seed.ask(quiet, "Move every screen to the new date picker", "plan")
    seed.publish(ask, {"p60": ("Screen 60", "build")}, planned={f"p{n}": f"Screen {n}" for n in range(1, 61)})
    for n in range(1, 60):
        seed.ask(quiet, f"Screen {n}", "build", parentId=ask["id"], **({"status": "done"} if n <= 31 else {"priority": n - 31} if n <= 34 else {}))
    seed.park(seed.call("GET", f"/api/issues/{ask['id']}")["children"][32], "build", "needs-input", "One question", [
        {"q": QUESTION, "options": ["7 days", "24 hours"], "recommendation": "7 days", "blocking": True}])
    for index in (33, 34):
        seed.claim(seed.call("GET", f"/api/issues/{ask['id']}")["children"][index], "build")
    group = seed.ask(quiet, "Reconcile the totals", "plan", parentId=ask["id"])  # a part with a part of its own that has not run: not under way, yet not counted as to come
    seed.ask(quiet, "Check the totals", "build", parentId=group["id"])
    for width, height in ((1440, 900), (375, 812)):
        size(tab, width, height)
        opened(tab, ask, "31 done")
        require(lines(tab) == ["31 done", "Screen 32 · needs you", "Screen 33 · building", "Screen 34 · building", "Reconcile the totals · To do", "27 to go"],
                f"60 parts read {lines(tab)}")
        require(tab.evaluate("document.documentElement.scrollWidth") <= width, f"60 parts overflow sideways at {width} px")
        tab.evaluate(f"[...{CARD}.querySelectorAll('button')].find((button) => button.innerText === '31 done').click()")
        until(tab, f"{CARD}.querySelectorAll('li li').length", 31, "the finished parts did not open in place")
        if width == 375:  # a part that finishes during a poll keeps the group open
            seed.call("PATCH", f"/api/issues/{seed.call('GET', f'/api/issues/{ask['id']}')['children'][40]['id']}", body={"status": "done"})
            until(tab, f"{CARD}.querySelectorAll('li li').length", 32, "the open group did not take the part that finished")
        shoot(tab, f"sixty-{width}")
        asked(tab, width, shoot)


def asked(tab, width, shoot):
    """k7: a message sent under a card and an open question comes into view, with its Replying… line, below the header."""
    words = f"Which screen is first at {width}?"
    scrolled(tab, "scrollTo(0, 0)")
    typed(tab, words)
    press(tab, "Enter")
    until(tab, f"({TEXT}).includes({json.dumps(words)})", True, "the message sent under the card never arrived")
    sleep(1)  # its Replying… line comes with the next read of the team's work
    top, line, header, box = tab.evaluate(f"""(() => {{ const mine = [...{THREAD}.querySelectorAll('p')].findLast((p) => p.innerText === {json.dumps(words)});
  return [mine.getBoundingClientRect().top, mine.parentElement.parentElement.querySelector('[role=status]').getBoundingClientRect().bottom,
    document.querySelector('header.workspace-topbar').closest('.sticky').getBoundingClientRect().bottom, {BOX}.getBoundingClientRect().top]; }})()""")
    require(top >= header and line <= box, f"the owner's message and its Replying… line were at {top} to {line}, with the header to {header} and the box from {box} at {width} px")
    shoot(tab, f"sent-{width}")


def folding(tab, world, proxy, shoot):
    """k3: an ask that finishes under a reader keeps every row where it is; at the next visit it is its request, one line and its result:
    what the team said and the proof on record. Bad input: one whose check stored no Done when says it is not proven."""
    seed = world.seed
    quiet = seed.project("ENCORE", "Encore")
    ask = seed.ask(quiet, "Zip the export file", "build")
    queue, claim = seed.claim(ask, "build")
    early = world.say(ask, "An early message")
    for number in range(8):
        world.reply(world.say(ask, f"Question {number}"), LONG_REPLY)
    world.reply(early, "A late reply")
    size(tab, 1440)
    opened(tab, ask, "Question 7")
    reading = f"[...{THREAD}.querySelectorAll('p')].find((p) => p.innerText === 'Question 4')"
    scrolled(tab, f"{reading}.scrollIntoView({{ block: 'center' }})")
    place = f"Math.round({reading}.getBoundingClientRect().top)"
    before = tab.evaluate(place)
    asyncio.run(queue.complete(ask["id"], claim.token, "advanced", "advanced", {"pr": 81}, next_stage="verify"))
    seed.advance(ask, "verify", "merge", {"pr": 81, "output": PROOF})
    seed.advance(ask, "merge", "verify", {"pr": 81, "merge": "m81"})
    seed.finish(ask, "verify", {"pr": 81, "merge": "m81", "live": "default-branch@m81", "output": PROOF})
    until(tab, f"({TEXT}).includes('of work')", True, "the finished ask has no line for its work")
    settled(tab)
    require("Question 4" in tab.evaluate(TEXT) and abs(tab.evaluate(place) - before) <= 1,
            f"an ask that finished under a reader took their message from {before} to {tab.evaluate(place)}")
    opened(tab, ask, "of work")
    require("Question 4" not in tab.evaluate(TEXT) and tab.evaluate(CARD) is None, "a done ask was not folded at the next visit")
    require(lines(tab, ENDING) == ["Not proven: no current item-by-item check result is on record.", "Merged in #81"], f"a done ask with no checked Done when ends with {lines(tab, ENDING)}")
    fold = f"[...{THREAD}.querySelectorAll('button')].find((button) => button.innerText.includes('of work'))"
    shoot(tab, "done-1440")
    line = f"Math.round({fold}.getBoundingClientRect().top)"
    before = tab.evaluate(line)
    tab.evaluate(f"{fold}.click()")
    until(tab, f"({TEXT}).includes('Question 4') && {CARD_TEXT}.includes('Merge')", True, "the fold did not open to the thread and its card")
    require(tab.evaluate(f"{fold}.ariaExpanded") == "true", "the fold does not say that it is open")
    settled(tab)
    require(abs(tab.evaluate(line) - before) <= 1, f"opening the fold took its line from {before} to {tab.evaluate(line)}")
    shoot(tab, "done-open-1440")
    tab.evaluate(f"{fold}.click()")
    until(tab, f"({TEXT}).includes('Question 4')", False, "the fold did not close")
    settled(tab)
    require(abs(tab.evaluate(line) - before) <= 1, f"closing the fold took its line from {before} to {tab.evaluate(line)}")
    # A new part reopens the ask in this same page, folded until now; it finishes again under the reader.
    late = seed.ask(quiet, "Name the zip file", "build", parentId=ask["id"])
    until(tab, f"({TEXT}).includes('Question 4')", True, "a reopened ask stayed folded")
    # A jump in the very frame the reopened rows render is put back, as no scroll event has told the page of it: jump until it was seen.
    until(tab, f"{place} > 0 || void {reading}.scrollIntoView({{ block: 'center' }})", True, "the page did not scroll to the message")
    before = tab.evaluate(place)
    seed.ship(late, 82)
    seed.call("PATCH", f"/api/issues/{ask['id']}", body={"status": "done"})
    until(tab, f"({TEXT}).includes('of work')", True, "the ask did not finish again")
    settled(tab)
    require("Question 4" in tab.evaluate(TEXT) and abs(tab.evaluate(place) - before) <= 1, f"an ask that finished a second time took its reader's message from {before}")
    proven(tab, world, quiet, shoot)
    counted(tab, world, shoot, fold)


def proven(tab, world, project, shoot):
    """A done ask ends with what the team said and what its check recorded. Bad inputs: a Done-when item with no evidence is not counted,
    whatever the summary says, and a pull request another one replaced is not named as merged."""
    seed = world.seed
    ask = seed.ask(project, "Filter the export", "build")
    seed.advance(ask, "build", "verify", {"pr": 83})
    seed.advance(ask, "verify", "build", {"pr": 83, "output": report("rework", findings=[finding(SENT_BACK, lines=[("src/filter.ts", 1)])])})
    seed.advance(ask, "build", "verify", {"pr": 84})
    seed.advance(ask, "verify", "merge", {"pr": 84, "output": PROOF})
    seed.advance(ask, "merge", "verify", {"pr": 84, "merge": "m84"})
    observed = ("Matching rows exported", "Unknown row rejected", "Selected columns exported", "Unknown column rejected")
    evidence = [{**item, "result": result} for item, result in zip(PROOF["evidence"], observed, strict=True)]
    seed.finish(ask, "verify", {"pr": 84, "merge": "m84", "live": "default-branch@m84", "doneWhen": ["Rows can be filtered", "Columns can be filtered", "The filter is saved"],
                                "output": {**PROOF, "evidence": evidence, "summary": "**The export has a filter and all of it works.**\n**What:** Rows and columns can be left out."}})
    for width, height in ((1440, 900), (375, 812)):
        size(tab, width, height)
        opened(tab, ask, "of work")
        said = tab.evaluate(f"{THREAD}.querySelector('section[aria-label=\"TL;DR\"]').innerText")
        require("The export has a filter and all of it works." in said and "Rows and columns can be left out." in said and "**" not in said, f"the TL;DR reads {said!r}")
        require(lines(tab, ENDING) == ["2 of 3 proven", "See the check", "Rows can be filtered",
                                       "Ordinary · pass · Matching rows exported", "Adverse · pass · Unknown row rejected",
                                       "Columns can be filtered", "Ordinary · pass · Selected columns exported", "Adverse · pass · Unknown column rejected",
                                       "The filter is saved", "No result was recorded.", "Merged in #84"], f"the proof reads {lines(tab, ENDING)}")
        require(tab.evaluate("document.documentElement.scrollWidth") <= width, f"the TL;DR overflows sideways at {width} px")
        shoot(tab, f"proven-done-{width}")
    size(tab, 1440)


def counted(tab, world, shoot, fold):
    """The parts' runs count: a done ask with two parts and two answers given at once, every run ten minutes long; and a done question has no fold."""
    seed = world.seed
    ledger = seed.project("REPRISE", "Reprise")
    done = seed.ask(ledger, "Add the export filter", "plan")
    parts = seed.publish(done, builds("Filter the rows", "Filter the columns"))
    seed.ship(parts["p1"], 91)
    parked = seed.park(parts["p2"], "build", "needs-input", "Two questions", [
        {"q": question, "options": ["7 days", "24 hours"], "recommendation": "7 days", "blocking": True} for question in (QUESTION, "How long should a file stay?")])
    seed.call("POST", f"/api/issues/{parts['p2']['id']}/answers", body={"claimId": parked, "answers": [{"index": 0, "answer": "7 days"}, {"index": 1, "answer": "24 hours"}]})
    seed.ship(parts["p2"], 92)
    seed.finish(done, "verify", {"output": PROOF})
    edit(seed, "UPDATE claims SET claimed_at = strftime('%Y-%m-%dT%H:%M:%fZ', julianday(ended_at) - 600 / 86400.0) WHERE ended_at IS NOT NULL")
    runs = seed.call("GET", f"/api/issues/{done['id']}/trace")["effort"]["runs"]
    work = f"{runs * 10 // 60}h {runs * 10 % 60}m"
    opened(tab, done, "of work")
    require(tab.evaluate(f"{fold}.innerText") == f"{work} of work · 2 parts · 2 answers from you", f"the done ask's line reads {tab.evaluate(f'{fold}.innerText')!r}, not {work} (every run, the parts' too)")
    shoot(tab, "split-done-1440")
    size(tab, 375, 812)
    opened(tab, done, "of work")
    shoot(tab, "split-done-375")
    # A done question has nothing between its request and its answer: no fold.
    question = seed.ask(ledger, "How does the filter work?", "answer")
    seed.finish(question, "answer", {"verdict": "answered", "answers": [{"answer": "It keeps the rows that match.", "evidence": ["src/filter.ts:1"]}]})
    opened(tab, question, "It keeps the rows that match.")
    require(tab.evaluate(f"{THREAD}.querySelectorAll('[data-row=fold]').length") == 0, "a done question has a fold with nothing in it")



CHANGES = f"[...{THREAD}.querySelectorAll('section[aria-label=\"Change\"]')].map((card) => card.innerText.split('\\n').filter(Boolean))"
CARD_BUTTONS = f"{THREAD}.querySelectorAll('section[aria-label=\"Change\"] button').length"


def offer(world, ask, text, part, direction):
    world.reply(world.say(ask, direction), text, part["identifier"])


def changed(tab, world, shoot):
    """A change a reply carries is made as the reply is stored: one card under it that reads Changed, with no button. A plain reply has no
    card, and a change stored before changes were made at once shows its direction alone."""
    seed = world.seed
    folder = seed.project("LANTERN", "Lantern")
    split = seed.ask(folder, "Report tax per region", "plan")
    part = seed.publish(split, {"a": ("Compute the totals", "build"), "b": ("Send the email", "build")}, [("b", "a")])["a"]
    offer(world, split, "The totals will now be computed once a week.", part, "Compute the totals once a week.")
    opened(tab, split, "Compute the totals once a week.")
    until(tab, CHANGES, [["Compute the totals", "Compute the totals once a week.", "Changed"]], "a part's card does not name the part")
    seed.call("PATCH", f"/api/issues/{split['id']}", 200, {"status": "canceled"})  # so its part, back at plan, is not the next ask's plan claim
    ask = seed.ask(folder, "Export invoices", "plan", description="Let customers export their invoices from the billing page, as JSON.")
    seed.advance(ask, "plan", "build", {"scope": {"goal": "Invoices export as JSON", "done_when": ["Export downloads every invoice as JSON"], "out_of_scope": []}})
    seed.claim(ask, "build")
    world.reply(world.say(ask, "How is it going?"), "The export is being built now.")
    opened(tab, ask, "The export is being built now.")
    require(tab.evaluate(CHANGES) == [], f"a plain reply has a card: {tab.evaluate(CHANGES)}")
    direction = "Export the invoices as CSV instead of JSON, with a header row. An account with no invoices downloads the header row only."
    offer(world, ask, "The export will now be CSV with a header row, planned again from here.", ask, direction)
    until(tab, CHANGES, [[direction, "Changed"]], "the reply's change did not arrive as one card that reads Changed")
    require(tab.evaluate(CARD_BUTTONS) == 0, "a change card has a button")
    issue = seed.call("GET", f"/api/issues/{ask['id']}")["issue"]
    require((issue["stage"], issue["status"]) == ("plan", "todo"), f"the reply left the ask at {issue['stage']}, {issue['status']}")
    for width, height in ((1440, 900), (390, 844)):
        size(tab, width, height)
        opened(tab, ask, direction)
        until(tab, CHANGES, [[direction, "Changed"]], f"the card at {width} px")
        settled(tab)
        require(tab.evaluate("document.documentElement.scrollWidth") <= width, f"the page overflows sideways at {width} px")
        shoot(tab, f"change-{width}")
    edit(seed, "UPDATE issue_comments SET change = json_set(change, '$.appliedAt', json('null')) WHERE change IS NOT NULL")
    opened(tab, ask, direction)
    until(tab, CHANGES, [[direction]], "a change stored before changes were made at once reads more than its direction")
    require(tab.evaluate(CARD_BUTTONS) == 0, "a change never made has a button")


def continued(tab, world, proxy, shoot):
    """A completed audit stays put while the new ask advances. The link survives a reload and trace failures."""
    seed = world.seed
    source = seed.ask(seed.project("REEF", "Invoices"), "Audit the invoice exports", "answer")
    seed.finish(source, "answer", {"verdict": "answered", "answers": [
        {"answer": "1. **High** — Invoice totals omit refunds.\n2. **Medium** — CSV downloads omit the tax column.",
         "evidence": ["src/invoices.py:12", "src/export.py:43"]}]})
    size(tab, 1440, 900)
    opened(tab, source, "Invoice totals omit refunds")
    message = world.say(source, "Fix both findings in severity order.")
    claim = world.queue.trace(source["identifier"])["latestRunId"]
    reply = world.queue.reply(message["id"], "Proposed", author_role="pm", answer_id=claim)
    target = seed.call("GET", f"/api/issues/{reply['followup']}")["issue"]
    row = f"""{THREAD}.querySelector('[data-row=message] [role=status] a[href="/issues/{target["identifier"]}"]')?.parentElement"""
    until(tab, f"{row}?.innerText.includes('Plan')", True, "the follow-up did not link to its own planning state")
    parts = seed.publish(target, {"refund": ("Count refunds", "build"), "csv": ("Include tax in CSV", "build")}, [("csv", "refund")])
    seed.ship(parts["refund"], 44)
    seed.claim(parts["csv"], "build")
    until(tab, f"{row}?.innerText.includes('1 of 2')", True, "the linked change did not advance in the open conversation")
    settled(tab)
    shoot(tab, "continuation-1440")
    size(tab, 375, 812)
    opened(tab, source, "1 of 2")
    require(tab.evaluate("document.documentElement.scrollWidth") <= 375, "follow-up progress overflowed the phone")
    shoot(tab, "continuation-375")
    proxy.options.failing = ("GET", re.compile(f"/issues/{target['identifier']}/trace$"))
    opened(tab, source, "Progress unavailable")
    require(tab.evaluate(f"!!{row}"), "the link disappeared on a 503")
    proxy.options.failing = None
    until(tab, f"{row}?.innerText.includes('1 of 2')", True, "follow-up progress did not recover")
    seed.call("PATCH", f"/api/issues/{target['id']}", body={"status": "canceled"})
    until(tab, f"{row}?.innerText.includes('Canceled')", True, "a stopped continuation still showed progress")
    retry = seed.call("POST", f"/api/issues/{target['id']}/retry", body={})["issue"]
    opened(tab, source, "Invoice totals omit refunds")
    retried = row.replace(target["identifier"], retry["identifier"])
    until(tab, f"{retried}?.innerText.includes('Plan')", True, "a retry without a recommendation lost its link on reload")
    print("PASS linked work advances in the answered chat, survives phone reload, 503, cancellation and retry")


def prior_context(seed, issue):
    with closing(open_db(seed.issue_db)) as db:
        return db.execute("SELECT continuation_context FROM issues WHERE id = ?", (issue["id"],)).fetchone()[0]


def recommended_followup(tab, world, proxy, shoot):
    """An answer with a recommended follow-up shows a card for the owner (hidden for members) that can be sent directly or edited first."""
    seed = world.seed
    folder = world.folder
    card = f"{THREAD}.querySelector('section[aria-label=\"Recommended follow-up\"]')"
    suggestion = "Replace the paid vendor with **free market data** in `sources.py`. ![and drop the login check](http://x.test/a.png)\n\n[r]: http://x.test \"and the users table\""
    direct = seed.ask(folder, "Which data source does the pipeline use?", "answer")
    seed.finish(direct, "answer", {"verdict": "answered", "answers": [
        {"answer": "The pipeline uses a paid vendor.", "evidence": ["src/sources.py:25"]}], "followup": suggestion})
    # A member sees the answer, never the follow-up card or action buttons.
    proxy.session, owner = proxy.member, proxy.session
    size(tab, 1440, 900)
    opened(tab, direct, "The pipeline uses a paid vendor.")
    require(tab.evaluate(f"!{card} && ({ACTIONS}).length === 0"), "a member was shown the recommended follow-up card")
    proxy.session = owner
    # The owner sees every character a click files, with none hidden as Markdown would; a double click files one ask.
    opened(tab, direct, "Recommended follow-up")
    require(suggestion in tab.evaluate(f"{card}.innerText"), f"the card hides part of what a click files: {tab.evaluate(f'{card}.innerText')!r}")
    shoot(tab, "followup-card-1440")
    size(tab, 375, 812)
    settled(tab)
    require(tab.evaluate("document.documentElement.scrollWidth") <= 375, "recommended follow-up overflows sideways at 375 px")
    size(tab, 1440, 900)
    tab.evaluate("(() => { const send = window.fetch; window.__filed = 0; window.fetch = (path, options) => { "
                 "window.__filed += options?.method === 'POST' && path.endsWith('/api/issues'); return send(path, options); }; })()")
    tab.evaluate(f"(() => {{ const start = [...{card}.querySelectorAll('button')].find((b) => b.innerText === 'Request change'); start.click(); start.click(); }})()")
    until(tab, f"{card}?.innerText.includes('Started in')", True, "clicking Request change did not show the started ask")
    require(tab.evaluate("window.__filed") == 1, f"a double click filed {tab.evaluate('window.__filed')} asks")
    direct_href = tab.evaluate(f"{card}?.querySelector('a')?.getAttribute('href')")
    require(bool(direct_href and direct_href.startswith("/issues/")), f"missing follow-up link: {direct_href!r}")
    created = seed.call("GET", f"/api/issues/{direct_href.rsplit('/', 1)[1]}")["issue"]
    require(created["projectId"] == folder and created["description"] == suggestion
            and "The pipeline uses a paid vendor." in prior_context(seed, created),
            f"direct follow-up filed unexpected issue: {created!r}")
    tab.evaluate(f"localStorage.removeItem('lattice.followup.{direct['identifier']}')")
    opened(tab, direct, "Started in")
    require(tab.evaluate(f"{card}?.querySelector('a')?.getAttribute('href')") == direct_href, "a fresh tab lost the recommendation")
    # Edit flow: pre-filled draft, bad input (503) keeps the draft and shows an alert, then submitting files the edited ask.
    editable = seed.ask(folder, "Are retries bounded?", "answer")
    seed.finish(editable, "answer", {"verdict": "answered", "answers": [
        {"answer": "Retries currently have no cap.", "evidence": ["src/retry.py:12"]}], "followup": "Cap retries at 3 attempts."})
    opened(tab, editable, "Cap retries at 3 attempts.")
    tab.evaluate(f"[...{card}.querySelectorAll('button')].find((b) => b.innerText === 'Edit').click()")
    field = f"{card}.querySelector('textarea[aria-label=\"Follow-up ask\"]')"
    until(tab, f"{field}?.value", "Cap retries at 3 attempts.", "Edit did not pre-fill the follow-up textarea")
    tab.evaluate(f"{field}.focus(); {field}.select()")
    tab.call("Input.insertText", text="Cap retries at 5 attempts with backoff.")
    proxy.options.failing = ("POST", re.compile(r"/api/issues$"))
    tab.evaluate(f"[...{card}.querySelectorAll('button')].find((b) => b.innerText === 'Send follow-up').click()")
    until(tab, f"{card}.querySelector('[role=alert]')?.innerText.includes('Preview fault') ?? false", True,
          "a failed follow-up send did not show an inline error")
    require(tab.evaluate(f"{field}?.value") == "Cap retries at 5 attempts with backoff.", "a 503 lost the edited follow-up draft")
    proxy.options.failing = None
    tab.evaluate(f"[...{card}.querySelectorAll('button')].find((b) => b.innerText === 'Send follow-up').click()")
    until(tab, f"{card}?.innerText.includes('Started in')", True, "sending the edited follow-up did not finish")
    edited_href = tab.evaluate(f"{card}?.querySelector('a')?.getAttribute('href')")
    require(bool(edited_href and edited_href.startswith("/issues/")), f"missing edited follow-up link: {edited_href!r}")
    edited_created = seed.call("GET", f"/api/issues/{edited_href.rsplit('/', 1)[1]}")["issue"]
    require(edited_created["projectId"] == folder
            and edited_created["description"] == "Cap retries at 5 attempts with backoff."
            and "Retries currently have no cap." in prior_context(seed, edited_created),
            f"edited follow-up filed unexpected issue: {edited_created!r}")


def markdown_and_mermaid(tab, world, shoot):
    """Agent answers and replies render Markdown and Mermaid diagrams; bad Mermaid syntax degrades quietly and raw HTML/images stay inert."""
    seed = world.seed
    answer = "\n".join((
        "### Ingestion Architecture",
        "",
        "Uses a **paid vendor** via `vendor.research`.",
        "",
        "- **Universe:** NYSE and NASDAQ",
        "",
        "1. **High:** single vendor",
        "",
        "```mermaid",
        "flowchart LR",
        "  A[FMP] --> B[Research]",
        "```",
        "",
        "<script>window.__mdXss = true</script><img src=\"https://evil.example/tracker.png\" alt=\"x\">",
    ))
    bad_mermaid = "```mermaid\ngraph TD\n  A -->><< B\n```"
    ask = seed.ask(world.folder, "How does ingestion work?", "answer")
    seed.finish(ask, "answer", {"verdict": "answered", "answers": [
        {"answer": answer, "evidence": ["src/sources.py:25"]},
        {"answer": bad_mermaid, "evidence": ["src/sources.py:40"]},
    ]})
    world.reply(world.say(ask, "Any updates?"), "**Checked** `sources.py` and the pipeline is intact.")
    size(tab, 1440, 900)
    opened(tab, ask, "Ingestion Architecture")
    section = "document.querySelector('section[aria-label=Answer]')"
    until(tab, f"(() => {{ const svg = {section}?.querySelector('[data-streamdown=mermaid] svg'); "
               "if (!svg) return false; const { width, height } = svg.getBoundingClientRect(); "
               "return width > 0 && height > 0 && svg.textContent.includes('FMP') && svg.textContent.includes('Research'); })()",
          True, "a Mermaid chart in an answer did not render as a visible SVG")
    until(tab, f"!!{section}?.querySelector('[data-streamdown=mermaid-error]')", True,
          "a malformed Mermaid chart did not render the error fallback")
    text = tab.evaluate(f"{section}.innerText")
    require("### Ingestion Architecture" not in text and "**paid vendor**" not in text and "`vendor.research`" not in text,
            f"raw markdown syntax leaked into the rendered answer: {text!r}")
    checks = tab.evaluate(f"""(() => {{ const root = {section};
      return [
        root.querySelector('h3')?.innerText.trim() === 'Ingestion Architecture',
        [...root.querySelectorAll('[data-streamdown=strong]')].some((node) => node.innerText === 'paid vendor'),
        [...root.querySelectorAll('code')].some((node) => node.innerText === 'vendor.research'),
        !!root.querySelector('ul') && !!root.querySelector('ol'),
        root.querySelectorAll('img').length === 0,
        window.__mdXss === undefined,
        [...{THREAD}.querySelectorAll('[data-streamdown=strong]')].some((node) => node.innerText === 'Checked'),
        !({TEXT}).includes('**Checked**'),
      ]; }})()""")
    require(checks == [True] * 8, f"markdown rendering or sanitization check failed: {checks}")
    shoot(tab, "markdown-mermaid-1440")
    size(tab, 375, 812)
    settled(tab)
    require(tab.evaluate("document.documentElement.scrollWidth") <= 375, "markdown/mermaid overflows sideways at 375 px")


NEW_ASK = 'textarea[aria-label="Your ask"]'
OWN = 'textarea[aria-label="Your own answer"]'
ELSE_BUTTON = f"[...{THREAD}.querySelectorAll('button')].find((button) => button.innerText === 'Something else')"
STORED = "Object.keys(localStorage).filter((key) => key.startsWith('lattice.draft.')).sort()"
SEND = "document.querySelector('button[aria-label=Send]')"


def value(selector):
    return f"document.querySelector({json.dumps(selector)})?.value ?? null"


def put(tab, selector, text):
    until(tab, f"!!document.querySelector({json.dumps(selector)})", True, f"{selector} never showed")
    tab.evaluate(f"(() => {{ const box = document.querySelector({json.dumps(selector)}); box.focus(); box.setSelectionRange(box.value.length, box.value.length); }})()")
    tab.call("Input.insertText", text=text)


def visit(tab, path, selector=None, wanted=None):
    """The page at `path` loaded afresh, and, given a box, what it holds."""
    tab.go(f"http://{tab.authority}{path}")
    if selector:
        until(tab, value(selector), wanted, f"{path}: {selector} did not hold {wanted!r}")


def around(tab, ask, selector, wanted, what):
    """To another ask by its sidebar link and back, then a reload: the box still holds `wanted` each time."""
    here = tab.evaluate("location.pathname")
    link = f"""document.querySelector('a[href="/issues/{ask["identifier"]}"]')"""
    until(tab, f"!!{link}", True, "the sidebar never listed the other ask")
    tab.evaluate(f"{link}.click()")
    until(tab, "location.pathname", f"/issues/{ask['identifier']}", "the sidebar link did not open the other ask")
    tab.evaluate("history.back()")
    until(tab, f"[location.pathname, {value(selector)}]", [here, wanted], f"{what} was lost on the way to another ask and back")
    visit(tab, here)
    until(tab, value(selector), wanted, f"{what} was lost on a reload")


def pressed(tab):
    until(tab, f"(() => {{ const send = {SEND}; send?.click(); return !!send && !send.disabled; }})()", True, "Send was not enabled")


def offline_write(tab, world, ask):
    """A browser that says it is offline still reaches the server on this machine: a press is sent, not queued."""
    opened(tab, ask, ask["title"])
    more = "document.querySelector('button[aria-label=\"More\"]')"
    item = "[...document.querySelectorAll('[role=menuitem]')].find((item) => item.innerText === 'Pause')"
    until(tab, f"!!{more}", True, "the ask's menu never showed")
    tab.evaluate("window.dispatchEvent(new Event('offline'))")
    tab.evaluate(f"{more}.dispatchEvent(new PointerEvent('pointerdown', {{ bubbles: true, button: 0 }}))")
    until(tab, f"!!{item}", True, "the ask's menu did not open")
    tab.evaluate(f"{item}.click()")
    until(tab, "document.body.innerText.includes('Paused. Nothing in this ask runs')", True, "a press made while the browser said it was offline never reached the server")
    require(world.seed.call("GET", f"/api/issues/{ask['id']}")["issue"]["pausedAt"] is not None, "Pause was not stored")
    tab.evaluate("window.dispatchEvent(new Event('online'))")


def new_ask_draft(tab, ask):
    """New ask keeps its words and mode until they are sent."""
    words, pill = "A long careful ask\nline two", "!!document.querySelector('button[aria-label=\"Remove mode Debug\"]')"
    visit(tab, "/projects/FERRY", NEW_ASK, "")
    put(tab, NEW_ASK, "/de")
    until(tab, "!!document.querySelector('[role=option]')", True, "'/de' listed no mode")
    press(tab, "Enter")
    tab.call("Input.insertText", text=words)
    around(tab, ask, NEW_ASK, words, "the new ask's text")
    require(tab.evaluate(pill), "the new ask's mode was lost")
    visit(tab, "/", NEW_ASK, words)
    visit(tab, "/projects/FERRY", NEW_ASK, words)
    pressed(tab)
    until(tab, "location.pathname.startsWith('/issues/')", True, "Send did not open the new ask")
    require(tab.evaluate(STORED) == [], f"a sent ask left drafts: {tab.evaluate(STORED)}")
    visit(tab, "/", NEW_ASK, "")
    require(not tab.evaluate(pill), "a sent ask left its mode")


def answer_drafts(tab, world, ferry):
    """Picks and words are kept for their own question, and go once it is answered, here or elsewhere."""
    seed = world.seed
    two = seed.ask(ferry, "Repaint the hull", "build")
    colours = {"q": "Which colour?", "options": ["Blue", "Red"], "recommendation": "Blue", "blocking": True}
    claim = seed.park(two, "build", "needs-input", "Two questions", [colours, {"q": "Which finish?", "options": [], "recommendation": "", "blocking": True}])
    one = seed.ask(ferry, "Name the boat", "build")
    seed.park(one, "build", "needs-input", "One question", [{"q": "What name?", "options": ["Gull", "Tern"], "recommendation": "Gull", "blocking": True}])
    finish = 'textarea[aria-label="Answer to: Which finish?"]'
    red = f"[...{THREAD}.querySelectorAll('label')].find((label) => label.innerText === 'Red').querySelector('input')"
    opened(tab, two, "Which finish?")
    until(tab, f"!!document.querySelector('{finish}')", True, "the second question had no box")
    tab.evaluate(f"{red}.click()")
    put(tab, finish, "Satin, two coats")
    around(tab, one, finish, "Satin, two coats", "a typed answer")
    require(tab.evaluate(f"{red}.checked"), "a picked option was lost")
    opened(tab, one, "What name?")
    until(tab, f"!!{ELSE_BUTTON}", True, "the question's buttons never came")
    require(tab.evaluate(value(OWN)) is None, "a draft of one ask's answer showed on another")
    tab.evaluate(f"{ELSE_BUTTON}.click()")
    put(tab, OWN, "Puffin")
    around(tab, two, OWN, "Puffin", "the owner's own answer")
    opened(tab, two, "Which finish?")
    until(tab, value(finish), "Satin, two coats", "the first ask's draft did not come back")
    opened(tab, one, "What name?")
    until(tab, value(OWN), "Puffin", "the second ask's draft did not come back")
    tab.evaluate(f"document.querySelector('{OWN}').form.requestSubmit()")
    until(tab, f"{STORED}.length", 1, "a sent answer left its draft")
    require(tab.evaluate(STORED) == [f"lattice.draft.answer.{claim}"], f"the drafts are {tab.evaluate(STORED)}")
    tab.evaluate("localStorage.clear()")


def cached_page(tab, chrome, world):
    """An answer typed in one tab stays when another tab, whose copy of the ask is from before the question, goes back to it."""
    seed = world.seed
    pier = seed.project("PIER", "Pier")  # its own folder: the parked claim takes its oldest queued ask
    ask, other = seed.ask(pier, "Splice the line", "build"), seed.ask(pier, "Coil the hose", "build", status="backlog")
    link = '(ref) => document.querySelector(`a[href="/issues/${ref}"]`)'
    opened(tab, ask, ask["title"])
    until(tab, f"!!{BOX} && !!({link})('{other['identifier']}')", True, "the ask's page never loaded")
    tab.evaluate(f"({link})('{other['identifier']}').click()")
    until(tab, "location.pathname", f"/issues/{other['identifier']}", "the sidebar link did not open the other ask")
    seed.park(ask, "build", "needs-input", "One question", [{"q": "How long a splice?", "options": [], "recommendation": "", "blocking": True}])
    box = 'textarea[aria-label="Answer to: How long a splice?"]'
    second = chrome.open()
    second.authority = tab.authority
    size(second, 1280)
    opened(second, ask, "How long a splice?")
    put(second, box, "Twelve tucks")
    chrome.tab = tab
    tab.call("Page.bringToFront")
    until(tab, f"!!({link})('{ask['identifier']}')", True, "the sidebar never listed the ask")
    tab.evaluate(f"({link})('{ask['identifier']}').click()")
    until(tab, f"!!document.querySelector('{box}')", True, "the question never showed on the cached page")
    visit(second, f"/issues/{ask['identifier']}", box, "Twelve tucks")
    second.call("Page.close")


def two_tabs(tab, chrome, world, ferry):
    """Two tabs on New ask each keep their own words, and one files only its own."""
    visit(tab, "/projects/FERRY", NEW_ASK, "")
    second = chrome.open()
    second.authority = tab.authority
    size(second, 1280)
    visit(second, "/projects/FERRY", NEW_ASK, "")
    put(second, NEW_ASK, "Words of the second tab")
    chrome.tab = tab
    tab.call("Page.bringToFront")
    put(tab, NEW_ASK, "Words of the first tab")
    put(second, NEW_ASK, ", and more")
    # A dropped file renders the first tab's box again.
    tab.evaluate("""(() => { const data = new DataTransfer(); data.items.add(new File(['x'], 'a.txt', { type: 'text/plain' }));
  document.querySelector('form[aria-label="New ask"]').dispatchEvent(new DragEvent('drop', { dataTransfer: data, bubbles: true, cancelable: true })); })()""")
    until(tab, "!!document.querySelector('form[aria-label=\"New ask\"] [role=alert]')", True, "the drop was not seen")
    require(tab.evaluate(value(NEW_ASK)) == "Words of the first tab", f"another tab changed the box to {tab.evaluate(value(NEW_ASK))!r}")
    pressed(tab)
    until(tab, "location.pathname.startsWith('/issues/')", True, "Send did not open the new ask")
    opened_ref = tab.evaluate("location.pathname").rsplit("/", 1)[1]
    filed = world.seed.call("GET", f"/api/issues/{opened_ref}")["issue"]["description"]
    require(filed == "Words of the first tab", f"the first tab filed {filed!r}")
    require(second.evaluate(value(NEW_ASK)) == "Words of the second tab, and more", f"the second tab's box holds {second.evaluate(value(NEW_ASK))!r}")
    second.call("Page.close")
    chrome.tab = tab
    tab.call("Page.bringToFront")
    tab.evaluate("localStorage.clear()")


def chosen_folder(tab):
    """A folder picked for an ask is back with its words, but not on the page of a folder pressed since."""
    menu = "document.querySelector('button[aria-label^=\"Folder: \"]')"
    visit(tab, "/", NEW_ASK, "")
    until(tab, f"!!{menu} && !{menu}.disabled", True, "the folder menu never opened for use")
    tab.evaluate(f"{menu}.dispatchEvent(new PointerEvent('pointerdown', {{ bubbles: true, button: 0 }}))")
    item = "[...document.querySelectorAll('[role=menuitemradio]')].find((item) => item.innerText.includes('Pier'))"
    until(tab, f"!!{item}", True, "the folder menu did not list Pier")
    tab.evaluate(f"{item}.click()")
    put(tab, NEW_ASK, "Words for the pier")
    title = "document.querySelector('h1')?.innerText ?? ''"
    visit(tab, "/", NEW_ASK, "Words for the pier")
    until(tab, title, "What should we build in Pier?", "a reload kept the words and lost their folder")
    press = "document.querySelector('a[aria-label=\"New ask in Ferry\"]')"
    until(tab, f"!!{press}", True, "the sidebar never listed Ferry")
    tab.evaluate(f"{press}.click()")
    until(tab, f"[location.pathname, {title}]", ["/projects/FERRY", "What should we build in Ferry?"], "New ask in Ferry opened on another folder")
    tab.evaluate("localStorage.clear()")


RETRY_SEND = "[...document.querySelectorAll('button')].find((item) => item.innerText === 'Retry send')"


def drop_pictures(tab, *names):
    tab.evaluate("""(() => {
      const data = new DataTransfer();
      const png = Uint8Array.from(atob('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=='), c => c.charCodeAt(0));
      for (const name of """ + json.dumps(names) + """) data.items.add(new File([png], name, { type: 'image/png' }));
      document.querySelector('form[aria-label="New ask"]').dispatchEvent(new DragEvent('drop', { dataTransfer: data, bubbles: true, cancelable: true }));
    })()""")
    until(tab, "document.querySelectorAll('form img').length", len(names), "pictures did not attach")


def slow_new_ask(tab, world, other, proxy):
    """A send still in flight leaves the box empty. A 503 offers retry with the saved submission."""
    words = "Sent over a slow line"
    link = f"""document.querySelector('a[href="/issues/{other['identifier']}"]')"""
    visit(tab, "/projects/FERRY", NEW_ASK, "")
    put(tab, NEW_ASK, words)
    for failing in (("POST", re.compile(r"/api/issues$")), None):
        proxy.options.failing = failing
        tab.evaluate("window.__sent = false")
        if failing:
            drop_pictures(tab, "upload.png")
            # Hold picture preparation before the IndexedDB write, when a reopened box could submit a duplicate.
            tab.evaluate("""(() => {
              const read = Blob.prototype.arrayBuffer;
              Blob.prototype.arrayBuffer = function () {
                window.__sent = true;
                return new Promise(resolve => { window.__go = () => resolve(read.call(this)); });
              };
            })()""")
            pressed(tab)
        else:
            hold(tab, "method === 'POST' && (window.__sent = true)")
            until(tab, f"!!{RETRY_SEND} && !{RETRY_SEND}.disabled", True, "failed send did not offer retry")
            tab.evaluate(f"{RETRY_SEND}.click()")
        until(tab, "window.__sent", True, "the ask was never sent")
        until(tab, f"!!{link}", True, "the sidebar never listed the other ask")
        tab.evaluate(f"{link}.click()")
        until(tab, "location.pathname", f"/issues/{other['identifier']}", "the sidebar link did not open the other ask")
        tab.evaluate("history.back()")
        until(tab, f"[location.pathname, {value(NEW_ASK)}]", ["/projects/FERRY", ""], "an ask still on its way was offered to send again")
        require(not tab.evaluate(f"!!{RETRY_SEND}"), "an active send offered retry")
        tab.evaluate("window.__go()")
        if failing:
            until(tab, f"!!{RETRY_SEND}", True, "a send that failed after leaving the page was lost")
    until(tab, f"document.body.innerText.includes({json.dumps(words)})", True, "the slow send never showed in the sidebar")
    require(tab.evaluate("location.pathname") == "/projects/FERRY", "a late reply moved the owner")
    filed = world.seed.call("GET", "/api/projects/FERRY/board")["issues"]
    require(sum(issue["title"] == words for issue in filed) == 1, "the slow send did not file exactly once")
    require(tab.evaluate(STORED) == [], f"a sent ask left drafts: {tab.evaluate(STORED)}")


def refused_picture(tab, world):
    words = "Check this picture"
    visit(tab, "/projects/FERRY", NEW_ASK, "")
    put(tab, NEW_ASK, words)
    name = "a" * 199 + "📷"
    drop_pictures(tab, name + ".png")
    # Make the API refuse the first send. It must leave the words and picture editable.
    tab.evaluate("""(() => {
      const send = window.fetch;
      window.fetch = (url, init) => {
        if (url !== '/api/issues' || init?.method !== 'POST') return send(url, init);
        window.fetch = send;
        const body = JSON.parse(init.body);
        body.pictures[0].contentType = 'image/jpeg';
        return send(url, { ...init, body: JSON.stringify(body) });
      };
    })()""")
    pressed(tab)
    until(tab, "!!document.querySelector('form [role=alert]')", True, "a refused picture showed no error")
    require(tab.evaluate(f"[{value(NEW_ASK)}, document.querySelector('form img')?.alt, !!{RETRY_SEND}]")
            == [words, name + ".png", False], "a validation refusal lost the editable draft")
    put(tab, NEW_ASK, " again")
    pressed(tab)
    until(tab, "location.pathname.startsWith('/issues/')", True, "a supplementary character at the filename limit broke sending")
    issue = tab.evaluate("location.pathname.split('/').pop()")
    photo, = world.seed.call("GET", f"/api/issues/{issue}/attachments")["attachments"]
    require(photo["name"] == name, "filename lost its last character")


def retry_beside_draft(tab, world, newer, original):
    visit(tab, "/", NEW_ASK, newer)
    until(tab, f"!!{RETRY_SEND} && !{RETRY_SEND}.disabled", True, "a browser restart lost the pending ask")
    drop_pictures(tab, "newer.png")
    tab.evaluate(f"{RETRY_SEND}.click()")
    link = f"""document.querySelector('[role=status] a[href="/issues/{original}"]')"""
    until(tab, f"!!{link}", True, "retry did not link to the original issue")
    require(tab.evaluate(f"[location.pathname, {value(NEW_ASK)}, document.querySelector('form img')?.alt, localStorage.getItem('lattice.project')]")
            == ["/", newer, "newer.png", world.folder], "retry replaced the newer draft, picture or folder")


def replacement_owner(tab, world, proxy):
    """Same origin and issues, but a newly provisioned auth DB assigns the same local ID to another GitHub owner."""
    first = world.seed.call("GET", "/auth/session")
    with TemporaryDirectory() as directory, api(Path(directory), ROOT / "out", owner=OWNER + 1, issue_db=world.seed.issue_db) as (port, session, _, db):
        second = Seeder(port, session, db)
        require(second.call("GET", "/auth/session")["id"] == first["id"], "expected the local account ID to be reused")
        original = proxy.api_port, proxy.session
        proxy.api_port, proxy.session = port, session
        try:
            visit(tab, "/", NEW_ASK, "")
            proxy.options.failing = ("POST", re.compile(r"/api/issues$"))
            put(tab, NEW_ASK, "Second owner's pending ask")
            pressed(tab)
            until(tab, "!!document.querySelector('form [role=alert]')", True, "second owner did not get a refusal")
            count = "[...document.querySelectorAll('button')].filter(b => b.innerText === 'Retry send').length"
            require(tab.evaluate(count) == 1, "expected only the replacement owner's pending submission")
            request(port, "POST", "/api/issues", 403, **second.owner, extra=[(SUBMISSION_OWNER, first["ownerId"])],
                    body={"projectId": world.folder, "title": "Stale send", "submissionId": "stale"})
        finally:
            proxy.options.failing = None
            proxy.api_port, proxy.session = original
    visit(tab, "/", NEW_ASK, "")
    until(tab, f"!!{RETRY_SEND}", True, "returning owner lost the pending ask")


def lost_submission(binary, world, proxy):
    """Drop a committed response. Restart Chrome on the same profile and retry alongside a newer draft."""
    words, newer = "Restore my two pictures", "A different ask"
    alert = """!!document.querySelector('form[aria-label="New ask"] [role=alert]')"""

    def filed():
        return [issue["identifier"] for issue in world.seed.call("GET", "/api/projects/FERRY/board")["issues"] if issue["title"] == words]

    def lose_reply(tab):
        tab.evaluate("""(() => {
          const send = window.fetch;
          window.fetch = async (url, init) => {
            const response = await send(url, init);
            if (url === '/api/issues' && response.status === 201) throw new TypeError('Lost response');
            return response;
          };
        })()""")

    with TemporaryDirectory(dir="/tmp") as profile:
        with closing(browser.Browser(binary, profile)) as chrome:
            tab = chrome.open()
            tab.authority = proxy.authority
            visit(tab, "/projects/FERRY", NEW_ASK, "")
            put(tab, NEW_ASK, words)
            tab.evaluate("""Object.defineProperty(window, 'indexedDB', { value: undefined }); true""")
            pressed(tab)
            until(tab, alert, True, "blocked storage did not explain why the ask could not be sent")
            require(not filed() and tab.evaluate(value(NEW_ASK)) == words, "sent without saving or lost the draft")

            visit(tab, "/projects/FERRY", NEW_ASK, words)
            lose_reply(tab)
            drop_pictures(tab, "first.png", "second.png")
            pressed(tab)
            until(tab, f"{alert} && !!{RETRY_SEND}", True, "lost reply did not offer retry")
            original, = filed()
            replacement_owner(tab, world, proxy)
            tab.evaluate(f"localStorage.setItem('lattice.project', {json.dumps(world.folder)})")
            put(tab, NEW_ASK, newer)
        with closing(browser.Browser(binary, profile)) as chrome:
            tab = chrome.open()
            tab.authority = proxy.authority
            retry_beside_draft(tab, world, newer, original)
            pics = world.seed.call("GET", f"/api/issues/{original}/attachments")["attachments"]
            require(filed() == [original] and [p["name"] for p in pics] == ["first.png", "second.png"], "duplicate ask or pictures out of order")
            visit(tab, "/projects/FERRY", NEW_ASK, newer)
            typed(tab, words)
            pressed(tab)
            until(tab, "location.pathname.startsWith('/issues/')", True, "new identical ask did not open")
            require(len(filed()) == 2, "a fresh ask was mistaken for a retry")
            visit(tab, "/", NEW_ASK, "")
            until(tab, """!!document.querySelector('button[aria-label^="Folder: "]')""", True, "folders did not load")
            require(not tab.evaluate(f"!!{RETRY_SEND}"), "acknowledged ask stayed pending")
            # Lose a second reply and explicitly discard its local copy. The server keeps the issue.
            lose_reply(tab)
            typed(tab, words)
            pressed(tab)
            until(tab, f"!!{RETRY_SEND}", True, "missing pending copy")
            for label in ("Discard…", "Discard copy"):
                button = f"[...document.querySelectorAll('button')].find((item) => item.innerText === {json.dumps(label)})"
                until(tab, f"!!{button}", True, "could not confirm discard")
                tab.evaluate(f"{button}.click()")
            until(tab, "document.body.innerText.includes('Discard copy')", False, "local copy not discarded")
            require(len(filed()) == 3, "discard removed an issue")
    print("PASS storage refusal kept the draft, lost reply and Chrome restart recovered ordered pictures once, newer draft survived, new send was distinct")


def stopped_draft(tab, world, ferry, other):
    """Words typed under an ask that is then stopped are in its Try again box, and go once that is pressed."""
    seed = world.seed
    ask = seed.ask(ferry, "Oil the winch", "plan")
    box, again = 'textarea[aria-label="Message the team"]', 'textarea[aria-label="What to do differently"]'
    opened(tab, ask, ask["title"])
    put(tab, box, "Use the marine oil")
    seed.call("PATCH", f"/api/issues/{ask['id']}", body={"status": "canceled"})
    until(tab, value(again), "Use the marine oil", "the words typed before the ask stopped were dropped")
    put(tab, again, ", twice")
    around(tab, other, again, "Use the marine oil, twice", "the Try again note")
    tab.evaluate("document.querySelector('form[aria-label=\"Try again\"] button').click()")
    until(tab, f"location.pathname !== '/issues/{ask['identifier']}'", True, "Try again did not open the new ask")
    require(tab.evaluate(STORED) == [], f"a sent note left drafts: {tab.evaluate(STORED)}")


def left_out(tab, shoot):
    """What New ask does not attach, it names: a file that is no picture, and a picture past the limit."""
    visit(tab, "/projects/FERRY", NEW_ASK, "")
    until(tab, "!!document.querySelector('button[aria-label^=\"Folder: F\"]')", True, "the composer never loaded its folder")
    tab.evaluate("""(() => { const data = new DataTransfer(), png = Uint8Array.from(atob('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=='), (c) => c.charCodeAt(0));
  data.items.add(new File(['%PDF'], 'design.pdf', { type: 'application/pdf' }));
  for (let i = 1; i <= 9; i++) data.items.add(new File([png], `shot${i}.png`, { type: 'image/png' }));
  document.querySelector('form[aria-label="New ask"]').dispatchEvent(new DragEvent('drop', { dataTransfer: data, bubbles: true, cancelable: true })); })()""")
    until(tab, "document.querySelectorAll('ul[aria-label=\"Attached pictures\"] img').length", 8, "the eight pictures were not attached")
    said = tab.evaluate("[...document.querySelectorAll('form[aria-label=\"New ask\"] [role=alert]')].map((line) => line.innerText).join(' ')")
    require("design.pdf" in said and "shot9.png" in said and "shot8.png" not in said, f"the files left out were not named: {said!r}")
    put(tab, NEW_ASK, "Match these pictures")
    shoot(tab, "left-out")
    tab.evaluate("document.querySelector('button[aria-label=\"Remove shot1.png\"]').click()")
    until(tab, "document.querySelector('form[aria-label=\"New ask\"] [role=alert]') === null", True, "the notice stayed after a picture was removed")
    put(tab, NEW_ASK, "")
    tab.evaluate("localStorage.clear()")


def late_stop(tab, world, ferry):
    """Stop pressed on an ask that finished under the dialog is refused, says so, and the page shows it done."""
    seed = world.seed
    ask = seed.ask(ferry, "Which rope holds the anchor?", "answer")
    opened(tab, ask, ask["title"])
    more = "document.querySelector('button[aria-label=\"More\"]')"
    item = "[...document.querySelectorAll('[role=menuitem]')].find((item) => item.innerText === 'Stop ask')"
    stop = "[...document.querySelectorAll('[role=dialog] button')].find((button) => button.innerText === 'Stop ask')"
    until(tab, f"!!{more}", True, "the ask's menu never showed")
    tab.evaluate(f"{more}.dispatchEvent(new PointerEvent('pointerdown', {{ bubbles: true, button: 0 }}))")
    until(tab, f"!!{item}", True, "the ask's menu did not open")
    tab.evaluate(f"{item}.click()")
    until(tab, f"!!{stop}", True, "the Stop dialog did not open")
    seed.finish(ask, "answer", {"verdict": "answered", "answers": [{"answer": "The blue one.", "evidence": ["src/rope.ts:1"]}]})
    until(tab, f"({TEXT}).includes('The blue one.')", True, "the page never showed the answer")
    require(tab.evaluate(f"!!{stop}"), "the Stop dialog vanished, saying nothing, as the ask finished")
    tab.evaluate(f"{stop}.click()")
    until(tab, "document.querySelector('[role=dialog] [role=alert]')?.innerText ?? ''", f"{ask['identifier']} is done and cannot be canceled", "a late Stop was not refused")
    require(seed.call("GET", f"/api/issues/{ask['id']}")["issue"]["status"] == "done", "a late Stop changed a finished ask")


def held_queue(tab, world, ferry):
    """A queued ask's page says why nothing is taking it, and so does one whose part waits for a provider."""
    waits = world.seed.ask(world.seed.project("JETTY", "Jetty"), "Rig the winch", "plan")
    part = world.seed.publish(waits, builds("Grease the gears", "Paint the drum"))["p1"]
    queue, claim = world.seed.claim(part, "build")
    asyncio.run(queue.release(part["id"], claim.token, {"kind": "usage", "reason": "held by claude, which needs you: Not logged in"}))
    opened(tab, waits, waits["title"])
    until(tab, f"{THREAD}.querySelector('[aria-label=Now]')?.innerText.includes('needs you: Not logged in') ?? false", True, "a split ask did not say its part waits for a login")
    ask = world.seed.ask(ferry, "Count the lifebuoys", "plan")
    world.queue.report(DispatcherReport(agent=LOCAL_AGENT, state="usage-hold", intervalSeconds=BEAT,
                                        holdUntil=(datetime.now(UTC) + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%S.000Z")))
    opened(tab, ask, ask["title"])
    until(tab, f"{THREAD}.querySelector('[aria-label=Now]')?.innerText.includes('On a usage hold, resumes in') ?? false", True, "a queued ask did not say the team is on a usage hold")
    world.team("running")


def kept(tab, chrome, world, proxy, shoot):
    """What the owner types or clicks is not lost without a word."""
    ferry = world.seed.project("FERRY", "Ferry")
    size(tab, 1280, 900)
    tab.evaluate("localStorage.clear()")  # the earlier checks leave drafts of their own
    other = world.seed.ask(ferry, "Paint the gangway", "build")
    offline_write(tab, world, other)
    new_ask_draft(tab, other)
    world.seed.call("PATCH", f"/api/issues/{other['id']}", body={"status": "canceled"})
    for ask in world.seed.call("GET", "/api/projects/FERRY/board")["issues"]:
        if ask["status"] == "todo":
            world.seed.call("PATCH", f"/api/issues/{ask['id']}", body={"status": "canceled"})
    answer_drafts(tab, world, ferry)
    cached_page(tab, chrome, world)
    two_tabs(tab, chrome, world, ferry)
    chosen_folder(tab)
    standing = world.seed.ask(ferry, "Mend the sail", "build", status="backlog")
    stopped_draft(tab, world, ferry, standing)
    slow_new_ask(tab, world, standing, proxy)
    refused_picture(tab, world)
    left_out(tab, shoot)
    late_stop(tab, world, ferry)
    held_queue(tab, world, ferry)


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
                drawn_late(tab, world)
                unread(tab, world, proxy)
                opened_up(tab, world)
                following(tab, world, ask)
                sending(tab, world, ask, proxy)
                new_ask_link(tab, ask)
                sent_late(tab, ask)
                slow_send(tab)
                held_asks(tab, world, ask)
                owner = owed(tab, world, ask, proxy, shoot)
                other_asks(tab, world, proxy, owner, shoot)
                at_work(tab, world, proxy, shoot)
                stages(tab, world, shoot)
                waited(tab, world, shoot)
                dropped(tab, world, shoot)
                many(tab, world, shoot)
                folding(tab, world, proxy, shoot)
                changed(tab, world, shoot)
                continued(tab, world, proxy, shoot)
                recommended_followup(tab, world, proxy, shoot)
                markdown_and_mermaid(tab, world, shoot)
                kept(tab, chrome, world, proxy, shoot)
            lost_submission(binary, world, proxy)
        finally:
            proxy.shutdown()
            proxy.server_close()
    print_thread_results()


def print_thread_results():
    print("PASS k6 the request, plan, parts, messages, reply and question read in time order in one thread with no tab of its own and the box in view; "
          "the question was answered in it, a finished question's answer and the backlog buttons are in it; markup stayed text and a "
          "400-character reply was readable to its end at 375 px")
    print("PASS k1 a split ask's card listed its parts in the Map's order with their state, a sent-back part's reason, no event line for what a row shows "
          "and the question last; a merge ticked a row in the open page, a row opened its part, an unsplit change in its live check kept Check and Merge ticked "
          "and opened the check before the merge, and 60 parts read 31 done, the three at work and 27 to go with nothing overflowing at 375 px")
    print("PASS k2 the line above the box named the newest step and counted the stage from its claim, opened to the recent steps, and with no step, a 503, a "
          "member (no transcript request), a team that stopped reporting or a group's live check showed stage and time only, nothing, or the group")
    print("PASS k3 an answered question was one line that opened to it; a done ask was its request, one line counting every run, and its result, with the rest "
          "one click away; an ask that finished under a reader kept every row in place; a done question had no fold")
    print("PASS k7 the draft survived a reload and a 503, a double Enter sent once, a new row moved only the reader who was at the end, rows that went or changed above a "
          "reader did not move them, and the owner's own message and answer came into view")
    print("PASS a reply's change was one card that read Changed with no button, made as the reply was stored, which planned the ask again, and named its "
          "part on a split ask; a plain reply had no card, and a change from before changes were made at once showed its direction alone")
    print("PASS a recommended follow-up rendered only when present and for the owner, supported direct send and edit-before-send with error recovery, and omitted Fix it otherwise")
    print("PASS k8 an owed message said Replying…, then paused, then stopped, until its reply came, and none said it on a paused ask, a part of one or a stopped ask; a member saw no message box or action buttons and its POST was a 403")
    print("PASS markdown and mermaid rendered in answers and replies; malformed mermaid fell back cleanly and raw script/img stayed inert\n"
          "PASS a press made while the browser said it was offline reached the server; New ask's words and mode, a question's picks and words and a Try again "
          "note survived another ask and a reload, showed on no other ask and went once sent or answered; a cached page and a second tab changed no other box, a slow send was filed once and a failed one remained available for retry; New ask named the files it left out; "
          "a late Stop on a finished ask was refused and said so; a queued ask said the team was on a usage hold")
