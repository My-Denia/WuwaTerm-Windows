"""What a review list must do when its underlying state changes.

Two kinds of change matter here and neither is visible to the Qt model on its own:
a row payload that carries a position, and a per-row status that a cache answers
from state the cache has to notice was edited in place.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import QSize  # noqa: E402
from PySide6.QtGui import QIcon  # noqa: E402
from PySide6.QtWidgets import QApplication, QListView  # noqa: E402

from wuwaterm_client.ui import review_models, review_states  # noqa: E402
from wuwaterm_client.ui.review_models import (  # noqa: E402
    ReviewRow,
    _SIZE_CACHE_EVICT,
)

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import compare_perf_revisions as bench  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def test_delegate_size_cache_holds_a_2000_segment_document_and_evicts_incrementally(
    qapp,
) -> None:
    """2000 segments produce 4002 rows; the cache must hold them without a wipe.

    A full clear re-measured every row on the next layout, which is the stall the
    old 4096-entry ceiling produced just past that size.
    """
    view = QListView()
    delegate = review_models.CachedRowDelegate(view)
    view.resize(320, 480)
    view.show()
    qapp.processEvents()
    try:
        assert review_models._MAX_SIZE_CACHE >= 8192
        model = review_models.ReviewListModel(view)
        model.set_rows([ReviewRow(text=f"row {i}", state=review_states.VERIFIED) for i in range(4002)])
        view.setModel(model)
        metrics = view.fontMetrics()
        font_key = (view.font().family(), float(view.font().pointSizeF()))

        # Measure a distinct text per row: 4002 entries, none evicted.
        for i in range(4002):
            delegate._measure(view, metrics, font_key, f"row {i}", False)
        assert len(delegate._size_cache) == 4002

        # Past the ceiling only the oldest entries go, and the newest survive.
        overflow = review_models._MAX_SIZE_CACHE + _SIZE_CACHE_EVICT
        for i in range(4002, overflow):
            delegate._measure(view, metrics, font_key, f"row {i}", False)
        assert 0 < len(delegate._size_cache) <= review_models._MAX_SIZE_CACHE
        newest_key = (view.viewport().width(), font_key[0], font_key[1], False, f"row {overflow - 1}")
        assert delegate._size_cache.get(newest_key) is not None
        assert isinstance(delegate._size_cache[newest_key], QSize)

        # A cached row is not measured again: the answer is the same object.
        cached = delegate._measure(view, metrics, font_key, f"row {overflow - 1}", False)
        assert cached is delegate._size_cache[newest_key]

        # A width change still invalidates everything: widths decide the height.
        assert len(delegate._size_cache) > 0
        view.resize(360, 480)
        qapp.processEvents()
        delegate._measure(view, metrics, font_key, "row 0", False)
        assert delegate._last_width == view.viewport().width()
    finally:
        view.close()


def test_delegate_size_cache_key_covers_state_icon_and_text(qapp) -> None:
    """A row that gains an icon or changes text must not reuse the old height."""
    view = QListView()
    delegate = review_models.CachedRowDelegate(view)
    view.resize(320, 480)
    view.show()
    qapp.processEvents()
    try:
        metrics = view.fontMetrics()
        font_key = (view.font().family(), float(view.font().pointSizeF()))
        plain = delegate._measure(view, metrics, font_key, "共鸣者\nRover", False)
        with_icon = delegate._measure(view, metrics, font_key, "共鸣者\nRover", True)
        assert plain is not with_icon
        longer = delegate._measure(view, metrics, font_key, "共鸣者\nRover · second line", False)
        assert longer.height() >= plain.height()
        assert delegate._size_cache[
            (view.viewport().width(), font_key[0], font_key[1], False, "共鸣者\nRover")
        ] is plain
        assert isinstance(review_states.icon("verified"), QIcon)
    finally:
        view.close()


SEGMENTS = 60


def test_add_remove_findings_touches_only_the_rows_it_changed(qapp) -> None:
    from wuwaterm_client import segment_records as sr
    from wuwaterm_client.api import ApiClient
    from wuwaterm_client.ui.manuscript_view import ManuscriptView

    with bench.isolated_profile_env():
        payload, basis = bench._build_populated_long_payload(SEGMENTS, check_limits=False)
        base_parts = sr.parts_of(payload)
        five = tuple(bench._distinct_sample_indices(SEGMENTS, 5))
        parts = bench._build_mutated_parts(
            payload, basis, add_indices=five[:3], remove_echo_indices=five[3:]
        )

        view = ManuscriptView(ApiClient(None))
        view.resize(1280, 760)
        view.show()
        qapp.processEvents()
        findings_spy = bench._ModelSignalSpy(view.findings)
        groups_spy = bench._ModelSignalSpy(view.term_groups)
        try:
            view._controller.capabilities = frozenset()
            view._term_basis = basis
            view._set_payload(payload)
            view._records()
            view._show_track(0)
            index = view.term_filter_combo.findData("all")
            if index >= 0:
                view.term_filter_combo.setCurrentIndex(index)
            view._show_segment_term_report()
            qapp.processEvents()

            findings_spy.reset()
            groups_spy.reset()
            view._put_parts(parts)
            view._show_segment_term_report()
            qapp.processEvents()

            findings = findings_spy.snapshot()["source"]
            groups = groups_spy.snapshot()["source"]

            # No whole-table reset, and the changed rows stay a small minority.
            assert findings["model_reset_count"] == 0
            assert groups["model_reset_count"] == 0
            assert findings["touched_ratio"] < 0.10, findings
            assert groups["touched_ratio"] < 0.10, groups
            # The five segments are really there: three gained a finding, two lost one.
            assert findings["rows_inserted_rows"] == 3
            assert findings["rows_removed_rows"] == 2

            # The same edit coming back is a no-op for the models.
            findings_spy.reset()
            groups_spy.reset()
            view._put_parts(base_parts)
            view._show_segment_term_report()
            qapp.processEvents()
            restored = findings_spy.snapshot()["source"]
            assert restored["model_reset_count"] == 0
            assert restored["touched_ratio"] < 0.10, restored

            # Selecting a finding still resolves to its business finding, by id.
            view.select_finding_index(0)
            qapp.processEvents()
            assert view.current_finding_index() == 0
            assert view.findings.source_model.row_at(view.findings.current_source_row()) is not None
        finally:
            findings_spy.close()
            groups_spy.close()
            view._derived_timer.stop()
            view._caret_timer.stop()
            view._recovery_timer.stop()
            view.confirm_discard = lambda: True
            view.close()
            view.deleteLater()
            qapp.processEvents()


def test_a_segment_status_is_rebuilt_when_a_counter_it_is_keyed_on_moves(qapp) -> None:
    """The status cache must be keyed on both change counters.

    Neither half of the state shows up in object identity: session results are
    edited in place and the failure map is written in place, so a cache keyed only
    on object addresses and lengths looks unchanged across both and a pair already
    asked about keeps answering from before the change.
    """
    from wuwaterm_client.api import ApiClient
    from wuwaterm_client.ui.manuscript_view import ManuscriptView

    with bench.isolated_profile_env():
        payload, _basis = bench._build_populated_long_payload(SEGMENTS, check_limits=False)
        view = ManuscriptView(ApiClient(None))
        view.resize(1280, 760)
        view.show()
        qapp.processEvents()
        try:
            view._controller.capabilities = frozenset()
            # Before the session's first check: records read as saved, so it is a
            # recorded failure that decides this pair's status.
            view._term_basis = None
            view._set_payload(payload)
            pairs = view._current_pairs()
            key = view._segment_key(pairs[0])

            # Asked once with no failure: that answer is now cached for this pair.
            assert view._segment_status(pairs[0]) == "saved"
            length_before = len(view._segment_failures)

            # Written in place, into the same dict, at the same length.
            view._segment_failures[key] = "failed"
            assert len(view._segment_failures) == length_before + 1
            view._controller.reviews.segment_failures_version += 1
            assert view._segment_status(pairs[0]) == "failed"

            # Removed in place, back to the same length, and back to the answer.
            view._segment_failures.pop(key, None)
            view._controller.reviews.segment_failures_version += 1
            assert view._segment_status(pairs[0]) == "saved"

            # The session's counter is part of the same key: an edit inside the
            # session must put the version the key was built from out of date.
            view._segment_status(pairs[0])
            version = view._controller.session.version
            assert view._segment_status_vals[5] == version
            view._controller.session.apply_edit("target", 0, 0, 5)
            assert view._controller.session.version > version
            view._segment_status(pairs[0])
            assert view._segment_status_vals[5] == view._controller.session.version
        finally:
            view._derived_timer.stop()
            view._caret_timer.stop()
            view._recovery_timer.stop()
            view.confirm_discard = lambda: True
            view.close()
            view.deleteLater()
            qapp.processEvents()
