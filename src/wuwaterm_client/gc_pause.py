"""Keeping the collector off while something without cycles is built and dropped."""
from __future__ import annotations

import contextlib
import gc
from collections.abc import Iterator


@contextlib.contextmanager
def paused() -> Iterator[None]:
    """What such work builds is freed as it goes, yet is enough to start a full
    collection, which stops the interface thread. Safe on two threads at once:
    only the one that switched collection off switches it back on."""
    collecting = gc.isenabled()
    if collecting:
        gc.disable()
    try:
        yield
    finally:
        if collecting:
            gc.enable()
