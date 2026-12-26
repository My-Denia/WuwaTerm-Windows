"""Atomic local crash-recovery draft storage for the Windows desktop workbench.

Saves and reloads an in-progress manuscript workfile in the existing v1-v7
JSON representation wrapped in a ``wuwaterm-recovery-v1`` envelope under
``%APPDATA%/WuwaTerm/recovery/`` (or an injected path).

Each window writes a ``draft-<id>.json`` of its own and holds
``<draft>.lock`` while that file is there, so a draft nobody holds was left by a
window that is gone. A window that restores one takes over its file and lock.
``draft.json`` is the single draft of 0.26.0 and older.

The workfile inside is in a format without translation state, so that an older
version can still restore the texts. Beside it the envelope carries
``translation_state`` (``document/state.py``), ``alignments`` when the workfile
may not hold the session's own, and the session list of alignments edits
invalidated (``alignment_invalidations``). All are session state, never part of
the manuscript.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent import futures
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from wuwaterm_client import config, gc_pause, manuscript
from wuwaterm_client.document_edits import MAX_SESSION_INVALIDATIONS, valid_invalidation

RECOVERY_FORMAT = "wuwaterm-recovery-v1"
RECOVERY_DIR_NAME = "recovery"
LEGACY_DRAFT_NAME = "draft.json"
_MAX_ENVELOPE_BYTES = manuscript.MAX_V3_BYTES * 2 + 65536
# A draft with nothing in it is a few hundred bytes, so a bigger file holds something.
_MAY_HOLD_NOTHING_BYTES = 4096
# Chunk sizes keep each C json.dumps call below ~2 ms so the background writer
# releases the GIL between chunks instead of stalling the UI thread.
_STRING_CHUNK = 65536
_INT_LIST_CHUNK = 4000
_ITEM_LIST_CHUNK = 1000


def _dump_compact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _write_json_string(handle: Any, text: str) -> None:
    handle.write(b'"')
    for i in range(0, len(text), _STRING_CHUNK):
        handle.write(_dump_compact(text[i:i + _STRING_CHUNK])[1:-1].encode("utf-8"))
        time.sleep(0)
    handle.write(b'"')


def _write_json_list(handle: Any, items: Sequence[Any], chunk: int) -> None:
    handle.write(b"[")
    for i in range(0, len(items), chunk):
        if i:
            handle.write(b",")
        handle.write(_dump_compact(items[i:i + chunk])[1:-1].encode("utf-8"))
        time.sleep(0)
    handle.write(b"]")


def _write_envelope(handle: Any, envelope: Mapping[str, Any]) -> None:
    """Write ``envelope`` as compact UTF-8 JSON (identical to ``json.dumps``) in
    chunks, releasing the GIL between chunks."""
    handle.write(b"{")
    first = True
    for key, value in envelope.items():
        if not first:
            handle.write(b",")
        first = False
        handle.write((_dump_compact(key) + ":").encode("utf-8"))
        if key == "workfile_json" and isinstance(value, str) and len(value) > _STRING_CHUNK:
            _write_json_string(handle, value)
        elif key == "translation_state" and isinstance(value, Mapping):
            handle.write(b"{")
            tfirst = True
            for tkey, tval in value.items():
                if not tfirst:
                    handle.write(b",")
                tfirst = False
                handle.write((_dump_compact(tkey) + ":").encode("utf-8"))
                if isinstance(tval, Sequence) and not isinstance(tval, (str, bytes, bytearray)):
                    chunk = _INT_LIST_CHUNK if tkey in ("source", "target") else _ITEM_LIST_CHUNK
                    if len(tval) > chunk:
                        _write_json_list(handle, tval, chunk)
                        continue
                handle.write(_dump_compact(tval).encode("utf-8"))
            handle.write(b"}")
        elif key == "alignments" and isinstance(value, Sequence) and len(value) > _ITEM_LIST_CHUNK:
            _write_json_list(handle, value, _ITEM_LIST_CHUNK)
        else:
            handle.write(_dump_compact(value).encode("utf-8"))
    handle.write(b"}\n")


@dataclass(frozen=True, slots=True)
class RecoveryState:
    status: Literal["missing", "valid", "corrupt"]
    payload: dict[str, Any] | None = None
    saved_at: str | None = None
    source_path: str | None = None
    dropped_conflicting_choices: int = 0
    error: str | None = None
    alignment_invalidations: tuple[dict[str, Any], ...] = ()
    translation_state: Any = None
    # The session's alignments when the workfile leaves them out: only true
    # beside a translation state that can be read.
    alignments: list[dict[str, Any]] | None = None


def default_recovery_path(base_dir: Path | None = None) -> Path:
    """A new window's own draft: no two windows write the same file."""
    root = base_dir if base_dir is not None else config.app_data_dir()
    return root / RECOVERY_DIR_NAME / f"draft-{uuid4().hex[:12]}.json"


def _lock_of(path: Path) -> Any:
    from PySide6.QtCore import QLockFile  # drafts are read without Qt too

    lock = QLockFile(str(path.with_name(f"{path.name}.lock")))
    lock.setStaleLockTime(0)  # held as long as the window is open
    return lock


def claim_draft(path: Path) -> Any:
    """Hold the draft at ``path``: its lock, or None while a live window holds
    it. Unlocking, or the process ending, lets it go."""
    with contextlib.suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
    lock = _lock_of(path)
    if lock.tryLock(0):
        return lock
    # Left by a window that is gone although its process id is in use again, or
    # the computer has been renamed since. A live holder's lock cannot be removed.
    if lock.removeStaleLockFile() and lock.tryLock(0):
        return lock
    return None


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
        lock.unlock()  # which removes the lock file


# Drafts restored or discarded in this run whose file would not go.
_DONE_WITH: set[Path] = set()


def remove_draft(path: Path) -> None:
    """Remove a draft that has been dealt with. One that cannot be removed now is
    not offered again in this run."""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        _DONE_WITH.add(path)


def _other_drafts(own: Path) -> list[Path]:
    """The drafts beside ``own`` that are not it, the newest first."""
    found = []
    for path in (own.parent / LEGACY_DRAFT_NAME, *own.parent.glob("draft-*.json")):
        with contextlib.suppress(OSError):
            if path != own and path not in _DONE_WITH:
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
        self.lock.unlock()

    def discard(self) -> None:
        remove_draft(self.path)
        self.release()

    def copied(self, written: bool) -> None:
        """Its text went into another draft. Remove it, or keep it for a later
        run if that one did not reach the disk."""
        if written:
            remove_draft(self.path)
        else:
            _DONE_WITH.add(self.path)
        self.release()


def offer_draft(own: Path, worth: Callable[[dict[str, Any]], bool],
                after: Path | None = None) -> DraftOffer | None:
    """The newest draft beside ``own`` that no window holds, or the one
    following ``after``. One that reads but holds nothing ``worth`` having back
    is removed."""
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
        lock.unlock()
    if offer is not None:
        offer.others = others
    return offer


def save_recovery(
    path: Path,
    payload: Mapping[str, Any],
    *,
    source_path: Path | str | None = None,
    alignment_invalidations: Sequence[Mapping[str, Any]] = (),
    alignments: list[dict[str, Any]] | None = None,
    translation_state: Mapping[str, Any] | None = None,
) -> None:
    """Atomically write ``payload`` (serialized as v1-v7 workfile) to ``path``,
    with the session state beside it: ``alignments`` are the session's own,
    which ``payload`` may leave out."""
    dropped_conflicts = 0
    try:
        workfile_json = manuscript.serialize_workfile(payload)
    except manuscript.WorkfileError as exc:
        if exc.code != "workfile_duplicate_choices":
            raise
        sanitized, dropped_conflicts = manuscript.sanitize_duplicate_choices(payload)
        workfile_json = manuscript.serialize_workfile(sanitized)
    envelope = {
        "format": RECOVERY_FORMAT,
        "saved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "source_path": None if source_path is None else str(source_path),
        "dropped_conflicting_choices": dropped_conflicts,
        "workfile_json": workfile_json,
    }
    invalidations = [dict(item) for item in alignment_invalidations if valid_invalidation(item)]
    if invalidations:
        envelope["alignment_invalidations"] = invalidations[-MAX_SESSION_INVALIDATIONS:]
    if alignments is not None and alignments != payload.get("alignments"):
        envelope["alignments"] = alignments
    if translation_state is not None:
        envelope["translation_state"] = translation_state
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        with tmp_path.open("wb") as handle:
            _write_envelope(handle, envelope)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


def load_recovery(path: Path) -> RecoveryState:
    """Read ``path`` without raising on missing, truncated, or invalid files."""
    if not path.exists():
        return RecoveryState(status="missing")
    try:
        size = path.stat().st_size
        if size > _MAX_ENVELOPE_BYTES:
            return RecoveryState(status="corrupt", error="recovery file exceeds size cap")
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get("format") != RECOVERY_FORMAT:
            return RecoveryState(status="corrupt", error="unrecognized recovery format")
        workfile_json = data.get("workfile_json")
        if not isinstance(workfile_json, str):
            return RecoveryState(status="corrupt", error="missing workfile payload")
        payload = manuscript.parse_workfile(workfile_json)
        held = data.get("alignments")
        if held is not None and not manuscript.valid_alignments(held, payload["source"], payload["target"]):
            held = None
        saved_at = data.get("saved_at")
        source_path = data.get("source_path")
        dropped_raw = data.get("dropped_conflicting_choices", 0)
        dropped = (
            dropped_raw
            if isinstance(dropped_raw, int) and not isinstance(dropped_raw, bool) and dropped_raw >= 0
            else 0
        )
        listed = data.get("alignment_invalidations", [])
        invalidations = tuple(
            item for item in (listed if isinstance(listed, list) else []) if valid_invalidation(item)
        )[-MAX_SESSION_INVALIDATIONS:]
        return RecoveryState(
            status="valid",
            payload=payload,
            saved_at=saved_at if isinstance(saved_at, str) else None,
            source_path=source_path if isinstance(source_path, str) else None,
            dropped_conflicting_choices=dropped,
            alignment_invalidations=invalidations,
            translation_state=data.get("translation_state"),
            alignments=held,
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, manuscript.WorkfileError, ValueError, TypeError) as exc:
        return RecoveryState(status="corrupt", error=str(exc))


_WRITER = futures.ThreadPoolExecutor(1, "recovery-draft")


def _write_quietly(write: Callable[[], None]) -> bool:
    with gc_pause.paused():
        try:
            write()
            return True
        except (OSError, manuscript.WorkfileError):
            pass  # A draft that cannot be written is skipped; the next one may be.
        except Exception:
            sys.excepthook(*sys.exc_info())
    return False


class DraftWriter:
    """Writes drafts off the caller's thread: one at a time, and of those not
    yet started only the latest. Quitting waits for the write under way."""

    def __init__(self) -> None:
        self._queued: list[futures.Future] = []

    def submit(self, write: Callable[[], None]) -> futures.Future[bool]:
        self._drop_waiting()
        job = _WRITER.submit(_write_quietly, write)
        self._queued.append(job)
        return job

    def wait(self) -> bool:
        """Until every draft still to be written is on disk; whether the last got there."""
        futures.wait(self._queued)
        return bool(self._queued) and self._queued[-1].result()

    def cancel(self) -> None:
        """Drop what has not started and wait for what has, so that a draft
        removed after this stays removed."""
        self._drop_waiting()
        self.wait()

    def _drop_waiting(self) -> None:
        self._queued = [item for item in self._queued if not item.cancel() and not item.done()]


def clear_recovery(path: Path) -> None:
    """Remove ``path`` if it exists."""
    with contextlib.suppress(OSError):
        path.unlink()
