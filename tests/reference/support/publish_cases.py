"""Prove the ask page's Publish card (k5), through the real API, worker and built page (out/) in headless Chrome, with the stand-in model CLI and the fake gh over
local bare repositories. Run by live_ui.py, the one proof that has the built page. A finished ask whose change sits on branches says, per folder, its name, its branch, that it is not published, and the owner's own unpushed
commits the change was built on, and offers one Publish; it is absent from "Needs you". The press shows each repo's state as the worker moves it (the one before it, checks,
merged with its pull request's link, and a red check on main) and live. A fix that changed CODEOWNERS stops the part, which the card says with the file named, offers
"Publish again" in its place, and puts the ask in "Needs you", where it opens the ask. No list shows a part as an ask: the sidebar, the work view and its lanes, the board; a
canceled part offers no Try again, and its address leads to its ask. Bad input: a member sees the state and no button, and a forced press is 403; a refused press shows its
reason in place; a double click files one set of parts; a press that never reached the server leaves the button usable with its error; a commit's words are text, never markup, and
a phone-width page does not overflow; an ask with nothing to publish (a question, a change merged the old way) has no card."""

import json
import re
from threading import Thread
from time import sleep, time

from folder_delivery import BUILD, CHECK, PM, SCOPED, branch_of, require_parked_last, sessions, tip
from folder_publish_stops import MAIN_RED
from folder_rework import RED, checked, fix
from folder_start import LIVE, asked
from http_oracle import ROOT, require
from support import browser
from support.api_server import request
from support.folder_publishing import PENDING, SECOND, merged, part_claims, parts, settle_state, two_repos
from support.folder_publishing import served as github
from support.ui_preview import Seeder, api, forwarder, landed
from support.ui_preview import press as file_parts
from support.ui_served import PLAIN, press, served, until, viewport
from support.worker_world import GITHUB, git, require_exit

CARD = "document.querySelector('section[aria-label=Publishing]')"
BUTTON = f"[...{CARD}?.querySelectorAll('button') ?? []].map((button) => button.innerText.trim())"
SIDEBAR = "[...document.querySelectorAll('nav[aria-label=Workspace] a[href^=\"/issues/\"]')].map((link) => decodeURIComponent(link.getAttribute('href')))"
NEEDS_YOU = "[...document.querySelectorAll('section[aria-label=\"Needs you\"] a[href^=\"/issues/\"]')].map((link) => decodeURIComponent(link.getAttribute('href')))"
SUBJECT = "<b>mine</b> https://evil.example/x"
PLAIN_COMMITS = ("Add the tide data", "Tidy the table header", "Rename the timetable file", "Fix the ferry names", "Add the Sunday sailings", "Drop the old map", "Start the timetable")
ACTIONS = [*(f"mkdir -p .github/actions/a{n} && printf 'name: a\\n' > .github/actions/a{n}/action.yml" for n in range(6)), "git add -- .github"]  # with CODEOWNERS, seven CI files


def card(tab):
    return tab.evaluate(f"{CARD}?.innerText ?? null")


def wait_card(tab, wanted, what, seconds=20):
    end = time() + seconds
    while wanted not in (shown := card(tab) or ""):
        require(time() < end, f"{what}: the card says {shown!r}")
        sleep(0.1)


def open_page(tab, proxy, ref):
    tab.go(f"http://{proxy.authority}/issues/{ref}")
    until(tab, "!!document.querySelector('h1')", True, f"{ref} did not render")


def call(proxy, method, path, expected, body=None):
    reply = request(proxy.server_address[1], method, path, expected, host=proxy.authority, origin=f"http://{proxy.authority}", body=body)[1]
    return json.loads(reply or "null")


def work_asks(proxy):
    work = call(proxy, "GET", "/api/work", 200)
    return [row["identifier"] for kind in work["asks"].values() for row in kind], [lane["title"] for lane in work["lanes"]]


def part_names(root):
    return [name for name, *_ in parts(root)]


def look(tab, proxy, names, commits):
    """The card on a finished ask nothing has published: each folder's name and branch, that it is not published, the owner's own commits and the one button; not in Needs you."""
    open_page(tab, proxy, "LAT-1")
    wait_card(tab, "Not published yet", "the finished ask did not say it is not published")
    shown = card(tab)
    require(all(text in shown for text in names) and shown.count(" · Not published") == len(names) and shown.count("lattice/lat-1-") == len(names), f"the card says {shown!r}")
    listed = "Also sends 8 commits of yours that were not pushed yet" in shown and SUBJECT in shown and PLAIN_COMMITS[-1] in shown and PLAIN_COMMITS[0] not in shown and "and 3 more" in shown
    require(commits is None or (listed == commits and (commits or "Also sends" not in shown)), f"the unpushed commits in the card: {shown!r}")
    require(tab.evaluate(BUTTON) == ["Publish"] and tab.evaluate(f"{CARD}.querySelectorAll('b, a').length") == 0, f"the card's buttons, or markup in a commit's words: {tab.evaluate(BUTTON)}")
    require(tab.evaluate(NEEDS_YOU) == [] and call(proxy, "GET", "/api/work", 200)["desk"] == [], "a finished ask that is not published is in Needs you")


def own_commits(tab, ahead):
    """Each folder's own unpushed commits are listed under that folder's name, and under no other."""
    repos = tab.evaluate(f"[...{CARD}.querySelectorAll(':scope > ul > li')].map((item) => item.innerText)")
    require(len(repos) == len(ahead), f"the card lists {repos!r}")
    for text, (name, subjects) in zip(repos, ahead.items(), strict=True):
        others = [subject for other, theirs in ahead.items() if other != name for subject in theirs]
        require(text.startswith(name) and f"Also sends {len(subjects)} commit" in text and all(subject in text for subject in subjects) and not any(subject in text for subject in others),
                f"{name}'s lines are {text!r}")


def as_member(tab, proxy, root):
    """A member sees the state and no button, and a forced press is 403."""
    owner, proxy.session = proxy.session, proxy.member
    open_page(tab, proxy, "LAT-1")
    wait_card(tab, "Not published yet", "the member did not see the state")
    require(tab.evaluate(BUTTON) == [], "a member was offered Publish")
    call(proxy, "POST", "/api/issues/LAT-1/publish", 403)
    proxy.session = owner
    require(part_names(root) == [], "a member's forced press filed parts")
    open_page(tab, proxy, "LAT-1")
    wait_card(tab, "Not published yet", "the owner's card did not come back")


def unreached(tab, root):
    """A press that never reached the server leaves the button and says so."""
    tab.evaluate("window.realFetch = window.fetch; window.fetch = (url, init) => init?.method === 'POST' ? Promise.reject(new TypeError('Failed to fetch')) : window.realFetch(url, init)")
    press(tab, "section[aria-label=Publishing] button")
    until(tab, f"({CARD}.innerText.includes('Couldn’t reach Lattice'))", True, "a press that never arrived showed no error")
    require(tab.evaluate(BUTTON) == ["Publish"] and part_names(root) == [], "the button was gone, or parts were filed, after a press that never arrived")
    tab.evaluate("window.fetch = window.realFetch")


def double_click(tab, root):
    """Two clicks at once file one set of parts."""
    tab.evaluate(f"(() => {{ const button = {CARD}.querySelector('button'); button.click(); button.click(); }})()")
    wait_card(tab, " · Publishing", "the press did not show the first repo being published")
    require(len(parts(root)) == 2 and "Waiting for the one before it" in card(tab) and tab.evaluate(BUTTON) == ["Stop publishing"], f"a double click filed {parts(root)}; the card says {card(tab)!r}")
    require("Couldn’t" not in card(tab) and "already under way" not in card(tab), f"the second click was refused: {card(tab)!r}")


def stop_publishing(tab, proxy, root):
    """Waiting for checks, a member is offered no way to stop; the owner's Stop publishing cancels the parts, says what stays on GitHub, offers Publish again and keeps focus in the card."""
    wait_card(tab, "Waiting for checks", "the ask's page did not show the wait for checks")
    require(tab.evaluate(BUTTON) == ["Stop publishing"], f"the owner's buttons while publishing: {tab.evaluate(BUTTON)}")
    owner, proxy.session = proxy.session, proxy.member
    open_page(tab, proxy, "LAT-1")
    wait_card(tab, "Waiting for checks", "the member did not see the wait for checks")
    require(tab.evaluate(BUTTON) == [], "a member was offered Stop publishing")
    proxy.session = owner
    open_page(tab, proxy, "LAT-1")
    wait_card(tab, "Waiting for checks", "the owner's card did not come back")
    press(tab, "section[aria-label=Publishing] button")
    wait_card(tab, "Publishing was stopped", "Stop publishing did not say it stopped")
    shown = card(tab)
    require([status for _, status, _ in parts(root)] == ["canceled", "canceled"] and shown.count("Publishing was stopped") == 2 and shown.count(" · Not published") == 2
            and "Anything Lattice had already pushed or opened on GitHub is still there" in shown and tab.evaluate(BUTTON) == ["Publish"], f"after stopping: {parts(root)} {shown!r}")
    until(tab, f"document.activeElement === {CARD}.querySelector('h2')", True, "focus left the card when Stop publishing took its button away")
    require(tab.evaluate(f"{CARD}.querySelector('h2').parentElement.getAttribute('aria-live')") == "polite", "the heading's change is not announced")


def no_part_is_an_ask(tab, proxy, root):
    """Parts exist, one waiting for checks: no list shows one as an ask, and a canceled one leads to its ask and offers no Try again."""
    asks, lanes = work_asks(proxy)
    board = [issue["identifier"] for issue in call(proxy, "GET", "/api/projects/LAT/board", 200)["issues"] if issue["parentId"] is None and not issue.get("publishFor")]
    until(tab, SIDEBAR, ["/issues/LAT-1"], "the sidebar did not list the finished ask alone")
    require(asks == ["LAT-1"] and lanes == [] and board == ["LAT-1"], f"the lists show {asks} {lanes} {board}")
    part = part_names(root)[0]
    open_page(tab, proxy, part)
    until(tab, "location.pathname", "/issues/LAT-1", "a part's address did not lead to its ask")
    stop_publishing(tab, proxy, root)
    message = call(proxy, "POST", f"/api/issues/{part}/retry", 409, {"text": ""})["error"]["message"]
    require("LAT-1" in message, f"the retry of a canceled part said {message!r}")
    open_page(tab, proxy, part)
    until(tab, "location.pathname", "/issues/LAT-1", "a canceled part's address did not lead to its ask")
    require(tab.evaluate("!!document.querySelector('form[aria-label=\"Try again\"]')") is False, "a canceled part offered Try again")


def published(tab, proxy, world, root):
    """Both repos publish, main red after the first merge: each repo's link, the failed check, no button, no overflow on a phone."""
    wait_card(tab, "Not published yet", "the card did not offer the canceled parts again")
    settle_state(world, {**MAIN_RED, "pr_age": 3600})
    call(proxy, "POST", "/api/issues/LAT-1/publish", 200)
    require_exit(root.worker(), 0, "the worker with both repos to publish")
    wait_card(tab, "web · Published", "the card did not show the second repo published")
    done = card(tab)
    links = tab.evaluate(f"[...{CARD}.querySelectorAll('a')].map((link) => link.href)")
    require(done.count("Published") >= 3 and len(links) == 2 and all(re.fullmatch(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+", link) for link in links)
            and "on the main branch failed: ci / gate." in done and "check-run" not in done and tab.evaluate(BUTTON) == [], f"the card says {done!r} {links}")
    asks, lanes = work_asks(proxy)
    require(asks == ["LAT-1"] and lanes == [], f"after merging the lists show {asks} {lanes}")
    viewport(tab, 390, 844)
    open_page(tab, proxy, "LAT-1")
    wait_card(tab, "Published", "the phone's card did not render")
    require(tab.evaluate("document.documentElement.scrollWidth <= innerWidth"), "the card overflows a phone-width page")


def two_folders(scratch, chrome):
    """Two folders over two repos from the first look to both merged."""
    ahead = {"page-a": ("Add the tide data", "Tidy the table header"), "web": ("Retime the ferry",)}  # the owner's commits in each folder, which GitHub lacks
    world, root, folders, _ = two_repos(scratch, "page-a", PENDING, ahead={"a": ahead["page-a"], "b": ahead["web"]})
    with served(world, root, host=True) as proxy:
        tab = chrome.open()
        viewport(tab, 1440)
        look(tab, proxy, [folder.name for folder in folders.values()], commits=None)
        own_commits(tab, ahead)
        double_click(tab, root)
        require_exit(root.worker(), 0, "the worker with the checks pending")
        wait_card(tab, "Waiting for checks", "the card did not follow the worker to its wait for checks")
        require(card(tab).count("Waiting for the one before it") == 1 and part_claims(root, part_names(root)[0])[-1][2] == "publish-checks", f"the card says {card(tab)!r}")
        require(tab.evaluate(f"[...{CARD}.querySelectorAll('a')].map((link) => link.innerText)") == ["Pull request 1"], f"the pull request waiting for its checks is not linked: {card(tab)!r}")
        no_part_is_an_ask(tab, proxy, root)
        published(tab, proxy, world, root)
    require(len(merged(world, GITHUB)[0]) == 1, f"merged {merged(world, GITHUB)}")
    print("PASS a finished ask over two folders, planned by the real stage, says per folder its name, branch, own unpushed commits and that it is not published and offers Publish; a double click files one pair of parts that show merging and waiting for "
          "the one before, then waiting for checks; no sidebar, work, lane or board list shows a part, a part's address and a canceled part's lead to the ask, and a canceled part's retry is refused; the owner's Stop publishing (a member has none) cancelled the parts, said what stays on GitHub, offered Publish and kept focus in the card; "
          "published, it links both pull requests, tells of main's red check, has no button and does not overflow at 390 px")


def stopped(scratch, chrome):
    """A folder with a commit of the owner's that GitHub lacks, and a fix that changes CODEOWNERS: the card from the first look to the approved merge."""
    world, root, folder = asked(scratch, "stop", SCOPED, BUILD, CHECK, LIVE, PM)
    for number, subject in enumerate((*PLAIN_COMMITS, SUBJECT)):  # eight commits GitHub lacks: the card names the newest five and counts the rest
        (folder / f"mine{number}.txt").write_text(f"{subject}\n")
        git(world.home, folder, "add", ".")
        git(world.home, folder, "commit", "-q", "-m", subject)
    github(world, root, state={"check_fields": RED, "bad_count": 1})
    require("done LAT-1 verify" in root.worker().stdout.splitlines(), f"the ask did not finish: {root.claims()}")
    branch = branch_of(root, "LAT-1")
    sessions(world, fix("CODEOWNERS", "* @owner", *ACTIONS), checked("CODEOWNERS"))
    with served(world, root, host=True) as proxy:
        tab = chrome.open()
        viewport(tab, 1440)
        look(tab, proxy, ["lattice"], commits=True)  # a one-folder project is named by its project
        as_member(tab, proxy, root)
        unreached(tab, root)
        # a refused press: the page cannot refresh, another press has filed the parts, and the stale button is pressed
        proxy.options.failing = ("GET", re.compile(r"/trace$"))
        call(proxy, "POST", "/api/issues/LAT-1/publish", 200)
        press(tab, "section[aria-label=Publishing] button")
        until(tab, f"({CARD}.innerText.includes('Publishing is already under way'))", True, "a refused press showed no reason in place")
        require(tab.evaluate(BUTTON) == ["Publish"] and len(parts(root)) == 1, f"the button or parts after the refusal: {tab.evaluate(BUTTON)} {parts(root)}")
        approved = tip(world, folder, branch)
        require_exit(root.worker(), 0, "the worker with a fix that changes a CI file")
        require_parked_last(root, part_names(root)[0], "a0/action.yml", "and 2 more", "approve them")
        press(tab, "section[aria-label=Publishing] button")
        wait_card(tab, "Publishing changed", "the stale Publish press was not refused")
        require_parked_last(root, part_names(root)[0], "a0/action.yml", "and 2 more", "approve them")
        proxy.options.failing = None
        wait_card(tab, "Publishing stopped", "the card did not show the stop")
        shown = card(tab)
        require(f"{branch} · {tip(world, folder, branch)[:7]}" in shown, f"the stop does not show the branch and the commit to look at: {shown!r}")
        require("a0/action.yml" in shown and "and 2 more, which decide" in shown and "Pressing Publish again approves those changes" in shown and tab.evaluate(BUTTON) == ["Publish again"]
                and "answer here" not in shown and shown.count(".github/actions/a") == 5 and "a5/action.yml" not in shown, f"the stopped card says {shown!r}")
        until(tab, NEEDS_YOU, ["/issues/LAT-1"], "a stopped part did not put its ask in Needs you, opening the ask")
        asks, lanes = work_asks(proxy)
        require(asks == ["LAT-1"] and lanes == [], f"the lists show {asks} {lanes}")
        press(tab, "section[aria-label=Publishing] button")
        until(tab, f"!{CARD}.innerText.includes('Publishing stopped')", True, "Publish again did not take the part")
        until(tab, f"{CARD}.contains(document.activeElement)", True, "focus fell out of the card when Publish took its button away")
        require_exit(root.worker(), 0, "the worker after the press that approved the fix")
        wait_card(tab, "Published", "the approved fix was not shown as published")
        require(tab.evaluate(NEEDS_YOU) == [] and merged(world, GITHUB)[1] == [tip(world, folder, branch)] and tip(world, folder, branch) != approved, "the approved fix did not merge, or the ask stayed in Needs you")
    print("PASS a folder with a commit of the owner's that GitHub lacks showed it as text beside Publish, not in Needs you; a member saw the state and no button and a forced press was 403; a press that never "
          "arrived left the button and an error; a press refused because parts were filed showed the server's reason in place; a fix that changed CODEOWNERS stopped the part, the card named the "
          "files, five of seven, and offered only Publish again, which approves them, the ask (never the part) was in Needs you, and the approved fix merged and left Needs you")


def one_kept(scratch, chrome):
    """Two folders, the second with no GitHub remote: the first stops for a review a person must give, linking its pull request; once given, the first is published and
    the second reads as kept on its branch, under the heading Published, with its own line and a quiet Publish; with a remote added, that Publish publishes it."""
    world, root, folders, _ = two_repos(scratch, "kept-a", {"review_decision": "REVIEW_REQUIRED"})
    git(world.home, folders["b"], "remote", "remove", "origin")
    with served(world, root, host=True) as proxy:
        tab = chrome.open()
        viewport(tab, 1440)
        open_page(tab, proxy, "LAT-1")
        wait_card(tab, "Not published yet", "the finished ask did not offer Publish")
        press(tab, "section[aria-label=Publishing] button")
        require_exit(root.worker(), 0, "the worker with a review required")
        wait_card(tab, "Publishing stopped", "the card did not show the stop for a review")
        shown = card(tab)
        links = tab.evaluate(f"[...{CARD}.querySelectorAll('a')].map((link) => [link.innerText, link.href])")
        require("needs a person's review" in shown and links == [["Pull request 1", f"https://github.com/{GITHUB}/pull/1"]] and tab.evaluate(BUTTON) == ["Publish again"],
                f"the stop for a review: {shown!r} {links}")
        settle_state(world, {"pr_age": 3600})
        press(tab, "section[aria-label=Publishing] button")
        until(tab, f"!{CARD}.innerText.includes('Publishing stopped')", True, "Publish again did not take the part")
        require_exit(root.worker(), 0, "the worker with the review given")
        wait_card(tab, "Kept on its branch", "the card did not say the folder without a remote is kept")
        shown = card(tab)
        require(shown.startswith("Published") and "kept-a · Published" in shown and "web · Kept on its branch" in shown and "This folder has no GitHub remote. Add one to publish." in shown
                and tab.evaluate(BUTTON) == ["Publish"], f"one published and one kept: {shown!r}")
        git(world.home, folders["b"], "remote", "add", "origin", f"https://github.com/{SECOND}.git")
        press(tab, "section[aria-label=Publishing] button")
        until(tab, f"!{CARD}.innerText.includes('Kept on its branch')", True, "the press did not take the kept folder")
        require_exit(root.worker(), 0, "the worker with the folder's remote added")
        wait_card(tab, "web · Published", "the kept folder was not published once it had a remote")
        require("Kept" not in card(tab) and tab.evaluate(BUTTON) == [], f"after the remote: {card(tab)!r}")
    print("PASS a pull request that needed a person's review stopped its part with the pull request linked and Publish again; one folder published and the other with no GitHub remote read as Published, "
          "the second kept with its own line and a Publish that, once the folder had a remote, published it")


def seeded(scratch, chrome):
    """Parts the worker never makes here, seeded: one parked while it is fixed on something other than GitHub's checks reads Being fixed and links its pull request; the owner's
    stop during a fix reads Publishing stopped with the button; a wait at the publish step that is not for checks reads Publishing; a start that could not count the owner's
    unpushed commits says so."""
    scratch.mkdir()
    with api(scratch, ROOT / "out") as (port, session, member, db):
        seed = Seeder(port, session, db)
        project = seed.project("TIDE", "Tide")
        asks = {}
        for name, subject in (("fixing", "tides"), ("stopped", "winds"), ("waiting", "moons")):
            asks[name], _ = landed(seed, project, f"Chart the {subject}", f"I charted the {subject}.", unknown=name == "waiting")
        parts_of = {name: file_parts(seed, ask)[0] for name, ask in asks.items()}
        part_issue = {name: seed.call("GET", f"/api/issues/{part}")["issue"] for name, part in parts_of.items()}
        seed.advance(part_issue["fixing"], "merge", "build", {"head": "a" * 40}, "a check on the pull request failed")
        pull = {"pull": {"github": "example-owner/tide", "number": 4}}
        seed.park(seed.call("GET", f"/api/issues/{parts_of['fixing']}")["issue"], "build", "full-ci-not-green", "waiting", [{"q": "CI is not green.", "options": [], "recommendation": "", "blocking": True}],
                  record=pull)
        seed.advance(part_issue["stopped"], "merge", "build", {"head": "b" * 40}, "a check on the pull request failed")
        seed.park(seed.call("GET", f"/api/issues/{parts_of['stopped']}")["issue"], "build", "blocked", "stopped", [{"q": "A reviewer must look at this.", "options": [], "recommendation": "", "blocking": True}],
                  record=pull)
        seed.park(part_issue["waiting"], "merge", "full-ci-not-green", "waiting", [{"q": "CI is not green.", "options": [], "recommendation": "", "blocking": True}])
        proxy = forwarder(port, session, PLAIN)
        Thread(target=proxy.serve_forever, daemon=True).start()
        try:
            tab = chrome.open()
            link = ["https://github.com/example-owner/tide/pull/4"]
            open_page(tab, proxy, asks["fixing"]["identifier"])
            wait_card(tab, "Being fixed", "a part waiting while it is fixed did not read Being fixed")
            links = tab.evaluate(f"[...{CARD}.querySelectorAll('a')].map((link) => link.href)")
            require("Waiting for checks" not in card(tab) and links == link and tab.evaluate(BUTTON) == ["Stop publishing"], f"the card says {card(tab)!r} {links}")
            open_page(tab, proxy, asks["stopped"]["identifier"])
            wait_card(tab, "Publishing stopped", "the owner's stop during a fix did not read Publishing stopped")
            require("Being fixed" not in card(tab) and "A reviewer must look at this." in card(tab) and tab.evaluate(BUTTON) == ["Publish again"], f"the card says {card(tab)!r}")
            open_page(tab, proxy, asks["waiting"]["identifier"])
            wait_card(tab, " · Publishing", "a wait that is not for checks did not read Publishing")
            require("Waiting for checks" not in card(tab) and "may also send commits of yours that are not there yet" in card(tab) and "Also sends" not in card(tab), f"the card says {card(tab)!r}")
        finally:
            proxy.shutdown()
            proxy.server_close()
    print("PASS a part parked while Lattice fixed it read Being fixed and linked its pull request, never Waiting for checks; the owner's stop during a fix read Publishing stopped with Publish again; "
          "a wait that was not for checks read Publishing; a start that could not count the owner's unpushed commits said they may be sent")


def nothing_to_publish(scratch, chrome):
    """A question and a change merged the old way have nothing on a branch: no card."""
    scratch.mkdir()
    with api(scratch, ROOT / "out") as (port, session, member, db):
        seed = Seeder(port, session, db)
        project = seed.project("LANTERN", "Lantern")
        question = seed.ask(project, "Which bulb is brightest?", "answer")
        seed.finish(question, "answer", {"verdict": "answered", "answers": [{"answer": "The hall's.", "evidence": ["src/bulbs.ts:1"]}]})
        shipped = seed.ask(project, "Light every room", "plan")
        parts_of = seed.publish(shipped, {"p1": ("Wire the hall", "build")})
        seed.ship(parts_of["p1"], 7)
        proxy = forwarder(port, session, PLAIN)
        Thread(target=proxy.serve_forever, daemon=True).start()
        try:
            tab = chrome.open()
            for ref in (question["identifier"], shipped["identifier"]):
                require(call(proxy, "GET", f"/api/issues/{ref}/trace", 200)["publish"] is None, f"{ref}'s trace holds a publish card")
                open_page(tab, proxy, ref)
                sleep(1.5)
                require(card(tab) is None and "Publish" not in tab.text(), f"{ref} shows a publish card: {card(tab)!r}")
        finally:
            proxy.shutdown()
            proxy.server_close()
    print("PASS a done question and a done change merged the old way show no publish card")


def proof(scratch, binary):
    """Every case of the card, each in its own directory under `scratch`, in one browser."""
    with browser.launched(binary) as chrome:
        for index, case in enumerate((two_folders, stopped, one_kept, seeded, nothing_to_publish)):
            case(scratch / str(index), chrome)
