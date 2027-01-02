"""Focused unit tests for ``TranslationMemoryDialog`` async writes, zero-debounce
search, exact entry_id binding, and clean handle release."""

from __future__ import annotations

import errno
import os
import sqlite3
from threading import Event, current_thread, get_ident
from time import monotonic, sleep

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from wuwaterm_client import strings
from wuwaterm_client import translation_memory as tm
from wuwaterm_client.ui.tm_dialog import TranslationMemoryDialog

STAMP = "2026-11-27T00:00:00Z"


def _until(condition, timeout: float = 3.0) -> None:
    deadline = monotonic() + timeout
    while not condition():
        assert monotonic() < deadline
        QApplication.processEvents()
        sleep(0.001)


def _loaded(dialog: TranslationMemoryDialog) -> None:
    _until(lambda: dialog.count_label.text() != strings.STATUS_LOADING and dialog._pending_write is None)


@pytest.fixture
def memory(tmp_path):
    return tm.TranslationMemory(tmp_path / "tm.sqlite3", clock=lambda: STAMP)


def test_dialog_writes_run_off_gui_thread(qapp, memory, monkeypatch) -> None:
    memory.add("初始原文", "Initial target", "en")
    threads: set[int] = set()
    real_connect = sqlite3.connect

    def traced_connect(*args, **kwargs):
        threads.add(get_ident())
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", traced_connect)
    dialog = TranslationMemoryDialog(memory)
    try:
        _loaded(dialog)
        # 1. Add runs off GUI thread.
        dialog.source_edit.setText("新增原文")
        dialog.target_edit.setText("Added target")
        dialog.submit_button.click()
        _loaded(dialog)
        assert dialog.notice_label.text() == strings.TM_NOTICE_ADDED
        assert dialog.table.model().rowCount() == 2

        # 2. Update runs off GUI thread.
        _until(dialog.edit_button.isEnabled)
        dialog.edit_button.click()
        dialog.target_edit.setText("Updated target")
        dialog.submit_button.click()
        _loaded(dialog)
        assert dialog.notice_label.text() == strings.TM_NOTICE_UPDATED

        # 3. Remove runs off GUI thread.
        _until(dialog.remove_button.isEnabled)

        def confirm_remove():
            next(b for b in QApplication.activeModalWidget().buttons() if b.text() == strings.TM_REMOVE).click()

        QTimer.singleShot(0, confirm_remove)
        dialog.remove_button.click()
        _loaded(dialog)
        assert dialog.notice_label.text() == strings.TM_NOTICE_REMOVED
        assert dialog.table.model().rowCount() == 1

        # 4. Clear runs off GUI thread (total count already cached from load).
        def confirm_clear():
            next(b for b in QApplication.activeModalWidget().buttons() if b.text() == strings.TM_CLEAR_CONFIRM).click()

        QTimer.singleShot(0, confirm_clear)
        dialog.clear_button.click()
        _loaded(dialog)
        assert dialog.notice_label.text() == strings.TM_NOTICE_CLEARED
        assert dialog.table.model().rowCount() == 0

        assert threads and get_ident() not in threads
    finally:
        dialog.close()


def test_dialog_zero_debounce_dispatches_search_immediately(qapp, memory, monkeypatch) -> None:
    memory.add("今汐", "Jinhsi", "en")
    dialog = TranslationMemoryDialog(memory)
    try:
        _loaded(dialog)
        dispatched: list[tuple] = []
        original_search = dialog._reader.search

        def spy_search(*filters):
            dispatched.append(filters)
            return original_search(*filters)

        monkeypatch.setattr(dialog._reader, "search", spy_search)
        dialog.search_edit.setText("今")
        dialog.search_edit.setText("今汐")
        # Both keystrokes dispatch synchronously with zero debounce delay.
        assert [call[0] for call in dispatched] == ["今", "今汐"]
        _loaded(dialog)
        assert dialog.table.model().rowCount() == 1
    finally:
        dialog.close()


def test_dialog_write_failure_restores_state_without_overwriting_newer_load(qapp, memory, monkeypatch) -> None:
    memory.add("重复原文", "重复译文", "en")
    memory.add("今汐", "Jinhsi", "en")
    dialog = TranslationMemoryDialog(memory)
    try:
        _loaded(dialog)
        before_text = dialog.count_label.text()
        assert before_text == strings.TM_ENTRY_COUNT.format(n=2)

        # (a) Duplicate update failure restores count_label, re-enables buttons, keeps edit draft.
        dialog.table.selectRow(0)
        _until(dialog.edit_button.isEnabled)
        dialog.edit_button.click()
        dialog.source_edit.setText("重复原文")
        dialog.target_edit.setText("重复译文")
        dialog.submit_button.click()
        _until(lambda: dialog._pending_write is None)
        assert dialog.form_error.text() == strings.TM_NOTICE_DUPLICATE
        assert dialog.count_label.text() == before_text
        assert dialog.submit_button.isEnabled()
        assert dialog.source_edit.text() == "重复原文"
        dialog.cancel_edit_button.click()

        # (b) Failing write while a newer search load starts must NOT clobber the newer load's label.
        entered, release = Event(), Event()

        def failing_add(*args, **kwargs):
            entered.set()
            assert release.wait(3)
            raise OSError(errno.ENOSPC, "disk full")

        monkeypatch.setattr(memory, "add", failing_add)
        dialog.source_edit.setText("新条目")
        dialog.target_edit.setText("New entry")
        dialog.submit_button.click()
        assert entered.wait(2)
        # User starts a new search while the write is blocked on the worker.
        dialog.search_edit.setText("今汐")
        release.set()
        _loaded(dialog)
        assert strings.TM_SAVE_FAILED.format(reason="disk full") == dialog.form_error.text()
        assert dialog.count_label.text() == strings.TM_FILTERED_COUNT.format(n=1, total=2)
        assert dialog.submit_button.isEnabled()

        # (c) Remove failure displays danger banner and restores count_label.
        monkeypatch.setattr(
            memory, "remove", lambda _entry_id: (_ for _ in ()).throw(OSError(errno.EROFS, "readonly")),
        )
        dialog.table.selectRow(0)
        _until(dialog.remove_button.isEnabled)
        filtered_text = dialog.count_label.text()
        monkeypatch.setattr(dialog, "_ask", lambda *args: True)
        dialog.remove_button.click()
        _until(lambda: dialog._pending_write is None)
        assert strings.TM_SAVE_FAILED.format(reason="readonly") in dialog.banner.message_text
        assert dialog.count_label.text() == filtered_text
        assert dialog.remove_button.isEnabled()
    finally:
        dialog.close()


def test_dialog_full_store_refusal_runs_off_gui_thread(qapp, memory, monkeypatch) -> None:
    memory.add("甲", "A", "en")
    monkeypatch.setattr(tm, "MAX_TM_ENTRIES", 1)
    dialog = TranslationMemoryDialog(memory)
    try:
        _loaded(dialog)
        dialog.source_edit.setText("乙")
        dialog.target_edit.setText("B")
        dialog.submit_button.click()
        _until(lambda: dialog._pending_write is None)
        assert dialog.form_error.text() == strings.TM_LIST_FULL
        assert dialog.count_label.text() == strings.TM_ENTRY_COUNT.format(n=1)
        assert len(memory) == 1
    finally:
        dialog.close()


def test_dialog_selection_binds_displayed_entry_id_against_external_inserts(qapp, memory, monkeypatch) -> None:
    older = memory.add("旧条目", "Older", "en")
    newer = memory.add("新条目", "Newer", "en")
    dialog = TranslationMemoryDialog(memory)
    try:
        _loaded(dialog)
        model = dialog.table.model()
        assert model.index(0, 0).data() == "新条目"
        assert model.index(1, 0).data() == "旧条目"

        # External writer inserts three newer rows, shifting live offsets by +3.
        for i in range(3):
            memory.add(f"外部新增{i}", f"External {i}", "en")

        # Clicking row 1 must stay bound to `older` (displayed at row 1), never drift to `newer`.
        dialog.table.selectRow(1)
        _until(dialog.edit_button.isEnabled)
        assert dialog._selected is not None and dialog._selected.id == older.id
        assert f"ID {older.id}" in dialog.details_label.text()

        # Removing removes `older`, leaving `newer` intact.
        monkeypatch.setattr(dialog, "_ask", lambda *args: True)
        dialog.remove_button.click()
        _loaded(dialog)
        assert memory.entry(older.id) is None
        assert memory.entry(newer.id) is not None
    finally:
        dialog.close()


def test_dialog_close_releases_db_handle_for_immediate_rename(qapp, memory, tmp_path) -> None:
    memory.add("今汐共鸣解放", "Jinhsi Resonance Liberation", "en")
    dialog = TranslationMemoryDialog(memory)
    _loaded(dialog)
    dialog.search_edit.setText("共鸣解放")
    _loaded(dialog)
    rows = dialog._reader.rows
    worker = dialog._reader.pool.submit(current_thread).result(timeout=1)
    assert rows is not None and rows.db is not None
    assert not rows.db.in_transaction

    dialog.close()
    _until(lambda: not worker.is_alive(), timeout=0.5)
    assert rows.db is None

    renamed = tmp_path / "tm_renamed.sqlite3"
    os.replace(memory.path, renamed)
    assert renamed.exists() and not memory.path.exists()


def _load_row(model, row: int) -> None:
    model.data(model.index(row, 0))
    _until(lambda: model.entry_id_at(row) is not None)


def test_dialog_virtual_window_keeps_selection_and_reloads_cleanly_on_external_insert(qapp, memory) -> None:
    # Seed 508 rows with the same timestamp so row 96 maps to ID 412 (508 - 96).
    with memory._write_transaction() as conn:
        conn.execute("DROP TRIGGER tm_entries_ai")
        conn.executemany(
            tm._INSERT,
            [
                {
                    "direction": "en",
                    "source_text": f"entry {i}",
                    "target_text": f"target {i}",
                    "prev_source_hash": None,
                    "next_source_hash": None,
                    "origin": "human_confirmed",
                    "terms_db_revision": None,
                    "game_version": None,
                    "note": "",
                    "use_count": 1,
                    "created_at": STAMP,
                    "updated_at": STAMP,
                    "source_hash": f"{i:064x}",
                    "source_norm": f"entry {i}",
                    "source_masked": f"entry {i}",
                    "source_fold": f"entry {i}",
                    "target_fold": f"target {i}",
                }
                for i in range(1, 509)
            ],
        )
        conn.execute(tm._FTS_TRIGGER_AI)
        conn.execute("INSERT INTO tm_fts(tm_fts) VALUES('rebuild')")

    dialog = TranslationMemoryDialog(memory)
    try:
        _loaded(dialog)
        model = dialog.table.model()
        assert model.rowCount() == 508 and model.resident_page_count == 1

        # Fetch page 1 (rows 96..191) on demand and select row 96 (ID 412).
        _load_row(model, 96)
        assert model.entry_id_at(96) == 412
        dialog.table.selectRow(96)
        _until(dialog.edit_button.isEnabled)
        assert dialog._selected is not None and dialog._selected.id == 412

        # Fetch two more pages; selection remains pinned to ID 412.
        for row in (192, 288):
            _load_row(model, row)
        assert dialog._selected is not None and dialog._selected.id == 412

        # External writer inserts 1 row -> next page fetch detects stale data_version,
        # reloads cleanly to 509 total, and clears stale selection.
        old_rows = dialog._reader.rows
        memory.add("external newest", "外部最新", "en")
        model.data(model.index(384, 0))
        _until(lambda: dialog._reader.rows is not old_rows)
        _loaded(dialog)
        assert model.rowCount() == 509 and model.resident_page_count == 1
        assert dialog.count_label.text() == strings.TM_ENTRY_COUNT.format(n=509)
        assert dialog._selected is None
        assert dialog._selected_row() is None
        assert dialog.details_label.text() == strings.TM_DETAILS_NONE
        assert not dialog.edit_button.isEnabled()
        assert not dialog.remove_button.isEnabled()
    finally:
        dialog.close()


def test_dialog_close_preserves_already_accepted_write_behind_blocked_worker(qapp, memory) -> None:
    memory.add("existing", "已有", "en")
    dialog = TranslationMemoryDialog(memory)
    _loaded(dialog)
    rows = dialog._reader.rows
    worker = dialog._reader.pool.submit(current_thread).result(timeout=1)

    entered, release = Event(), Event()

    def block_worker() -> None:
        entered.set()
        assert release.wait(3)

    # Block the single worker thread so the accepted write sits queued when close() fires.
    dialog._reader.pool.submit(block_worker)
    assert entered.wait(2)

    dialog.source_edit.setText("关窗不丢失")
    dialog.target_edit.setText("Must persist")
    dialog.submit_button.click()
    assert dialog._pending_write is not None

    # Closing immediately must not drop the accepted write or deadlock the GUI thread.
    dialog.close()
    assert dialog._reader.stopped
    release.set()
    _until(lambda: not worker.is_alive())

    assert rows.db is None
    saved = memory.entries(query="关窗不丢失")
    assert len(saved) == 1 and saved[0].target_text == "Must persist"


def test_dialog_inflight_write_locks_form_and_preserves_modified_draft(qapp, memory, monkeypatch) -> None:
    memory.add("初始条目", "Initial", "en")
    dialog = TranslationMemoryDialog(memory)
    try:
        _loaded(dialog)
        dialog.table.selectRow(0)
        _until(dialog.edit_button.isEnabled)

        entered, release = Event(), Event()
        real_add = memory.add

        def slow_add(*args, **kwargs):
            entered.set()
            assert release.wait(3)
            return real_add(*args, **kwargs)

        monkeypatch.setattr(memory, "add", slow_add)
        dialog.source_edit.setText("提交中条目")
        dialog.target_edit.setText("Saving entry")
        dialog.submit_button.click()
        assert entered.wait(2)

        # Form inputs and double-click editing are locked while the write is in flight.
        for widget in (dialog.source_edit, dialog.target_edit, dialog.terms_edit,
                       dialog.game_edit, dialog.note_edit, dialog.direction_combo):
            assert not widget.isEnabled()
        dialog._edit_selected()
        assert dialog._editing is None

        # Even if the draft is changed programmatically before completion, completion must not wipe it.
        dialog.source_edit.setText("刚输入的新草稿")
        release.set()
        _loaded(dialog)

        assert memory.entries(query="提交中条目")
        assert dialog.source_edit.text() == "刚输入的新草稿"
        for widget in (dialog.source_edit, dialog.target_edit, dialog.terms_edit,
                       dialog.game_edit, dialog.note_edit, dialog.direction_combo):
            assert widget.isEnabled()
    finally:
        dialog.close()


def test_dialog_reuses_reader_connection_across_searches_and_releases_on_close(qapp, memory, tmp_path) -> None:
    memory.add("今汐施放共鸣解放", "After Jinhsi casts Resonance Liberation", "en")
    memory.add("Kelvin 温标", "Kelvin scale", "en")
    dialog = TranslationMemoryDialog(memory)
    _loaded(dialog)
    first_rows = dialog._reader.rows
    first_db = first_rows.db
    assert first_db is not None and not first_db.in_transaction

    for query, expected_rows in (("今汐", 1), ("共鸣解放", 1), ("kelvin", 1), ("After", 1)):
        dialog.search_edit.setText(query)
        _loaded(dialog)
        assert dialog.table.model().rowCount() == expected_rows
        assert dialog._reader.rows is not first_rows
        assert dialog._reader.rows.db is first_db
        assert not first_db.in_transaction
    assert first_rows.db is None

    final_rows = dialog._reader.rows
    worker = dialog._reader.pool.submit(current_thread).result(timeout=1)
    dialog.close()
    _until(lambda: not worker.is_alive(), timeout=0.5)
    assert final_rows.db is None

    renamed = tmp_path / "tm_reused_renamed.sqlite3"
    os.replace(memory.path, renamed)
    assert renamed.exists() and not memory.path.exists()


def _seed_same_stamp_k(memory: tm.TranslationMemory, count: int) -> None:
    with memory._write_transaction() as conn:
        conn.execute("DROP TRIGGER tm_entries_ai")
        conn.executemany(
            tm._INSERT,
            [
                {
                    "direction": "en",
                    "source_text": "k",
                    "target_text": f"t{i}",
                    "prev_source_hash": None,
                    "next_source_hash": None,
                    "origin": "human_confirmed",
                    "terms_db_revision": None,
                    "game_version": None,
                    "note": "",
                    "use_count": 1,
                    "created_at": STAMP,
                    "updated_at": STAMP,
                    "source_hash": f"{i:064x}",
                    "source_norm": "k",
                    "source_masked": "k",
                    "source_fold": "k",
                    "target_fold": f"t{i}",
                }
                for i in range(1, count + 1)
            ],
        )
        conn.execute(tm._FTS_TRIGGER_AI)
        conn.execute("INSERT INTO tm_fts(tm_fts) VALUES('rebuild')")


def test_dialog_filtered_external_insert_reloads_without_wrong_delete_or_duplicate_id(qapp, memory) -> None:
    _seed_same_stamp_k(memory, 577)
    dialog = TranslationMemoryDialog(memory)
    try:
        _loaded(dialog)
        dialog.search_edit.setText("k")
        _loaded(dialog)
        model = dialog.table.model()
        assert model.rowCount() == 577 and model.resident_page_count == 1
        assert dialog.count_label.text() == strings.TM_FILTERED_COUNT.format(n=577, total=577)
        old_rows = dialog._reader.rows

        # Second connection inserts ID 578 with the same timestamp.
        inserted = memory.add("k", "t578", "en")
        assert inserted.id == 578

        # Trigger page 1 fetch -> detects stale data_version and reloads cleanly.
        model.data(model.index(96, 0))
        _until(lambda: dialog._reader.rows is not old_rows)
        _loaded(dialog)

        assert model.rowCount() == 578 and model.resident_page_count == 1
        assert dialog.count_label.text() == strings.TM_FILTERED_COUNT.format(n=578, total=578)
        assert dialog._selected is None
        assert not dialog.edit_button.isEnabled()
        assert not dialog.remove_button.isEnabled()

        # Fetch page 1 (rows 96..191) and page 2 (rows 192..287) via keyset: zero duplicate IDs.
        page0_ids = [model.entry_id_at(i) for i in range(96)]
        _load_row(model, 96)
        page1_ids = [model.entry_id_at(i) for i in range(96, 192)]
        assert page0_ids == list(range(578, 482, -1))
        assert page1_ids == list(range(482, 386, -1))
        assert not (set(page0_ids) & set(page1_ids))

        _load_row(model, 192)
        assert [model.entry_id_at(i) for i in range(192, 288)] == list(range(386, 290, -1))

        # Selecting row 96 binds strictly to displayed ID 482.
        dialog.table.selectRow(96)
        _until(dialog.remove_button.isEnabled)
        assert model.entry_id_at(96) == 482
        assert dialog._selected is not None and dialog._selected.id == 482
    finally:
        dialog.close()


def test_dialog_filtered_external_delete_reloads_and_fetches_to_end_without_holes(qapp, memory) -> None:
    _seed_same_stamp_k(memory, 577)
    dialog = TranslationMemoryDialog(memory)
    try:
        _loaded(dialog)
        dialog.search_edit.setText("k")
        _loaded(dialog)
        model = dialog.table.model()
        assert model.rowCount() == 577
        old_rows = dialog._reader.rows

        # Second connection deletes 10 oldest rows (IDs 1..10), leaving 567 rows.
        with sqlite3.connect(memory.path) as writer:
            writer.execute("DELETE FROM tm_entries WHERE id <= 10")
            writer.commit()

        # Next page fetch detects stale data_version and reloads cleanly.
        model.data(model.index(96, 0))
        _until(lambda: dialog._reader.rows is not old_rows)
        _loaded(dialog)

        assert dialog.count_label.text() == strings.TM_FILTERED_COUNT.format(n=567, total=567)
        assert model.rowCount() == 567

        # Fetch all remaining pages to exact end (567 rows, IDs 577..11).
        for start in range(96, 567, tm.ManagerRows.PAGE):
            _load_row(model, start)
        assert [model.entry_id_at(i) for i in range(480, 567)] == list(range(97, 10, -1))
        assert model.data(model.index(566, 1)) == "t11"
    finally:
        dialog.close()


def test_dialog_stale_during_failed_write_reloads_and_preserves_form_and_error(qapp, memory) -> None:
    _seed_same_stamp_k(memory, 577)
    dialog = TranslationMemoryDialog(memory)
    try:
        _loaded(dialog)
        dialog.search_edit.setText("k")
        _loaded(dialog)
        model = dialog.table.model()
        assert model.rowCount() == 577
        old_rows = dialog._reader.rows

        # Fill form with a draft that fails with tm_duplicate_entry.
        dialog.source_edit.setText("k")
        dialog.target_edit.setText("t578")

        # Second connection inserts ID 578, then trigger a page fetch immediately followed by a failing write.
        inserted = memory.add("k", "t578", "en")
        assert inserted.id == 578
        model.data(model.index(96, 0))

        def fail_duplicate():
            raise tm.TmError("tm_duplicate_entry")

        dialog._start_write("add", fail_duplicate, form=dialog._form_snapshot())
        _until(lambda: dialog._pending_write is None)
        _until(lambda: dialog._reader.rows is not old_rows)
        _loaded(dialog)

        # Reloaded to 578 rows, form draft & error preserved.
        assert dialog.count_label.text() == strings.TM_FILTERED_COUNT.format(n=578, total=578)
        assert dialog.source_edit.text() == "k"
        assert dialog.target_edit.text() == "t578"
        assert dialog.form_error.text() == strings.TM_NOTICE_DUPLICATE

        _load_row(model, 96)
        assert model.entry_id_at(96) == 482
        assert model.data(model.index(96, 1)) == "t482"
    finally:
        dialog.close()


def test_dialog_over_1000_filtered_matches_displays_exact_count_and_pages_without_offset(
    qapp, memory, monkeypatch
) -> None:
    _seed_same_stamp_k(memory, 1150)
    offset_sql: list[str] = []
    real_connect = sqlite3.connect

    def traced_connect(*args, **kwargs):
        db = real_connect(*args, **kwargs)
        db.set_trace_callback(lambda sql: offset_sql.append(sql) if "OFFSET" in sql.upper() else None)
        return db

    monkeypatch.setattr(sqlite3, "connect", traced_connect)
    dialog = TranslationMemoryDialog(memory)
    try:
        _loaded(dialog)
        # Unfiltered displays exact total (1150).
        assert dialog.count_label.text() == strings.TM_ENTRY_COUNT.format(n=1150)
        dialog.search_edit.setText("k")
        _loaded(dialog)
        model = dialog.table.model()
        assert dialog.count_label.text() == strings.TM_FILTERED_COUNT.format(n=1150, total=1150)
        assert model.rowCount() == 1150 and model.resident_page_count == 1

        # Sequential paging fetches pages via pure keyset without OFFSET.
        _load_row(model, 96)
        assert model.entry_id_at(0) == 1150 and model.entry_id_at(96) == 1054 and model.entry_id_at(191) == 959
        assert offset_sql == []
    finally:
        dialog.close()


def test_dialog_deep_locate_edit_and_reselect_past_1000_rows(qapp, memory) -> None:
    _seed_same_stamp_k(memory, 2600)
    dialog = TranslationMemoryDialog(memory)
    dialog.show()
    try:
        _loaded(dialog)
        dialog.search_edit.setText("k")
        _loaded(dialog)
        model = dialog.table.model()
        assert model.rowCount() == 2600
        assert dialog.count_label.text() == strings.TM_FILTERED_COUNT.format(n=2600, total=2600)

        # Select row 2,450 (ID 150, well past the old 1,000-row locate cap) while its page is unloaded.
        target_row, target_id = 2450, 150
        dialog.table.selectRow(target_row)
        _until(lambda: dialog._selected is not None and dialog._selected.id == target_id)
        _until(dialog.edit_button.isEnabled)
        assert model.entry_id_at(target_row) == target_id
        assert dialog.details_label.text().startswith(f"ID {target_id} ")

        # Edit and save: clock keeps STAMP so ID 150 stays at row 2,450 and must re-locate & scroll into view.
        dialog.edit_button.click()
        dialog.target_edit.setText("edited-deep-150")
        dialog.submit_button.click()
        _loaded(dialog)
        _until(lambda: dialog._selected is not None and dialog._selected.id == target_id)

        assert dialog.notice_label.text() == strings.TM_NOTICE_UPDATED
        assert dialog._selected_row() == target_row
        assert model.entry_id_at(target_row) == target_id
        assert model.data(model.index(target_row, 1)) == "edited-deep-150"
        assert model.resident_page_count <= model.MAX_CACHED_PAGES
        rect = dialog.table.visualRect(model.index(target_row, 0))
        assert dialog.table.viewport().rect().intersects(rect)
    finally:
        dialog.close()


def test_dialog_long_scroll_keeps_lru_cache_bounded_and_cleans_up_on_filter_and_close(qapp, memory) -> None:
    _seed_same_stamp_k(memory, 2600)
    dialog = TranslationMemoryDialog(memory)
    try:
        _loaded(dialog)
        model = dialog.table.model()
        assert model.rowCount() == 2600
        page_size = tm.ManagerRows.PAGE
        total_pages = (2600 + page_size - 1) // page_size
        assert total_pages > model.MAX_CACHED_PAGES * 3

        # Scroll through all 28 pages sequentially: resident cache stays strictly bounded at MAX_CACHED_PAGES.
        for p in range(total_pages):
            row = p * page_size
            _load_row(model, row)
            assert model.entry_id_at(row) == 2600 - row
            assert model.resident_page_count <= model.MAX_CACHED_PAGES

        assert model.resident_page_count == model.MAX_CACHED_PAGES
        # Oldest page (page 0) was evicted during long scroll, and reloads cleanly when revisited.
        assert 0 not in model._pages
        _load_row(model, 0)
        assert model.entry_id_at(0) == 2600
        assert model.resident_page_count == model.MAX_CACHED_PAGES

        # Switching filter resets cache cleanly.
        dialog.search_edit.setText("t2599")
        _loaded(dialog)
        assert model.rowCount() == 1 and model.resident_page_count == 1
        assert model.entry_id_at(0) == 2599
    finally:
        worker = dialog._reader.pool.submit(current_thread).result(timeout=1)
        rows = dialog._reader.rows
        dialog.close()
        assert model.resident_page_count == 0
        assert model.rowCount() == 0
        _until(lambda: not worker.is_alive(), timeout=1.0)
        assert rows.db is None


def test_dialog_truncates_long_list_previews_and_loads_full_detail_for_edit(qapp, memory) -> None:
    long_source = "超长原文前缀-" + ("甲乙丙丁" * 100) + "-结尾"
    long_target = "long-target-prefix-" + ("word " * 100) + "-tail"
    full_note = "备注说明-" + ("注" * 120)
    entry = memory.add(long_source, long_target, "en", note=full_note)

    dialog = TranslationMemoryDialog(memory)
    try:
        _loaded(dialog)
        model = dialog.table.model()
        shown_source = model.index(0, 0).data()
        shown_target = model.index(0, 1).data()
        assert len(shown_source) == tm.ManagerRows._PREVIEW_CHARS + 1 and shown_source.endswith("…")
        assert len(shown_target) == tm.ManagerRows._PREVIEW_CHARS + 1 and shown_target.endswith("…")
        assert shown_source[:-1] == long_source[:tm.ManagerRows._PREVIEW_CHARS]
        assert shown_target[:-1] == long_target[:tm.ManagerRows._PREVIEW_CHARS]

        # Selecting and editing fetches full untruncated fields via detail(id).
        dialog.table.selectRow(0)
        _until(dialog.edit_button.isEnabled)
        assert dialog._selected is not None and dialog._selected.id == entry.id
        assert dialog._selected.source_text == long_source
        assert dialog._selected.target_text == long_target
        dialog.edit_button.click()
        assert dialog.source_edit.text() == long_source
        assert dialog.target_edit.text() == long_target
        assert dialog.note_edit.text() == full_note
    finally:
        dialog.close()


def test_dialog_pending_selection_recovers_after_rapid_scroll_evicts_selected_page(qapp, memory) -> None:
    _seed_same_stamp_k(memory, 2600)
    dialog = TranslationMemoryDialog(memory)
    try:
        _loaded(dialog)
        model = dialog.table.model()
        assert model.rowCount() == 2600

        # Block the single reader worker while selecting an unloaded row (1500 -> page 15),
        # then flood 9+ other unloaded pages so _max_pending=8 evicts page 15 before it runs.
        entered, release = Event(), Event()

        def block_worker() -> None:
            entered.set()
            assert release.wait(5)

        dialog._reader.pool.submit(block_worker)
        assert entered.wait(2)

        target_row = 1500
        target_page = target_row // tm.ManagerRows.PAGE
        expected_id = 2600 - target_row
        dialog.table.selectRow(target_row)
        assert dialog._pending_selection_row == target_row
        assert target_page in model._pending_pages

        for p in range(target_page + 1, target_page + model.MAX_CACHED_PAGES + 3):
            model.data(model.index(p * tm.ManagerRows.PAGE, 0))
        # Rapid scrolling evicted the selected page from pending requests before it could run.
        assert target_page not in model._pending_pages

        # Once other pages arrive, _receive() must re-queue the selected page and restore actions.
        release.set()
        _until(lambda: dialog._selected is not None and dialog._selected.id == expected_id)
        _until(lambda: dialog.edit_button.isEnabled() and dialog.remove_button.isEnabled())
        assert dialog._pending_selection_row is None
        assert f"ID {expected_id} " in dialog.details_label.text()
    finally:
        dialog.close()
