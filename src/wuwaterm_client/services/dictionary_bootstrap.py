"""Observable dictionary state and the on-disk readiness floor for Core trials."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..config import app_data_dir, normalize_mirror_prefix


STATE_UNREADY = "unready"
STATE_DOWNLOADING = "downloading"
STATE_BUILDING_TERMS = "building_terms"
STATE_READY_TERMS_ONLY = "ready_terms_only"
STATE_BUILDING_KNOWLEDGE = "building_knowledge"
STATE_READY = "ready"
STATE_ERROR = "error"
STATE_CANCELLED = "cancelled"

DATA_DIR_NAME = "data"
REVISIONS_DIR_NAME = "revisions"
ACTIVE_FORMAT_VERSION = 1
ACTIVE_FILE_NAME = "active.json"
TERMS_DB_NAME = "terms.db"
KNOWLEDGE_DB_NAME = "knowledge.db"

_UNSET = object()


class DictionaryImportError(RuntimeError):
    """A file offered as a dictionary is not one this client can use."""


@dataclass(frozen=True)
class BootstrapProgress:
    """One observable step of an update, delivered to the progress callback."""

    state: str
    message: str = ""
    fraction: float | None = None


@dataclass(frozen=True)
class DictionarySnapshot:
    """What the client can use right now.

    ``state`` describes the latest attempt, while ``terms_db`` and
    ``knowledge_db`` describe the ACTIVE revision: a failed update keeps the
    previously published revision usable and only reports the failure.
    """

    state: str = STATE_UNREADY
    revision: str | None = None
    terms_db: Path | None = None
    knowledge_db: Path | None = None
    source_game_version: str | None = None
    error: str | None = None
    pinned_commit: str | None = None

    @property
    def preparing(self) -> bool:
        return self.state in (STATE_DOWNLOADING, STATE_BUILDING_TERMS, STATE_BUILDING_KNOWLEDGE)

    @property
    def terms_ready(self) -> bool:
        return self.terms_db is not None

    @property
    def knowledge_ready(self) -> bool:
        return self.knowledge_db is not None


ProgressCallback = Callable[[BootstrapProgress], None]


def _default_data_dir() -> Path:
    return app_data_dir() / DATA_DIR_NAME


class DictionaryFeed:
    """Read-only UI state. The managed child owns all dictionary writes."""

    def __init__(
        self,
        *,
        data_dir: Path | None = None,
        base_url_prefix: str | None = None,
    ) -> None:
        self._data_dir = Path(data_dir) if data_dir is not None else _default_data_dir()
        self._lock = threading.Lock()
        self._progress_listeners: list[ProgressCallback] = []
        # Download-progress throttling state (see _download_progress).
        self._last_download_key: tuple[int, int] | None = None
        self._last_download_message = ""
        self._last_download_at = 0.0
        self._base_url_prefix = _coerce_mirror_prefix(base_url_prefix)
        self._snapshot = DictionarySnapshot()

    @property
    def data_dir(self) -> Path:
        return self._data_dir

    @property
    def base_url_prefix(self) -> str | None:
        with self._lock:
            return self._base_url_prefix

    def set_base_url_prefix(self, value: str | None) -> None:
        """Update the optional HTTPS mirror prefix used for pinned data fetches."""
        cleaned = _coerce_mirror_prefix(value)
        with self._lock:
            self._base_url_prefix = cleaned

    @property
    def revisions_dir(self) -> Path:
        return self._data_dir / REVISIONS_DIR_NAME

    def terms_db_path(self, revision: str) -> Path:
        return self.revisions_dir / revision / TERMS_DB_NAME

    def knowledge_db_path(self, revision: str) -> Path:
        return self.revisions_dir / revision / KNOWLEDGE_DB_NAME

    def snapshot(self) -> DictionarySnapshot:
        with self._lock:
            return self._snapshot

    def add_progress_listener(self, callback: ProgressCallback) -> None:
        with self._lock:
            if callback not in self._progress_listeners:
                self._progress_listeners.append(callback)

    def remove_progress_listener(self, callback: ProgressCallback) -> None:
        with self._lock:
            with contextlib.suppress(ValueError):
                self._progress_listeners.remove(callback)

    def _emit_progress(self, progress: BootstrapProgress) -> None:
        with self._lock:
            callbacks = self._progress_listeners.copy()
        for callback in callbacks:
            with contextlib.suppress(Exception):
                callback(progress)

    def _store_snapshot(self, snapshot: DictionarySnapshot) -> None:
        with self._lock:
            self._snapshot = snapshot

    def _report(
        self,
        state: str,
        *,
        message: str = "",
        fraction: float | None = None,
        revision: str | None = None,
        terms_db: Path | None = None,
        knowledge_db: Path | None = None,
        source_game_version: str | None = None,
        error: str | None = None,
        pinned_commit: str | None = None,
    ) -> None:
        snapshot = DictionarySnapshot(
            state=state,
            revision=revision,
            terms_db=terms_db,
            knowledge_db=knowledge_db,
            source_game_version=source_game_version,
            error=error,
            pinned_commit=pinned_commit,
        )
        self._store_snapshot(snapshot)
        self._emit_progress(
            BootstrapProgress(state=state, message=message, fraction=fraction)
        )

    def _download_progress(
        self, completed_files: int, total_files: int, downloaded_bytes: int
    ) -> None:
        """Core's ``on_progress`` sink: one downloading progress event per call.

        The message is the language-neutral ``done/total · MiB`` readout the
        dialogs append to their localized downloading line; the fraction is
        the completed-file share. Emitted as progress only — the stored
        snapshot still describes the active revision, not this attempt.
        """
        try:
            done = int(completed_files)
            total = int(total_files)
            downloaded = int(downloaded_bytes)
        except (TypeError, ValueError):
            return
        fraction = None
        if total > 0:
            fraction = min(1.0, max(0.0, done / total))
        megabytes = downloaded / (1024 * 1024)
        message = (
            f"{done}/{total} · {megabytes:.1f} MB"
            if total > 0
            else f"{megabytes:.1f} MB"
        )
        # Core fires this per downloaded chunk (thousands of calls); emit only
        # when the file counts change, at completion, or at most about ten
        # times a second when the rendered readout actually changed. Progress
        # listeners are Qt-bridged label updates — unthrottled, they would
        # flood the event loop for the whole download.
        now = time.monotonic()
        files_changed = (done, total) != self._last_download_key
        completed = total > 0 and done >= total
        if not files_changed and not completed:
            if now - self._last_download_at < 0.1 or message == self._last_download_message:
                return
        self._last_download_key = (done, total)
        self._last_download_message = message
        self._last_download_at = now
        self._emit_progress(
            BootstrapProgress(
                state=STATE_DOWNLOADING, message=message, fraction=fraction
            )
        )

    @staticmethod
    def read_term_count(terms_db: Path | None) -> int | None:
        """Read term count from a local ``terms.db``, or ``None`` if unavailable."""
        if terms_db is None or not terms_db.is_file():
            return None
        try:
            uri = terms_db.resolve().as_uri() + "?mode=ro"
            with contextlib.closing(sqlite3.connect(uri, uri=True)) as db:
                return db.execute("SELECT COUNT(*) FROM terms").fetchone()[0]
        except (sqlite3.Error, OSError):
            return None


def _safe_revision_name(value: object) -> bool:
    """One plain directory name, never a path or a drive.

    ``active.json`` is ordinary data on disk, so ``..``, an absolute path or a
    ``C:`` prefix would otherwise escape the revisions directory.
    """
    if not isinstance(value, str) or not value or len(value) > 128:
        return False
    if value in (".", "..") or value != value.strip():
        return False
    return all(ch.isascii() and (ch.isalnum() or ch in "._-") for ch in value)


def read_active_snapshot(data_dir: Path) -> DictionarySnapshot:
    """The revision published by ``data_dir/active.json``, or unready.

    Never raises: the pointer is ordinary data on disk, and a hand-edited or
    corrupted value must not name anything outside the revisions directory.
    This is also the honest readiness floor for a Core that has not started
    yet - a managed child's own status is not evidence about what is on disk.
    """
    data_dir = Path(data_dir)
    try:
        raw = json.loads((data_dir / ACTIVE_FILE_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return DictionarySnapshot()
    if not isinstance(raw, dict) or raw.get("format") != ACTIVE_FORMAT_VERSION:
        return DictionarySnapshot()
    revision = raw.get("revision")
    if not _safe_revision_name(revision):
        return DictionarySnapshot()
    revisions = data_dir / REVISIONS_DIR_NAME
    root = revisions.resolve()
    terms = revisions / revision / TERMS_DB_NAME
    knowledge = revisions / revision / KNOWLEDGE_DB_NAME
    if not terms.resolve().is_relative_to(root) or not knowledge.resolve().is_relative_to(root):
        return DictionarySnapshot()
    has_terms = raw.get("terms") is True and terms.is_file()
    # ``terms.db`` is the primary dictionary; a lone companion
    # ``knowledge.db`` without ``terms.db`` is never usable and must not
    # report ``ready_terms_only``.
    if not has_terms:
        return DictionarySnapshot()
    has_knowledge = raw.get("knowledge") is True and knowledge.is_file()
    game_version = raw.get("source_game_version")
    pinned_commit = raw.get("pinned_commit")
    return DictionarySnapshot(
        state=STATE_READY if has_knowledge else STATE_READY_TERMS_ONLY,
        revision=revision,
        terms_db=terms,
        knowledge_db=knowledge if has_knowledge else None,
        source_game_version=game_version if isinstance(game_version, str) else None,
        pinned_commit=pinned_commit if isinstance(pinned_commit, str) and pinned_commit else None,
    )


def _coerce_mirror_prefix(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("dictionary mirror prefix must be an HTTPS URL string")
    if not value.strip():
        return None
    normalized = normalize_mirror_prefix(value)
    if normalized is None:
        raise ValueError(f"invalid dictionary mirror prefix: {value!r}")
    return normalized
