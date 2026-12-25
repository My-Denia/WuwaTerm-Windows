"""Keeping the collector off while something without cycles is built and dropped."""
from __future__ import annotations

import contextlib
import gc
import threading
from collections.abc import Iterator

_lock = threading.Lock()
_holders = 0
_resume = False


@contextlib.contextmanager
def paused() -> Iterator[None]:
    """What such work builds is freed as it goes, yet is enough to start a full
    collection, which stops the interface thread. Two threads may hold this at
    once: collection comes back on when the last one leaves, in either order."""
    global _holders, _resume
    with _lock:
        if not _holders:
            _resume = gc.isenabled()
            gc.disable()
        _holders += 1
    try:
        yield
    finally:
        with _lock:
            _holders -= 1
            if not _holders and _resume:
                gc.enable()
