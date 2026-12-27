"""Sibling-file publication for workfiles, exported documents and local dictionaries."""

import os
from contextlib import suppress
from pathlib import Path
from tempfile import NamedTemporaryFile


def atomic_write_bytes(destination: Path, content: bytes) -> None:
    """Keep the previous file until the replacement has been flushed and closed."""
    destination = Path(destination)
    file = NamedTemporaryFile(dir=destination.parent, prefix=f".{destination.name}.", suffix=".tmp", delete=False)
    try:
        with file:
            file.write(content)
            file.flush()
            os.fsync(file.fileno())
        os.replace(file.name, destination)
    except BaseException:
        with suppress(OSError):
            os.unlink(file.name)
        raise
