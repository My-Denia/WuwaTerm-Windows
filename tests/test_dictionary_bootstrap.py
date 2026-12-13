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


def _terms_builder(source: Path, terms_db: Path, *, profile_name=None, source_commit=None) -> int:
    Path(terms_db).write_bytes(b"terms")
    return 7


def _knowledge_builder(source: Path, knowledge_db: Path, *, terms_db_path=None, profile_name=None):
    Path(knowledge_db).write_bytes(b"knowledge")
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
    terms.write_bytes(b"terms")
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

    chunk1_delivered = threading.Event()
    release_chunk2 = threading.Event()
    chunks_yielded: list[int] = []
    terms_built: list[Path] = []
    progress_states: list[str] = []

    class _SlowChunkStream(httpx.SyncByteStream):
        def __iter__(self):
            chunks_yielded.append(1)
            chunk1_delivered.set()
            yield b'{"k":"v"'
            release_chunk2.wait(timeout=5.0)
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
        assert await asyncio.to_thread(chunk1_delivered.wait, 5.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release_chunk2.set()
        if svc._task is not None:
            await asyncio.gather(svc._task, return_exceptions=True)

    asyncio.run(scenario())

    assert terms_built == []
    assert svc.snapshot().state == STATE_UNREADY
    assert svc.snapshot().terms_ready is False
    assert not svc.active_path.exists()
    assert STATE_CANCELLED in progress_states
