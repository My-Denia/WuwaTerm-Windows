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
        source/                   # pinned WutheringData TextMaps (33 files)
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
import json
import os
import shutil
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..config import app_data_dir

# -- State names -----------------------------------------------------------

STATE_UNREADY = "unready"
STATE_DOWNLOADING = "downloading"
STATE_BUILDING_TERMS = "building_terms"
STATE_READY_TERMS_ONLY = "ready_terms_only"
STATE_BUILDING_KNOWLEDGE = "building_knowledge"
STATE_READY = "ready"
STATE_ERROR = "error"

DATA_DIR_NAME = "data"
REVISIONS_DIR_NAME = "revisions"
SOURCE_DIR_NAME = "source"
ACTIVE_FILE_NAME = "active.json"
TERMS_DB_NAME = "terms.db"
KNOWLEDGE_DB_NAME = "knowledge.db"
ACTIVE_FORMAT_VERSION = 1

# The active revision plus one predecessor: enough to roll back a bad build,
# small enough that the two databases cannot pile up.
KEEP_INACTIVE_REVISIONS = 1


class DictionaryBootstrapError(RuntimeError):
    """A dictionary update or import failed in a way the caller can report."""


class DictionaryImportError(DictionaryBootstrapError):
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
    ) -> None:
        self._data_dir = Path(data_dir) if data_dir is not None else _default_data_dir()
        self._profile_name = profile_name
        self._on_progress = on_progress
        self._source_fetcher = source_fetcher
        self._terms_builder = terms_builder
        self._knowledge_builder = knowledge_builder
        self._lock = threading.Lock()
        # One writer at a time: an update and an import both create revision
        # directories and republish the pointer, and they may run in two
        # different worker threads.
        self._write_lock = threading.Lock()
        self._task: asyncio.Task | None = None
        self._snapshot = self._read_active()

    # -- Paths -------------------------------------------------------------

    @property
    def data_dir(self) -> Path:
        return self._data_dir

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

    def snapshot(self) -> DictionarySnapshot:
        with self._lock:
            return self._snapshot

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
    ) -> None:
        snapshot = DictionarySnapshot(
            state=state,
            revision=revision,
            terms_db=terms_db,
            knowledge_db=knowledge_db,
            source_game_version=source_game_version,
            error=error,
        )
        self._store_snapshot(snapshot)
        callback = self._on_progress
        if callback is not None:
            with contextlib.suppress(Exception):
                callback(BootstrapProgress(state=state, message=message, fraction=fraction))

    def _read_active(self) -> DictionarySnapshot:
        """The published revision, or an unready snapshot. Never raises."""
        try:
            raw = json.loads(self.active_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return DictionarySnapshot()
        if not isinstance(raw, dict) or raw.get("format") != ACTIVE_FORMAT_VERSION:
            return DictionarySnapshot()
        revision = raw.get("revision")
        if not _safe_revision_name(revision):
            return DictionarySnapshot()
        # A pointer is data from disk: a hand-edited or corrupted value must
        # not be able to name anything outside the revisions directory.
        root = self.revisions_dir.resolve()
        terms = self.terms_db_path(revision)
        knowledge = self.knowledge_db_path(revision)
        if not terms.resolve().is_relative_to(root) or not knowledge.resolve().is_relative_to(root):
            return DictionarySnapshot()
        has_terms = raw.get("terms") is True and terms.is_file()
        has_knowledge = raw.get("knowledge") is True and knowledge.is_file()
        if not has_terms and not has_knowledge:
            return DictionarySnapshot()
        game_version = raw.get("source_game_version")
        return DictionarySnapshot(
            state=STATE_READY if has_terms and has_knowledge else STATE_READY_TERMS_ONLY,
            revision=revision,
            terms_db=terms if has_terms else None,
            knowledge_db=knowledge if has_knowledge else None,
            source_game_version=game_version if isinstance(game_version, str) else None,
        )

    # -- Publication -------------------------------------------------------

    def _publish(
        self,
        revision: str,
        *,
        terms: bool,
        knowledge: bool,
        source_game_version: str | None,
    ) -> DictionarySnapshot:
        """Atomically replace ``active.json`` with the named revision."""
        self._data_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "format": ACTIVE_FORMAT_VERSION,
            "revision": revision,
            "terms": bool(terms),
            "knowledge": bool(knowledge),
            "source_game_version": source_game_version,
        }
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
            os.replace(temporary, self.active_path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temporary)
            raise
        snapshot = DictionarySnapshot(
            state=STATE_READY if terms and knowledge else STATE_READY_TERMS_ONLY,
            revision=revision,
            terms_db=self.terms_db_path(revision) if terms else None,
            knowledge_db=self.knowledge_db_path(revision) if knowledge else None,
            source_game_version=source_game_version,
        )
        self._store_snapshot(snapshot)
        return snapshot

    # -- Core delegation ---------------------------------------------------

    def _pinned_source_revision(self) -> str:
        """The WutheringData commit Core pins for the configured profile."""
        from wuwaterm.constants import get_source_profile

        return str(get_source_profile(self._profile_name).pinned_commit)

    def _fetch_source(self, destination: Path) -> Any:
        if self._source_fetcher is not None:
            return self._source_fetcher(destination)
        from wuwaterm.data_source import fetch_pinned_source_http

        return fetch_pinned_source_http(
            destination, profile_name=self._profile_name
        )

    def _build_terms(self, source_dir: Path, terms_db: Path, revision: str) -> int:
        builder = self._terms_builder
        if builder is None:
            from wuwaterm.builder import build_database_atomic

            builder = build_database_atomic
        return int(
            builder(
                source_dir,
                terms_db,
                profile_name=self._profile_name,
                source_commit=revision,
            )
        )

    def _build_knowledge(self, source_dir: Path, knowledge_db: Path, terms_db: Path) -> Any:
        builder = self._knowledge_builder
        if builder is None:
            from wuwaterm.knowledge_builder import build_knowledge_database_atomic

            builder = build_knowledge_database_atomic
        return builder(
            source_dir,
            knowledge_db,
            terms_db_path=terms_db,
            profile_name=self._profile_name,
        )

    # -- Update ------------------------------------------------------------

    async def update(self, *, force: bool = False) -> DictionarySnapshot:
        """Fetch, build and publish the pinned revision.

        One update runs at a time; a second caller joins the running one
        instead of starting a parallel build over the same files.
        """
        task = self._task
        if task is not None and not task.done():
            return await asyncio.shield(task)
        task = asyncio.ensure_future(asyncio.to_thread(self._update_blocking, force))
        self._task = task
        try:
            return await asyncio.shield(task)
        finally:
            if self._task is task and task.done():
                self._task = None

    def _update_blocking(self, force: bool) -> DictionarySnapshot:
        with self._write_lock:
            return self._update_locked(force)

    def _update_locked(self, force: bool) -> DictionarySnapshot:
        try:
            pinned = self._pinned_source_revision()
        except Exception as exc:  # noqa: BLE001 - reported, never raised into the UI
            return self._fail(f"cannot resolve the pinned dictionary source: {exc}")

        # A forced rebuild writes a NEW revision directory. Replacing the
        # files of the revision a running client has open is what fails with
        # WinError 32 on Windows, and there is no reason to risk it.
        revision = pinned if not force else _unique_revision(pinned)
        terms_db = self.terms_db_path(revision)
        knowledge_db = self.knowledge_db_path(revision)
        source_dir = self.source_dir(revision)
        active = self._read_active()
        game_version = active.source_game_version if active.revision == revision else None

        try:
            if not force and terms_db.is_file() and knowledge_db.is_file():
                if (
                    active.revision != revision
                    or active.terms_db != terms_db
                    or active.knowledge_db != knowledge_db
                ):
                    return self._publish(
                        revision,
                        terms=True,
                        knowledge=True,
                        source_game_version=game_version or self._terms_game_version(terms_db),
                    )
                return self.snapshot()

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
                    )
                game_version = self._ensure_source(
                    source_dir,
                    revision=revision,
                    terms_db=terms_db,
                    knowledge_db=None,
                    game_version=game_version,
                )
                self._report(
                    STATE_BUILDING_KNOWLEDGE,
                    message="building knowledge database",
                    revision=revision,
                    terms_db=terms_db,
                    source_game_version=game_version,
                )
                self._build_knowledge(source_dir, knowledge_db, terms_db)
                published = self._publish(
                    revision,
                    terms=True,
                    knowledge=True,
                    source_game_version=game_version,
                )
                self._cleanup(published.revision)
                return published

            game_version = self._ensure_source(
                source_dir,
                revision=revision,
                terms_db=active.terms_db,
                knowledge_db=active.knowledge_db,
                game_version=game_version,
            )

            self._report(
                STATE_BUILDING_TERMS,
                message="building term dictionary",
                revision=revision,
                terms_db=active.terms_db,
                knowledge_db=active.knowledge_db,
                source_game_version=game_version,
            )
            # The build provenance is the pinned source commit, not the
            # directory name a forced rebuild may have added a suffix to.
            self._build_terms(source_dir, terms_db, pinned)
            self._publish(
                revision,
                terms=True,
                knowledge=False,
                source_game_version=game_version,
            )

            self._report(
                STATE_BUILDING_KNOWLEDGE,
                message="building knowledge database",
                revision=revision,
                terms_db=terms_db,
                source_game_version=game_version,
            )
            self._build_knowledge(source_dir, knowledge_db, terms_db)
            published = self._publish(
                revision,
                terms=True,
                knowledge=True,
                source_game_version=game_version,
            )
        except Exception as exc:  # noqa: BLE001 - a failed build is a reported state
            return self._fail(_describe(exc))
        self._cleanup(published.revision)
        return published

    def _ensure_source(
        self,
        source_dir: Path,
        *,
        revision: str,
        terms_db: Path | None,
        knowledge_db: Path | None,
        game_version: str | None,
    ) -> str | None:
        """Fetch the pinned TextMaps when they are not on disk yet."""
        if (source_dir / ".wuwaterm-source.json").is_file():
            return game_version
        self._report(
            STATE_DOWNLOADING,
            message="downloading pinned game data",
            revision=revision,
            terms_db=terms_db,
            knowledge_db=knowledge_db,
            source_game_version=game_version,
        )
        provenance = self._fetch_source(source_dir)
        raw_game = getattr(provenance, "game_version", None)
        if isinstance(raw_game, str) and raw_game:
            return raw_game
        return game_version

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

    # -- Import ------------------------------------------------------------

    async def import_terms_db(self, source: Path) -> DictionarySnapshot:
        """Adopt a local ``terms.db`` as a new revision, without editing it.

        The file is validated by Core's own reader, copied into a fresh
        revision directory and published; the user's file is opened read-only
        and never modified or moved.
        """
        return await asyncio.to_thread(self._import_blocking, Path(source))

    def _import_blocking(self, source: Path) -> DictionarySnapshot:
        with self._write_lock:
            return self._import_locked(source)

    def _import_locked(self, source: Path) -> DictionarySnapshot:
        identity = self._validate_terms_db(source)
        revision = identity.revision
        target_dir = self.revisions_dir / revision
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / TERMS_DB_NAME
        readable = target.is_file() and os.access(target, os.R_OK)
        if not readable:
            descriptor, temporary = tempfile.mkstemp(
                prefix=f".{TERMS_DB_NAME}.", suffix=".tmp", dir=target_dir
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
        knowledge = self.knowledge_db_path(revision)
        published = self._publish(
            revision,
            terms=True,
            knowledge=knowledge.is_file(),
            source_game_version=identity.source_game_version,
        )
        self._cleanup(revision)
        return published

    # -- Cleanup -----------------------------------------------------------

    def _cleanup(self, keep: str | None) -> None:
        """Best-effort removal of old revisions.

        A file still open elsewhere makes Windows refuse with
        ``PermissionError``/``WinError 32``; that is expected while the client
        is running, so the revision is simply left for the next cleanup and
        the switch is never interrupted.
        """
        try:
            entries = [entry for entry in self.revisions_dir.iterdir() if entry.is_dir()]
        except OSError:
            return
        stale = [entry for entry in entries if entry.name != keep]
        stale.sort(key=_last_modified, reverse=True)
        for entry in stale[KEEP_INACTIVE_REVISIONS:]:
            try:
                shutil.rmtree(entry)
            except OSError:
                continue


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
