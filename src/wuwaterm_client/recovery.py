"""Atomic local crash-recovery draft storage for the Windows desktop workbench.

Saves and reloads an in-progress manuscript workfile in the v8
JSON representation embedded directly in a ``wuwaterm-recovery-v2`` envelope
under ``%APPDATA%/WuwaTerm/recovery/`` (or an injected path). Legacy
``wuwaterm-recovery-v1`` string-escaped envelopes remain readable.

Each window writes a ``draft-<id>.json`` of its own and holds
``<draft>.lock`` while that file is there, so a draft nobody holds was left by a
window that is gone. A window that restores one takes over its file and lock.
A draft that was dealt with but would not go gets a mark of its own beside the
folder, ``recovery-done/<draft>.done``, holding the SHA-256 of the dealt-with
contents, so that no later run offers them.
``draft.json`` is the single draft of 0.26.0 and older.

Older drafts stored translation state beside a v1–v7 workfile. Only
those drafts need the outer field when restoring the document.
"""

from __future__ import annotations

import atexit
import contextlib
import hashlib
import json
import logging
import sys
import threading
import time
from collections.abc import Callable, Mapping
from concurrent import futures
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from wuwaterm_client import config, gc_pause, manuscript
from wuwaterm_client.file_io import (
    ReplacementBlocked,
    atomic_write_bytes,
    atomic_writer,
)

_LOG = logging.getLogger(__name__)
RECOVERY_FORMAT_V1 = "wuwaterm-recovery-v1"
RECOVERY_FORMAT = "wuwaterm-recovery-v2"
RECOVERY_DIR_NAME = "recovery"
LEGACY_DRAFT_NAME = "draft.json"
_MAX_ENVELOPE_BYTES = manuscript.MAX_V3_BYTES * 2 + 65536
# A draft with nothing in it is a few hundred bytes, so a bigger file holds something.
_MAY_HOLD_NOTHING_BYTES = 4096
# Chunk sizes keep each C json.dumps call below ~2 ms so the background writer
# releases the GIL between chunks instead of stalling the UI thread.
_STRING_CHUNK = 65536


def _dump_compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _write_json_string(handle: Any, text: str) -> None:
    handle.write(b'"')
    for i in range(0, len(text), _STRING_CHUNK):
        handle.write(_dump_compact(text[i:i + _STRING_CHUNK])[1:-1].encode("utf-8"))
        time.sleep(0)
    handle.write(b'"')


def _write_raw_utf8(handle: Any, text: str) -> None:
    for i in range(0, len(text), _STRING_CHUNK):
        handle.write(text[i:i + _STRING_CHUNK].encode("utf-8"))
        time.sleep(0)


def _write_json_value(handle: Any, value: Any) -> None:
    if isinstance(value, str):
        if len(value) > _STRING_CHUNK:
            _write_json_string(handle, value)
        else:
            handle.write(_dump_compact(value).encode("utf-8"))
    elif isinstance(value, dict):
        handle.write(b"{")
        first = True
        for key, item in value.items():
            if not first:
                handle.write(b",")
            first = False
            handle.write((_dump_compact(key) + ":").encode("utf-8"))
            _write_json_value(handle, item)
        handle.write(b"}")
    else:
        handle.write(_dump_compact(value).encode("utf-8"))


def _write_workfile_object(
    handle: Any,
    written: Mapping[str, Any],
    raw_translation_state: str | None = None,
) -> None:
    handle.write(b"{")
    first = True
    for key, value in written.items():
        if not first:
            handle.write(b",")
        first = False
        handle.write((_dump_compact(key) + ":").encode("utf-8"))
        if key == "translation_state" and raw_translation_state is not None:
            _write_raw_utf8(handle, raw_translation_state)
        elif key in ("source", "target") and isinstance(value, str) and len(value) > _STRING_CHUNK:
            _write_json_string(handle, value)
        elif key == "format_envelope" and isinstance(value, dict):
            _write_json_value(handle, value)
        elif key in ("semantic_texts", "semantic_history") and isinstance(value, list) and value:
            handle.write(b"[")
            for idx, item in enumerate(value):
                if idx:
                    handle.write(b",")
                _write_json_value(handle, item)
            handle.write(b"]")
        else:
            handle.write(_dump_compact(value).encode("utf-8"))
    handle.write(b"}")


def _write_recovery_envelope(
    handle: Any,
    header: Mapping[str, Any],
    written: Mapping[str, Any] | None,
    raw_payload: str | None,
) -> int:
    """Write a ``wuwaterm-recovery-v2`` envelope as compact UTF-8 JSON in one
    pass, releasing the GIL between chunks. Returns the workfile byte count."""
    handle.write(b"{")
    for key, value in header.items():
        handle.write((_dump_compact(key) + ":" + _dump_compact(value) + ",").encode("utf-8"))
    handle.write(b'"workfile":')
    start = handle.tell()
    if written is not None:
        _write_workfile_object(handle, written, raw_payload)
    else:
        assert raw_payload is not None
        _write_raw_utf8(handle, raw_payload)
    workfile_bytes = handle.tell() - start
    handle.write(b"}\n")
    return workfile_bytes


@dataclass(frozen=True, slots=True)
class RecoveryState:
    status: Literal["missing", "valid", "corrupt"]
    payload: dict[str, Any] | None = None
    saved_at: str | None = None
    source_path: str | None = None
    dropped_conflicting_choices: int = 0
    error: str | None = None
    translation_state: Any = None


def default_recovery_path(base_dir: Path | None = None) -> Path:
    """A new window's own draft: no two windows write the same file."""
    root = base_dir if base_dir is not None else config.app_data_dir()
    return root / RECOVERY_DIR_NAME / f"draft-{uuid4().hex[:12]}.json"


def _lock_of(path: Path) -> Any:
    from PySide6.QtCore import QLockFile  # drafts are read without Qt too

    lock = QLockFile(str(path.with_name(f"{path.name}.lock")))
    lock.setStaleLockTime(0)  # held as long as the window is open
    return lock


def claim_draft(path: Path, *, writing: bool = False) -> Any:
    """Hold the draft at ``path``: its lock, or None while a live window holds
    it. Unlocking, or the process ending, lets it go."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        if writing:
            raise
        return None
    lock = _lock_of(path)
    if lock.tryLock(0):
        return lock
    if writing and lock.error() == lock.LockError.PermissionError:
        raise PermissionError("Cannot create draft lock")
    # Left by a window that is gone although its process id is in use again, or
    # the computer has been renamed since. A live holder's lock cannot be removed.
    if lock.removeStaleLockFile() and lock.tryLock(0):
        return lock
    return None


def release_lock(lock: Any) -> None:
    """Let a draft's lock go. Where its file cannot be deleted Qt goes on trying
    for about eight seconds, so wait only briefly; quitting waits for the rest."""
    thread = threading.Thread(target=lock.unlock, name="recovery-unlock")
    thread.start()
    thread.join(0.1)


def _held(path: Path) -> bool:
    """Whether a live window holds the draft, asked without locking it, which
    writes a file. A lock that can be removed was left behind, and now is gone."""
    return path.with_name(f"{path.name}.lock").exists() and not _lock_of(path).removeStaleLockFile()


def _sweep(folder: Path) -> None:
    """Remove what killed windows left that is no draft: a lock with none beside
    it, and a half-written file. A live window's are left alone."""
    for left in (*folder.glob("draft*.json.lock"), *folder.glob(".draft*.json.tmp-*")):
        is_lock = left.suffix == ".lock"
        draft = folder / (left.stem if is_lock else left.stem[1:])
        if is_lock and draft.exists():
            continue
        lock = claim_draft(draft)
        if lock is None:
            continue
        if not is_lock:
            with contextlib.suppress(OSError):
                left.unlink()
        release_lock(lock)  # which removes the lock file


# What this run last wrote to or read from each draft: a folder that turns a
# removal down may refuse reading too.
_SEEN: dict[Path, str] = {}
# Drafts restored or discarded in this run whose file would not go, by the
# SHA-256 of what was dealt with.
_DONE_WITH: dict[Path, str] = {}


def _digest(path: Path) -> str | None:
    try:
        with path.open("rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()
    except OSError:
        return None


def _marks(folder: Path) -> Path:
    # Beside the drafts' folder, not in it: what keeps a draft from being removed
    # is mostly that the folder takes no writes.
    return folder.with_name(f"{folder.name}-done")


def _mark_of(path: Path) -> Path:
    # One file for each draft, so windows marking theirs cannot undo each other.
    return _marks(path.parent) / f"{path.name}.done"


def _marked(path: Path) -> bool:
    """Whether a mark says that exactly what is in the draft was dealt with."""
    try:
        with _mark_of(path).open("rb") as handle:
            mark = handle.read(65)  # a digest is 64; anything longer is not one
    except OSError:
        return False
    digest = _digest(path)
    return digest is not None and mark == digest.encode("ascii")


def _done(path: Path) -> bool:
    return _marked(path) or (path in _DONE_WITH and _DONE_WITH[path] == _digest(path))


def _done_in_this_run(path: Path) -> str | None:
    """Do not offer what is in the draft now again; its digest, if it is known."""
    digest = _digest(path) or _SEEN.get(path)
    if digest is not None:
        _DONE_WITH[path] = digest
    return digest


def remove_draft(path: Path) -> None:
    """Remove a draft that has been dealt with. One that cannot be removed now is
    not offered again, in this run or a later one."""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        digest = _done_in_this_run(path)
        if digest is not None:
            with contextlib.suppress(OSError):
                _marks(path.parent).mkdir(parents=True, exist_ok=True)
                atomic_write_bytes(_mark_of(path), digest.encode("ascii"))
    else:
        with contextlib.suppress(OSError):
            _mark_of(path).unlink(missing_ok=True)


def _finish_removals(folder: Path) -> None:
    """Remove the marked drafts that will go now, and the marks of drafts that
    are gone."""
    for path in (folder / LEGACY_DRAFT_NAME, *folder.glob("draft-*.json")):
        if not _marked(path):
            continue
        lock = claim_draft(path)  # no window writes it while it is removed
        if lock is None:
            continue
        if _marked(path):
            remove_draft(path)
        release_lock(lock)
    for mark in _marks(folder).glob("*.done"):
        try:
            (folder / mark.stem).stat()  # only its name is used, never its contents
        except FileNotFoundError:
            with contextlib.suppress(OSError):
                mark.unlink()
        except OSError:
            pass


def _other_drafts(own: Path) -> list[Path]:
    """The drafts beside ``own`` that are not it, the newest first."""
    found = []
    for path in (own.parent / LEGACY_DRAFT_NAME, *own.parent.glob("draft-*.json")):
        with contextlib.suppress(OSError):
            if path != own and not _done(path):
                found.append((path.stat().st_mtime_ns, path.name, path))
    return [item[-1] for item in sorted(found, reverse=True)]


@dataclass(slots=True)
class DraftOffer:
    """A draft whose window is gone, held so no other window offers it."""

    path: Path
    state: RecoveryState
    lock: Any
    others: int = 0  # further drafts that no window holds

    def release(self) -> None:
        release_lock(self.lock)

    def discard(self) -> None:
        remove_draft(self.path)
        self.release()

    def copied(self, written: bool) -> None:
        """Its text went into another draft. Remove it, or keep it for a later
        run if that one did not reach the disk."""
        if written:
            remove_draft(self.path)
        else:
            _done_in_this_run(self.path)
        self.release()


def offer_draft(own: Path, worth: Callable[[dict[str, Any]], bool],
                after: Path | None = None) -> DraftOffer | None:
    """The newest draft beside ``own`` that no window holds, or the one
    following ``after``. One that reads but holds nothing ``worth`` having back
    is removed."""
    _finish_removals(own.parent)
    _sweep(own.parent)
    found = _other_drafts(own)
    if after in found:
        at = found.index(after) + 1
        found = found[at:] + found[:at]

    def offerable(state: RecoveryState) -> bool:
        return state.status == "corrupt" or (state.payload is not None and worth(state.payload))

    offer, others = None, 0
    for path in found:
        # With one to offer the rest are only counted: no lock is taken and a big
        # file is not read, or a long list of large drafts would freeze the window.
        if offer is not None:
            if _held(path):
                continue
            with contextlib.suppress(OSError):
                if path.stat().st_size > _MAY_HOLD_NOTHING_BYTES or offerable(load_recovery(path)):
                    others += 1
                    continue
        lock = claim_draft(path)  # to offer it, or to remove it as empty
        if lock is None:
            continue
        state = load_recovery(path)
        if offer is None and offerable(state):
            offer = DraftOffer(path, state, lock)
            continue
        if state.status == "valid" and not offerable(state):
            clear_recovery(path)
        release_lock(lock)
    if offer is not None:
        offer.others = others
    return offer


def save_recovery(
    path: Path,
    payload: Mapping[str, Any],
    *,
    source_path: Path | str | None = None,
    frozen: Any = None,
) -> None:
    """Atomically save the workfile, including its local unit snapshot."""
    dropped_conflicts = 0
    trusted_state = False
    if frozen is not None:
        from wuwaterm_client.document.state import FileSnapshot, _FrozenSnapshot

        if isinstance(frozen, FileSnapshot):
            to_prepare: Mapping[str, Any] = {
                **payload,
                "alignments": None,
                "paragraph_protection": frozen.protection_entries(),
            }
            raw_state: str | None = frozen.state
            trusted_state = isinstance(frozen, _FrozenSnapshot)
        else:
            to_prepare = {**payload, **frozen.fields()}
            raw_state = None
    else:
        to_prepare = payload
        raw_state = None
    try:
        written, raw_payload, snapshots = manuscript.prepare_recovery_workfile(
            to_prepare, raw_translation_state=raw_state, trusted_translation_state=trusted_state,
        )
    except manuscript.WorkfileError as exc:
        if exc.code != "workfile_duplicate_choices":
            raise
        sanitized, dropped_conflicts = manuscript.sanitize_duplicate_choices(to_prepare)
        written, raw_payload, snapshots = manuscript.prepare_recovery_workfile(
            sanitized, raw_translation_state=raw_state, trusted_translation_state=trusted_state,
        )
    header = {
        "format": RECOVERY_FORMAT,
        "saved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source_path": None if source_path is None else str(source_path),
        "dropped_conflicting_choices": dropped_conflicts,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with atomic_writer(path) as handle:
        while True:
            workfile_bytes = _write_recovery_envelope(handle, header, written, raw_payload)
            if workfile_bytes > manuscript.MAX_V3_BYTES:
                if snapshots:
                    snapshots.pop(0)
                    handle.seek(0)
                    handle.truncate(0)
                    continue
                raise manuscript.WorkfileError("workfile_too_large", "自动保存的稿件超过大小上限。")
            break
        if handle.tell() > _MAX_ENVELOPE_BYTES:
            raise manuscript.WorkfileError("workfile_too_large", "自动保存的稿件超过大小上限。")
        handle.seek(0)
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
    _SEEN[path] = digest


def load_recovery(path: Path) -> RecoveryState:
    """Read ``path`` without raising on missing, truncated, or invalid files."""
    if not path.exists():
        return RecoveryState(status="missing")
    try:
        size = path.stat().st_size
        if size > _MAX_ENVELOPE_BYTES:
            return RecoveryState(status="corrupt", error="recovery file exceeds size cap")
        raw = path.read_bytes()
        _SEEN[path] = hashlib.sha256(raw).hexdigest()
        data, has_workfile_duplicate_keys = manuscript.parse_json_envelope(raw.decode("utf-8"))
        if not isinstance(data, dict):
            return RecoveryState(status="corrupt", error="unrecognized recovery format")
        fmt = data.get("format")
        if fmt == RECOVERY_FORMAT:
            workfile = data.get("workfile")
            if not isinstance(workfile, dict):
                return RecoveryState(status="corrupt", error="missing workfile payload")
            if has_workfile_duplicate_keys:
                return RecoveryState(status="corrupt", error="duplicate workfile keys")
            cap = manuscript.workfile_byte_cap(workfile)
            workfile_size = (
                len(_dump_compact(workfile).encode("utf-8"))
                if size > cap
                else size
            )
            payload = manuscript.validate_workfile_object(workfile, workfile_size)
        elif fmt == RECOVERY_FORMAT_V1:
            workfile_json = data.get("workfile_json")
            if not isinstance(workfile_json, str):
                return RecoveryState(status="corrupt", error="missing workfile payload")
            payload = manuscript.parse_workfile(workfile_json)
        else:
            return RecoveryState(status="corrupt", error="unrecognized recovery format")
        saved_at = data.get("saved_at")
        source_path = data.get("source_path")
        dropped_raw = data.get("dropped_conflicting_choices", 0)
        dropped = (
            dropped_raw
            if isinstance(dropped_raw, int) and not isinstance(dropped_raw, bool) and dropped_raw >= 0
            else 0
        )
        return RecoveryState(
            status="valid",
            payload=payload,
            saved_at=saved_at if isinstance(saved_at, str) else None,
            source_path=source_path if isinstance(source_path, str) else None,
            dropped_conflicting_choices=dropped,
            translation_state=data.get("translation_state"),
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, manuscript.WorkfileError, ValueError, TypeError) as exc:
        return RecoveryState(status="corrupt", error=str(exc))


_WRITER: futures.ThreadPoolExecutor | None = None
_WRITER_LOCK = threading.Lock()
_ATEXIT_REGISTERED = False
_DRAIN_SECONDS = 0.5
REFUSED = "refused"


def _submit_write(write: Callable[[], None]) -> futures.Future[bool | str | None]:
    """Lazily start the shared single-worker recovery writer on first write."""
    global _WRITER, _ATEXIT_REGISTERED
    with _WRITER_LOCK:
        if _WRITER is None:
            _WRITER = futures.ThreadPoolExecutor(1, "recovery-draft")
            if not _ATEXIT_REGISTERED:
                atexit.register(shutdown_writer)
                _ATEXIT_REGISTERED = True
        return _WRITER.submit(_write_quietly, write)


def shutdown_writer(*, wait: bool = True) -> None:
    """Release the shared recovery writer if it has been started."""
    global _WRITER
    with _WRITER_LOCK:
        writer, _WRITER = _WRITER, None
    if writer is not None:
        writer.shutdown(wait=wait)


def _write_quietly(write: Callable[[], None]) -> bool | str | None:
    """Only ordinary I/O errors can improve on a timer."""
    with gc_pause.paused():
        try:
            write()
            return True
        except manuscript.WorkfileError as exc:
            return None if exc.code == "workfile_too_large" else REFUSED
        except ReplacementBlocked:
            return False
        except (PermissionError, ValueError, TypeError, OverflowError, RecursionError):
            return REFUSED
        except OSError:
            return False
        except Exception:
            sys.excepthook(*sys.exc_info())
            return REFUSED


class DraftWriter:
    """One submitted snapshot per window. New edits stay on the UI thread."""

    def __init__(self) -> None:
        self._job: futures.Future | None = None

    def submit(self, write: Callable[[], None]) -> futures.Future[bool | str | None]:
        assert self._job is None or self._job.done()
        self._job = _submit_write(write)
        return self._job

    def wait(self) -> bool:
        """Keep the legacy draft if its new copy is slow or failed."""
        try:
            return self._job is not None and self._job.result(timeout=5) is True
        except TimeoutError:
            _LOG.warning("Recovery draft copy still pending")
            return False

    def retire(self, path: Path, lock: Any) -> Path:
        """Retain the lock through cleanup. A slow write keeps its own file."""
        def discard(_job):
            try:
                remove_draft(path)
            finally:
                release_lock(lock)

        job, self._job = self._job, None
        if job is not None and not job.cancel():
            try:
                job.result(timeout=_DRAIN_SECONDS)
            except TimeoutError:
                _LOG.warning("Recovery write still pending, deferring draft cleanup")
                job.add_done_callback(discard)
                return path.with_name(f"draft-{uuid4().hex[:12]}.json")
        discard(job)
        return path


def clear_recovery(path: Path) -> None:
    """Remove ``path`` if it exists."""
    with contextlib.suppress(OSError):
        path.unlink()
