"""A stand-in for `sudo`: check the call is `-n -u <user> [--] <command...>`, record its argv, then run the command as this same user.

A proof installs this file as the executable (a shebang line for its own Python prepended) with a JSON sidecar named after it,
`<executable>.json`: `user` (the one name it accepts) and `record` (a file each call's argv is appended to as one JSON line)."""

import json
import os
import sys

config = json.load(open(sys.argv[0] + ".json"))
args = sys.argv[1:]
if args[:3] != ["-n", "-u", config["user"]]:
    sys.exit(f"stand-in sudo: expected -n -u {config['user']}, got {args[:3]}")
with open(config["record"], "a") as record:
    record.write(json.dumps(args) + "\n")
command = args[4:] if args[3:4] == ["--"] else args[3:]
if command[:2] == ["/usr/bin/env", "-i"]:  # the real sudo runs the session as another user, whose git sees the owner's clone as foreign
    command[2:2] = ["GIT_TEST_ASSUME_DIFFERENT_OWNER=1"]
os.execv(command[0], command)
