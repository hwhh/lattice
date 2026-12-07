"""A root's worker slots and Settings requests share one bounded provider quota refresh."""

import fcntl
from pathlib import Path
from time import time

from lattice.state.executors import read_quota_cache, write_quota_cache

from .provider_usage import provider_cards
from .routing import QUOTA_TTL


def collect_quota(root: Path, settings: dict, *, only_if_stale: bool = False) -> list[dict]:
    state = root / "state"
    if not state.is_dir():
        return [] if only_if_stale else provider_cards(settings)
    with (state / "quotas.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if only_if_stale and (cached := read_quota_cache(root)) is not None:
            observed_at, _ = cached
            if 0 <= time() - observed_at < QUOTA_TTL:
                return []
        observed_at = time()
        cards = provider_cards(settings)
        write_quota_cache(root, cards, observed_at)
        return cards
