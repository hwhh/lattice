"""Prove the owner's writes and reads below a run never follow a link the agent planted: each is replaced or refused, and what the link
aimed at (a file or folder of the owner) is untouched. Through the helper and through a real caller (`write_pictures`)."""

import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from http_oracle import require

from lattice.runner.antigravity import restore_tool_policy
from lattice.runner.inrun import InRunError, make_dir, make_link, read_file, remove, write_file
from lattice.runner.rundir import empty_run, write_pictures
from lattice.worker.oracle import OracleProtocolError


def refuses(action, label):
    try:
        action()
    except InRunError:
        return
    require(False, f"{label}: a link was followed or accepted")


def prove_removal(run, outside, secret):
    """`remove`, the tool-policy restore built on it, and a folder the owner cannot open."""
    tool_home = outside / "agy-x"
    (tool_home / ".gemini/config").mkdir(parents=True)
    (tool_home / ".gemini/antigravity-cli").mkdir()
    (tool_home / ".gemini/config/keep").write_text("owner")
    (tool_home / ".gemini/antigravity-cli/settings.json").write_text("owner")
    try:
        restore_tool_policy(run, run / "tmp/agy-x", ("read_file",))
    except OracleProtocolError:
        pass
    else:
        require(False, "restore_tool_policy accepted a home below a linked folder")
    refuses(lambda: remove(run, run / "tmp/agy-x/.gemini/config"), "remove below a linked folder")
    require((tool_home / ".gemini/config/keep").read_text() == "owner" and (tool_home / ".gemini/antigravity-cli/settings.json").exists(),
            "the tool policy was removed through a linked folder")
    print("PASS the tool policy below a run folder that became a link is refused, and nothing outside the run is deleted")

    (run / "gone").mkdir()
    (run / "gone/inner").mkdir()
    (run / "gone/inner/file").write_text("x")
    (run / "pointer").symlink_to(secret)
    remove(run, run / "gone")
    remove(run, run / "pointer")
    remove(run, run / "never-there")
    remove(run, run / "no-parent/never-there")
    require(not (run / "gone").exists() and not os.path.lexists(run / "pointer") and secret.read_text() == "owner", "remove did not remove a folder and a link, only them")
    print("PASS remove deletes a folder with its contents or a link itself, and a missing path is not an error")

    (run / "locked").mkdir()
    (run / "locked/file").write_text("x")
    (run / "locked").chmod(0)
    try:
        refuses(lambda: make_dir(run, run / "locked/inner"), "make_dir below a folder the owner cannot open")
        refuses(lambda: write_file(run, run / "locked/file", b"y"), "write_file below a folder the owner cannot open")
        refuses(lambda: remove(run, run / "locked/file"), "remove below a folder the owner cannot open")
    finally:
        (run / "locked").chmod(0o700)
    print("PASS a folder the owner cannot open is refused like a link, not raised as another error")


def main(scratch):
    run = scratch / "run"
    run.mkdir(mode=0o700)
    secret = scratch / "owner-secret"
    secret.write_text("owner")
    outside = scratch / "owner-folder"
    outside.mkdir(mode=0o755)

    (run / "file").symlink_to(secret)
    write_file(run, run / "file", b"new")
    require(secret.read_text() == "owner" and not (run / "file").is_symlink() and (run / "file").read_bytes() == b"new", "write through a planted file link")
    print("PASS a link planted at a file the owner writes is replaced, never written through")

    (run / "tmp").symlink_to(outside)
    refuses(lambda: write_file(run, run / "tmp/settings", b"x"), "write below a linked folder")
    refuses(lambda: make_dir(run, run / "tmp"), "make_dir on a linked folder")
    refuses(lambda: make_dir(run, run / "tmp/cache"), "make_dir below a linked folder")
    refuses(lambda: make_link(run, run / "tmp/login", secret), "make_link below a linked folder")
    require(not list(outside.iterdir()) and outside.stat().st_mode & 0o777 == 0o755, "a linked folder was written to or changed")
    print("PASS a link planted where the owner makes a folder, or as a parent of what it writes, is refused and its target untouched")

    (run / "login").symlink_to(secret)
    make_link(run, run / "login", scratch / "other")
    require(os.readlink(run / "login") == str(scratch / "other") and secret.read_text() == "owner", "a planted link at a link target was followed")
    print("PASS a planted link where the owner makes a link is replaced")

    (run / "note").symlink_to(secret)
    refuses(lambda: read_file(run, run / "note"), "read of a planted link")
    refuses(lambda: read_file(run, run / "tmp/x"), "read below a linked folder")
    require(read_file(run, run / "file") == b"new", "a plain file was not read")
    print("PASS a read of a planted link, or below one, is refused")

    root = scratch / "root"
    runs = scratch / "runs"
    for folder in (root, runs):
        folder.mkdir(mode=0o700)
    made = empty_run(root, runs, "linked")
    made.pictures.symlink_to(outside)
    refuses(lambda: write_pictures(made, [("image/png", b"png")]), "write_pictures")
    require(not list(outside.iterdir()), "a picture was written through a linked folder")
    print("PASS the pictures of a run whose folder is a planted link are refused and written nowhere else")
    prove_removal(run, outside, secret)


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-inrun-") as directory:
        main(Path(directory).resolve())
    sys.exit(0)
