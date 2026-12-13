"""Prove the folder finder, `POST /api/folders {path, after?}`, through the real API under a temporary HOME of made-up folders.

The owner's browser session on the same origin walks from the home folder (path null) down one level at a time, and every reply holds the
real path, its parent (null at home) and the sub-folders' names, sorted: no files, no dot names, no links, no private folder. Refused,
each with 422 and one line, and no change to the disk: a link out of home, `..`, a path that is not spelled as it is on disk, a real folder
outside home, a file, a missing folder, an unreadable one, and a private one (the controller's GitHub login folder). A member, a native
session, another origin and no session get a refusal that names no folder. A folder with 5,000 children is listed 500 at a time, its last
child reached by the name each reply says to continue after, and then opened through the open route."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory


from http_oracle import require
from project_files import FolderApi
from support.api_server import request
from support.worker_world import Root, World

PAGE = 500
CHILDREN = 5_000


def home_of(world):
    """The made-up home: four folders, a file, a dot folder, a link out and a link in, an unreadable folder, and the controller's login folder."""
    home, outside = world.home, world.scratch / "elsewhere"
    outside.mkdir()
    for name in ("alpha/deep", "beta", "zeta", "locked", ".hidden", ".ssh", "gh login"):
        (home / name).mkdir(parents=True)
    (home / "notes.txt").touch()
    (home / "out").symlink_to(outside)
    (home / "in").symlink_to(home / "alpha")
    (home / "locked").chmod(0)
    return home, outside


def browse(api, body, expected=200, **options):
    return api.send("POST", "/api/folders", expected, body, **options)


def refused(api, path, expected=422, *, who=None, origin=None, extra=()):
    """The text of a refusal of `path`."""
    _, raw = request(api.port, "POST", "/api/folders", expected, host=api.owner["host"], cookies=(who or api.owner)["cookies"],
                     origin=origin or api.origin, body={"path": str(path)}, extra=extra)
    return raw.decode()


def walk(api, home):
    top = browse(api, {"path": None})
    require(top == {"path": str(home), "parent": None, "folders": ["alpha", "beta", "locked", "zeta"], "after": None}, f"home was listed as {top}")
    inner = browse(api, {"path": str(home / "alpha")})
    require(inner == {"path": str(home / "alpha"), "parent": str(home), "folders": ["deep"], "after": None}, f"alpha was listed as {inner}")
    require(browse(api, {"path": str(home / "alpha/deep")})["folders"] == [], "an empty folder listed something")
    require(browse(api, {"path": str(home / "beta"), "after": None})["folders"] == [], "after null was refused")


def prove_refusals(api, home, outside):
    before = sorted(home.rglob("*"))
    cases = {
        "a link out of home": home / "out", "a link inside home": home / "in", "..": home / "alpha/..", "up out of home": home / "..",
        "another spelling": f"{home}/alpha/", "a real folder outside home": outside, "the root": "/", "a file": home / "notes.txt",
        "a missing folder": home / "missing", "an unreadable folder": home / "locked", "a private folder": home / "gh login",
        "a private dot folder": home / ".ssh",
    }
    for what, path in cases.items():
        said = json.loads(refused(api, path))["error"]["message"]
        require(said and "\n" not in said, f"{what} was refused with {said!r}")
    for body in ({}, {"path": 1}, {"path": "alpha"}, {"path": f"{home}\n"}, {"path": None, "name": "x"}, {"path": None, "after": 1}):
        browse(api, body, 400)
    require(sorted(home.rglob("*")) == before, "a refusal changed the disk")


def prove_sessions(api, home):
    """Each refusal says nothing of any folder, whether or not the folder is real."""
    folder = home / "alpha"
    for what, expected, options in (
        ("a member", 403, {"who": api.member()}), ("another origin", 403, {"origin": "https://elsewhere.test"}),
        ("no session", 401, {"who": {"cookies": None}}), ("a native owner session", 401, {"who": {"cookies": None}, "extra": (api.native(),)}),
    ):
        text = refused(api, folder, expected, **options)
        require("alpha" not in text and str(home) not in text, f"{what} was refused with {text!r}")


def prove_paging(api, home):
    many = home / "many"
    many.mkdir()
    # Mixed case across every page border: sorted by byte, the capitals would all come first.
    names = [f"{'D' if number % 2 else 'd'}{number:04d}" for number in range(CHILDREN)]
    for name in names:
        (many / name).mkdir()
    seen, after, pages = [], None, 0
    while True:
        page = browse(api, {"path": str(many), "after": after})
        require(len(page["folders"]) <= PAGE, f"a page held {len(page['folders'])} names")
        seen += page["folders"]
        pages += 1
        require(pages <= CHILDREN // PAGE, "the pages did not end")
        after = page["after"]
        if after is None:
            break
        require(after == page["folders"][-1], "the name to continue after is not the page's last")
    require(seen == names and pages == CHILDREN // PAGE, f"{pages} pages gave {len(seen)} names, in order: {seen == names}")
    require(browse(api, {"path": str(many), "after": names[-1]})["folders"] == [], "a name after the last listed something")
    (many / names[-1] / ".git").mkdir()  # opening runs no git
    opened = api.open(many / names[-1])
    require(api.listed()[opened["key"]]["folder"] == str(many / names[-1]), f"the last child opened as {opened}")


def main():
    with TemporaryDirectory() as raw:
        world = World(Path(raw).resolve())
        root = Root(world, "finder", kind=None)
        home, outside = home_of(world)
        host = json.loads((root.path / "host.json").read_text())
        (root.path / "host.json").write_text(json.dumps({**host, "controllerGithubConfigDir": str(home / "gh login")}))
        api = FolderApi(root)
        try:
            with api.running():
                walk(api, home)
                print("PASS the owner's browser walks from home one level at a time and sees sorted folders only: no file, dot name, link or private folder")
                prove_refusals(api, home, outside)
                print("PASS a link, .., a spelling that is not the disk's, a folder outside home, a file, a missing, an unreadable and a private folder are refused in one line")
                prove_sessions(api, home)
                print("PASS a member, a native session, another origin and no session are refused and name no folder")
                prove_paging(api, home)
                print("PASS 5,000 children are listed 500 at a time, the last one reached and opened")
        finally:
            (home / "locked").chmod(0o700)


if __name__ == "__main__":
    main()
