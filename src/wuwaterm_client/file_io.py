"""Sibling-file publication for workfiles, exported documents and local dictionaries."""

import os
from contextlib import AbstractContextManager, contextmanager, nullcontext, suppress
from pathlib import Path
from typing import BinaryIO, Callable, Iterator, TypeVar

# Names carry 64 random bits, so a second clash already means something is wrong.
_NAME_ATTEMPTS = 64
_Made = TypeVar("_Made")


def _create_new(directory: Path, prefix: str, create: Callable[[str], _Made]) -> tuple[_Made, str]:
    """Make something under a name nobody has, retrying only a taken name.

    Not `tempfile`: on Windows it also takes a PermissionError for a taken name
    while `os.access` calls the directory writable, which it does for one an ACL
    closes, and tries `os.TMP_MAX` (two billion) names before giving up.
    """
    for attempt in range(1, _NAME_ATTEMPTS + 1):
        path = os.path.join(directory, f"{prefix}{os.urandom(8).hex()}")
        try:
            return create(path), path
        except FileExistsError:
            if attempt == _NAME_ATTEMPTS:
                raise


def create_temp_file(directory: Path, prefix: str) -> tuple[int, str]:
    """A new private file: its descriptor and its path."""
    flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_BINARY", 0)
    return _create_new(directory, prefix, lambda path: os.open(path, flags, 0o600))


def create_temp_dir(directory: Path, prefix: str) -> str:
    """A new private directory; removing it is the caller's."""
    return _create_new(directory, prefix, lambda path: os.mkdir(path, 0o700))[1]


class ReplacementBlocked(PermissionError):
    """Windows denied replacing an existing file after the sibling was flushed."""


def atomic_write_bytes(destination: Path, content: bytes) -> None:
    with atomic_writer(destination) as file:
        file.write(content)


@contextmanager
def atomic_writer(
    destination: Path, *, replace_guard: AbstractContextManager[None] | None = None,
) -> Iterator[BinaryIO]:
    """Keep the previous file until the replacement has been flushed and closed."""
    destination = Path(destination)
    descriptor, temporary = create_temp_file(destination.parent, f".{destination.name}.tmp-")
    try:
        try:
            file = os.fdopen(descriptor, "w+b")
        except BaseException:
            # Nothing owns it yet, and Windows cannot unlink a file held open.
            os.close(descriptor)
            raise
        with file:
            yield file
            file.flush()
            os.fsync(file.fileno())
        # Check the destination after flushing, while the caller can still veto publication.
        with replace_guard if replace_guard is not None else nullcontext():
            try:
                os.replace(temporary, destination)
            except PermissionError as exc:
                # A handle without delete sharing can yield ACCESS_DENIED as well
                # as SHARING_VIOLATION or LOCK_VIOLATION. Creation already succeeded.
                if getattr(exc, "winerror", None) in (5, 32, 33) and destination.is_file():
                    raise ReplacementBlocked(exc.errno, exc.strerror, temporary, exc.winerror, str(destination)) from exc
                raise
    except BaseException:
        with suppress(OSError):
            os.unlink(temporary)
        raise
