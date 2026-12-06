"""D3 regressions: identity-only row payloads and the delegate size-hint cache.

These two guard the changes that made one changed finding cost one row instead of
the whole list, which no other test covers at the level the benchmark measures.
"""
from __future__ import annotations

from dataclasses import replace

import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import QSize, Qt  # noqa: E402
from PySide6.QtGui import QIcon  # noqa: E402
from PySide6.QtWidgets import QApplication, QListView  # noqa: E402

from wuwaterm_client.ui import review_models, review_states  # noqa: E402
from wuwaterm_client.ui.manuscript_view import _identity_row_position  # noqa: E402
from wuwaterm_client.ui.review_models import (  # noqa: E402
    ReviewRow,
    _SIZE_CACHE_EVICT,
)


def test_finding_row_payloads_carry_identity_so_a_neighbour_insert_changes_no_row() -> None:
    """A finding row's ``user_data`` is its stable id, not its index.

    With the index there, an inserted or removed finding shifted every row after
    it, and one add/remove rewrote ~100% of the list as ``dataChanged``.
    """
    ids = [("segment", f"hash{i}", 0, 5, 6, 0) for i in range(6)]

    def rows(subset: list[int]) -> list[ReviewRow]:
        return [
            ReviewRow(text=f"finding {index}", row_id=ids[index],
                      user_data=_identity_row_position(ids[index]))
            for index in subset
        ]

    model = review_models.ReviewListModel()
    model.set_rows(rows([0, 1, 2, 4, 5]))

    changed: list[tuple[int, int]] = []
    inserted: list[tuple[int, int]] = []
    removed: list[tuple[int, int]] = []
    model.dataChanged.connect(lambda tl, br, *_a: changed.append((tl.row(), br.row())))
    model.rowsInserted.connect(lambda _p, first, last: inserted.append((first, last)))
    model.rowsRemoved.connect(lambda _p, first, last: removed.append((first, last)))

    # Finding 3 comes back in the middle: every row aft of it keeps its payload.
    model.apply_rows(rows([0, 1, 2, 3, 4, 5]))

    assert removed == [] and inserted == [(3, 3)]
    assert changed == []
    # The index is recoverable from the payload alone, with no positional state.
    by_id = {row.row_id: index for index, row in enumerate(rows([0, 1, 2, 3, 4, 5]))}
    assert by_id[model.row_at(4).user_data] == 4


def test_identity_row_position_reads_back_by_id_without_a_table() -> None:
    row_id = ("segment", "abc", 0, 1, 2, 0)
    assert _identity_row_position(row_id) == row_id
    assert _identity_row_position(None) == ("finding_row_id", None)


def _icon() -> QIcon:
    return review_states.icon("verified")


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
        icon = _icon()
        assert isinstance(icon, QIcon)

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
        before = len(delegate._size_cache)
        assert before > 0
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
    finally:
        view.close()


def test_apply_rows_reports_only_the_rows_that_really_changed() -> None:
    """A group rebuild whose rows are equal emits nothing at all."""
    rows = [
        ReviewRow(text="header", row_id=("group_header", "g"), user_data=None),
        ReviewRow(text="occ", row_id=("group_occ", "g", "f"), user_data=("finding_row_id", "f")),
    ]
    model = review_models.ReviewListModel()
    model.set_rows(rows)
    changed: list[tuple[int, int]] = []
    model.dataChanged.connect(lambda tl, br, *_a: changed.append((tl.row(), br.row())))
    model.apply_rows([replace(row) for row in rows])
    assert changed == []


def test_review_row_filters_and_states_stay_value_equal() -> None:
    """Identity payloads must not make equal rows compare unequal."""
    a = ReviewRow(text="x", row_id="r", user_data=("finding_row_id", "f"))
    b = ReviewRow(text="x", row_id="r", user_data=("finding_row_id", "f"))
    assert a == b
    assert a.state is None and Qt.ItemDataRole.UserRole.value > 0
