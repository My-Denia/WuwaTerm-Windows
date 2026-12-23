"""Regression tests for PR #69 independent review findings.

Covers:
1. Switching manuscripts preserves service-level ``live_review_dictionary`` while
   endpoint/credential changes still clear it.
2. ``ModelListView.clear()`` emits ``currentRowChanged(-1)`` once when a row was
   selected, zero times when unselected, and respects ``signalsBlocked()``.
3. Clearing extra selections cancels ``LosslessEditor``'s locate pulse timer so
   stale source highlights never resurrect after switching to a target finding.
4. ``scripts/benchmark_windows_perf.py`` isolates user profile/TM paths, reports
   ``window_construct_ms`` (not ``cold_start``), and returns ``None`` (never 0)
   when RSS cannot be queried.
5. Structure-check title does not misstate server-side execution as local rules.
"""
from __future__ import annotations

import hashlib
import importlib.util
import os
import sys
from pathlib import Path

import pytest

pytest.importorskip("PySide6")

from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from wuwaterm_client import strings  # noqa: E402
from wuwaterm_client import translation_memory as tm  # noqa: E402
from wuwaterm_client.api import ApiClient  # noqa: E402
from wuwaterm_client.manuscript import empty_workfile, save_workfile  # noqa: E402
from wuwaterm_client.ui.editor_widget import LosslessEditor  # noqa: E402
from wuwaterm_client.ui.manuscript_view import ManuscriptView  # noqa: E402
from wuwaterm_client.ui.review_models import ModelListView, ReviewRow  # noqa: E402

REVISION = hashlib.sha256(b"live-review-dict").hexdigest()
STAMP = "2026-11-30T00:00:00Z"


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def test_switching_manuscript_preserves_live_review_dictionary_provenance(qapp, tmp_path: Path) -> None:
    memory = tm.TranslationMemory(tmp_path / "tm.sqlite3", clock=lambda: STAMP)
    memory.add(
        "Second doc.",
        "第二篇。",
        "en",
        prev_source="First line.",
        origin="human_confirmed",
        terms_db_revision=REVISION,
    )

    other_path = tmp_path / "other.json"
    other = empty_workfile()
    source = "First line. Second doc."
    target = "甲句。"
    other.update(
        source=source,
        target=target,
        direction="en",
        alignments=[
            {
                "source": {"start": 0, "end": len("First line."), "text": "First line."},
                "target": {"start": 0, "end": len(target), "text": target},
            },
            {
                "source": {
                    "start": source.index("Second doc."),
                    "end": source.index("Second doc.") + len("Second doc."),
                    "text": "Second doc.",
                },
                "target": None,
            },
        ],
    )
    save_workfile(other_path, other)

    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        view._record_live_review_dictionary({"revision": REVISION, "term_count": 100})
        assert view._terms_db_revision() == REVISION
        assert view._controller._tm_provenance()[0] == REVISION

        # Creating a new manuscript or opening another workfile must keep service-level live provenance.
        assert view.new_document()
        assert view._live_review_dictionary is not None
        assert view._terms_db_revision() == REVISION

        assert view.open_path(other_path)
        assert view._live_review_dictionary is not None
        assert view._terms_db_revision() == REVISION
        view._check_memory_reuse()
        assert view.tm_panel.summary is not None
        assert view.tm_panel.summary.fresh == 1
        assert view.tm_panel.summary.fillable == 1

        # Endpoint / credential changes still clear live provenance.
        view.reset_for_endpoint_change()
        assert view._live_review_dictionary is None
        assert view._terms_db_revision() is None

        view._record_live_review_dictionary({"revision": REVISION, "term_count": 100})
        assert view._terms_db_revision() == REVISION
        view.reset_for_credential_change()
        assert view._live_review_dictionary is None
        assert view._terms_db_revision() is None
    finally:
        view.close()


def test_model_list_view_clear_emits_current_row_changed_once_and_respects_block_signals(qapp) -> None:
    listing = ModelListView()
    emitted: list[int] = []
    listing.currentRowChanged.connect(emitted.append)
    try:
        listing.set_rows([ReviewRow(text="Row 1"), ReviewRow(text="Row 2")])
        listing.setCurrentRow(0)
        emitted.clear()

        # Clearing with a selected row emits -1 exactly once.
        listing.clear()
        assert emitted == [-1]
        assert listing.currentRow() == -1

        # Clearing again when already empty / unselected emits nothing.
        emitted.clear()
        listing.clear()
        assert emitted == []

        # Clearing when nothing is selected emits nothing.
        listing.set_rows([ReviewRow(text="Row 1")])
        emitted.clear()
        listing.clear()
        assert emitted == []

        # Respects caller signalsBlocked().
        listing.set_rows([ReviewRow(text="Row 1"), ReviewRow(text="Row 2")])
        listing.setCurrentRow(1)
        emitted.clear()
        listing.blockSignals(True)
        listing.clear()
        listing.blockSignals(False)
        assert emitted == []
        assert listing.currentRow() == -1
    finally:
        listing.close()


def test_clearing_extra_selections_cancels_locate_pulse_timer(qapp) -> None:
    editor = LosslessEditor()
    try:
        editor.set_raw_text("Alpha term beta")
        span = {"start": 6, "end": 10, "text": "term"}
        assert editor.select_raw_span(span, move_cursor=True, pulse=True)
        assert editor._locate_pulse_timer.isActive()
        assert len(editor.extraSelections()) == 1

        # Clearing highlights cancels the pulse timer so nothing resurrects after 180 ms.
        editor.setExtraSelections([])
        assert not editor._locate_pulse_timer.isActive()
        assert editor.extraSelections() == []

        QTest.qWait(250)
        assert editor.extraSelections() == []
    finally:
        editor.close()


def test_switching_l1_source_finding_to_target_finding_does_not_resurrect_source_highlight(qapp) -> None:
    view = ManuscriptView(ApiClient(None))
    try:
        payload = empty_workfile()
        payload.update(source="Source 123 text", target="Target 456 text", direction="en")
        view._set_payload(payload)
        view._l1_rows = [
            (0, {"rule_id": "number_missing", "source_span": {"start": 7, "end": 10, "text": "123"}, "target_span": None}),
            (0, {"rule_id": "number_unexpected", "source_span": None, "target_span": {"start": 7, "end": 10, "text": "456"}}),
        ]

        view._select_l1_row(0)
        assert len(view.source_edit.extraSelections()) == 1
        assert view.source_edit._locate_pulse_timer.isActive()

        # Immediately jump to target-only finding: source highlight clears and stays cleared.
        view._select_l1_row(1)
        assert view.source_edit.extraSelections() == []
        assert not view.source_edit._locate_pulse_timer.isActive()
        assert len(view.target_edit.extraSelections()) == 1

        QTest.qWait(250)
        assert view.source_edit.extraSelections() == []
        assert len(view.target_edit.extraSelections()) == 1
    finally:
        view.close()


def test_benchmark_isolates_user_profile_and_reports_window_construct_and_none_rss(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script_path = Path(__file__).resolve().parents[1] / "scripts" / "benchmark_windows_perf.py"
    spec = importlib.util.spec_from_file_location("benchmark_windows_perf", script_path)
    assert spec is not None and spec.loader is not None
    bench = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bench)

    # Point real APPDATA at a sentinel directory; the benchmark must never create WuwaTerm/tm.sqlite3 there.
    sentinel_appdata = tmp_path / "real_appdata"
    sentinel_appdata.mkdir()
    monkeypatch.setenv("APPDATA", str(sentinel_appdata))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(sentinel_appdata))

    results = bench.run_benchmark(quick=True, items=32)
    assert "window_construct_ms" in results
    assert "cold_start" not in results
    assert list(sentinel_appdata.iterdir()) == []
    assert os.environ.get("APPDATA") == str(sentinel_appdata)

    # When OS RSS lookup fails, _rss_mib returns None instead of 0.0.
    monkeypatch.setattr(bench.sys, "platform", "win32")
    monkeypatch.setattr(bench, "_windows_rss_mib", lambda: None)
    assert bench._rss_mib() is None


def test_structure_check_title_does_not_claim_local_rules() -> None:
    assert "本地规则" not in strings.MANUSCRIPT_L1_TITLE
    assert "提交当前段落" not in strings.MANUSCRIPT_L1_NOTE_DETAIL
    assert strings.MANUSCRIPT_L1_NOTE in strings.MANUSCRIPT_L1_NOTE_DETAIL


def test_review_list_model_and_view_stable_row_id_and_proxy_mapping(qapp) -> None:
    listing = ModelListView()
    try:
        rows = [
            ReviewRow(text="Row A", row_id=("doc", 0, 2, 0), group_id=("group", "A"), filter_keys=frozenset({"all"})),
            ReviewRow(
                text="Row B",
                row_id=("doc", 5, 7, 0),
                group_id=("group", "B"),
                filter_keys=frozenset({"all", "focus"}),
            ),
            ReviewRow(
                text="Row C",
                row_id=("doc", 9, 11, 0),
                group_id=("group", "C"),
                filter_keys=frozenset({"all", "focus"}),
            ),
        ]
        listing.set_rows(rows)
        assert listing.source_model.row_for_id(("doc", 0, 2, 0)) == 0
        assert listing.source_model.row_for_id(("doc", 5, 7, 0)) == 1
        assert listing.source_model.row_for_id(("doc", 9, 11, 0)) == 2
        assert listing.source_model.row_for_id(("missing",)) == -1
        assert listing.source_model.row_for_id(None) == -1

        # Append and update keep row_for_id accurate.
        extra = ReviewRow(
            text="Row D",
            row_id=("doc", 12, 15, 0),
            group_id=("group", "D"),
            filter_keys=frozenset({"all", "focus"}),
        )
        listing.addItem(extra)
        assert listing.source_model.row_for_id(("doc", 12, 15, 0)) == 3
        listing.update_row(
            2,
            ReviewRow(
                text="Row C2",
                row_id=("doc", 9, 11, 1),
                group_id=("group", "C"),
                filter_keys=frozenset({"all", "focus"}),
            ),
        )
        assert listing.source_model.row_for_id(("doc", 9, 11, 0)) == -1
        assert listing.source_model.row_for_id(("doc", 9, 11, 1)) == 2

        # Proxy filtering shifts proxy rows relative to source rows.
        listing.set_filter_key("focus")
        assert listing.count() == 3
        assert listing.source_row_for_proxy(0) == 1
        assert listing.source_row_for_proxy(1) == 2
        assert listing.source_row_for_proxy(2) == 3
        assert listing.proxy_row_for_source(0) == -1
        assert listing.proxy_row_for_source(1) == 0
        assert listing.proxy_row_for_source(2) == 1
        assert listing.proxy_row_for_id(("doc", 0, 2, 0)) == -1
        assert listing.proxy_row_for_id(("doc", 5, 7, 0)) == 0
        assert listing.proxy_row_for_id(("doc", 9, 11, 1)) == 1
        assert listing.row_for_id(("doc", 5, 7, 0)) == rows[1]

        assert not listing.select_row_id(("doc", 0, 2, 0))
        assert listing.select_row_id(("doc", 9, 11, 1))
        assert listing.currentRow() == 1
        assert listing.current_source_row() == 2
        assert listing.current_row_id() == ("doc", 9, 11, 1)
        assert listing.current_row_data() is not None
        assert listing.current_row_data().text == "Row C2"

        listing.clear()
        assert listing.source_model.row_for_id(("doc", 5, 7, 0)) == -1
        assert listing.current_row_id() is None
    finally:
        listing.close()


def test_review_list_model_apply_rows_incremental_updates_and_fallbacks(qapp) -> None:
    from dataclasses import replace

    listing = ModelListView()
    model = listing.source_model
    resets: list[int] = []
    data_changes: list[tuple[int, int]] = []
    inserts: list[tuple[int, int]] = []
    removes: list[tuple[int, int]] = []
    model.modelReset.connect(lambda: resets.append(1))
    model.dataChanged.connect(lambda tl, br, *_a: data_changes.append((tl.row(), br.row())))
    model.rowsInserted.connect(lambda _p, first, last: inserts.append((first, last)))
    model.rowsRemoved.connect(lambda _p, first, last: removes.append((first, last)))
    try:
        base = [
            ReviewRow(text="A", row_id="a", filter_keys=frozenset({"all"})),
            ReviewRow(text="B", row_id="b", filter_keys=frozenset({"all"})),
            ReviewRow(text="C", row_id="c", filter_keys=frozenset({"all"})),
            ReviewRow(text="D", row_id="d", filter_keys=frozenset({"all"})),
        ]
        model.set_rows(base)
        resets.clear()
        data_changes.clear()
        inserts.clear()
        removes.clear()

        # No-op apply emits nothing.
        model.apply_rows(list(base))
        assert resets == [] and data_changes == [] and inserts == [] and removes == []

        # Same ID order merges contiguous changes into minimal dataChanged ranges with zero reset.
        updated = [
            replace(base[0], text="A1"),
            base[1],
            replace(base[2], text="C1"),
            replace(base[3], text="D1"),
        ]
        model.apply_rows(updated)
        assert resets == [] and inserts == [] and removes == []
        assert data_changes == [(0, 0), (2, 3)]
        assert [model.row_at(i).text for i in range(4)] == ["A1", "B", "C1", "D1"]

        # Middle remove/insert preserves common prefix and suffix with zero reset.
        data_changes.clear()
        spliced = [
            replace(updated[0], text="A2"),
            ReviewRow(text="X", row_id="x", filter_keys=frozenset({"all"})),
            ReviewRow(text="Y", row_id="y", filter_keys=frozenset({"all"})),
            replace(updated[3], text="D2"),
        ]
        model.apply_rows(spliced)
        assert resets == []
        assert removes == [(1, 2)]
        assert inserts == [(1, 2)]
        assert data_changes == [(0, 0), (3, 3)]
        assert model.row_for_id("x") == 1 and model.row_for_id("y") == 2 and model.row_for_id("b") == -1

        # Missing row_id falls back to reset.
        resets.clear()
        model.apply_rows([ReviewRow(text="NoID", row_id=None), spliced[1]])
        assert len(resets) == 1
        assert model.rowCount() == 2

        # Duplicate row_id falls back to reset.
        model.set_rows(base)
        resets.clear()
        model.apply_rows([
            ReviewRow(text="Dup1", row_id="dup"),
            ReviewRow(text="Dup2", row_id="dup"),
        ])
        assert len(resets) == 1
        assert model.rowCount() == 2

        # Major reorder falls back to reset.
        model.set_rows(base)
        resets.clear()
        inserts.clear()
        removes.clear()
        model.apply_rows(list(reversed(base)))
        assert len(resets) == 1
        assert [model.row_at(i).row_id for i in range(4)] == ["d", "c", "b", "a"]
        assert model.row_for_id("d") == 0 and model.row_for_id("a") == 3

        # Simultaneous head+tail insertion preserves monotonic common IDs without reset or breaking persistent indices.
        from PySide6.QtCore import QPersistentModelIndex

        model.set_rows(base)
        persistent_b = QPersistentModelIndex(model.index(1, 0))
        assert persistent_b.isValid() and persistent_b.row() == 1
        resets.clear()
        inserts.clear()
        removes.clear()
        data_changes.clear()
        head_tail = [
            ReviewRow(text="X", row_id="x", filter_keys=frozenset({"all"})),
            *base,
            ReviewRow(text="Y", row_id="y", filter_keys=frozenset({"all"})),
        ]
        model.apply_rows(head_tail)
        assert resets == []
        assert removes == []
        assert inserts == [(0, 0), (5, 5)]
        assert data_changes == []
        assert persistent_b.isValid() and persistent_b.row() == 2
        assert model.row_for_id("b") == 2 and model.row_for_id("y") == 5

        # Mixed head/middle/tail inserts + middle deletes + payload updates preserve surviving persistent indices.
        five = [
            *base,
            ReviewRow(text="E", row_id="e", filter_keys=frozenset({"all"})),
        ]
        model.set_rows(five)
        persistent_a = QPersistentModelIndex(model.index(0, 0))
        persistent_c = QPersistentModelIndex(model.index(2, 0))
        persistent_e = QPersistentModelIndex(model.index(4, 0))
        resets.clear()
        inserts.clear()
        removes.clear()
        data_changes.clear()
        mixed = [
            ReviewRow(text="X", row_id="x", filter_keys=frozenset({"all"})),
            replace(five[0], text="A_mod"),
            ReviewRow(text="M", row_id="m", filter_keys=frozenset({"all"})),
            five[2],
            replace(five[4], text="E_mod"),
            ReviewRow(text="Y", row_id="y", filter_keys=frozenset({"all"})),
        ]
        model.apply_rows(mixed)
        assert resets == []
        assert removes == [(3, 3), (1, 1)]
        assert inserts == [(0, 0), (2, 2), (5, 5)]
        assert data_changes == [(1, 1), (4, 4)]
        assert persistent_a.isValid() and persistent_a.row() == 1
        assert persistent_c.isValid() and persistent_c.row() == 3
        assert persistent_e.isValid() and persistent_e.row() == 4
        assert [model.row_at(i).row_id for i in range(6)] == ["x", "a", "m", "c", "e", "y"]
    finally:
        listing.close()


def test_review_list_apply_rows_re_evaluates_filter_keys_and_relayouts_multiline_height(qapp) -> None:
    from dataclasses import replace

    listing = ModelListView()
    listing.resize(240, 360)
    listing.show()
    qapp.processEvents()
    src_resets: list[int] = []
    proxy_resets: list[int] = []
    listing.source_model.modelReset.connect(lambda: src_resets.append(1))
    listing.proxy_model.modelReset.connect(lambda: proxy_resets.append(1))
    try:
        rows = [
            ReviewRow(text="Short line", row_id="r0", filter_keys=frozenset({"all", "pending"})),
            ReviewRow(text="Second line", row_id="r1", filter_keys=frozenset({"all", "confirmed"})),
        ]
        listing.set_rows(rows)
        listing.set_filter_key("pending")
        qapp.processEvents()
        src_resets.clear()
        proxy_resets.clear()
        assert listing.count() == 1
        assert listing.row_at_proxy(0).row_id == "r0"

        rect0_before = listing.visualRect(listing.proxy_model.index(0, 0))
        long_text = (
            "Line 1 header\n"
            "Line 2 wraps across multiple lines inside the 240px review list viewport without truncation\n"
            "Line 3 trailing note"
        )
        # Grow r0 to multi-line AND admit r1 into "pending" via apply_rows (zero reset).
        listing.apply_rows([
            replace(rows[0], text=long_text),
            replace(rows[1], filter_keys=frozenset({"all", "pending"})),
        ])
        qapp.processEvents()
        assert src_resets == [] and proxy_resets == []
        assert listing.count() == 2
        assert [listing.row_at_proxy(i).row_id for i in range(2)] == ["r0", "r1"]

        rect0_after = listing.visualRect(listing.proxy_model.index(0, 0))
        rect1_after = listing.visualRect(listing.proxy_model.index(1, 0))
        hint0 = listing.sizeHintForRow(0)
        assert rect0_after.height() > rect0_before.height()
        assert rect0_after.height() >= hint0
        assert rect1_after.top() >= rect0_after.bottom() + 1

        # Remove r0 from "pending" via filter_keys change: proxy drops it without reset.
        listing.apply_rows([
            replace(rows[0], text=long_text, filter_keys=frozenset({"all", "confirmed"})),
            replace(rows[1], filter_keys=frozenset({"all", "pending"})),
        ])
        qapp.processEvents()
        assert src_resets == [] and proxy_resets == []
        assert listing.count() == 1
        assert listing.row_at_proxy(0).row_id == "r1"
    finally:
        listing.close()


def test_model_list_view_apply_rows_preserves_identity_scroll_anchor_and_emits_once(qapp) -> None:
    from PySide6.QtCore import QPoint

    listing = ModelListView()
    listing.resize(260, 180)
    listing.show()
    qapp.processEvents()
    emitted: list[int] = []
    resets: list[int] = []
    listing.currentRowChanged.connect(emitted.append)
    listing.source_model.modelReset.connect(lambda: resets.append(1))
    try:
        rows = [
            ReviewRow(text=f"Row {i}\nDetail {i}", row_id=f"r{i}", filter_keys=frozenset({"all"}))
            for i in range(40)
        ]
        listing.set_rows(rows)
        listing.setCurrentRow(20)
        qapp.processEvents()
        # Scroll so r10 is near the top of the viewport, distinct from the selected r20.
        r10_rect = listing.visualRect(listing.proxy_model.index(10, 0))
        sb = listing.verticalScrollBar()
        sb.setValue(sb.value() + r10_rect.top() + 8)
        qapp.processEvents()

        anchor_idx = listing.indexAt(QPoint(4, 4))
        assert anchor_idx.isValid()
        anchor_id = listing.row_at_proxy(anchor_idx.row()).row_id
        anchor_top_before = listing.visualRect(anchor_idx).top()

        emitted.clear()
        resets.clear()
        prepended = [
            ReviewRow(text=f"New {k}\nHeader {k}", row_id=f"new{k}", filter_keys=frozenset({"all"}))
            for k in range(3)
        ] + rows
        listing.apply_rows(prepended)
        qapp.processEvents()

        assert resets == []
        assert listing.current_row_id() == "r20"
        assert listing.currentRow() == 23
        # Exactly one valid notification (no intermediate -1).
        assert emitted == [23]
        new_anchor_proxy = listing.proxy_row_for_id(anchor_id)
        assert new_anchor_proxy >= 0
        anchor_top_after = listing.visualRect(listing.proxy_model.index(new_anchor_proxy, 0)).top()
        assert abs(anchor_top_after - anchor_top_before) <= 2

        # Removing the selected row clears selection cleanly with a single -1 notification.
        emitted.clear()
        without_r20 = [r for r in prepended if r.row_id != "r20"]
        listing.apply_rows(without_r20)
        qapp.processEvents()
        assert listing.currentRow() == -1
        assert listing.current_row_id() is None
        assert emitted == [-1]
    finally:
        listing.close()


def test_scroll_anchor_at_top_keeps_selected_row_in_viewport_when_filter_inserts_preceding_rows(qapp) -> None:
    listing = ModelListView()
    listing.resize(260, 190)
    listing.show()
    qapp.processEvents()
    resets: list[int] = []
    listing.source_model.modelReset.connect(lambda: resets.append(1))
    listing.proxy_model.modelReset.connect(lambda: resets.append(1))
    try:
        rows = [
            ReviewRow(
                text=f"Confirmed {i}\nVerified line {i}",
                row_id=f"c{i}",
                filter_keys=frozenset({"all", "confirmed"}),
            )
            for i in range(6)
        ] + [
            ReviewRow(
                text=f"Unhandled {i}\nNeeds review {i}",
                row_id=f"u{i}",
                filter_keys=frozenset({"all", "unhandled", "pending"}),
            )
            for i in range(3)
        ]
        listing.set_rows(rows)
        listing.set_filter_key("unhandled")
        listing.setCurrentRow(0)
        qapp.processEvents()
        resets.clear()

        # Scrollbar starts at top (value == 0) with u0 selected and visible at top of the 190px viewport.
        assert listing.verticalScrollBar().value() == 0
        assert listing.current_row_id() == "u0"
        before_rect = listing.visualRect(listing.proxy_model.index(0, 0))
        assert before_rect.intersects(listing.viewport().rect())

        # Switching to "all" re-inserts 6 confirmed rows (~276px) above u0; u0 must stay inside the viewport.
        listing.set_filter_key("all")
        qapp.processEvents()
        assert resets == []
        assert listing.current_row_id() == "u0"
        assert listing.currentRow() == 6
        after_rect = listing.visualRect(listing.proxy_model.index(6, 0))
        vp_rect = listing.viewport().rect()
        assert after_rect.isValid()
        assert after_rect.top() >= 0 and after_rect.bottom() <= vp_rect.bottom()
        assert listing.verticalScrollBar().value() > 0

        # Same guarantee when apply_rows() prepends preceding rows while scrollbar is at top.
        listing.set_filter_key("unhandled")
        listing.verticalScrollBar().setValue(0)
        listing.setCurrentRow(0)
        qapp.processEvents()
        assert listing.verticalScrollBar().value() == 0
        prepended = [
            ReviewRow(
                text=f"Prepended {i}\nPending line {i}",
                row_id=f"p{i}",
                filter_keys=frozenset({"all", "unhandled", "pending"}),
            )
            for i in range(6)
        ] + rows
        listing.apply_rows(prepended)
        qapp.processEvents()
        assert resets == []
        assert listing.current_row_id() == "u0"
        u0_proxy = listing.proxy_row_for_id("u0")
        assert u0_proxy == 6
        u0_rect = listing.visualRect(listing.proxy_model.index(u0_proxy, 0))
        assert u0_rect.isValid()
        assert u0_rect.top() >= 0 and u0_rect.bottom() <= listing.viewport().rect().bottom()
    finally:
        listing.close()


def test_model_list_view_emitted_row_stays_synced_during_block_signals(qapp) -> None:
    listing = ModelListView()
    emitted: list[int] = []
    listing.currentRowChanged.connect(emitted.append)
    try:
        rows = [
            ReviewRow(text="A", row_id="a", filter_keys=frozenset({"all", "fa"})),
            ReviewRow(text="B", row_id="b", filter_keys=frozenset({"all", "fb"})),
            ReviewRow(text="C", row_id="c", filter_keys=frozenset({"all", "fb"})),
        ]
        listing.set_rows(rows)
        listing.setCurrentRow(0)
        assert emitted == [0]
        emitted.clear()

        # 1. setCurrentRow during blockSignals updates _emitted_row without emitting.
        listing.blockSignals(True)
        listing.setCurrentRow(2)
        listing.blockSignals(False)
        assert emitted == []
        assert listing.currentRow() == 2
        assert listing._emitted_row == 2
        # Selecting row 0 afterwards must emit 0 (not be dropped by stale _emitted_row).
        listing.setCurrentRow(0)
        assert emitted == [0]
        emitted.clear()

        # 2. apply_rows shifting the selected row during blockSignals updates _emitted_row.
        listing.blockSignals(True)
        listing.apply_rows([
            ReviewRow(text="Z", row_id="z", filter_keys=frozenset({"all", "fa"})),
            *rows,
        ])
        listing.blockSignals(False)
        assert emitted == []
        assert listing.currentRow() == 1
        assert listing._emitted_row == 1
        listing.setCurrentRow(0)
        assert emitted == [0]
        emitted.clear()

        # 3. set_filter_key removing the selected row during blockSignals clears current and syncs _emitted_row.
        listing.set_rows(rows)
        listing.setCurrentRow(0)
        emitted.clear()
        listing.blockSignals(True)
        listing.set_filter_key("fb")
        listing.blockSignals(False)
        assert emitted == []
        assert listing.currentRow() == -1
        assert listing._emitted_row == -1
        # Selecting proxy row 0 or 1 after unblocking must emit cleanly.
        listing.setCurrentRow(1)
        assert emitted == [1]
    finally:
        listing.close()
