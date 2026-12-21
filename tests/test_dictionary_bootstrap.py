"""Tests for the versioned local dictionary storage.

The Core build steps are injected: these tests exercise the revision layout,
the atomic pointer, the ordering that keeps terms usable when the knowledge
build fails, and the cleanup rules - not WutheringData extraction, which has
its own suite in Core and needs the pinned game data.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from wuwaterm_client.services import dictionary_bootstrap as bootstrap
from wuwaterm_client.services.dictionary_bootstrap import (
    ACTIVE_FILE_NAME,
    SOURCE_MARKER_NAME,
    STATE_BUILDING_KNOWLEDGE,
    STATE_BUILDING_TERMS,
    STATE_CANCELLED,
    STATE_DOWNLOADING,
    STATE_ERROR,
    STATE_READY,
    STATE_READY_TERMS_ONLY,
    STATE_UNREADY,
    DictionaryBootstrapService,
    DictionaryImportError,
    DictionarySnapshot,
)


def _pinned_commit() -> str:
    from wuwaterm.constants import get_source_profile

    return str(get_source_profile(None).pinned_commit)


class _Fetcher:
    def __init__(self) -> None:
        self.calls: list[Path] = []

    def __call__(self, destination: Path):
        self.calls.append(destination)
        destination.mkdir(parents=True, exist_ok=True)
        (destination / ".wuwaterm-source.json").write_text("{}", encoding="utf-8")
        return SimpleNamespace(game_version="9.9.9")


def _write_minimal_terms_db(
    path: Path,
    *,
    schema_version: str | None = None,
    localized: bool = True,
    pre_hant: bool = False,
) -> None:
    """A minimal real ``terms.db`` that Core's reader and revision hash can read.

    Built from Core's own schema rather than a hand-written table, so the
    bootstrap sees exactly what a real build produces: the full ``terms``
    column set, the metadata row that records the schema, and (unless a test
    asks otherwise) one Japanese localization row. ``schema_version``
    defaults to Core's current one; a test passes an older value to model a
    dictionary built by an earlier Core.
    """
    import sqlite3

    from wuwaterm.db import SCHEMA, SCHEMA_VERSION

    Path(path).unlink(missing_ok=True)
    conn = sqlite3.connect(path)
    try:
        schema = SCHEMA.replace(", 'zh-Hant'", "") if pre_hant else SCHEMA
        conn.executescript(schema)
        conn.execute(
            "INSERT INTO metadata(key, value) VALUES ('schema_version', ?)",
            (SCHEMA_VERSION if schema_version is None else schema_version,),
        )
        conn.execute(
            "INSERT INTO terms(category, source_file, source_id, text_key, zh, en, "
            "zh_norm, en_norm, pinyin, pinyin_abbrev, priority) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "test", "min.json", "1", "k1", "测试", "test",
                "测试", "test", "ce shi", "cs", 0,
            ),
        )
        if localized:
            conn.execute(
                "INSERT INTO term_localizations(term_id, lang, surface, normalized) "
                "VALUES (1, 'ja', 'テスト', 'テスト')"
            )
        conn.commit()
    finally:
        conn.close()


def _write_schema2_terms_db(path: Path) -> None:
    """The same term rows in a schema-2 file: no ``term_localizations`` table."""
    import sqlite3

    _write_minimal_terms_db(path, schema_version="2", localized=False)
    conn = sqlite3.connect(path)
    try:
        conn.execute("DROP TABLE term_localizations")
        conn.commit()
    finally:
        conn.close()


def _write_empty_terms_db(path: Path) -> None:
    """A schema-valid ``terms.db`` with metadata but no term rows."""
    import sqlite3

    from wuwaterm.db import SCHEMA, SCHEMA_VERSION

    Path(path).unlink(missing_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.executescript(SCHEMA)
        conn.execute(
            "INSERT INTO metadata(key, value) VALUES ('schema_version', ?)",
            (SCHEMA_VERSION,),
        )
        conn.commit()
    finally:
        conn.close()


def _write_terms_db_without_terms_table(path: Path) -> None:
    """A ``terms.db`` with valid metadata but no ``terms`` table."""
    import sqlite3

    from wuwaterm.db import SCHEMA_VERSION

    Path(path).unlink(missing_ok=True)
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT INTO metadata(key, value) VALUES ('schema_version', ?)",
            (SCHEMA_VERSION,),
        )
        conn.commit()
    finally:
        conn.close()


def _terms_builder(source: Path, terms_db: Path, *, profile_name=None, source_commit=None) -> int:
    _write_minimal_terms_db(Path(terms_db))
    return 7


def _knowledge_builder(source: Path, knowledge_db: Path, *, terms_db_path=None, profile_name=None):
    from wuwaterm.knowledge_db import compute_terms_db_revision

    _write_real_knowledge_db(
        Path(knowledge_db), terms_db_revision=compute_terms_db_revision(Path(terms_db_path))
    )
    return SimpleNamespace(entities=1)


@pytest.fixture()
def service(tmp_path: Path) -> DictionaryBootstrapService:
    return DictionaryBootstrapService(
        data_dir=tmp_path / "data",
        source_fetcher=_Fetcher(),
        terms_builder=_terms_builder,
        knowledge_builder=_knowledge_builder,
    )


def test_missing_or_corrupt_pointer_is_unready(tmp_path: Path) -> None:
    data = tmp_path / "data"
    assert DictionaryBootstrapService(data_dir=data).snapshot().state == STATE_UNREADY
    data.mkdir(parents=True)
    (data / ACTIVE_FILE_NAME).write_text("not json", encoding="utf-8")
    assert DictionaryBootstrapService(data_dir=data).snapshot().state == STATE_UNREADY


def test_a_pointer_to_a_deleted_revision_is_unready(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir(parents=True)
    (data / ACTIVE_FILE_NAME).write_text(
        json.dumps({"format": 1, "revision": "gone", "terms": True, "knowledge": False}),
        encoding="utf-8",
    )
    assert DictionaryBootstrapService(data_dir=data).snapshot().state == STATE_UNREADY


def test_update_publishes_terms_before_knowledge(service: DictionaryBootstrapService) -> None:
    states: list[str] = []
    service._on_progress = lambda progress: states.append(progress.state)

    snapshot = asyncio.run(service.update())

    revision = _pinned_commit()
    assert snapshot.state == STATE_READY
    assert snapshot.revision == revision
    assert snapshot.terms_db == service.terms_db_path(revision)
    assert snapshot.knowledge_db == service.knowledge_db_path(revision)
    assert snapshot.source_game_version == "9.9.9"
    assert states == [
        STATE_DOWNLOADING,
        STATE_BUILDING_TERMS,
        STATE_READY_TERMS_ONLY,
        STATE_BUILDING_KNOWLEDGE,
        STATE_READY,
    ]
    pointer = json.loads(service.active_path.read_text(encoding="utf-8"))
    assert pointer["revision"] == revision
    assert pointer["terms"] is True and pointer["knowledge"] is True
    # No temporary pointer file survives the atomic replace.
    assert sorted(item.name for item in service.data_dir.iterdir()) == [
        ACTIVE_FILE_NAME, "revisions",
    ]


def test_a_failed_knowledge_build_keeps_terms_published(tmp_path: Path) -> None:
    def failing_knowledge(source, knowledge_db, *, terms_db_path=None, profile_name=None):
        raise RuntimeError("knowledge extraction failed")

    service = DictionaryBootstrapService(
        data_dir=tmp_path / "data",
        source_fetcher=_Fetcher(),
        terms_builder=_terms_builder,
        knowledge_builder=failing_knowledge,
    )

    snapshot = asyncio.run(service.update())

    assert snapshot.state == STATE_ERROR
    assert "knowledge extraction failed" in (snapshot.error or "")
    # The point: the failure did not take the working dictionary with it.
    assert snapshot.terms_ready and not snapshot.knowledge_ready
    assert snapshot.state != STATE_READY_TERMS_ONLY  # the attempt failed...
    pointer = json.loads(service.active_path.read_text(encoding="utf-8"))
    assert pointer["terms"] is True and pointer["knowledge"] is False
    # ...and a fresh read of the pointer still sees the usable revision.
    assert DictionaryBootstrapService(data_dir=service.data_dir).snapshot().terms_ready


def test_a_second_update_does_not_refetch_or_rebuild_terms(tmp_path: Path) -> None:
    fetcher = _Fetcher()

    def forbidden(*args, **kwargs):
        raise AssertionError("terms must not be rebuilt when they already exist")

    service = DictionaryBootstrapService(
        data_dir=tmp_path / "data",
        source_fetcher=fetcher,
        terms_builder=forbidden,
        knowledge_builder=_knowledge_builder,
    )
    revision = _pinned_commit()
    terms = service.terms_db_path(revision)
    terms.parent.mkdir(parents=True)
    _write_minimal_terms_db(terms)
    # The TextMaps are already on disk: a resume must not fetch them again.
    source = service.source_dir(revision)
    source.mkdir(parents=True)
    (source / ".wuwaterm-source.json").write_text("{}", encoding="utf-8")

    snapshot = asyncio.run(service.update())

    assert snapshot.state == STATE_READY
    assert fetcher.calls == []


def test_import_copies_the_chosen_database_and_leaves_it_untouched(
    service: DictionaryBootstrapService, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    revision = "a" * 64
    monkeypatch.setattr(
        DictionaryBootstrapService,
        "_validate_terms_db",
        staticmethod(
            lambda source: SimpleNamespace(revision=revision, source_game_version="3.8.0")
        ),
    )
    source = tmp_path / "elsewhere" / "terms.db"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"user-dictionary")

    snapshot = asyncio.run(service.import_terms_db(source))

    assert snapshot.revision == revision and snapshot.terms_ready
    assert source.read_bytes() == b"user-dictionary"
    assert service.terms_db_path(revision).read_bytes() == b"user-dictionary"
    pointer = json.loads(service.active_path.read_text(encoding="utf-8"))
    assert pointer["revision"] == revision and pointer["terms"] is True


def test_a_file_that_is_not_a_dictionary_is_refused(tmp_path: Path) -> None:
    not_a_database = tmp_path / "terms.db"
    not_a_database.write_text("this is not sqlite", encoding="utf-8")

    with pytest.raises(DictionaryImportError):
        DictionaryBootstrapService._validate_terms_db(not_a_database)


def test_cleanup_keeps_the_active_revision_and_one_predecessor(
    service: DictionaryBootstrapService,
) -> None:
    for index, name in enumerate(("oldest", "older", "active")):
        directory = service.revisions_dir / name
        directory.mkdir(parents=True)
        os.utime(directory, (1000 + index, 1000 + index))

    service._cleanup("active")

    assert sorted(item.name for item in service.revisions_dir.iterdir()) == ["active", "older"]


def test_a_locked_old_revision_is_left_for_next_time(
    service: DictionaryBootstrapService, monkeypatch: pytest.MonkeyPatch
) -> None:
    for index, name in enumerate(("keep", "locked", "newest")):
        directory = service.revisions_dir / name
        directory.mkdir(parents=True)
        os.utime(directory, (1000 + index, 1000 + index))

    def refuse(path):
        raise PermissionError(13, "in use", str(path))

    monkeypatch.setattr(bootstrap.shutil, "rmtree", refuse)

    # Must not raise: a locked revision is expected on Windows while a reader
    # is still open, and it must never interrupt the switch.
    service._cleanup("keep")

    assert (service.revisions_dir / "locked").is_dir()


def test_cleanup_keeps_the_newest_readable_previous_revision_beyond_temp_dirs(
    service: DictionaryBootstrapService,
) -> None:
    """Late unreadable/temporary directories must not evict the rollback target."""
    modified = {
        "active": 1000,
        "readable-older": 1010,
        "readable-newer": 1020,
        "corrupt": 1030,
        "temp-empty": 1040,
    }
    for name in modified:
        service.revisions_dir.joinpath(name).mkdir(parents=True)
    _write_minimal_terms_db(service.terms_db_path("active"))
    _write_minimal_terms_db(service.terms_db_path("readable-older"))
    _write_minimal_terms_db(service.terms_db_path("readable-newer"))
    (service.revisions_dir / "corrupt" / "terms.db").write_text(
        "not a database", encoding="utf-8"
    )
    for name, stamp in modified.items():
        os.utime(service.revisions_dir / name, (stamp, stamp))

    service._cleanup("active")

    remaining = {item.name for item in service.revisions_dir.iterdir()}
    # The newest readable predecessor survives even though three later
    # directories (including a corrupt terms.db) sort ahead of it.
    assert {"active", "readable-newer"} <= remaining
    assert "readable-older" not in remaining


def test_cleanup_ignores_newer_empty_or_termsless_dictionaries(
    service: DictionaryBootstrapService,
) -> None:
    """Only a non-empty ``terms.db`` counts as the protected rollback target."""
    modified = {
        "active": 1000,
        "readable-usable": 1010,
        "newer-empty": 1020,
        "newer-termsless": 1030,
        "temp-empty": 1040,
    }
    for name in modified:
        service.revisions_dir.joinpath(name).mkdir(parents=True)
    _write_minimal_terms_db(service.terms_db_path("active"))
    _write_minimal_terms_db(service.terms_db_path("readable-usable"))
    _write_empty_terms_db(service.terms_db_path("newer-empty"))
    _write_terms_db_without_terms_table(service.terms_db_path("newer-termsless"))
    for name, stamp in modified.items():
        os.utime(service.revisions_dir / name, (stamp, stamp))

    service._cleanup("active")

    remaining = {item.name for item in service.revisions_dir.iterdir()}
    assert {"active", "readable-usable"} <= remaining
    assert "newer-empty" not in remaining
    assert "newer-termsless" not in remaining


def test_cleanup_fails_safe_when_protected_revisions_provider_returns_none(
    tmp_path: Path,
) -> None:
    def provider() -> tuple[str, ...]:
        return None  # type: ignore[return-value]

    service = DictionaryBootstrapService(
        data_dir=tmp_path / "data",
        protected_revisions_provider=provider,
    )
    for index, name in enumerate(("active", "stale-old", "stale-new")):
        directory = service.revisions_dir / name
        directory.mkdir(parents=True)
        os.utime(directory, (1000 + index, 1000 + index))

    with pytest.raises(ValueError, match="collection of revision names"):
        service.protected_revisions()
    service._cleanup("active")
    assert {item.name for item in service.revisions_dir.iterdir()} == {
        "active",
        "stale-old",
        "stale-new",
    }


def test_cleanup_keeps_explicitly_protected_revisions(tmp_path: Path) -> None:
    pinned = ("core-previous",)
    failing = False

    def provider() -> tuple[str, ...]:
        if failing:
            raise RuntimeError("manager not ready")
        return pinned

    service = DictionaryBootstrapService(
        data_dir=tmp_path / "data",
        protected_revisions=("builtin-old",),
        protected_revisions_provider=provider,
    )
    for index, name in enumerate(
        ("builtin-old", "core-previous", "active", "stale-old", "stale-new")
    ):
        directory = service.revisions_dir / name
        directory.mkdir(parents=True)
        os.utime(directory, (1000 + index, 1000 + index))

    assert service.protected_revisions() == frozenset({"builtin-old", "core-previous"})
    service._cleanup("active")
    remaining = {item.name for item in service.revisions_dir.iterdir()}
    assert {"active", "builtin-old", "core-previous", "stale-new"} == remaining

    # A provider that cannot answer fails safe: cleanup deletes nothing.
    stale = service.revisions_dir / "stale-old"
    stale.mkdir()
    os.utime(stale, (900, 900))
    failing = True
    service._cleanup("active")
    assert {item.name for item in service.revisions_dir.iterdir()} == remaining | {
        "stale-old"
    }


def test_normal_update_after_forced_rebuild_stays_on_rebuilt_revision(
    service: DictionaryBootstrapService,
) -> None:
    """Initial build A -> forced rebuild B -> normal update must stay on B, never revert to A."""
    first = asyncio.run(service.update())
    rebuilt = asyncio.run(service.update(force=True))
    assert rebuilt.revision is not None
    assert rebuilt.revision != first.revision
    assert first.terms_db is not None and first.terms_db.is_file()
    assert rebuilt.terms_db is not None and rebuilt.terms_db.is_file()

    after_normal = asyncio.run(service.update())

    assert after_normal.state == STATE_READY
    assert after_normal.revision == rebuilt.revision
    assert after_normal.terms_db == rebuilt.terms_db
    pointer = json.loads(service.active_path.read_text(encoding="utf-8"))
    assert pointer["revision"] == rebuilt.revision


def test_missing_terms_db_with_remaining_knowledge_db_is_unready(tmp_path: Path) -> None:
    """A lone knowledge.db without terms.db must never report ready_terms_only."""
    data = tmp_path / "data"
    revision = "rev-missing-terms"
    rev_dir = data / "revisions" / revision
    rev_dir.mkdir(parents=True)
    (rev_dir / "knowledge.db").write_bytes(b"knowledge-only")
    (data / ACTIVE_FILE_NAME).write_text(
        json.dumps(
            {
                "format": 1,
                "revision": revision,
                "terms": True,
                "knowledge": True,
            }
        ),
        encoding="utf-8",
    )

    snapshot = DictionaryBootstrapService(data_dir=data).snapshot()

    assert snapshot.state == STATE_UNREADY
    assert snapshot.terms_ready is False
    assert snapshot.knowledge_ready is False
    assert snapshot.terms_db is None
    assert snapshot.knowledge_db is None


def test_cancel_signal_stops_bootstrap_before_building_terms(tmp_path: Path) -> None:
    """Cancelling an update stops the worker thread cleanly instead of publishing in background."""
    import threading

    fetch_entered = threading.Event()
    observed_cancel = threading.Event()
    release_fetch = threading.Event()
    terms_built: list[Path] = []
    progress_states: list[str] = []

    def blocking_fetcher(destination: Path, *, cancel_event: threading.Event):
        fetch_entered.set()
        if cancel_event.wait(timeout=5.0):
            observed_cancel.set()
        release_fetch.wait(timeout=5.0)
        destination.mkdir(parents=True, exist_ok=True)
        (destination / ".wuwaterm-source.json").write_text("{}", encoding="utf-8")
        return SimpleNamespace(game_version="9.9.9")

    def recording_terms_builder(source: Path, terms_db: Path, **_kwargs) -> int:
        terms_built.append(terms_db)
        Path(terms_db).write_bytes(b"terms")
        return 1

    svc = DictionaryBootstrapService(
        data_dir=tmp_path / "data",
        source_fetcher=blocking_fetcher,
        terms_builder=recording_terms_builder,
        knowledge_builder=_knowledge_builder,
        on_progress=lambda p: progress_states.append(p.state),
    )

    async def scenario() -> None:
        task = asyncio.create_task(svc.update())
        await asyncio.to_thread(fetch_entered.wait, 5.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # Wait until the worker thread actually observed cancel_event before releasing.
        assert await asyncio.to_thread(observed_cancel.wait, 5.0)
        release_fetch.set()
        if svc._task is not None:
            await asyncio.gather(svc._task, return_exceptions=True)

    asyncio.run(scenario())

    assert terms_built == []
    assert svc.snapshot().state == STATE_UNREADY
    assert svc.snapshot().terms_ready is False
    assert STATE_CANCELLED in progress_states


def test_successful_update_resets_waiters_and_allows_subsequent_cancel(tmp_path: Path) -> None:
    """Waiters must return to 0 after normal completion so a later cancel still signals."""
    import threading

    fetch_entered = threading.Event()
    observed_cancel = threading.Event()
    call_index = 0

    def fetcher(destination: Path, *, cancel_event: threading.Event):
        nonlocal call_index
        call_index += 1
        if call_index == 2:
            fetch_entered.set()
            if cancel_event.wait(timeout=5.0):
                observed_cancel.set()
        destination.mkdir(parents=True, exist_ok=True)
        (destination / ".wuwaterm-source.json").write_text("{}", encoding="utf-8")
        return SimpleNamespace(game_version="9.9.9")

    svc = DictionaryBootstrapService(
        data_dir=tmp_path / "data",
        source_fetcher=fetcher,
        terms_builder=_terms_builder,
        knowledge_builder=_knowledge_builder,
    )

    async def scenario() -> None:
        first = await svc.update()
        assert first.state == STATE_READY
        assert svc._active_update is None

        second_task = asyncio.create_task(svc.update(force=True))
        await asyncio.to_thread(fetch_entered.wait, 5.0)
        second_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second_task
        assert await asyncio.to_thread(observed_cancel.wait, 5.0)
        if svc._task is not None:
            await asyncio.gather(svc._task, return_exceptions=True)

    asyncio.run(scenario())
    assert observed_cancel.is_set() is True


def test_shared_update_cancels_only_when_last_waiter_cancels(tmp_path: Path) -> None:
    """Cancelling one caller of a shared update must not abort other active waiters."""
    import threading

    fetch_entered = threading.Event()
    release_fetch = threading.Event()
    seen_cancel_states: list[bool] = []

    def blocking_fetcher(destination: Path, *, cancel_event: threading.Event):
        fetch_entered.set()
        release_fetch.wait(timeout=5.0)
        seen_cancel_states.append(cancel_event.is_set())
        destination.mkdir(parents=True, exist_ok=True)
        (destination / ".wuwaterm-source.json").write_text("{}", encoding="utf-8")
        return SimpleNamespace(game_version="9.9.9")

    svc = DictionaryBootstrapService(
        data_dir=tmp_path / "data",
        source_fetcher=blocking_fetcher,
        terms_builder=_terms_builder,
        knowledge_builder=_knowledge_builder,
    )

    async def scenario() -> None:
        caller1 = asyncio.create_task(svc.update())
        await asyncio.to_thread(fetch_entered.wait, 5.0)
        caller2 = asyncio.create_task(svc.update())
        await asyncio.sleep(0)
        assert svc._active_update is not None and svc._active_update.waiters == 2

        caller1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller1
        # Caller 2 is still waiting, so the generation must stay uncancelled.
        assert svc._active_update is not None
        assert svc._active_update.waiters == 1
        assert svc._active_update.cancelled is False
        assert svc._active_update.cancel_event.is_set() is False

        release_fetch.set()
        result = await caller2
        assert result.state == STATE_READY
        assert svc._active_update is None

    asyncio.run(scenario())
    assert seen_cancel_states == [False]


def test_retry_after_cancel_starts_fresh_generation_with_uncancelled_event(
    tmp_path: Path,
) -> None:
    """A retry must never join an already-cancelled generation's event."""
    import threading

    first_entered = threading.Event()
    release_first = threading.Event()
    observed_events: list[bool] = []
    call_count = 0

    def fetcher(destination: Path, *, cancel_event: threading.Event):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            first_entered.set()
            assert cancel_event.wait(timeout=5.0)
            release_first.wait(timeout=5.0)
            observed_events.append(cancel_event.is_set())
            # Mirror real fetch_pinned_source_http: aborted fetch does not promote source.
            return SimpleNamespace(game_version="9.9.9")
        observed_events.append(cancel_event.is_set())
        destination.mkdir(parents=True, exist_ok=True)
        (destination / ".wuwaterm-source.json").write_text("{}", encoding="utf-8")
        return SimpleNamespace(game_version="9.9.9")

    svc = DictionaryBootstrapService(
        data_dir=tmp_path / "data",
        source_fetcher=fetcher,
        terms_builder=_terms_builder,
        knowledge_builder=_knowledge_builder,
    )

    async def scenario() -> None:
        first_task = asyncio.create_task(svc.update())
        await asyncio.to_thread(first_entered.wait, 5.0)
        first_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first_task
        # Start a retry WHILE the cancelled generation is still winding down.
        retry_task = asyncio.create_task(svc.update())
        await asyncio.sleep(0)
        release_first.set()
        result = await retry_task
        assert result.state == STATE_READY
        assert result.terms_ready is True

    asyncio.run(scenario())
    # Generation 1 saw cancelled=True; generation 2 got a brand-new uncancelled event.
    assert observed_events == [True, False]


def test_http_download_aborts_mid_stream_on_cancel(tmp_path: Path) -> None:
    """Real fetch_pinned_source_http download aborts chunk-by-chunk when cancelled."""
    import threading

    import httpx

    chunk1_started = threading.Event()
    release_chunk1 = threading.Event()
    chunks_yielded: list[int] = []
    terms_built: list[Path] = []
    progress_states: list[str] = []

    class _SlowChunkStream(httpx.SyncByteStream):
        def __iter__(self):
            chunks_yielded.append(1)
            chunk1_started.set()
            release_chunk1.wait(timeout=5.0)
            yield b'{"k":"v"'
            chunks_yielded.append(2)
            yield b"}"

        def close(self) -> None:
            pass

    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, stream=_SlowChunkStream(), request=request)
    )

    def recording_terms(source: Path, terms_db: Path, **_kwargs) -> int:
        terms_built.append(terms_db)
        return 1

    svc = DictionaryBootstrapService(
        data_dir=tmp_path / "data",
        http_transport=transport,
        terms_builder=recording_terms,
        knowledge_builder=_knowledge_builder,
        on_progress=lambda p: progress_states.append(p.state),
    )

    async def scenario() -> None:
        task = asyncio.create_task(svc.update())
        assert await asyncio.to_thread(chunk1_started.wait, 5.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release_chunk1.set()
        if svc._task is not None:
            await asyncio.gather(svc._task, return_exceptions=True)

    asyncio.run(scenario())

    assert 1 in chunks_yielded
    assert 2 not in chunks_yielded
    assert terms_built == []
    assert svc.snapshot().state == STATE_UNREADY
    assert svc.snapshot().terms_ready is False
    assert not svc.active_path.exists()
    assert STATE_CANCELLED in progress_states


def test_cancel_during_publish_fsync_never_replaces_active_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelling during ``os.fsync`` in ``_publish`` must abort before ``os.replace``."""
    import os

    real_fsync = os.fsync
    real_replace = os.replace

    def run_fsync_cancel_case(svc: DictionaryBootstrapService) -> None:
        cancel_results: list[bool] = []
        replace_after_cancel = 0

        def intercept_fsync(fd: int) -> None:
            real_fsync(fd)
            if not cancel_results:
                cancel_results.append(svc.cancel_update())

        def intercept_replace(src, dst) -> None:
            nonlocal replace_after_cancel
            if cancel_results and Path(dst) == svc.active_path:
                replace_after_cancel += 1
            real_replace(src, dst)

        monkeypatch.setattr(os, "fsync", intercept_fsync)
        monkeypatch.setattr(os, "replace", intercept_replace)
        try:
            result = asyncio.run(svc.update())
        finally:
            monkeypatch.setattr(os, "fsync", real_fsync)
            monkeypatch.setattr(os, "replace", real_replace)

        assert cancel_results == [True]
        assert replace_after_cancel == 0
        assert not svc.active_path.exists()
        assert result.state == STATE_UNREADY
        assert list(svc.data_dir.glob(".active.json.*")) == []

    # 1. Full build path.
    svc_full = DictionaryBootstrapService(
        data_dir=tmp_path / "data-full",
        source_fetcher=_Fetcher(),
        terms_builder=_terms_builder,
        knowledge_builder=_knowledge_builder,
    )
    run_fsync_cancel_case(svc_full)

    # 2. Existing revision reuse path (terms.db & knowledge.db already on disk, no active.json).
    svc_reuse = DictionaryBootstrapService(
        data_dir=tmp_path / "data-reuse",
        source_fetcher=_Fetcher(),
        terms_builder=_terms_builder,
        knowledge_builder=_knowledge_builder,
    )
    pinned = svc_reuse._pinned_source_revision()
    rev_dir = svc_reuse.revisions_dir / pinned
    from wuwaterm.knowledge_db import compute_terms_db_revision

    rev_dir.mkdir(parents=True, exist_ok=True)
    _write_minimal_terms_db(rev_dir / "terms.db")
    _write_real_knowledge_db(
        rev_dir / "knowledge.db",
        terms_db_revision=compute_terms_db_revision(rev_dir / "terms.db"),
    )
    monkeypatch.setattr(svc_reuse, "_terms_game_version", lambda _p: "9.9.9")
    run_fsync_cancel_case(svc_reuse)


def test_default_http_transport_preserves_env_proxy_routing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Default cancellable transport must keep httpx ``HTTPS_PROXY`` / ``NO_PROXY`` routing."""
    import threading

    import httpx
    import wuwaterm.data_source as data_source_module

    from wuwaterm_client.services.dictionary_bootstrap import _CancellableTransport

    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8888")
    monkeypatch.setenv("NO_PROXY", "bypass.example.invalid")

    captured_transports: list[httpx.BaseTransport | None] = []

    def fake_fetch(destination: Path, *, profile_name=None, transport=None):
        captured_transports.append(transport)
        assert isinstance(transport, _CancellableTransport)
        https_target = transport._transport_for_url(
            httpx.URL("https://raw.githubusercontent.com/org/repo/main/file.json")
        )
        bypass_target = transport._transport_for_url(
            httpx.URL("https://bypass.example.invalid/file.json")
        )
        assert https_target is not transport._inner
        assert bypass_target is transport._inner

        routed: list[str] = []
        closed: list[str] = []

        def proxy_handle(req: httpx.Request) -> httpx.Response:
            routed.append(f"proxy:{req.url.host}")
            return httpx.Response(200, content=b"{}", request=req)

        def direct_handle(req: httpx.Request) -> httpx.Response:
            routed.append(f"direct:{req.url.host}")
            return httpx.Response(200, content=b"{}", request=req)

        real_proxy_close = https_target.close
        real_direct_close = transport._inner.close

        def spy_proxy_close() -> None:
            closed.append("proxy")
            real_proxy_close()

        def spy_direct_close() -> None:
            closed.append("direct")
            real_direct_close()

        monkeypatch.setattr(https_target, "handle_request", proxy_handle)
        monkeypatch.setattr(transport._inner, "handle_request", direct_handle)
        monkeypatch.setattr(https_target, "close", spy_proxy_close)
        monkeypatch.setattr(transport._inner, "close", spy_direct_close)

        resp_proxy = transport.handle_request(
            httpx.Request("GET", "https://raw.githubusercontent.com/org/repo/main/file.json")
        )
        resp_proxy.close()
        resp_direct = transport.handle_request(
            httpx.Request("GET", "https://bypass.example.invalid/file.json")
        )
        resp_direct.close()
        assert routed == ["proxy:raw.githubusercontent.com", "direct:bypass.example.invalid"]

        transport.close()
        assert "direct" in closed
        assert "proxy" in closed
        return SimpleNamespace(game_version="9.9.9")

    monkeypatch.setattr(data_source_module, "fetch_pinned_source_http", fake_fetch)

    svc = DictionaryBootstrapService(data_dir=tmp_path / "data")
    svc._fetch_source(tmp_path / "source", cancel_event=threading.Event())
    assert len(captured_transports) == 1


def _write_real_knowledge_db(path: Path, *, terms_db_revision: str) -> None:
    """Create a real SQLite ``knowledge.db`` matching Core's ``KnowledgeBaseReader`` schema."""
    import sqlite3

    from wuwaterm.knowledge_db import (
        KB_BUILDER_VERSION,
        KB_SCHEMA,
        KB_SCHEMA_VERSION,
        compute_kb_feature_fingerprint,
    )

    conn = sqlite3.connect(path)
    try:
        conn.executescript(KB_SCHEMA)
        conn.executemany(
            "INSERT INTO kb_metadata (key, value) VALUES (?, ?)",
            [
                ("kb_schema_version", KB_SCHEMA_VERSION),
                ("kb_builder_version", KB_BUILDER_VERSION),
                ("kb_feature_fingerprint", compute_kb_feature_fingerprint()),
                ("terms_db_revision", terms_db_revision),
            ],
        )
        conn.commit()
    finally:
        conn.close()


def test_import_adopts_revision_matched_sibling_knowledge_db_readonly(
    service: DictionaryBootstrapService, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A valid sibling ``knowledge.db`` matching ``terms.db`` revision is copied and activated."""
    revision = "c" * 64
    monkeypatch.setattr(
        DictionaryBootstrapService,
        "_validate_terms_db",
        staticmethod(
            lambda _source: SimpleNamespace(revision=revision, source_game_version="3.9.0")
        ),
    )
    bundle = tmp_path / "offline-bundle"
    bundle.mkdir(parents=True)
    source_terms = bundle / "terms.db"
    source_kb = bundle / "knowledge.db"
    source_terms.write_bytes(b"user-terms-bytes")
    _write_real_knowledge_db(source_kb, terms_db_revision=revision)
    original_kb_bytes = source_kb.read_bytes()

    snapshot = asyncio.run(service.import_terms_db(source_terms))

    assert snapshot.state == STATE_READY
    assert snapshot.revision == revision
    assert snapshot.terms_ready is True
    assert snapshot.knowledge_ready is True
    assert snapshot.knowledge_db == service.knowledge_db_path(revision)
    assert service.knowledge_db_path(revision).read_bytes() == original_kb_bytes
    # User source files are opened read-only and never modified.
    assert source_terms.read_bytes() == b"user-terms-bytes"
    assert source_kb.read_bytes() == original_kb_bytes
    pointer = json.loads(service.active_path.read_text(encoding="utf-8"))
    assert pointer["revision"] == revision
    assert pointer["terms"] is True and pointer["knowledge"] is True


def test_import_ignores_mismatched_or_corrupt_sibling_knowledge_db_safely(
    service: DictionaryBootstrapService, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Mismatched or corrupt sibling ``knowledge.db`` degrades to terms-only without blocking."""
    rev_mismatch = "d" * 64
    rev_corrupt = "e" * 64
    revisions_by_name = {"mismatch": rev_mismatch, "corrupt": rev_corrupt}
    monkeypatch.setattr(
        DictionaryBootstrapService,
        "_validate_terms_db",
        staticmethod(
            lambda source: SimpleNamespace(
                revision=revisions_by_name[source.parent.name],
                source_game_version="3.9.0",
            )
        ),
    )

    # 1. Revision mismatch: valid SQLite KB built for a different terms.db revision.
    mismatch_dir = tmp_path / "mismatch"
    mismatch_dir.mkdir(parents=True)
    mismatch_terms = mismatch_dir / "terms.db"
    mismatch_kb = mismatch_dir / "knowledge.db"
    mismatch_terms.write_bytes(b"terms-mismatch")
    _write_real_knowledge_db(mismatch_kb, terms_db_revision="9" * 64)
    mismatch_kb_bytes = mismatch_kb.read_bytes()

    snap_mismatch = asyncio.run(service.import_terms_db(mismatch_terms))

    assert snap_mismatch.state == STATE_READY_TERMS_ONLY
    assert snap_mismatch.terms_ready is True
    assert snap_mismatch.knowledge_ready is False
    assert snap_mismatch.knowledge_db is None
    assert not service.knowledge_db_path(rev_mismatch).exists()
    assert mismatch_kb.read_bytes() == mismatch_kb_bytes
    pointer_mismatch = json.loads(service.active_path.read_text(encoding="utf-8"))
    assert pointer_mismatch["terms"] is True and pointer_mismatch["knowledge"] is False

    # 2. Corrupt companion file: non-SQLite garbage bytes.
    corrupt_dir = tmp_path / "corrupt"
    corrupt_dir.mkdir(parents=True)
    corrupt_terms = corrupt_dir / "terms.db"
    corrupt_kb = corrupt_dir / "knowledge.db"
    corrupt_terms.write_bytes(b"terms-corrupt")
    corrupt_kb.write_bytes(b"not a sqlite file at all")

    snap_corrupt = asyncio.run(service.import_terms_db(corrupt_terms))

    assert snap_corrupt.state == STATE_READY_TERMS_ONLY
    assert snap_corrupt.terms_ready is True
    assert snap_corrupt.knowledge_ready is False
    assert not service.knowledge_db_path(rev_corrupt).exists()
    assert corrupt_kb.read_bytes() == b"not a sqlite file at all"
    # No leftover temporary files in revision directory.
    assert list((service.revisions_dir / rev_corrupt).glob("*.tmp")) == []


def test_mirror_prefix_is_validated_and_forwarded_to_core_http_fetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Custom HTTPS mirror prefix reaches Core's ``fetch_pinned_source_http`` normalized."""
    import wuwaterm.data_source as data_source_module

    captured: list[dict[str, object]] = []

    def spy_fetch(
        destination: Path,
        *,
        profile_name=None,
        base_url_prefix=None,
        transport=None,
    ):
        captured.append(
            {
                "destination": destination,
                "profile_name": profile_name,
                "base_url_prefix": base_url_prefix,
            }
        )
        return SimpleNamespace(game_version="3.9.0")

    monkeypatch.setattr(data_source_module, "fetch_pinned_source_http", spy_fetch)

    with pytest.raises(ValueError):
        DictionaryBootstrapService(
            data_dir=tmp_path / "bad",
            base_url_prefix="http://mirror.example.invalid/data",
        )

    svc = DictionaryBootstrapService(
        data_dir=tmp_path / "data",
        base_url_prefix="https://mirror.example.invalid/WutheringData/",
    )
    assert svc.base_url_prefix == "https://mirror.example.invalid/WutheringData"
    svc._fetch_source(tmp_path / "source")
    assert captured == [
        {
            "destination": tmp_path / "source",
            "profile_name": None,
            "base_url_prefix": "https://mirror.example.invalid/WutheringData",
        }
    ]

    with pytest.raises(ValueError):
        svc.set_base_url_prefix("https://mirror.example.invalid/a/../b")
    assert svc.base_url_prefix == "https://mirror.example.invalid/WutheringData"

    svc.set_base_url_prefix("")
    assert svc.base_url_prefix is None
    svc._fetch_source(tmp_path / "source2")
    assert captured[-1]["base_url_prefix"] is None


def test_download_progress_reports_files_bytes_and_fraction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Core's on_progress callback becomes downloading BootstrapProgress."""
    import wuwaterm.data_source as data_source_module

    from wuwaterm_client.services.dictionary_bootstrap import BootstrapProgress

    seen_callbacks = []

    def fake_fetch(destination, *, profile_name=None, transport=None, on_progress=None):
        assert on_progress is not None
        on_progress(0, 33, 0)
        on_progress(12, 33, int(48.2 * 1024 * 1024))
        on_progress(33, 33, int(48.2 * 1024 * 1024))
        return SimpleNamespace(game_version="3.9.0")

    monkeypatch.setattr(data_source_module, "fetch_pinned_source_http", fake_fetch)
    svc = DictionaryBootstrapService(
        data_dir=tmp_path / "data", on_progress=seen_callbacks.append
    )
    svc._fetch_source(tmp_path / "source")

    downloads = [p for p in seen_callbacks if isinstance(p, BootstrapProgress)]
    assert [p.state for p in downloads] == [STATE_DOWNLOADING] * 3
    assert downloads[0].message == "0/33 · 0.0 MB"
    assert downloads[0].fraction == 0.0
    assert downloads[1].message.startswith("12/33 · 48.")
    assert downloads[1].fraction == pytest.approx(12 / 33)
    assert downloads[2].fraction == 1.0


def test_download_progress_is_throttled_between_file_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Per-chunk callbacks collapse; file changes and completion still emit."""
    import wuwaterm.data_source as data_source_module

    def fake_fetch(destination, *, profile_name=None, transport=None, on_progress=None):
        assert on_progress is not None
        for chunk in range(20):
            on_progress(12, 33, chunk * 1024 * 1024)
        on_progress(33, 33, 48 * 1024 * 1024)
        return SimpleNamespace(game_version="3.9.0")

    monkeypatch.setattr(data_source_module, "fetch_pinned_source_http", fake_fetch)
    seen: list = []
    svc = DictionaryBootstrapService(data_dir=tmp_path / "data", on_progress=seen.append)
    svc._fetch_source(tmp_path / "source")
    messages = [p.message for p in seen if p.state == STATE_DOWNLOADING]
    assert messages == ["12/33 · 0.0 MB", "33/33 · 48.0 MB"]


def test_per_update_mirror_prefix_override_does_not_mutate_confirmed_default(
    tmp_path: Path,
) -> None:
    """Per-update ``base_url_prefix`` scopes to that run without leaving residual state."""
    seen: list[str | None] = []

    def fetcher(destination: Path, *, base_url_prefix: str | None = None):
        seen.append(base_url_prefix)
        destination.mkdir(parents=True, exist_ok=True)
        (destination / ".wuwaterm-source.json").write_text("{}", encoding="utf-8")
        return SimpleNamespace(game_version="9.9.9")

    svc = DictionaryBootstrapService(
        data_dir=tmp_path / "data",
        source_fetcher=fetcher,
        terms_builder=_terms_builder,
        knowledge_builder=_knowledge_builder,
    )
    assert svc.base_url_prefix is None

    # Trial override on a single update must not mutate the service default.
    asyncio.run(svc.update(base_url_prefix="https://trial.example.invalid/WutheringData/"))
    assert seen == ["https://trial.example.invalid/WutheringData"]
    assert svc.base_url_prefix is None

    # Next default update uses None, never the earlier trial mirror.
    asyncio.run(svc.update(force=True))
    assert seen == ["https://trial.example.invalid/WutheringData", None]

    # Confirmed default can also be explicitly overridden with None for one run.
    svc.set_base_url_prefix("https://confirmed.example.invalid/data")
    asyncio.run(svc.update(force=True, base_url_prefix=None))
    assert seen[-1] is None
    assert svc.base_url_prefix == "https://confirmed.example.invalid/data"
    asyncio.run(svc.update(force=True))
    assert seen[-1] == "https://confirmed.example.invalid/data"


def test_import_succeeds_when_companion_knowledge_mkstemp_raises_oserror(
    service: DictionaryBootstrapService, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Failure creating the optional ``knowledge.db`` temp file never blocks ``terms.db`` import."""
    import tempfile

    revision = "1" * 64
    monkeypatch.setattr(
        DictionaryBootstrapService,
        "_validate_terms_db",
        staticmethod(
            lambda _source: SimpleNamespace(revision=revision, source_game_version="3.9.0")
        ),
    )
    bundle = tmp_path / "mkstemp-fail-bundle"
    bundle.mkdir(parents=True)
    source_terms = bundle / "terms.db"
    source_kb = bundle / "knowledge.db"
    source_terms.write_bytes(b"terms-ok")
    _write_real_knowledge_db(source_kb, terms_db_revision=revision)
    original_kb_bytes = source_kb.read_bytes()

    real_mkstemp = tempfile.mkstemp
    failed_kb_mkstemp = 0

    def fail_on_kb_mkstemp(*args, **kwargs):
        nonlocal failed_kb_mkstemp
        prefix = kwargs.get("prefix", "")
        if isinstance(prefix, str) and "knowledge.db" in prefix:
            failed_kb_mkstemp += 1
            raise OSError("simulated disk full during companion KB copy")
        return real_mkstemp(*args, **kwargs)

    monkeypatch.setattr(bootstrap.tempfile, "mkstemp", fail_on_kb_mkstemp)

    snapshot = asyncio.run(service.import_terms_db(source_terms))

    assert failed_kb_mkstemp == 1
    assert snapshot.state == STATE_READY_TERMS_ONLY
    assert snapshot.revision == revision
    assert snapshot.terms_ready is True
    assert snapshot.knowledge_ready is False
    assert not service.knowledge_db_path(revision).exists()
    assert source_terms.read_bytes() == b"terms-ok"
    assert source_kb.read_bytes() == original_kb_bytes
    pointer = json.loads(service.active_path.read_text(encoding="utf-8"))
    assert pointer["terms"] is True and pointer["knowledge"] is False


def _tamper_kb_metadata(knowledge_db: Path, key: str, value: str) -> None:
    """Rewrite one ``kb_metadata`` value, simulating a database from an older Core."""
    import sqlite3

    conn = sqlite3.connect(knowledge_db)
    try:
        conn.execute("UPDATE kb_metadata SET value = ? WHERE key = ?", (value, key))
        conn.commit()
    finally:
        conn.close()


def _counting_builders():
    """Real-file fakes that count how often each build stage runs."""
    from wuwaterm.knowledge_db import compute_terms_db_revision

    builds = {"terms": 0, "knowledge": 0}

    def terms_builder(source, terms_db, *, profile_name=None, source_commit=None) -> int:
        builds["terms"] += 1
        _write_minimal_terms_db(Path(terms_db))
        return 1

    def knowledge_builder(source, knowledge_db, *, terms_db_path=None, profile_name=None):
        builds["knowledge"] += 1
        _write_real_knowledge_db(
            Path(knowledge_db),
            terms_db_revision=compute_terms_db_revision(Path(terms_db_path)),
        )
        return SimpleNamespace(entities=1)

    return builds, terms_builder, knowledge_builder


def test_matching_embedded_knowledge_identity_hits_cache_without_download_or_rebuild(
    tmp_path: Path,
) -> None:
    """Same upstream commit + a knowledge.db current for this Core: no refetch/rebuild."""
    fetcher = _Fetcher()
    builds, terms_builder, knowledge_builder = _counting_builders()
    service = DictionaryBootstrapService(
        data_dir=tmp_path / "data",
        source_fetcher=fetcher,
        terms_builder=terms_builder,
        knowledge_builder=knowledge_builder,
    )

    first = asyncio.run(service.update())
    assert first.state == STATE_READY
    assert builds == {"terms": 1, "knowledge": 1}

    second = asyncio.run(service.update())

    assert second.state == STATE_READY
    assert second.revision == first.revision
    assert second.terms_db == first.terms_db
    assert second.knowledge_db == first.knowledge_db
    assert builds == {"terms": 1, "knowledge": 1}
    assert len(fetcher.calls) == 1


def test_stale_knowledge_fingerprint_rebuilds_in_candidate_and_switches(
    tmp_path: Path,
) -> None:
    """Same upstream commit + stale fingerprint/builder: rebuild knowledge only, then switch."""
    from wuwaterm.knowledge_db import compute_terms_db_revision

    fetcher = _Fetcher()
    builds, terms_builder, knowledge_builder = _counting_builders()
    service = DictionaryBootstrapService(
        data_dir=tmp_path / "data",
        source_fetcher=fetcher,
        terms_builder=terms_builder,
        knowledge_builder=knowledge_builder,
    )
    first = asyncio.run(service.update())
    assert first.state == STATE_READY
    assert first.revision is not None and first.knowledge_db is not None
    old_knowledge = first.knowledge_db
    old_terms = first.terms_db
    assert old_terms is not None
    _tamper_kb_metadata(old_knowledge, "kb_feature_fingerprint", "0" * 64)

    second = asyncio.run(service.update())

    assert second.state == STATE_READY
    assert second.revision is not None and second.revision != first.revision
    # Terms were copied into the candidate, not rebuilt; nothing was refetched.
    assert builds == {"terms": 1, "knowledge": 2}
    assert len(fetcher.calls) == 1
    assert second.terms_db is not None and second.terms_db.is_file()
    assert second.knowledge_db is not None
    assert DictionaryBootstrapService._validate_knowledge_db(
        second.knowledge_db,
        expected_terms_revision=compute_terms_db_revision(second.terms_db),
    )
    # The drifted revision stays on disk untouched; only the pointer moved.
    assert old_knowledge.is_file() and old_terms.is_file()
    pointer = json.loads(service.active_path.read_text(encoding="utf-8"))
    assert pointer["revision"] == second.revision and pointer["knowledge"] is True

    # A stale builder version is drift too: tamper again and update once more.
    # The second candidate carries no source copy, so this drift must reuse
    # the pinned source retained on disk instead of downloading it again.
    _tamper_kb_metadata(second.knowledge_db, "kb_builder_version", "0")
    third = asyncio.run(service.update())
    assert third.state == STATE_READY
    assert third.revision is not None and third.revision != second.revision
    assert builds == {"terms": 1, "knowledge": 3}
    assert len(fetcher.calls) == 1


def test_stale_knowledge_fingerprint_rebuild_failure_preserves_active_revision(
    tmp_path: Path,
) -> None:
    """A failed drift rebuild leaves the active pointer and both old files untouched."""
    from wuwaterm.knowledge_db import compute_terms_db_revision

    knowledge_calls = 0

    def flaky_knowledge(source, knowledge_db, *, terms_db_path=None, profile_name=None):
        nonlocal knowledge_calls
        knowledge_calls += 1
        if knowledge_calls > 1:
            raise RuntimeError("knowledge rebuild failed offline")
        _write_real_knowledge_db(
            Path(knowledge_db),
            terms_db_revision=compute_terms_db_revision(Path(terms_db_path)),
        )
        return SimpleNamespace(entities=1)

    service = DictionaryBootstrapService(
        data_dir=tmp_path / "data",
        source_fetcher=_Fetcher(),
        terms_builder=_terms_builder,
        knowledge_builder=flaky_knowledge,
    )
    first = asyncio.run(service.update())
    assert first.state == STATE_READY
    assert first.revision is not None
    assert first.terms_db is not None and first.knowledge_db is not None
    _tamper_kb_metadata(first.knowledge_db, "kb_feature_fingerprint", "0" * 64)
    tampered_bytes = first.knowledge_db.read_bytes()
    terms_bytes = first.terms_db.read_bytes()

    result = asyncio.run(service.update())

    assert result.state == STATE_ERROR
    assert "knowledge rebuild failed offline" in (result.error or "")
    assert result.revision == first.revision
    assert result.terms_db == first.terms_db
    assert result.knowledge_db == first.knowledge_db
    assert first.knowledge_db.read_bytes() == tampered_bytes
    assert first.terms_db.read_bytes() == terms_bytes
    pointer = json.loads(service.active_path.read_text(encoding="utf-8"))
    assert pointer["revision"] == first.revision and pointer["knowledge"] is True
    # No candidate revision is left behind, and a fresh read still sees the old dictionary.
    assert [entry.name for entry in service.revisions_dir.iterdir()] == [first.revision]
    fresh = DictionaryBootstrapService(data_dir=service.data_dir)
    assert fresh.snapshot().state == STATE_READY
    assert fresh.snapshot().revision == first.revision


def _upgrade_service(
    tmp_path: Path,
) -> tuple[DictionaryBootstrapService, _Fetcher, dict, DictionarySnapshot]:
    """A ready revision plus counting builders, for the schema-drift tests."""
    fetcher = _Fetcher()
    builds, terms_builder, knowledge_builder = _counting_builders()
    service = DictionaryBootstrapService(
        data_dir=tmp_path / "data",
        source_fetcher=fetcher,
        terms_builder=terms_builder,
        knowledge_builder=knowledge_builder,
    )
    first = asyncio.run(service.update())
    assert first.state == STATE_READY
    assert first.terms_db is not None and first.knowledge_db is not None
    return service, fetcher, builds, first


def test_schema2_terms_db_rebuilds_in_candidate_and_switches(tmp_path: Path) -> None:
    """ADR 0027: schema 2 -> 3 keeps ``terms_db_revision`` identical.

    The knowledge identity check therefore still passes on a schema-2 file and
    the old code would call it a cache hit forever, serving a dictionary with
    no Japanese/Korean surfaces. Only an explicit schema check can see the
    upgrade, and the replacement has to happen in a new revision directory:
    on Windows the active file is open by the running client.
    """
    from wuwaterm.db import SCHEMA_VERSION
    from wuwaterm.knowledge_db import compute_terms_db_revision
    from wuwaterm.lookup import TermService

    service, fetcher, builds, first = _upgrade_service(tmp_path)
    old_terms = first.terms_db
    old_knowledge = first.knowledge_db
    assert old_terms is not None and old_knowledge is not None
    # Same term rows, older schema: the revision hash is deliberately unchanged.
    old_revision = compute_terms_db_revision(old_terms)
    _write_schema2_terms_db(old_terms)
    assert compute_terms_db_revision(old_terms) == old_revision
    assert DictionaryBootstrapService._validate_knowledge_db(
        old_knowledge, expected_terms_revision=old_revision
    ), "fixture failed: the schema-2 drift must be invisible to the knowledge check"

    second = asyncio.run(service.update())

    assert second.state == STATE_READY
    assert second.revision is not None and second.revision != first.revision
    assert second.terms_db is not None and second.knowledge_db is not None
    assert builds == {"terms": 2, "knowledge": 2}
    # A complete pinned source is reused, not downloaded again.
    assert len(fetcher.calls) == 1
    current = TermService(second.terms_db)
    try:
        assert current.metadata().get("schema_version") == SCHEMA_VERSION
        assert current.localized_terms_available() is True
    finally:
        current.close()
    assert DictionaryBootstrapService._validate_knowledge_db(
        second.knowledge_db,
        expected_terms_revision=compute_terms_db_revision(second.terms_db),
    )
    # The active pointer switched; the old revision's files were not rewritten.
    pointer = json.loads(service.active_path.read_text(encoding="utf-8"))
    assert pointer["revision"] == second.revision
    assert old_terms.is_file() and old_knowledge.is_file()


def test_schema3_ja_ko_only_terms_rebuild_once(tmp_path: Path) -> None:
    """A nonempty legacy localization table cannot store native zh-Hant."""
    service, _, builds, first = _upgrade_service(tmp_path)
    assert first.terms_db is not None
    _write_minimal_terms_db(first.terms_db, pre_hant=True)

    second = asyncio.run(service.update())
    assert second.state == STATE_READY
    assert second.revision != first.revision
    third = asyncio.run(service.update())
    assert third.state == STATE_READY
    assert third.revision == second.revision
    assert builds["terms"] == 2


def test_schema3_terms_without_localized_rows_rebuilds(tmp_path: Path) -> None:
    """A schema-3 build of the 33-file source: right schema, empty side table."""
    service, _fetcher, builds, first = _upgrade_service(tmp_path)
    assert first.terms_db is not None
    _write_minimal_terms_db(first.terms_db, localized=False)

    second = asyncio.run(service.update())

    assert second.state == STATE_READY
    assert second.revision != first.revision
    assert builds["terms"] == 2


def test_schema_drift_terms_rebuild_failure_preserves_active_revision(
    tmp_path: Path,
) -> None:
    """A failed rebuild removes the candidate and leaves the pointer alone."""
    calls = 0

    def flaky_terms(source, terms_db, *, profile_name=None, source_commit=None) -> int:
        nonlocal calls
        calls += 1
        if calls > 1:
            raise RuntimeError("terms rebuild failed offline")
        _write_minimal_terms_db(Path(terms_db))
        return 1

    service = DictionaryBootstrapService(
        data_dir=tmp_path / "data",
        source_fetcher=_Fetcher(),
        terms_builder=flaky_terms,
        knowledge_builder=_knowledge_builder,
    )
    first = asyncio.run(service.update())
    assert first.state == STATE_READY and first.terms_db is not None
    _write_schema2_terms_db(first.terms_db)
    terms_bytes = first.terms_db.read_bytes()
    pointer_before = service.active_path.read_bytes()

    result = asyncio.run(service.update())

    assert result.state == STATE_ERROR
    assert "terms rebuild failed offline" in (result.error or "")
    assert result.revision == first.revision
    assert result.terms_db == first.terms_db
    assert first.terms_db.read_bytes() == terms_bytes
    assert service.active_path.read_bytes() == pointer_before
    assert [entry.name for entry in service.revisions_dir.iterdir()] == [first.revision]


def test_incomplete_pinned_source_is_refetched(tmp_path: Path) -> None:
    """A source marker from before the 33 -> 35 manifest is not "already fetched".

    The marker is still valid and every file it names is on disk; only the
    manifest grew. Trusting the marker would rebuild the same unlocalized
    dictionary from the same incomplete source forever.
    """
    from wuwaterm.constants import ARIKATSU_REQUIRED_SOURCE_FILES

    service, fetcher, _builds, first = _upgrade_service(tmp_path)
    assert first.revision is not None and first.knowledge_db is not None
    source_dir = service.source_dir(first.revision)
    marker_path = source_dir / SOURCE_MARKER_NAME
    marker = json.loads(marker_path.read_text(encoding="utf-8"))
    # The old HTTP marker: a file map with the 33 pre-localization entries.
    marker["files"] = {
        relative: "0" * 64 for relative in ARIKATSU_REQUIRED_SOURCE_FILES[:-2]
    }
    marker_path.write_text(json.dumps(marker), encoding="utf-8")
    # Force a stage that needs the source: the companion database is gone.
    first.knowledge_db.unlink()

    second = asyncio.run(service.update())

    assert second.state == STATE_READY
    assert len(fetcher.calls) == 2, "the incomplete source was reused"


def test_corrupt_source_marker_is_refetched(tmp_path: Path) -> None:
    """A marker that cannot be parsed proves nothing about the source tree."""
    service, fetcher, _builds, first = _upgrade_service(tmp_path)
    assert first.revision is not None and first.knowledge_db is not None
    marker_path = service.source_dir(first.revision) / SOURCE_MARKER_NAME
    marker_path.write_text("{not json", encoding="utf-8")
    first.knowledge_db.unlink()

    second = asyncio.run(service.update())

    assert second.state == STATE_READY
    assert len(fetcher.calls) == 2, "the corrupt marker was trusted"


def test_import_upgrades_a_same_revision_dictionary_in_a_new_revision(
    service: DictionaryBootstrapService, tmp_path: Path
) -> None:
    """ADR 0027: a schema-3 import over an imported schema-2 file.

    ``terms_db_revision`` is deliberately identical across schema 2 and 3, so
    the target file exists and is readable and the old code published the OLD
    database - the Japanese/Korean surfaces never arrived. Rewriting it in
    place would also hit WinError 32 on Windows while a client has it open.
    """
    from wuwaterm.lookup import TermService

    legacy = tmp_path / "legacy.db"
    _write_schema2_terms_db(legacy)
    first = asyncio.run(service.import_terms_db(legacy))
    assert first.revision is not None and first.terms_db is not None
    old_terms = first.terms_db

    upgraded = tmp_path / "upgraded.db"
    _write_minimal_terms_db(upgraded)

    second = asyncio.run(service.import_terms_db(upgraded))

    assert second.revision is not None
    assert second.revision.startswith(f"{first.revision}-r")
    assert second.terms_db is not None and second.terms_db != old_terms
    kept = TermService(old_terms)
    try:
        assert kept.metadata().get("schema_version") == "2", "the old file was rewritten"
    finally:
        kept.close()
    current = TermService(second.terms_db)
    try:
        assert current.localized_terms_available() is True
    finally:
        current.close()
    pointer = json.loads(service.active_path.read_text(encoding="utf-8"))
    assert pointer["revision"] == second.revision


def test_validate_knowledge_db_rejects_internally_corrupt_kb_with_intact_metadata(
    tmp_path: Path,
) -> None:
    """Metadata and table names intact but a damaged internal page: not valid."""
    import sqlite3

    kb = tmp_path / "knowledge.db"
    revision = "a" * 64
    _write_real_knowledge_db(kb, terms_db_revision=revision)
    assert DictionaryBootstrapService._validate_knowledge_db(
        kb, expected_terms_revision=revision
    )

    conn = sqlite3.connect(kb)
    try:
        rootpage = conn.execute(
            "SELECT rootpage FROM sqlite_master WHERE name = 'kb_entities'"
        ).fetchone()[0]
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        metadata_before = dict(
            conn.execute("SELECT key, value FROM kb_metadata").fetchall()
        )
    finally:
        conn.close()
    offset = (int(rootpage) - 1) * int(page_size)
    damaged = bytearray(kb.read_bytes())
    assert len(damaged) > offset + 64
    damaged[offset : offset + 64] = b"\xff" * 64
    kb.write_bytes(bytes(damaged))

    # The identity rows themselves are untouched: only quick_check can see this.
    conn = sqlite3.connect(f"{kb.resolve().as_uri()}?mode=ro", uri=True)
    try:
        metadata_after = dict(conn.execute("SELECT key, value FROM kb_metadata").fetchall())
    finally:
        conn.close()
    assert metadata_after == metadata_before
    assert not DictionaryBootstrapService._validate_knowledge_db(
        kb, expected_terms_revision=revision
    )


def test_validate_knowledge_db_rejects_unmerged_transaction_sidecars(tmp_path: Path) -> None:
    """A standalone artifact with -wal/-journal state beside it is not validated as-is."""
    kb = tmp_path / "knowledge.db"
    revision = "b" * 64
    _write_real_knowledge_db(kb, terms_db_revision=revision)
    assert DictionaryBootstrapService._validate_knowledge_db(
        kb, expected_terms_revision=revision
    )

    for suffix in ("-wal", "-journal"):
        sidecar = kb.with_name(kb.name + suffix)
        sidecar.write_bytes(b"unmerged")
        assert not DictionaryBootstrapService._validate_knowledge_db(
            kb, expected_terms_revision=revision
        )
        sidecar.unlink()
    assert DictionaryBootstrapService._validate_knowledge_db(
        kb, expected_terms_revision=revision
    )


def test_drift_rebuild_progress_keeps_original_active_until_failure(tmp_path: Path) -> None:
    """Active is an imported revision; a drifted pinned cache must not leak into progress."""
    from wuwaterm.knowledge_db import compute_terms_db_revision

    pinned = _pinned_commit()
    data_dir = tmp_path / "data"
    pinned_dir = data_dir / "revisions" / pinned
    pinned_dir.mkdir(parents=True)
    _write_minimal_terms_db(pinned_dir / "terms.db")
    _write_real_knowledge_db(
        pinned_dir / "knowledge.db",
        terms_db_revision=compute_terms_db_revision(pinned_dir / "terms.db"),
    )
    _tamper_kb_metadata(pinned_dir / "knowledge.db", "kb_feature_fingerprint", "0" * 64)
    pinned_source = pinned_dir / "source"
    pinned_source.mkdir()
    (pinned_source / ".wuwaterm-source.json").write_text("{}", encoding="utf-8")

    imported_dir = data_dir / "revisions" / "importedrev"
    imported_dir.mkdir(parents=True)
    _write_minimal_terms_db(imported_dir / "terms.db")
    imported_terms_bytes = (imported_dir / "terms.db").read_bytes()
    (data_dir / ACTIVE_FILE_NAME).write_text(
        json.dumps(
            {
                "format": 1,
                "revision": "importedrev",
                "terms": True,
                "knowledge": False,
                "source_game_version": "3.9.0",
            }
        ),
        encoding="utf-8",
    )

    def failing_knowledge(source, knowledge_db, *, terms_db_path=None, profile_name=None):
        raise RuntimeError("rebuild failed offline")

    service = DictionaryBootstrapService(
        data_dir=data_dir,
        source_fetcher=_Fetcher(),
        terms_builder=_terms_builder,
        knowledge_builder=failing_knowledge,
    )
    recorded: list[tuple[str, str | None, Path | None, Path | None]] = []

    def record(progress) -> None:
        snapshot = service.snapshot()
        recorded.append(
            (progress.state, snapshot.revision, snapshot.terms_db, snapshot.knowledge_db)
        )

    service.add_progress_listener(record)

    result = asyncio.run(service.update())

    assert result.state == STATE_ERROR
    assert "rebuild failed offline" in (result.error or "")
    # Every progress snapshot described the imported active revision only:
    # the unverified candidate/pinned paths never became the runtime snapshot.
    assert recorded
    imported_terms = imported_dir / "terms.db"
    for _state, revision, terms_db, knowledge_db in recorded:
        assert revision == "importedrev"
        assert terms_db == imported_terms
        assert knowledge_db is None
    pointer = json.loads(service.active_path.read_text(encoding="utf-8"))
    assert pointer["revision"] == "importedrev" and pointer["knowledge"] is False
    assert imported_terms.read_bytes() == imported_terms_bytes
    assert sorted(entry.name for entry in service.revisions_dir.iterdir()) == sorted(
        ["importedrev", pinned]
    )


def test_publish_retries_a_transient_replace_sharing_error(
    service: DictionaryBootstrapService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A momentary NTFS sharing violation on ``active.json`` is retried."""
    real_replace = os.replace
    failures = 2
    attempts: list[int] = []
    sleeps: list[float] = []

    def flaky_replace(src, dst) -> None:
        if Path(dst) == service.active_path and len(attempts) < failures:
            attempts.append(1)
            raise PermissionError(5, "sharing violation")
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", flaky_replace)
    monkeypatch.setattr(bootstrap.time, "sleep", sleeps.append)

    snapshot = service._publish(
        "rev-retry", terms=True, knowledge=False, source_game_version=None
    )

    assert len(attempts) == failures
    assert len(sleeps) == failures
    assert sum(sleeps) <= 0.25
    assert snapshot.revision == "rev-retry"
    pointer = json.loads(service.active_path.read_text(encoding="utf-8"))
    assert pointer["revision"] == "rev-retry"


def test_publish_raises_after_persistent_replace_failures(
    service: DictionaryBootstrapService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pointer that never becomes replaceable still fails loudly."""
    attempts: list[int] = []
    sleeps: list[float] = []

    def blocked_replace(src, dst) -> None:
        attempts.append(1)
        raise PermissionError(5, "sharing violation")

    monkeypatch.setattr(os, "replace", blocked_replace)
    monkeypatch.setattr(bootstrap.time, "sleep", sleeps.append)

    with pytest.raises(PermissionError):
        service._publish("rev-blocked", terms=True, knowledge=False, source_game_version=None)

    assert len(attempts) == bootstrap._ACTIVE_REPLACE_ATTEMPTS
    assert sum(sleeps) <= 0.25
    assert not service.active_path.exists()
    assert list(service.data_dir.glob(f".{ACTIVE_FILE_NAME}.*")) == []


def test_cancel_during_replace_backoff_stops_publication(
    service: DictionaryBootstrapService, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelling between replace attempts aborts instead of publishing late.

    The cancel lock must be free while the retry backs off; holding it for the
    whole ladder both blocks ``cancel_update()`` and can still replace the
    pointer after the user cancelled.
    """
    assert asyncio.run(service.update()).state == STATE_READY
    old_pointer = json.dumps(
        {"format": 1, "revision": "old-rev", "terms": True, "knowledge": False}
    )
    service.active_path.write_text(old_pointer, encoding="utf-8")

    real_replace = os.replace
    failures: list[int] = []
    replacements: list[int] = []

    def flaky_replace(src, dst) -> None:
        if Path(dst) == service.active_path:
            if not failures:
                failures.append(1)
                raise PermissionError(5, "sharing violation")
            replacements.append(1)
        real_replace(src, dst)

    cancel_results: list[bool] = []

    def cancelling_sleep(delay: float) -> None:
        # The lock must be free here; the old code held it across the backoff.
        if not service._cancel_lock.acquire(blocking=False):
            cancel_results.append(False)
            return
        service._cancel_lock.release()
        cancel_results.append(service.cancel_update())

    monkeypatch.setattr(os, "replace", flaky_replace)
    monkeypatch.setattr(bootstrap.time, "sleep", cancelling_sleep)

    result = asyncio.run(service.update())

    assert cancel_results == [True]
    assert len(failures) == 1
    assert replacements == []
    assert result.state == STATE_UNREADY
    assert service.active_path.read_text(encoding="utf-8") == old_pointer
    assert list(service.data_dir.glob(f".{ACTIVE_FILE_NAME}.*")) == []
