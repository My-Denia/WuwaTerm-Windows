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
import os
import sys
import threading
import time
import weakref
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


def _lock_file_path(path: Path) -> Path:
    return path.with_name(f"{path.name}.lock")


def _lock_key(lock_path: Path | str) -> str:
    return os.path.normcase(os.path.abspath(str(lock_path)))


def _lock_of(path: Path) -> Any:
    from PySide6.QtCore import QLockFile  # drafts are read without Qt too

    lock = QLockFile(str(_lock_file_path(path)))
    lock.setStaleLockTime(0)  # held as long as the window is open
    return lock


@dataclass
class _PathLockSlot:
    """In-process lifecycle for one draft lock path.

    Ensures at most one claim/hold/unlock cycle touches a given lock file path
    at a time inside this process. Slow unlocks still return promptly so saves
    never stall on Windows file-deletion retries, while a subsequent same-process
    claim waits for the in-flight unlock to finish before calling ``tryLock(0)``.
    """

    cond: threading.Condition
    state: Literal["free", "claiming", "held", "releasing"] = "free"
    lock_ref: Callable[[], Any] | None = None
    last_info: tuple[Any, ...] | None = None
    orphaned_info: tuple[Any, ...] | None = None
    unlock_thread: threading.Thread | None = None
    releasing_lock: Any = None
    waiters: int = 0


_SLOTS_LOCK = threading.RLock()
_LOCK_SLOTS: dict[str, _PathLockSlot] = {}
_LOCK_KEYS: dict[int, tuple[str, Path, weakref.finalize | None]] = {}


def _get_lock_info(lock: Any) -> tuple[Any, ...] | None:
    getter = getattr(lock, "getLockInfo", None)
    if not callable(getter):
        return None
    try:
        info = getter()
    except Exception:
        return None
    if isinstance(info, tuple) and info and isinstance(info[0], int) and info[0] > 0:
        return info
    return None


def _make_ref(lock: Any) -> Callable[[], Any]:
    try:
        return weakref.ref(lock)
    except TypeError:
        return lambda: lock


def _unregister_lock_key(lock_id: int) -> None:
    with _SLOTS_LOCK:
        _LOCK_KEYS.pop(lock_id, None)


def _pop_lock_key_locked(lock_id: int) -> None:
    entry = _LOCK_KEYS.pop(lock_id, None)
    if entry is not None and entry[2] is not None:
        entry[2].detach()


def _register_lock_key_locked(lock: Any, key: str, lock_path: Path) -> None:
    lock_id = id(lock)
    _pop_lock_key_locked(lock_id)
    finalizer: weakref.finalize | None = None
    with contextlib.suppress(TypeError):
        finalizer = weakref.finalize(lock, _unregister_lock_key, lock_id)
    _LOCK_KEYS[lock_id] = (key, lock_path, finalizer)


def _resolve_lock_target(lock: Any) -> tuple[str, Path] | None:
    with _SLOTS_LOCK:
        tracked = _LOCK_KEYS.get(id(lock))
    if tracked is not None:
        return tracked[0], tracked[1]
    file_name = getattr(lock, "fileName", None)
    if callable(file_name):
        name = file_name()
        if name:
            lock_path = Path(name)
            return _lock_key(lock_path), lock_path
    return None


def _slot_is_live_held(slot: _PathLockSlot) -> bool:
    if slot.state != "held":
        return False
    ref = slot.lock_ref
    lock = ref() if ref is not None else None
    if lock is None:
        slot.state = "free"
        slot.lock_ref = None
        slot.last_info = None
        return False
    is_locked = getattr(lock, "isLocked", None)
    if callable(is_locked) and not is_locked():
        slot.state = "free"
        slot.lock_ref = None
        slot.last_info = None
        return False
    return True


def _prune_slot_locked(key: str, slot: _PathLockSlot) -> None:
    if slot.state == "free" and slot.waiters == 0 and slot.orphaned_info is None:
        if _LOCK_SLOTS.get(key) is slot:
            del _LOCK_SLOTS[key]


def claim_draft(path: Path, *, writing: bool = False) -> Any:
    """Hold the draft at ``path``: its lock, or None while a live window holds
    it. Unlocking, or the process ending, lets it go."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        if writing:
            raise
        return None
    lock_path = _lock_file_path(path)
    key = _lock_key(lock_path)
    with _SLOTS_LOCK:
        slot = _LOCK_SLOTS.get(key)
        if slot is None:
            slot = _PathLockSlot(threading.Condition(_SLOTS_LOCK))
            _LOCK_SLOTS[key] = slot
        slot.waiters += 1
        try:
            while slot.state in ("releasing", "claiming"):
                slot.cond.wait()
            if _slot_is_live_held(slot):
                return None
            slot.state = "claiming"
            orphaned_info = slot.orphaned_info
            slot.orphaned_info = None
        finally:
            slot.waiters -= 1
            if slot.state != "claiming":
                _prune_slot_locked(key, slot)

    acquired = None
    acquired_info = None
    keep_orphaned_info = orphaned_info
    try:
        lock = _lock_of(path)
        if lock.tryLock(0):
            acquired = lock
            keep_orphaned_info = None
        else:
            if writing and lock.error() == lock.LockError.PermissionError:
                raise PermissionError("Cannot create draft lock")
            # Left by a window that is gone although its process id is in use again, or
            # the computer has been renamed since. A live holder's lock cannot be removed.
            if lock.removeStaleLockFile() and lock.tryLock(0):
                acquired = lock
                keep_orphaned_info = None
            elif orphaned_info is not None:
                # A previous release_lock() in this process finished while Windows still
                # blocked deletion of the lock file, leaving our own live PID on disk.
                lock_exists = True
                with contextlib.suppress(OSError):
                    lock_exists = lock_path.exists()
                if not lock_exists:
                    keep_orphaned_info = None
                else:
                    current_info = _get_lock_info(lock)
                    if current_info == orphaned_info:
                        try:
                            lock_path.unlink(missing_ok=True)
                        except OSError:
                            pass
                        else:
                            keep_orphaned_info = None
                            if lock.tryLock(0):
                                acquired = lock
                    elif current_info is not None:
                        keep_orphaned_info = None
        if acquired is not None:
            acquired_info = _get_lock_info(acquired)
        return acquired
    finally:
        with _SLOTS_LOCK:
            if acquired is not None:
                slot.state = "held"
                slot.lock_ref = _make_ref(acquired)
                slot.last_info = acquired_info
                slot.orphaned_info = None
                _register_lock_key_locked(acquired, key, lock_path)
            else:
                slot.state = "free"
                slot.lock_ref = None
                slot.last_info = None
                if keep_orphaned_info is not None:
                    slot.orphaned_info = keep_orphaned_info
            slot.cond.notify_all()
            _prune_slot_locked(key, slot)


def release_lock(lock: Any) -> bool:
    """Let a draft's lock go. Where its file cannot be deleted Qt goes on trying
    for about eight seconds, so wait only briefly; quitting waits for the rest.

    Returns True if the unlock has completed (or no unlock was needed), or False
    if the background unlock thread is still running for this lock path.
    """
    target = _resolve_lock_target(lock)
    if target is None:
        thread = threading.Thread(target=lock.unlock, name="recovery-unlock")
        thread.start()
        thread.join(0.1)
        return not thread.is_alive()

    key, lock_path = target
    existing_thread: threading.Thread | None = None
    is_locked_fn = getattr(lock, "isLocked", None)
    with _SLOTS_LOCK:
        slot = _LOCK_SLOTS.get(key)
        if slot is None:
            slot = _PathLockSlot(threading.Condition(_SLOTS_LOCK))
            _LOCK_SLOTS[key] = slot
        slot.waiters += 1
        try:
            while slot.state in ("releasing", "claiming"):
                if slot.state == "releasing" and slot.releasing_lock is lock:
                    break
                slot.cond.wait()
            if slot.state == "releasing" and slot.releasing_lock is lock:
                existing_thread = slot.unlock_thread
            elif (
                slot.state == "held"
                and slot.lock_ref is not None
                and (current := slot.lock_ref()) is not None
                and current is not lock
            ):
                _pop_lock_key_locked(id(lock))
                return True
            else:
                slot_held_this = (
                    slot.state == "held"
                    and slot.lock_ref is not None
                    and slot.lock_ref() is lock
                )
                lock_reports_locked = callable(is_locked_fn) and bool(is_locked_fn())
                if not slot_held_this and callable(is_locked_fn) and not lock_reports_locked:
                    _pop_lock_key_locked(id(lock))
                    _prune_slot_locked(key, slot)
                    return True
                can_record_orphan = slot_held_this or lock_reports_locked
                held_info = slot.last_info if slot_held_this else None
                fetch_info_before_unlock = (not slot_held_this) and lock_reports_locked
                slot.state = "releasing"
                slot.lock_ref = None
                slot.last_info = None
                slot.releasing_lock = lock

                def _run_unlock(
                    expected_info=held_info,
                    record_orphan=can_record_orphan,
                    fetch_info=fetch_info_before_unlock,
                ) -> None:
                    info = expected_info
                    if info is None and fetch_info:
                        info = _get_lock_info(lock)
                    try:
                        lock.unlock()
                    finally:
                        lock_exists = False
                        with contextlib.suppress(OSError):
                            lock_exists = lock_path.exists()
                        with _SLOTS_LOCK:
                            _pop_lock_key_locked(id(lock))
                            if record_orphan:
                                slot.orphaned_info = (
                                    info
                                    if lock_exists
                                    and info is not None
                                    and info[0] == os.getpid()
                                    else None
                                )
                            slot.state = "free"
                            slot.unlock_thread = None
                            slot.releasing_lock = None
                            slot.cond.notify_all()
                            _prune_slot_locked(key, slot)

                thread = threading.Thread(target=_run_unlock, name="recovery-unlock")
                slot.unlock_thread = thread
                # Publish and start under the same lock; joiners cannot observe
                # an unstarted Thread. The worker may wait for this lock on exit.
                try:
                    thread.start()
                except BaseException:
                    if thread.ident is None:
                        slot.state = "held" if can_record_orphan else "free"
                        slot.lock_ref = _make_ref(lock) if can_record_orphan else None
                        slot.last_info = held_info
                        slot.unlock_thread = None
                        slot.releasing_lock = None
                        slot.cond.notify_all()
                    raise
        finally:
            slot.waiters -= 1
            if slot.state != "releasing":
                _prune_slot_locked(key, slot)
    if existing_thread is not None:
        existing_thread.join(0.1)
        return not existing_thread.is_alive()
    thread.join(0.1)
    return not thread.is_alive()


def _held(path: Path) -> bool:
    """Whether a live window holds the draft, asked without locking it, which
    writes a file. A lock that can be removed was left behind, and now is gone."""
    lock_path = _lock_file_path(path)
    key = _lock_key(lock_path)
    with _SLOTS_LOCK:
        slot = _LOCK_SLOTS.get(key)
        if slot is not None:
            if _slot_is_live_held(slot) or slot.state == "claiming":
                return True
            if slot.state == "releasing":
                return False
            orphaned_info = slot.orphaned_info
            _prune_slot_locked(key, slot)
        else:
            orphaned_info = None
    if not lock_path.exists():
        return False
    probe = _lock_of(path)
    if orphaned_info is not None and _get_lock_info(probe) == orphaned_info:
        return False
    return not probe.removeStaleLockFile()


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
        """Retain the lock through cleanup. A slow write or slow unlock keeps its own file."""
        def discard(_job) -> bool:
            try:
                remove_draft(path)
            finally:
                released = release_lock(lock)
            return released

        job, self._job = self._job, None
        if job is not None and not job.cancel():
            try:
                job.result(timeout=_DRAIN_SECONDS)
            except TimeoutError:
                _LOG.warning("Recovery write still pending, deferring draft cleanup")
                job.add_done_callback(discard)
                return path.with_name(f"draft-{uuid4().hex[:12]}.json")
        if not discard(job):
            return path.with_name(f"draft-{uuid4().hex[:12]}.json")
        return path


def clear_recovery(path: Path) -> None:
    """Remove ``path`` if it exists."""
    with contextlib.suppress(OSError):
        path.unlink()
