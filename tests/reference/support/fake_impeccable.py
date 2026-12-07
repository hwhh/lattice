"""A stand-in for the pinned Impeccable engine, installed as a script at `<path>`. It appends each call (argv, cwd, HOME, the
config files in its cwd tree) to `<path>.log`, prints its version for `--version`, and for `detect` reports one primary finding
per line of each file it is given that holds the marker. `<path>.json` sets `marker`, `version` and `mode` (`exit1`, `garbage`
or `foreign` break its answer). It refuses a `detect` call without `--no-config` and `--no-advisory`."""

import json
import os
from pathlib import Path
import sys

me = Path(__file__)
setting = json.loads(Path(f"{me}.json").read_text()) if Path(f"{me}.json").exists() else {}
args = sys.argv[1:]
with open(f"{me}.log", "a") as log:
    configs = [str(path) for path in Path.cwd().rglob("config.json")]
    log.write(json.dumps({"argv": sys.argv, "cwd": os.getcwd(), "home": os.environ.get("HOME"), "env": sorted(os.environ), "configs": configs}) + "\n")
if args == ["--version"]:
    print(setting.get("version", "0.1.32+engine"))
    sys.exit(0)
if args[:2] != ["detect", "--json"] or not {"--no-config", "--no-advisory"} <= set(args) or not [a for a in args if a.startswith("/")]:
    sys.exit(64)
mode = setting.get("mode")
if mode == "exit1":
    sys.exit(1)
if mode == "garbage":
    print("not json")
    sys.exit(2)
found = []
for path in (a for a in args if a.startswith("/")):
    for number, line in enumerate(Path(path).read_text().splitlines(), 1):
        if setting.get("marker", "FLAGME") in line:
            found.append({"antipattern": "side-tab", "name": "Side-tab", "severity": "warning", "line": number, "snippet": line.strip(), "file": path})
if mode == "foreign":
    found.append({"antipattern": "side-tab", "name": "Side-tab", "severity": "warning", "line": 1, "snippet": "x", "file": "/etc/passwd"})
print(json.dumps(found))
sys.exit(2 if found else 0)
