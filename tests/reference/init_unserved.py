"""Prove `init` tells the owner, when this root's launchd service is loaded, that the running worker will not serve a project `init` just created, and says nothing otherwise.

Only launchctl is a stand-in: a script that answers `print` by the file the proof writes."""

from contextlib import redirect_stdout
import io
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from cli_ask import private_root, synthetic_host
from http_oracle import require

from lattice.cli import service
from lattice.cli.main import main

FAKE = """#!/bin/sh
[ "$1" = print ] && [ -e "$LOADED" ]
"""


def init(root):
    out = io.StringIO()
    with redirect_stdout(out):
        main(["--root", str(root), "init", "--repo", "lattice"])
    return out.getvalue()


def prove(scratch):
    os.environ["HOME"] = str(scratch / "home")
    loaded = scratch / "loaded"
    os.environ["LOADED"] = str(loaded)
    fake = scratch / "launchctl"
    fake.write_text(FAKE)
    fake.chmod(0o755)
    service.LAUNCHCTL = str(fake)
    root = private_root(scratch, "root", synthetic_host(scratch))
    expected = f"restart it to serve lattice: launchctl kickstart -k {service._domain()}/{service.label_for(root)}"

    require("restart it" not in init(root), "a root with no service must not be told to restart a worker")
    (scratch / "root/db/lattice.sqlite").unlink()
    plist = service.plist_path(root)
    plist.parent.mkdir(parents=True)
    plist.write_text("")
    require("restart it" not in init(root), "an installed but unloaded service must not be told to restart")
    (scratch / "root/db/lattice.sqlite").unlink()
    loaded.touch()
    require(expected in init(root), "a loaded service must be told to restart, with the exact command")
    require("restart it" not in init(root), "a second init created nothing, so it must not say the worker misses a project")
    print("PASS init names the restart command only when it creates a project the loaded service has not served")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lattice-init-unserved-") as directory:
        prove(Path(directory).resolve())
