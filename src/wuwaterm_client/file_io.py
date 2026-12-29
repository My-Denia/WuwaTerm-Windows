"""Sibling-file publication for workfiles, exported documents and local dictionaries."""

import os
from contextlib import contextmanager, suppress
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import BinaryIO, Iterator


def atomic_write_bytes(destination: Path, content: bytes) -> None:
    with atomic_writer(destination) as file:
        file.write(content)


@contextmanager
def atomic_writer(destination: Path) -> Iterator[BinaryIO]:
    """Keep the previous file until the replacement has been flushed and closed."""
    destination = Path(destination)
    file = NamedTemporaryFile(dir=destination.parent, prefix=f".{destination.name}.tmp-", delete=False)
    try:
        with file:
            yield file
            file.flush()
            os.fsync(file.fileno())
        os.replace(file.name, destination)
    except BaseException:
        with suppress(OSError):
            os.unlink(file.name)
        raise
