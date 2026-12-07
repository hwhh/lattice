"""A stand-in `sandbox-exec -p <profile> <argv...>` for hosts without Seatbelt. It reads only the rule forms the production profiles
(lattice/runner/confined.py) emit and refuses any other with exit 2. File-read rules are judged as Seatbelt does, the last rule that
matches a path wins and the default is deny; a path argument of the inner command that is denied makes it print
`<tool>: <path>: Operation not permitted` on stderr and exit 1, otherwise the inner command runs unchanged. Other rules (writes, network,
process) are accepted and not enforced."""

import os
from pathlib import Path
import re
import sys

IGNORED = {"default", "process-fork", "process-exec", "signal", "sysctl-read", "mach-lookup", "ipc-posix-shm-read-data", "network-outbound",
           "system-socket", "network-bind", "network-inbound", "file-read-metadata", "file-write*", "file-write-flags", "file-write-acl",
           "file-write-unlink"}
FILTER = re.compile(r'\((subpath|literal) "((?:[^"\\]|\\.)*)"\)')


def forms(text: str) -> list[str]:
    """The top-level parenthesised forms, quotes respected."""
    found, depth, start, quoted, escaped = [], 0, 0, False, False
    for index, char in enumerate(text):
        if quoted:
            escaped = not escaped and char == "\\"
            quoted = escaped or char != '"'
        elif char == '"':
            quoted = True
        elif char == "(":
            depth, start = depth + 1, (index if depth == 0 else start)
        elif char == ")":
            depth -= 1
            if depth == 0:
                found.append(text[start:index + 1])
    if depth:
        raise ValueError("unbalanced profile")
    return found


def read_rules(profile: str) -> list[tuple[str, list[tuple[str, str]]]]:
    rules = []
    for form in forms(profile):
        match = re.fullmatch(r"\((allow|deny|version)\s+([\w*-]+)(.*)\)", form, re.S)
        if match is None:
            raise ValueError(f"unknown form {form[:60]}")
        kind, op, rest = match.groups()
        if kind == "version":
            continue
        if op == "file-read*":
            filters = [(name, value.replace('\\"', '"').replace("\\\\", "\\")) for name, value in FILTER.findall(rest)]
            if FILTER.sub("", rest).strip():
                raise ValueError(f"unknown file-read rule {form[:60]}")
            rules.append((kind, filters))
        elif op not in IGNORED:
            raise ValueError(f"unknown operation {op}")
    return rules


def readable(rules: list[tuple[str, list[tuple[str, str]]]], path: str) -> bool:
    real, verdict = os.path.realpath(path), False
    for kind, filters in rules:
        hit = not filters or any(real == value if name == "literal" else real == value or real.startswith(value.rstrip("/") + "/") for name, value in filters)
        if hit:
            verdict = kind == "allow"
    return verdict


def main() -> int:
    argv = sys.argv[1:]
    if argv[:1] != ["-p"] or len(argv) < 3:
        sys.stderr.write("sandbox-exec stand-in: usage: -p <profile> <command...>\n")
        return 2
    try:
        rules = read_rules(argv[1])
    except ValueError as error:
        sys.stderr.write(f"sandbox-exec stand-in: {error}\n")
        return 2
    command = argv[2:]
    for path in (arg for arg in command[1:] if arg.startswith("/")):
        if not readable(rules, path):
            sys.stderr.write(f"{Path(command[0]).name}: {path}: Operation not permitted\n")
            return 1
    os.execv(command[0], command)


if __name__ == "__main__":
    sys.exit(main())
