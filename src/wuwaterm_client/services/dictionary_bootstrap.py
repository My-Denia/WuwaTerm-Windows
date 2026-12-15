"""Versioned local dictionary storage for direct mode.

The shared Core engine is the only thing that reads or writes dictionary
content: this service owns *where the files live and which revision is
active*, and delegates every build step to Core's own entry points
(``wuwaterm.data_source.fetch_pinned_source_http``,
``wuwaterm.builder.build_database_atomic`` and
``wuwaterm.knowledge_builder.build_knowledge_database_atomic``).

Layout under ``%APPDATA%/WuwaTerm/data`` (never inside the frozen
``_internal`` directory, and never the workbench's own glossary or
translation-memory files)::

    data/
      active.json                 # which revision the client should use
      revisions/<source-commit>/
        source/                   # pinned WutheringData TextMaps (35 files)
        terms.db
        knowledge.db

``active.json`` is the only mutable pointer, and it is replaced per FILE
(``mkstemp`` + flush/fsync + ``os.replace``) rather than by renaming a
directory. That is deliberate: on Windows a directory rename fails with
``WinError 32`` whenever any process still holds a handle inside it, and the
terms database is open whenever the client is translating. A file replace
has no such conflict, so a revision switch never depends on closing every
reader first.

Nothing here is exposed to the public: the data directory holds the owner's
derived dictionary only, and no API key ever reaches it.
"""

from __future__ import annotations

import asyncio
import contextlib
import filecmp
import inspect
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Collection, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from ..config import app_data_dir, normalize_mirror_prefix

# -- State names -----------------------------------------------------------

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
SOURCE_DIR_NAME = "source"
SOURCE_MARKER_NAME = ".wuwaterm-source.json"
ACTIVE_FILE_NAME = "active.json"
TERMS_DB_NAME = "terms.db"
KNOWLEDGE_DB_NAME = "knowledge.db"
ACTIVE_FORMAT_VERSION = 1

# One recent leftover directory beyond the active revision and whichever
# readable/protected revisions must survive: enough to roll back a bad build,
# small enough that stale builds cannot pile up.
KEEP_INACTIVE_REVISIONS = 1

# Distinguishes "use the service's confirmed default mirror prefix" from an
# explicit per-update override of ``None`` (no mirror).
_UNSET: Any = object()

# On Windows, replacing ``active.json`` can raise ``PermissionError``
# (WinError 5) while another reader or a scanner holds the file open for an
# instant. Five attempts with a short doubling backoff stay well under a
# quarter second and never turn a persistent failure into a silent one.
_ACTIVE_REPLACE_ATTEMPTS = 5
_ACTIVE_REPLACE_BACKOFF_SECONDS = 0.01


class DictionaryBootstrapError(RuntimeError):
    """A dictionary update or import failed in a way the caller can report."""


class DictionaryImportError(DictionaryBootstrapError):
    """A file offered as a dictionary is not one this client can use."""


class _UpdateCancelled(Exception):
    """Internal signal raised at cancellation checkpoints inside a worker thread."""


class _CancellableStream(httpx.SyncByteStream):
    """Wrap an HTTP response stream so each chunk checks ``cancel_event``."""

    def __init__(self, inner: httpx.SyncByteStream, cancel_event: threading.Event) -> None:
        self._inner = inner
        self._cancel_event = cancel_event

    def __iter__(self) -> Iterator[bytes]:
        if self._cancel_event.is_set():
            raise _UpdateCancelled
        iterator = iter(self._inner)
        while True:
            if self._cancel_event.is_set():
                raise _UpdateCancelled
            try:
                chunk = next(iterator)
            except StopIteration:
                return
            if self._cancel_event.is_set():
                raise _UpdateCancelled
            yield chunk

    def close(self) -> None:
        self._inner.close()


class _CancellableTransport(httpx.BaseTransport):
    """Wrap an httpx transport (or env-proxy router) to abort requests and streams on cancel."""

    def __init__(
        self,
        inner: httpx.BaseTransport,
        cancel_event: threading.Event,
        *,
        mounts: dict[Any, httpx.BaseTransport | None] | None = None,
    ) -> None:
        self._inner = inner
        self._mounts = dict(mounts) if mounts else {}
        self._cancel_event = cancel_event
        self._closed = False

    @classmethod
    def from_env(cls, cancel_event: threading.Event) -> _CancellableTransport:
        """Build a cancellable transport preserving httpx's ``trust_env=True`` proxy routing."""
        probe = httpx.Client(
            trust_env=True,
            follow_redirects=False,
            limits=httpx.Limits(max_connections=4, max_keepalive_connections=4),
        )
        return cls(probe._transport, cancel_event, mounts=probe._mounts)

    def _transport_for_url(self, url: httpx.URL) -> httpx.BaseTransport:
        for pattern, transport in self._mounts.items():
            if pattern.matches(url):
                return self._inner if transport is None else transport
        return self._inner

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if self._cancel_event.is_set():
            raise _UpdateCancelled
        target = self._transport_for_url(request.url)
        response = target.handle_request(request)
        if self._cancel_event.is_set():
            response.close()
            raise _UpdateCancelled
        return httpx.Response(
            status_code=response.status_code,
            headers=response.headers,
            stream=_CancellableStream(response.stream, self._cancel_event),
            extensions=response.extensions,
        )

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._inner.close()
        for transport in self._mounts.values():
            if transport is not None:
                transport.close()


@dataclass
class _ActiveUpdate:
    """State for one generation of a background dictionary update."""

    task: asyncio.Task[DictionarySnapshot]
    cancel_event: threading.Event
    waiters: int = 0
    cancelled: bool = False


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


class DictionaryBootstrapService:
    """Own the active dictionary revision and (re)build it from Core.

    All disk work runs off the caller's thread. ``update`` and
    ``import_terms_db`` are the only writers; ``snapshot`` is a cheap read
    the UI may call on every refresh. The progress callback runs on the
    worker thread, so a Qt caller must marshal it to its own thread.
    """

    def __init__(
        self,
        *,
        data_dir: Path | None = None,
        profile_name: str | None = None,
        on_progress: ProgressCallback | None = None,
        source_fetcher: Callable[[Path], Any] | None = None,
        terms_builder: Callable[..., int] | None = None,
        knowledge_builder: Callable[..., Any] | None = None,
        http_transport: httpx.BaseTransport | None = None,
        base_url_prefix: str | None = None,
        protected_revisions: Collection[str] = (),
        protected_revisions_provider: Callable[[], Collection[str]] | None = None,
    ) -> None:
        self._data_dir = Path(data_dir) if data_dir is not None else _default_data_dir()
        self._profile_name = profile_name
        self._on_progress = on_progress
        self._progress_listeners: list[ProgressCallback] = []
        # Download-progress throttling state (see _download_progress).
        self._last_download_key: tuple[int, int] | None = None
        self._last_download_message = ""
        self._last_download_at = 0.0
        self._source_fetcher = source_fetcher
        self._terms_builder = terms_builder
        self._knowledge_builder = knowledge_builder
        self._http_transport = http_transport
        self._base_url_prefix = _coerce_mirror_prefix(base_url_prefix)
        if isinstance(protected_revisions, (str, bytes)):
            raise ValueError("protected_revisions must be a collection of revision names")
        self._configured_protected_revisions = tuple(protected_revisions)
        self._protected_revisions_provider = protected_revisions_provider
        self._lock = threading.Lock()
        # Short critical section serializing update cancellation acceptance and
        # the final ``os.replace`` of ``active.json`` (temp-file write and
        # ``os.fsync`` stay outside this lock).
        self._cancel_lock = threading.Lock()
        # One writer at a time: an update and an import both create revision
        # directories and republish the pointer, and they may run in two
        # different worker threads.
        self._write_lock = threading.Lock()
        self._active_update: _ActiveUpdate | None = None
        self._snapshot = self._read_active()

    # -- Paths -------------------------------------------------------------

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
    def active_path(self) -> Path:
        return self._data_dir / ACTIVE_FILE_NAME

    @property
    def revisions_dir(self) -> Path:
        return self._data_dir / REVISIONS_DIR_NAME

    def terms_db_path(self, revision: str) -> Path:
        return self.revisions_dir / revision / TERMS_DB_NAME

    def knowledge_db_path(self, revision: str) -> Path:
        return self.revisions_dir / revision / KNOWLEDGE_DB_NAME

    def source_dir(self, revision: str) -> Path:
        return self.revisions_dir / revision / SOURCE_DIR_NAME

    # -- Reading state -----------------------------------------------------

    @property
    def _task(self) -> asyncio.Task[DictionarySnapshot] | None:
        active = self._active_update
        return active.task if active is not None else None

    def snapshot(self) -> DictionarySnapshot:
        with self._lock:
            return self._snapshot

    def is_updating(self) -> bool:
        with self._cancel_lock:
            active = self._active_update
            return (
                active is not None
                and not active.task.done()
                and not active.cancelled
            )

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
            callbacks: list[ProgressCallback] = []
            if self._on_progress is not None:
                callbacks.append(self._on_progress)
            callbacks.extend(self._progress_listeners)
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

    def _read_active(self) -> DictionarySnapshot:
        return read_active_snapshot(self._data_dir)

    # -- Publication -------------------------------------------------------

    def _publish(
        self,
        revision: str,
        *,
        terms: bool,
        knowledge: bool,
        source_game_version: str | None,
        pinned_commit: str | None = None,
        cancel_event: threading.Event | None = None,
    ) -> DictionarySnapshot:
        """Atomically replace ``active.json`` with the named revision."""
        if cancel_event is not None:
            self._check_cancelled(cancel_event)
        self._data_dir.mkdir(parents=True, exist_ok=True)
        effective_knowledge = bool(terms and knowledge)
        payload: dict[str, Any] = {
            "format": ACTIVE_FORMAT_VERSION,
            "revision": revision,
            "terms": bool(terms),
            "knowledge": effective_knowledge,
            "source_game_version": source_game_version,
        }
        if pinned_commit:
            payload["pinned_commit"] = pinned_commit
        descriptor, temporary = tempfile.mkstemp(
            prefix=f".{ACTIVE_FILE_NAME}.", dir=self._data_dir
        )
        try:
            try:
                handle = os.fdopen(descriptor, "w", encoding="utf-8")
            except BaseException:
                os.close(descriptor)
                raise
            with handle:
                json.dump(payload, handle, indent=2, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            self._replace_active(temporary, cancel_event)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temporary)
            raise
        if not terms:
            state = STATE_UNREADY
        elif effective_knowledge:
            state = STATE_READY
        else:
            state = STATE_READY_TERMS_ONLY
        snapshot = DictionarySnapshot(
            state=state,
            revision=revision if terms else None,
            terms_db=self.terms_db_path(revision) if terms else None,
            knowledge_db=self.knowledge_db_path(revision) if effective_knowledge else None,
            source_game_version=source_game_version if terms else None,
            pinned_commit=pinned_commit if terms else None,
        )
        self._store_snapshot(snapshot)
        return snapshot

    def _replace_active(
        self, temporary: str, cancel_event: threading.Event | None = None
    ) -> None:
        """Replace ``active.json``, retrying only a transient sharing error.

        ``os.replace`` is still the atomic primitive: the retry repeats the
        same replace of the same fully written temporary file, so a reader
        sees either the old pointer or the new one, never a partial file.
        ``PermissionError`` is the NTFS sharing violation; every other error,
        and the last attempt's ``PermissionError``, propagates unchanged.

        The cancel lock is held for one attempt only: the backoff between
        attempts runs unlocked, so ``cancel_update()`` is never blocked by a
        retry, and the next attempt re-checks cancellation before replacing.
        """
        delay = _ACTIVE_REPLACE_BACKOFF_SECONDS
        for attempt in range(_ACTIVE_REPLACE_ATTEMPTS):
            with self._cancel_lock:
                if cancel_event is not None and cancel_event.is_set():
                    raise _UpdateCancelled
                try:
                    os.replace(temporary, self.active_path)
                    return
                except PermissionError:
                    if attempt == _ACTIVE_REPLACE_ATTEMPTS - 1:
                        raise
            time.sleep(delay)
            delay *= 2

    # -- Core delegation ---------------------------------------------------

    def _pinned_source_revision(self) -> str:
        """The WutheringData commit Core pins for the configured profile."""
        from wuwaterm.constants import get_source_profile

        return str(get_source_profile(self._profile_name).pinned_commit)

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

    def _fetch_source(
        self,
        destination: Path,
        *,
        cancel_event: threading.Event | None = None,
        base_url_prefix: str | None = _UNSET,
    ) -> Any:
        prefix = (
            self.base_url_prefix
            if base_url_prefix is _UNSET
            else _coerce_mirror_prefix(base_url_prefix)
        )
        if self._source_fetcher is not None:
            fetcher_kwargs: dict[str, Any] = {}
            if cancel_event is not None and _accepts_kwarg(self._source_fetcher, "cancel_event"):
                fetcher_kwargs["cancel_event"] = cancel_event
            if _accepts_kwarg(self._source_fetcher, "base_url_prefix"):
                fetcher_kwargs["base_url_prefix"] = prefix
            if _accepts_kwarg(self._source_fetcher, "on_progress"):
                fetcher_kwargs["on_progress"] = self._download_progress
            return self._source_fetcher(destination, **fetcher_kwargs)
        from wuwaterm.data_source import fetch_pinned_source_http

        owned_transport: _CancellableTransport | None = None
        if self._http_transport is not None:
            transport: httpx.BaseTransport | None = (
                _CancellableTransport(self._http_transport, cancel_event)
                if cancel_event is not None
                else self._http_transport
            )
        elif cancel_event is not None:
            owned_transport = _CancellableTransport.from_env(cancel_event)
            transport = owned_transport
        else:
            transport = None
        try:
            fetch_kwargs: dict[str, Any] = {
                "profile_name": self._profile_name,
                "transport": transport,
            }
            if prefix is not None:
                fetch_kwargs["base_url_prefix"] = prefix
            if _accepts_kwarg(fetch_pinned_source_http, "on_progress"):
                fetch_kwargs["on_progress"] = self._download_progress
            return fetch_pinned_source_http(destination, **fetch_kwargs)
        finally:
            if owned_transport is not None:
                owned_transport.close()

    def _build_terms(
        self,
        source_dir: Path,
        terms_db: Path,
        revision: str,
        *,
        cancel_event: threading.Event | None = None,
    ) -> int:
        builder = self._terms_builder
        if builder is None:
            from wuwaterm.builder import build_database_atomic

            builder = build_database_atomic
        kwargs: dict[str, Any] = {
            "profile_name": self._profile_name,
            "source_commit": revision,
        }
        if cancel_event is not None and _accepts_kwarg(builder, "cancel_event"):
            kwargs["cancel_event"] = cancel_event
        return int(builder(source_dir, terms_db, **kwargs))

    def _build_knowledge(
        self,
        source_dir: Path,
        knowledge_db: Path,
        terms_db: Path,
        *,
        cancel_event: threading.Event | None = None,
    ) -> Any:
        builder = self._knowledge_builder
        if builder is None:
            from wuwaterm.knowledge_builder import build_knowledge_database_atomic

            builder = build_knowledge_database_atomic
        kwargs: dict[str, Any] = {
            "terms_db_path": terms_db,
            "profile_name": self._profile_name,
        }
        if cancel_event is not None and _accepts_kwarg(builder, "cancel_event"):
            kwargs["cancel_event"] = cancel_event
        return builder(source_dir, knowledge_db, **kwargs)

    # -- Update ------------------------------------------------------------

    def cancel_update(self) -> bool:
        """Signal the active background dictionary update to stop cleanly.

        Returns ``True`` if a live update was in flight and received the signal.
        """
        with self._cancel_lock:
            active = self._active_update
            if active is None or active.task.done():
                return False
            active.cancelled = True
            active.cancel_event.set()
            return True

    async def update(
        self,
        *,
        force: bool = False,
        base_url_prefix: str | None = _UNSET,
    ) -> DictionarySnapshot:
        """Fetch, build and publish the pinned revision.

        ``base_url_prefix`` scopes a mirror override to this single update
        generation without mutating the service's confirmed default; omitting
        it uses ``self.base_url_prefix``.

        One non-cancelled update runs at a time; concurrent callers join the
        same generation and share its waiter count. If the last active caller
        cancels, that generation's cancellation event is signalled without
        affecting other generations; a retry never joins an already-cancelled
        generation and waits for the cancelled worker to unwind before starting
        a fresh generation.

        Cancellation boundary:
        - Network download (``fetch_pinned_source_http``): aborted in real time
          at every HTTP request and streamed response chunk.
        - Local SQLite builds (``build_database_atomic`` /
          ``build_knowledge_database_atomic``): checked immediately before and
          after each build stage and before publishing ``active.json``, so a
          cancelled update never publishes or overwrites ``active.json``.
        """
        resolved_prefix = (
            self.base_url_prefix
            if base_url_prefix is _UNSET
            else _coerce_mirror_prefix(base_url_prefix)
        )
        while True:
            wait_for: asyncio.Task[DictionarySnapshot] | None = None
            with self._cancel_lock:
                current = self._active_update
                if current is not None and not current.task.done() and current.cancelled:
                    wait_for = current.task
                elif current is None or current.task.done():
                    cancel_event = threading.Event()
                    task = asyncio.ensure_future(
                        asyncio.to_thread(
                            self._update_blocking, force, cancel_event, resolved_prefix
                        )
                    )
                    active = _ActiveUpdate(task=task, cancel_event=cancel_event, waiters=1)
                    self._active_update = active
                else:
                    active = current
                    active.waiters += 1
            if wait_for is not None:
                # A previous generation was cancelled and is still unwinding its
                # worker thread / write lock. Never join a cancelled generation;
                # wait for it to finish cleanly, then start a fresh generation.
                try:
                    await asyncio.shield(wait_for)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass
                continue
            break

        caller_cancelled = False
        try:
            return await asyncio.shield(active.task)
        except asyncio.CancelledError:
            caller_cancelled = True
            raise
        finally:
            with self._cancel_lock:
                active.waiters = max(0, active.waiters - 1)
                if caller_cancelled and active.waiters == 0 and not active.task.done():
                    active.cancelled = True
                    active.cancel_event.set()
                if self._active_update is active and active.task.done():
                    self._active_update = None

    @staticmethod
    def _check_cancelled(cancel_event: threading.Event) -> None:
        if cancel_event.is_set():
            raise _UpdateCancelled

    def _update_blocking(
        self,
        force: bool,
        cancel_event: threading.Event,
        base_url_prefix: str | None = _UNSET,
    ) -> DictionarySnapshot:
        with self._write_lock:
            return self._update_locked(force, cancel_event, base_url_prefix)

    def _update_locked(
        self,
        force: bool,
        cancel_event: threading.Event,
        base_url_prefix: str | None = _UNSET,
    ) -> DictionarySnapshot:
        try:
            self._check_cancelled(cancel_event)
            pinned = self._pinned_source_revision()
        except _UpdateCancelled:
            return self._cancel_active()
        except Exception as exc:  # noqa: BLE001 - reported, never raised into the UI
            return self._fail(f"cannot resolve the pinned dictionary source: {exc}")

        active = self._read_active()
        # A forced rebuild writes a NEW revision directory. Replacing the
        # files of the revision a running client has open is what fails with
        # WinError 32 on Windows, and there is no reason to risk it. A later
        # normal update for the same pinned commit stays on that active
        # revision instead of reverting to an older predecessor directory.
        if force:
            revision = _unique_revision(pinned)
        elif active.terms_ready and _revision_matches_pinned(active, pinned):
            assert active.revision is not None
            revision = active.revision
        else:
            revision = pinned
        terms_db = self.terms_db_path(revision)
        knowledge_db = self.knowledge_db_path(revision)
        source_dir = self.source_dir(revision)
        game_version = active.source_game_version if active.revision == revision else None

        try:
            self._check_cancelled(cancel_event)
            if not force and terms_db.is_file() and not self._terms_db_is_current(terms_db):
                # A Core upgrade can keep the same upstream commit while the
                # dictionary schema moves. ADR 0027 is the case that matters:
                # schema 3 adds the Japanese/Korean side table and
                # deliberately leaves ``terms_db_revision`` unchanged, so the
                # knowledge identity check below cannot see the drift and
                # would keep serving a dictionary without localized surfaces.
                # The 33 -> 35 source manifest has the same shape. Rebuild in
                # a candidate revision; never overwrite the files a running
                # client has open (WinError 32 on Windows).
                return self._rebuild_drifted_terms(
                    active=active,
                    pinned=pinned,
                    terms_db=terms_db,
                    source_dir=source_dir,
                    game_version=game_version,
                    cancel_event=cancel_event,
                    base_url_prefix=base_url_prefix,
                )
            if not force and terms_db.is_file() and knowledge_db.is_file():
                # Cache hit requires identity, not just presence: a client
                # upgrade can keep the same upstream commit while the
                # embedded Core's KB schema/builder/feature fingerprint
                # moves on, leaving the cached knowledge.db stale.
                expected_terms_revision = self._terms_db_revision(terms_db)
                if expected_terms_revision is not None and self._validate_knowledge_db(
                    knowledge_db, expected_terms_revision=expected_terms_revision
                ):
                    if (
                        active.revision != revision
                        or active.terms_db != terms_db
                        or active.knowledge_db != knowledge_db
                    ):
                        return self._publish(
                            revision,
                            terms=True,
                            knowledge=True,
                            source_game_version=game_version
                            or self._terms_game_version(terms_db),
                            pinned_commit=pinned,
                            cancel_event=cancel_event,
                        )
                    return self.snapshot()
                return self._rebuild_drifted_knowledge(
                    active=active,
                    pinned=pinned,
                    terms_db=terms_db,
                    source_dir=source_dir,
                    game_version=game_version,
                    expected_terms_revision=expected_terms_revision,
                    cancel_event=cancel_event,
                    base_url_prefix=base_url_prefix,
                )

            if not force and terms_db.is_file():
                # Terms are usable and only the companion database is
                # missing: finish that stage instead of rebuilding terms.
                game_version = game_version or self._terms_game_version(terms_db)
                if (
                    active.revision != revision
                    or active.terms_db != terms_db
                    or active.knowledge_db is not None
                ):
                    self._publish(
                        revision,
                        terms=True,
                        knowledge=False,
                        source_game_version=game_version,
                        pinned_commit=pinned,
                        cancel_event=cancel_event,
                    )
                self._check_cancelled(cancel_event)
                game_version = self._ensure_source(
                    source_dir,
                    revision=revision,
                    terms_db=terms_db,
                    knowledge_db=None,
                    game_version=game_version,
                    pinned_commit=pinned,
                    cancel_event=cancel_event,
                    base_url_prefix=base_url_prefix,
                )
                self._check_cancelled(cancel_event)
                self._report(
                    STATE_BUILDING_KNOWLEDGE,
                    message="building knowledge database",
                    revision=revision,
                    terms_db=terms_db,
                    source_game_version=game_version,
                    pinned_commit=pinned,
                )
                self._build_knowledge(
                    source_dir, knowledge_db, terms_db, cancel_event=cancel_event
                )
                self._check_cancelled(cancel_event)
                published = self._publish(
                    revision,
                    terms=True,
                    knowledge=True,
                    source_game_version=game_version,
                    pinned_commit=pinned,
                    cancel_event=cancel_event,
                )
                self._emit_progress(
                    BootstrapProgress(state=STATE_READY, message="dictionary ready", fraction=1.0)
                )
                self._cleanup(published.revision)
                return published

            game_version = self._ensure_source(
                source_dir,
                revision=revision,
                terms_db=active.terms_db,
                knowledge_db=active.knowledge_db,
                game_version=game_version,
                pinned_commit=pinned,
                cancel_event=cancel_event,
                base_url_prefix=base_url_prefix,
            )
            self._check_cancelled(cancel_event)

            self._report(
                STATE_BUILDING_TERMS,
                message="building term dictionary",
                revision=revision,
                terms_db=active.terms_db,
                knowledge_db=active.knowledge_db,
                source_game_version=game_version,
                pinned_commit=pinned,
            )
            # The build provenance is the pinned source commit, not the
            # directory name a forced rebuild may have added a suffix to.
            self._build_terms(source_dir, terms_db, pinned, cancel_event=cancel_event)
            self._check_cancelled(cancel_event)
            self._publish(
                revision,
                terms=True,
                knowledge=False,
                source_game_version=game_version,
                pinned_commit=pinned,
                cancel_event=cancel_event,
            )
            self._emit_progress(
                BootstrapProgress(
                    state=STATE_READY_TERMS_ONLY,
                    message="term dictionary ready",
                )
            )
            self._check_cancelled(cancel_event)

            self._report(
                STATE_BUILDING_KNOWLEDGE,
                message="building knowledge database",
                revision=revision,
                terms_db=terms_db,
                source_game_version=game_version,
                pinned_commit=pinned,
            )
            self._build_knowledge(
                source_dir, knowledge_db, terms_db, cancel_event=cancel_event
            )
            self._check_cancelled(cancel_event)
            published = self._publish(
                revision,
                terms=True,
                knowledge=True,
                source_game_version=game_version,
                pinned_commit=pinned,
                cancel_event=cancel_event,
            )
            self._emit_progress(
                BootstrapProgress(state=STATE_READY, message="dictionary ready", fraction=1.0)
            )
        except _UpdateCancelled:
            return self._cancel_active()
        except Exception as exc:  # noqa: BLE001 - a failed build is a reported state
            return self._fail(_describe(exc))
        self._cleanup(published.revision)
        return published

    def _source_is_complete(self, source_dir: Path) -> bool:
        """Whether the pinned source on disk is the whole Core manifest.

        A marker alone is not enough. The Arikatsu manifest grew from 33 to
        35 files (ADR 0027 added the Japanese and Korean MultiText), and a
        source fetched before that still carries a perfectly valid marker
        with two files missing - a build from it would silently produce a
        dictionary with no localized surfaces.

        The HTTP marker records the files it fetched, so comparing that set
        with Core's manifest is cheap. A marker without a file map is not an
        HTTP manifest (a test fixture or a hand-made directory) and is left
        to Core's own provenance gate at build time; a marker that cannot be
        read or parsed proves nothing and is refetched. Hashing every file
        here would mean re-reading four ~220 MiB MultiText files on every
        update.
        """
        marker = source_dir / SOURCE_MARKER_NAME
        if not marker.is_file():
            return False
        from wuwaterm.constants import (
            ARIKATSU_REQUIRED_SOURCE_FILES,
            get_source_profile,
        )

        if get_source_profile(self._profile_name).layout != "arikatsu_textmaps":
            return True
        try:
            raw = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            # A marker that cannot be read or parsed cannot prove the source is
            # complete; refetch instead of trusting it.
            return False
        files = raw.get("files") if isinstance(raw, dict) else None
        if not isinstance(files, dict) or not files:
            return True
        required = ARIKATSU_REQUIRED_SOURCE_FILES
        if any(relative not in files for relative in required):
            return False
        return all(
            (source_dir / relative).is_file()
            and not (source_dir / relative).is_symlink()
            for relative in required
        )

    def _existing_pinned_source_dir(self, pinned: str, preferred: Path) -> Path:
        """A retained source directory for ``pinned``, if one is on disk.

        Drift candidates are published without a source copy, so a second
        drift would otherwise download the same pinned TextMaps again.
        Prefers ``preferred``, then the exact pinned revision, then any
        ``<pinned>-r*`` rebuild revision still retained. A directory only
        counts when it holds the complete manifest: reusing a 33-file source
        for a schema-3 build would rebuild the same unlocalized dictionary
        forever.
        """
        if self._source_is_complete(preferred):
            return preferred
        exact = self.source_dir(pinned)
        if self._source_is_complete(exact):
            return exact
        try:
            entries = sorted(self.revisions_dir.iterdir())
        except OSError:
            return preferred
        for entry in entries:
            if entry.is_dir() and entry.name.startswith(f"{pinned}-r"):
                candidate = entry / SOURCE_DIR_NAME
                if self._source_is_complete(candidate):
                    return candidate
        return preferred

    def _rebuild_drifted_knowledge(
        self,
        *,
        active: DictionarySnapshot,
        pinned: str,
        terms_db: Path,
        source_dir: Path,
        game_version: str | None,
        expected_terms_revision: str | None,
        cancel_event: threading.Event,
        base_url_prefix: str | None = _UNSET,
    ) -> DictionarySnapshot:
        """Rebuild a drifted ``knowledge.db`` beside the active revision.

        The replacement is built in a candidate revision directory (with a
        copy of the unchanged ``terms.db``) from the existing pinned
        source, and ``active.json`` switches only after the rebuilt file
        passes the same embedded-Core identity check that detected the
        drift. Any failure -- offline, cancelled, or a build error --
        removes the candidate and leaves the active pointer and the old
        revision's files untouched, so the previous dictionary stays
        usable; the caller reports the failure via ``_fail``.

        Progress snapshots keep describing the *active* revision (or stay
        empty when there is none) for the whole rebuild: the candidate
        paths are unverified until ``_publish`` succeeds, and exposing
        them early would make runtime consumers switch to a revision
        that a failure then has to roll back.
        """
        if expected_terms_revision is None:
            raise DictionaryBootstrapError(
                "cannot verify the existing dictionary against the embedded Core"
            )
        candidate_revision = _unique_revision(pinned)
        candidate_terms = self.terms_db_path(candidate_revision)
        candidate_knowledge = self.knowledge_db_path(candidate_revision)
        candidate_game_version = game_version or self._terms_game_version(terms_db)
        build_source_dir = self._existing_pinned_source_dir(pinned, source_dir)
        try:
            candidate_terms.parent.mkdir(parents=True, exist_ok=True)
            _copy_readonly_atomic(terms_db, candidate_terms, prefix=f".{TERMS_DB_NAME}.")
            self._check_cancelled(cancel_event)
            fetched_game_version = self._ensure_source(
                build_source_dir,
                revision=active.revision,
                terms_db=active.terms_db,
                knowledge_db=active.knowledge_db,
                game_version=active.source_game_version,
                pinned_commit=active.pinned_commit,
                cancel_event=cancel_event,
                base_url_prefix=base_url_prefix,
            )
            self._check_cancelled(cancel_event)
            self._report(
                STATE_BUILDING_KNOWLEDGE,
                message="building knowledge database",
                revision=active.revision,
                terms_db=active.terms_db,
                knowledge_db=active.knowledge_db,
                source_game_version=active.source_game_version,
                pinned_commit=active.pinned_commit,
            )
            self._build_knowledge(
                build_source_dir, candidate_knowledge, candidate_terms, cancel_event=cancel_event
            )
            self._check_cancelled(cancel_event)
            if not self._validate_knowledge_db(
                candidate_knowledge, expected_terms_revision=expected_terms_revision
            ):
                raise DictionaryBootstrapError(
                    "the rebuilt knowledge database does not match the embedded Core"
                )
            published = self._publish(
                candidate_revision,
                terms=True,
                knowledge=True,
                source_game_version=candidate_game_version
                or fetched_game_version
                or self._terms_game_version(candidate_terms),
                pinned_commit=pinned,
                cancel_event=cancel_event,
            )
        except BaseException:
            with contextlib.suppress(OSError):
                shutil.rmtree(candidate_terms.parent, ignore_errors=True)
            raise
        self._emit_progress(
            BootstrapProgress(state=STATE_READY, message="dictionary ready", fraction=1.0)
        )
        self._cleanup(published.revision)
        return published

    def _rebuild_drifted_terms(
        self,
        *,
        active: DictionarySnapshot,
        pinned: str,
        terms_db: Path,
        source_dir: Path,
        game_version: str | None,
        cancel_event: threading.Event,
        base_url_prefix: str | None = _UNSET,
    ) -> DictionarySnapshot:
        """Rebuild a stale ``terms.db`` (and its companion) beside the active revision.

        ADR 0027's schema 2 -> 3 upgrade deliberately leaves
        ``terms_db_revision`` unchanged, so nothing downstream of the term rows
        can notice it - the only visible difference is the Japanese/Korean side
        table. The source manifest's 33 -> 35 growth is invisible for the same
        reason: the old marker is still valid.

        Mirrors :meth:`_rebuild_drifted_knowledge`. The replacement is built in
        a fresh ``<pinned>-r*`` candidate from a COMPLETE pinned source, the
        rebuilt terms must pass the same schema check that detected the drift,
        and the companion knowledge database must validate against the rebuilt
        terms. ``active.json`` switches only after all of that; any failure
        (offline, cancelled, build error) removes the candidate and leaves the
        active pointer and its files untouched.

        Progress snapshots keep describing the *active* revision for the whole
        rebuild: the candidate paths are unverified until ``_publish``
        succeeds, and exposing them early would make runtime consumers switch
        to a revision a failure then has to roll back.
        """
        candidate_revision = _unique_revision(pinned)
        candidate_terms = self.terms_db_path(candidate_revision)
        candidate_knowledge = self.knowledge_db_path(candidate_revision)
        candidate_game_version = game_version or self._terms_game_version(terms_db)
        build_source_dir = self._existing_pinned_source_dir(pinned, source_dir)
        try:
            candidate_terms.parent.mkdir(parents=True, exist_ok=True)
            fetched_game_version = self._ensure_source(
                build_source_dir,
                revision=active.revision,
                terms_db=active.terms_db,
                knowledge_db=active.knowledge_db,
                game_version=active.source_game_version,
                pinned_commit=active.pinned_commit,
                cancel_event=cancel_event,
                base_url_prefix=base_url_prefix,
            )
            self._check_cancelled(cancel_event)
            self._report(
                STATE_BUILDING_TERMS,
                message="building term dictionary",
                revision=active.revision,
                terms_db=active.terms_db,
                knowledge_db=active.knowledge_db,
                source_game_version=active.source_game_version,
                pinned_commit=active.pinned_commit,
            )
            self._build_terms(
                build_source_dir, candidate_terms, pinned, cancel_event=cancel_event
            )
            self._check_cancelled(cancel_event)
            if not self._terms_db_is_current(candidate_terms):
                raise DictionaryBootstrapError(
                    "the rebuilt term dictionary does not match the embedded Core"
                )
            expected_terms_revision = self._terms_db_revision(candidate_terms)
            if expected_terms_revision is None:
                raise DictionaryBootstrapError(
                    "cannot verify the rebuilt dictionary against the embedded Core"
                )
            self._report(
                STATE_BUILDING_KNOWLEDGE,
                message="building knowledge database",
                revision=active.revision,
                terms_db=active.terms_db,
                knowledge_db=active.knowledge_db,
                source_game_version=active.source_game_version,
                pinned_commit=active.pinned_commit,
            )
            self._build_knowledge(
                build_source_dir,
                candidate_knowledge,
                candidate_terms,
                cancel_event=cancel_event,
            )
            self._check_cancelled(cancel_event)
            if not self._validate_knowledge_db(
                candidate_knowledge, expected_terms_revision=expected_terms_revision
            ):
                raise DictionaryBootstrapError(
                    "the rebuilt knowledge database does not match the embedded Core"
                )
            published = self._publish(
                candidate_revision,
                terms=True,
                knowledge=True,
                source_game_version=candidate_game_version
                or fetched_game_version
                or self._terms_game_version(candidate_terms),
                pinned_commit=pinned,
                cancel_event=cancel_event,
            )
        except BaseException:
            with contextlib.suppress(OSError):
                shutil.rmtree(candidate_terms.parent, ignore_errors=True)
            raise
        self._emit_progress(
            BootstrapProgress(state=STATE_READY, message="dictionary ready", fraction=1.0)
        )
        self._cleanup(published.revision)
        return published

    def _terms_db_is_current(self, terms_db: Path) -> bool:
        """Whether the embedded Core can serve ``terms_db`` as its own build.

        Two independent statements, both required:

        * ``metadata.schema_version`` equals Core's ``SCHEMA_VERSION``. A
          schema-2 file has no ``term_localizations`` table at all.
        * when the pinned source carries Japanese/Korean MultiText, that table
          is readable and non-empty. A schema-3 build of the old 33-file
          source has the table and no rows, which is exactly the state that
          would make the capability silently absent.

        An unreadable or unverifiable file is drift, not a hard failure: the
        caller rebuilds in a candidate revision and keeps the active one on
        any failure.
        """
        try:
            from wuwaterm.constants import get_source_profile
            from wuwaterm.db import SCHEMA_VERSION
            from wuwaterm.lookup import TermService

            service = TermService(terms_db)
            try:
                schema_version = service.metadata().get("schema_version")
                localized = bool(service.localized_terms_available())
            finally:
                service.close()
        except Exception:  # noqa: BLE001 - unverifiable is drift
            return False
        if schema_version != SCHEMA_VERSION:
            return False
        if (
            get_source_profile(self._profile_name).layout == "arikatsu_textmaps"
            and not localized
        ):
            return False
        return True

    def _ensure_source(
        self,
        source_dir: Path,
        *,
        revision: str,
        terms_db: Path | None,
        knowledge_db: Path | None,
        game_version: str | None,
        pinned_commit: str | None = None,
        cancel_event: threading.Event | None = None,
        base_url_prefix: str | None = _UNSET,
    ) -> str | None:
        """Fetch the pinned TextMaps when they are not on disk yet."""
        if cancel_event is not None:
            self._check_cancelled(cancel_event)
        if self._source_is_complete(source_dir):
            return game_version
        self._report(
            STATE_DOWNLOADING,
            message="downloading pinned game data",
            revision=revision,
            terms_db=terms_db,
            knowledge_db=knowledge_db,
            source_game_version=game_version,
            pinned_commit=pinned_commit,
        )
        try:
            provenance = self._fetch_source(
                source_dir,
                cancel_event=cancel_event,
                base_url_prefix=base_url_prefix,
            )
        except _UpdateCancelled:
            raise
        except Exception:
            # Core's ``fetch_pinned_source_http`` wraps non-DataSourceError
            # transport exceptions in ``DataSourceError``; recognize an abort
            # caused by our cancel_event as cancellation rather than an error.
            if cancel_event is not None and cancel_event.is_set():
                raise _UpdateCancelled from None
            raise
        if cancel_event is not None:
            self._check_cancelled(cancel_event)
        raw_game = getattr(provenance, "game_version", None)
        if isinstance(raw_game, str) and raw_game:
            return raw_game
        return game_version

    def _cancel_active(self) -> DictionarySnapshot:
        """Restore the active revision snapshot after cancellation."""
        active = self._read_active()
        self._store_snapshot(active)
        self._emit_progress(
            BootstrapProgress(state=STATE_CANCELLED, message="dictionary update cancelled")
        )
        return active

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

    def _terms_game_version(self, terms_db: Path) -> str | None:
        """The game version recorded in an existing dictionary, or None."""
        from wuwaterm.lookup import TermService

        service = TermService(terms_db)
        try:
            value = service.metadata().get("source_game_version")
        except Exception:  # noqa: BLE001 - a missing value is not a failure
            return None
        finally:
            service.close()
        return value if isinstance(value, str) and value else None

    def _fail(self, message: str) -> DictionarySnapshot:
        """Report a failed attempt while keeping the active revision usable."""
        active = self._read_active()
        self._report(
            STATE_ERROR,
            message=message,
            revision=active.revision,
            terms_db=active.terms_db,
            knowledge_db=active.knowledge_db,
            source_game_version=active.source_game_version,
            error=message,
            pinned_commit=active.pinned_commit,
        )
        return self.snapshot()

    @staticmethod
    def _validate_terms_db(source: Path) -> Any:
        """Core reads the file as a dictionary, or this raises."""
        if not source.is_file():
            raise DictionaryImportError(f"not a file: {source.name}")
        from wuwaterm.application import dictionary_identity, probe_database
        from wuwaterm.lookup import TermService

        service = None
        try:
            service = TermService(source)
            if not probe_database(service):
                raise DictionaryImportError("the file is not a readable WuwaTerm dictionary")
            if service.term_count() <= 0:
                raise DictionaryImportError("the dictionary contains no terms")
            return dictionary_identity(service)
        except DictionaryImportError:
            raise
        except Exception as exc:
            raise DictionaryImportError(
                f"the file is not a readable WuwaTerm dictionary: {_describe(exc)}"
            ) from exc
        finally:
            if service is not None:
                service.close()

    @staticmethod
    def _terms_db_revision(terms_db: Path) -> str | None:
        """The embedded Core's revision hash for ``terms_db``, or ``None``.

        ``None`` means the file could not be verified (missing, unreadable,
        or not a dictionary this Core can hash); callers treat that as
        identity drift rather than a cache hit or a hard failure here.
        """
        try:
            from wuwaterm.knowledge_db import compute_terms_db_revision

            return compute_terms_db_revision(terms_db)
        except Exception:  # noqa: BLE001 - unverifiable is drift, decided by the caller
            return None

    @staticmethod
    def _validate_knowledge_db(source: Path, *, expected_terms_revision: str) -> bool:
        """Whether ``source`` is a ``knowledge.db`` built by this embedded Core.

        The one identity check for both the update cache and companion
        imports. ``source`` is treated as a standalone read-only artifact:
        a symlink or any unmerged transaction sidecar (``-wal``/``-shm``/
        ``-journal``) beside it is a mismatch, and the file is opened with
        ``immutable=1`` so SQLite never replays or creates sidecars here.
        Identity is a read-only pass over ``kb_metadata`` where
        ``kb_schema_version``, ``kb_builder_version`` and
        ``kb_feature_fingerprint`` must equal the embedded Core's current
        values (read from ``wuwaterm.knowledge_db`` -- never copied here)
        and ``terms_db_revision`` must match the corresponding ``terms.db``.
        The required logical tables must be present and
        ``PRAGMA quick_check`` must return exactly ``ok`` -- metadata
        alone cannot see internal page corruption. Missing keys (a
        database written by an older Core), mismatched values, missing
        tables, corruption, or any I/O error are all a mismatch.

        Never raises and never writes to ``source``.
        """
        if not expected_terms_revision or not source.is_file() or source.is_symlink():
            return False
        if any(
            source.with_name(source.name + suffix).exists()
            or source.with_name(source.name + suffix).is_symlink()
            for suffix in ("-wal", "-shm", "-journal")
        ):
            return False
        try:
            from wuwaterm.knowledge_db import (
                EXPECTED_KB_LOGICAL_TABLES,
                KB_BUILDER_VERSION,
                KB_SCHEMA_VERSION,
                compute_kb_feature_fingerprint,
            )

            expected = {
                "kb_schema_version": str(KB_SCHEMA_VERSION),
                "kb_builder_version": str(KB_BUILDER_VERSION),
                "kb_feature_fingerprint": compute_kb_feature_fingerprint(),
                "terms_db_revision": expected_terms_revision,
            }
        except Exception:  # noqa: BLE001 - without Core identity, nothing matches
            return False
        conn: sqlite3.Connection | None = None
        metadata: dict[str, str] = {}
        tables: set[str] = set()
        quick_check: list[str] = []
        try:
            conn = sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro&immutable=1", uri=True)
            metadata = {
                str(key): str(value)
                for key, value in conn.execute("SELECT key, value FROM kb_metadata")
            }
            tables = {
                str(row[0])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            quick_check = [
                str(row[0]).strip().lower() for row in conn.execute("PRAGMA quick_check")
            ]
        except Exception:  # noqa: BLE001 - corrupt or unreadable is a mismatch
            return False
        finally:
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()
        if not EXPECTED_KB_LOGICAL_TABLES.issubset(tables) or quick_check != ["ok"]:
            return False
        return all(metadata.get(key) == value for key, value in expected.items())

    # -- Import ------------------------------------------------------------

    async def import_terms_db(self, source: Path) -> DictionarySnapshot:
        """Adopt a local ``terms.db`` as a new revision, without editing it.

        The file is validated by Core's own reader, copied into a fresh
        revision directory and published; the user's file is opened read-only
        and never modified or moved. When a sibling ``knowledge.db`` in the
        same directory is intact and matches ``terms.db``'s revision, it is
        also copied read-only and activated alongside ``terms.db``; mismatched
        or unreadable companions are safely ignored without blocking import.
        """
        return await asyncio.to_thread(self._import_blocking, Path(source))

    def _import_blocking(self, source: Path) -> DictionarySnapshot:
        with self._write_lock:
            return self._import_locked(source)

    def _import_locked(self, source: Path) -> DictionarySnapshot:
        identity = self._validate_terms_db(source)
        # The term-row revision is the identity the companion knowledge database
        # is bound to, and ADR 0027 deliberately keeps it unchanged when the
        # schema gains Japanese/Korean surfaces. The DIRECTORY may therefore
        # have to move while the expected revision stays this one.
        identity_revision = identity.revision
        revision = identity_revision
        target_dir = self.revisions_dir / revision
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / TERMS_DB_NAME
        readable = target.is_file() and os.access(target, os.R_OK)
        if readable and not self._same_dictionary_content(source, target):
            # The previously imported dictionary has the same term rows but an
            # older schema (or no/other JA/KO surfaces). Reusing it would
            # publish the OLD file under the new import's name, and rewriting
            # it in place would hit WinError 32 on Windows while the running
            # client has it open. A fresh ``<revision>-r*`` directory gets the
            # new file, and ``active.json`` switches atomically afterwards.
            revision = _unique_revision(identity_revision)
            target_dir = self.revisions_dir / revision
            target_dir.mkdir(parents=True, exist_ok=True)
            target = target_dir / TERMS_DB_NAME
            readable = False
        if not readable:
            _copy_readonly_atomic(source, target, prefix=f".{TERMS_DB_NAME}.")

        knowledge = self.knowledge_db_path(revision)
        knowledge_ready = (
            knowledge.is_file()
            and os.access(knowledge, os.R_OK)
            and self._validate_knowledge_db(
                knowledge, expected_terms_revision=identity_revision
            )
        )
        if not knowledge_ready:
            sibling_knowledge = source.parent / KNOWLEDGE_DB_NAME
            if sibling_knowledge.is_file() and not _same_file_path(sibling_knowledge, knowledge):
                if self._validate_knowledge_db(
                    sibling_knowledge, expected_terms_revision=identity_revision
                ):
                    knowledge_ready = self._copy_companion_knowledge(
                        sibling_knowledge,
                        knowledge,
                        expected_terms_revision=identity_revision,
                    )

        published = self._publish(
            revision,
            terms=True,
            knowledge=knowledge_ready,
            source_game_version=identity.source_game_version,
        )
        self._emit_progress(
            BootstrapProgress(
                state=published.state,
                message="imported local dictionary",
                fraction=1.0 if published.knowledge_ready else None,
            )
        )
        self._cleanup(revision)
        return published

    @staticmethod
    def _same_dictionary_content(left: Path, right: Path) -> bool:
        """Whether two ``terms.db`` files carry the same schema and JA/KO data.

        Called only when both files already share ``terms_db_revision``, so
        their Chinese/English rows are identical by construction. What is
        left to compare is exactly what ADR 0027 moves without touching that
        revision: the schema version and the localized surfaces' own
        revision, both recorded in ``metadata`` by the builder. When no
        localized revision is recorded (schema 2), fall back to comparing the
        bytes rather than assuming equality.
        """
        try:
            from wuwaterm.lookup import TermService

            def identity(path: Path) -> tuple[str | None, str | None]:
                service = TermService(path)
                try:
                    metadata = service.metadata()
                finally:
                    service.close()
                return (
                    metadata.get("schema_version"),
                    metadata.get("localized_terms_revision"),
                )

            left_identity = identity(left)
            right_identity = identity(right)
            if left_identity != right_identity:
                return False
            if left_identity[1] is not None:
                return True
            return filecmp.cmp(left, right, shallow=False)
        except Exception:  # noqa: BLE001 - unreadable is "not the same"; the caller writes a new revision
            return False

    def _copy_companion_knowledge(
        self,
        source: Path,
        target: Path,
        *,
        expected_terms_revision: str,
    ) -> bool:
        """Copy a validated companion ``knowledge.db`` atomically without blocking import."""
        temp_path: Path | None = None
        try:
            descriptor, temporary = tempfile.mkstemp(
                prefix=f".{KNOWLEDGE_DB_NAME}.", suffix=".tmp", dir=target.parent
            )
            temp_path = Path(temporary)
            try:
                writer = os.fdopen(descriptor, "wb")
            except BaseException:
                os.close(descriptor)
                raise
            with writer, source.open("rb") as reader:
                shutil.copyfileobj(reader, writer)
                writer.flush()
                os.fsync(writer.fileno())
            if temp_path.stat().st_size != source.stat().st_size:
                return False
            # Re-validate the copied artifact before promoting in case the
            # source changed while copying.
            if not self._validate_knowledge_db(
                temp_path, expected_terms_revision=expected_terms_revision
            ):
                return False
            os.replace(temp_path, target)
            return True
        except Exception:  # noqa: BLE001 - companion KB failure never blocks terms.db import
            return False
        finally:
            if temp_path is not None:
                with contextlib.suppress(OSError):
                    if temp_path.exists():
                        temp_path.unlink()

    # -- Cleanup -----------------------------------------------------------

    def protected_revisions(self) -> frozenset[str]:
        """Revision names cleanup must keep in addition to the active one.

        Static entries configured at construction plus whatever the optional
        provider asks to pin (for example a Core manager holding the previous
        or builtin dictionary). A name that does not exist on disk is kept in
        the set harmlessly; cleanup only compares directory names.
        """
        names = {
            name
            for name in self._configured_protected_revisions
            if _safe_revision_name(name)
        }
        provider = self._protected_revisions_provider
        if provider is not None:
            reported = provider()
            if reported is None or isinstance(reported, (str, bytes)):
                raise ValueError(
                    "protected revision names must be a collection of revision names"
                )
            for name in reported:
                if _safe_revision_name(name):
                    names.add(name)
        return frozenset(names)

    def _revision_is_readable(
        self, revision: str, *, valid_versions: tuple[str, ...] | None = None
    ) -> bool:
        """Whether ``revision`` carries a readable ``terms.db`` for this Core."""
        if not _safe_revision_name(revision):
            return False
        terms = self.terms_db_path(revision)
        if not terms.is_file():
            return False
        version, has_terms = _read_terms_db_identity(terms)
        if version is None or not has_terms:
            return False
        valid = (
            _valid_terms_schema_versions()
            if valid_versions is None
            else valid_versions
        )
        if valid:
            return version in valid
        return version.isdigit()

    def _newest_readable_revision(self, entries: Sequence[Path]) -> str | None:
        valid = _valid_terms_schema_versions()
        for entry in sorted(
            entries, key=lambda item: (_last_modified(item), item.name), reverse=True
        ):
            if self._revision_is_readable(entry.name, valid_versions=valid):
                return entry.name
        return None

    def _cleanup(self, keep: str | None) -> None:
        """Best-effort removal of old revisions, never a protected one.

        The active revision, the newest readable predecessor (so a rollback
        target still has a readable ``terms.db``) and every revision named by
        :meth:`protected_revisions` survive regardless of directory mtimes. If
        the protection provider cannot answer, nothing is removed: an unknown
        pin set must not delete a revision a caller still needs.

        A file still open elsewhere makes Windows refuse with
        ``PermissionError``/``WinError 32``; that is expected while the client
        is running, so the revision is simply left for the next cleanup and
        the switch is never interrupted.
        """
        try:
            entries = [entry for entry in self.revisions_dir.iterdir() if entry.is_dir()]
        except OSError:
            return
        try:
            protected = set(self.protected_revisions())
        except Exception:  # noqa: BLE001 - unknown pins must fail safe
            return
        keep_names = protected | (set() if keep is None else {keep})
        previous = self._newest_readable_revision(
            [entry for entry in entries if entry.name not in keep_names]
        )
        if previous is not None:
            keep_names.add(previous)
        stale = [entry for entry in entries if entry.name not in keep_names]
        stale.sort(key=_last_modified, reverse=True)
        for entry in stale[KEEP_INACTIVE_REVISIONS:]:
            try:
                shutil.rmtree(entry)
            except OSError:
                continue


def _read_terms_db_identity(terms_db: Path) -> tuple[str | None, bool]:
    """Read schema version and whether ``terms`` has a row, in one read-only open."""
    connection: sqlite3.Connection | None = None
    try:
        uri = f"{terms_db.resolve().as_uri()}?mode=ro"
        connection = sqlite3.connect(uri, uri=True)
        version_row = connection.execute(
            "SELECT value FROM metadata WHERE key = 'schema_version'"
        ).fetchone()
        terms_row = connection.execute("SELECT 1 FROM terms LIMIT 1").fetchone()
    except (OSError, sqlite3.Error, ValueError):
        return None, False
    finally:
        if connection is not None:
            with contextlib.suppress(Exception):
                connection.close()
    version = (
        version_row[0]
        if version_row is not None and isinstance(version_row[0], str)
        else None
    )
    return version, terms_row is not None


def _valid_terms_schema_versions() -> tuple[str, ...]:
    """Schema versions the embedded Core reads, or empty when Core is absent."""
    try:
        from wuwaterm.db import LEGACY_SCHEMA_VERSIONS, SCHEMA_VERSION
    except ImportError:
        return ()
    return (SCHEMA_VERSION, *LEGACY_SCHEMA_VERSIONS)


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


def _accepts_kwarg(func: object, name: str) -> bool:
    try:
        parameters = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return False
    return name in parameters or any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    )


def _revision_matches_pinned(active: DictionarySnapshot, pinned: str) -> bool:
    if active.revision is None:
        return False
    if active.pinned_commit is not None:
        return active.pinned_commit == pinned
    return active.revision == pinned or active.revision.startswith(f"{pinned}-r")


def _unique_revision(pinned: str) -> str:
    """A fresh revision directory name for a forced rebuild."""
    return f"{pinned}-r{time.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:8]}"


def _last_modified(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _describe(exc: BaseException) -> str:
    text = str(exc).strip()
    return text if text else type(exc).__name__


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


def _same_file_path(left: Path, right: Path) -> bool:
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return False


def _copy_readonly_atomic(source: Path, target: Path, *, prefix: str) -> None:
    descriptor, temporary = tempfile.mkstemp(
        prefix=prefix, suffix=".tmp", dir=target.parent
    )
    os.close(descriptor)
    temp_path = Path(temporary)
    try:
        with source.open("rb") as reader, open(temp_path, "wb") as writer:
            shutil.copyfileobj(reader, writer)
            writer.flush()
            os.fsync(writer.fileno())
        if temp_path.stat().st_size != source.stat().st_size:
            raise DictionaryImportError("the copied dictionary is incomplete")
        os.replace(temp_path, target)
    except BaseException:
        with contextlib.suppress(OSError):
            temp_path.unlink()
        raise
