"""Foreground checks, keyed by the exact submitted command. Never keep tool text."""

import re
import shlex

from lattice.worker.oracle import command_key


def codex_command(value: object) -> object:
    """Codex prints its shell argv joined and quoted. Undo just that outer argv."""
    if not isinstance(value, str) or not re.match(r"^/bin/(?:ba|z)?sh -l?c ", value):
        return value
    try:
        argv = shlex.split(value)
    except ValueError:
        return value
    return argv[2] if len(argv) == 3 else value


class Commands:
    """Each start supersedes the previous check. Only its own terminal event may turn it green."""

    def __init__(self) -> None:
        self._calls: dict[str, str] = {}
        self._active: set[str] = set()
        self._latest: dict[str, str] = {}
        self._completed: dict[str, bool] = {}
        self._invalid = False

    def start(self, identifier: object, command: object, *, foreground: bool = True) -> None:
        if (not isinstance(identifier, str) or not identifier or len(identifier) > 256 or identifier in self._calls
                or len(self._calls) >= 1024 or not isinstance(command, str) or not command.strip()):
            self._invalid = True
            return
        key = command_key(command)
        self._calls[identifier] = key
        self._latest[key] = identifier
        self._completed.pop(key, None)
        if foreground:
            self._active.add(identifier)

    def end(self, identifier: object, ok: bool, command: object = None) -> None:
        if not isinstance(identifier, str) or identifier not in self._calls:
            if command is not None:  # a completion carrying a command without its start
                self._invalid = True
            return
        key = self._calls[identifier]
        if command is not None and (not isinstance(command, str) or key != command_key(command)):
            self._invalid = True
        if self._latest[key] == identifier:
            if identifier in self._active:
                self._completed[key] = ok
            else:
                self._completed.pop(key, None)
        self._active.discard(identifier)

    def results(self) -> dict[str, bool]:
        return {} if self._invalid else dict(self._completed)
