"""Record the git file layout that remote discovery reads, using the host's git: after `git clone`,
`.git/refs/remotes/origin/HEAD` is `ref: refs/remotes/origin/<branch>` plus a newline and stays a loose file through
`git pack-refs --all`; `.git/config` has a `[remote "origin"]` section with a `url = <value>` line; an `init` +
`remote add` repo has no origin/HEAD (the case discovery refuses) until `git remote set-head origin --auto`
(a plain `git fetch origin` already creates it on newer git, so the probe fetches the branch by explicit refspec)."""

import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from http_oracle import require

BRANCH = "trunk"
# A clean environment: the owner's global and system config must not change the layout being recorded.
ENV = {
    **os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "probe", "GIT_AUTHOR_EMAIL": "probe@example.invalid",
    "GIT_COMMITTER_NAME": "probe", "GIT_COMMITTER_EMAIL": "probe@example.invalid",
}


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, env=ENV, check=True, capture_output=True, text=True).stdout


def build_origin(root):
    origin = root / "origin.git"
    seed = root / "seed"
    git("init", "--bare", "-b", BRANCH, str(origin), cwd=root)
    git("init", "-b", BRANCH, str(seed), cwd=root)
    (seed / "file.txt").write_text("x\n")
    git("add", "file.txt", cwd=seed)
    git("commit", "-m", "seed", cwd=seed)
    git("push", str(origin), BRANCH, cwd=seed)
    return origin


def config_url_lines(repo):
    config = (repo / ".git" / "config").read_bytes()
    print(f"{repo.name} .git/config: {config!r}")
    require(b'[remote "origin"]\n' in config, f"{repo.name}: no [remote \"origin\"] section")
    return [line for line in config.decode().splitlines() if line.startswith("\turl = ")]


def main():
    print(git("--version", cwd=".").strip())
    with TemporaryDirectory() as tmp:
        root = Path(tmp).resolve()
        origin = build_origin(root)

        clone = root / "clone"
        git("clone", str(origin), str(clone), cwd=root)
        head = clone / ".git" / "refs" / "remotes" / "origin" / "HEAD"
        expected = f"ref: refs/remotes/origin/{BRANCH}\n".encode()
        print(f"clone origin/HEAD: {head.read_bytes()!r}")
        require(head.read_bytes() == expected, "clone: origin/HEAD bytes")
        git("pack-refs", "--all", cwd=clone)
        print(f"clone origin/HEAD after pack-refs --all: {head.read_bytes()!r}")
        require(head.is_file() and head.read_bytes() == expected, "clone: origin/HEAD not loose after pack-refs --all")
        require(config_url_lines(clone) == [f"\turl = {origin}"], "clone: url line")

        added = root / "added"
        git("init", "-b", BRANCH, str(added), cwd=root)
        git("remote", "add", "origin", str(origin), cwd=added)
        added_head = added / ".git" / "refs" / "remotes" / "origin" / "HEAD"
        require(config_url_lines(added) == [f"\turl = {origin}"], "init+remote add: url line")
        require(not added_head.exists(), "init+remote add: origin/HEAD must be absent")
        # `set-head --auto` needs the branch ref. Fetch it by explicit refspec: a plain `git fetch origin` already
        # writes origin/HEAD on newer git (seen on 2.54, even with fetch.followRemoteHEAD=never).
        git("fetch", "origin", f"{BRANCH}:refs/remotes/origin/{BRANCH}", cwd=added)
        require(not added_head.exists(), "init+remote add+fetch of the branch: origin/HEAD must be absent")
        git("remote", "set-head", "origin", "--auto", cwd=added)
        print(f"added origin/HEAD after set-head --auto: {added_head.read_bytes()!r}")
        require(added_head.read_bytes() == expected, "set-head --auto: origin/HEAD bytes")
    print("git layout recorded")


if __name__ == "__main__":
    main()
