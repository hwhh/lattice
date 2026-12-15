"""Keep the Mac awake while the worker holds a claim."""

from collections.abc import Iterator
from contextlib import contextmanager
import os
from pathlib import Path
import subprocess

CAFFEINATE = Path("/usr/bin/caffeinate")


@contextmanager  # ty: ignore[deprecated]
def keep_awake() -> Iterator[None]:
    """Hold `caffeinate -i -s` on the worker's pid for the block. `-w` ends it with the worker, so a crash orphans nothing.
    `-i` stops idle sleep; `-s` stops any sleep, but macOS honours it on AC power only. On battery a closed lid still sleeps
    the Mac, and the lease sweep covers that. Where there is no caffeinate (not macOS) there is nothing to hold."""
    if not CAFFEINATE.is_file():
        yield
        return
    process = subprocess.Popen((CAFFEINATE, "-i", "-s", "-w", str(os.getpid())), stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        yield
    finally:
        process.terminate()
        process.wait()
