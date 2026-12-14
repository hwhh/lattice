"""The host.json keys of the agent user, for a proof: `nobody` as the agent, a scratch folder as its home, the stand-in `sudo`."""

import json
from pathlib import Path
from shlex import quote
import sys

from lattice.worker.agent_user import AgentUser

STAND_IN = Path(__file__).with_name("stand_in_sudo.py")
USER = "nobody"  # exists on macOS and Linux, is not root and is not the user running the proofs


def install_sudo(folder: Path) -> Path:
    """The stand-in `sudo` and its sidecar in `folder`; its calls are recorded in `<folder>/sudo-calls`."""
    sudo = folder / "sudo"
    sudo.write_text(f"#!{sys.executable}\n{STAND_IN.read_text()}")
    sudo.chmod(0o700)
    Path(f"{sudo}.json").write_text(json.dumps({"user": USER, "record": str(folder / "sudo-calls")}))
    return sudo


def lets_owner_in(host: Path) -> None:
    """Have the host's stand-in `sudo` lift every `uchg` flag when the agent user is asked to open its files to the owner. One user runs
    the proofs, so that flag stands for what the owner is refused in another user's folder. An ACL entry macOS does not take lifts nothing."""
    host_file = host / "host.json"
    keys = json.loads(host_file.read_text())
    sudo = host_file.with_name("opening-sudo")
    sudo.write_text(f'#!/bin/sh\n[ "$4" = /usr/bin/find ] && mkdir -p "$0.probe" && /bin/chmod "${{13}}" "${{14}}" "$0.probe" && /usr/bin/chflags -R nouchg "$5"\nexec {quote(keys["sudoBin"])} "$@"\n')
    sudo.chmod(0o700)
    host_file.write_text(json.dumps({**keys, "sudoBin": str(sudo)}))


def host_keys(folder: Path) -> dict[str, str]:
    """`agentUser`, `agentHome` (made here) and `sudoBin` for a host.json, with the stand-in in `folder`."""
    home = folder / "agent-home"
    home.mkdir(exist_ok=True)
    return {"agentUser": USER, "agentHome": str(home), "sudoBin": str(install_sudo(folder))}


def agent_in(folder: Path) -> AgentUser:
    """The agent user object for a proof that builds its objects by hand: the same keys as `host_keys`."""
    keys = host_keys(folder)
    return AgentUser(keys["agentUser"], Path(keys["agentHome"]), Path(keys["sudoBin"]))


def sudo_calls(folder: Path) -> list[list[str]]:
    record = folder / "sudo-calls"
    return [json.loads(line) for line in record.read_text().splitlines()] if record.exists() else []
