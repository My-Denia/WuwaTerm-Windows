"""Qt Model/View list architecture with width-cached size hints for review lists.

Replaces O(N) QListWidget `.clear() + addItem()` rebuilds and uncached
`_WordWrapDelegate` re-measurement with:

* :class:`ReviewRow` — immutable row payload
* :class:`ReviewListModel` (`QAbstractListModel`) — bulk model reset & targeted row updates
* :class:`ReviewFilterProxyModel` (`QSortFilterProxyModel`) — non-destructive key filtering
* :class:`CachedRowDelegate` (`QStyledItemDelegate`) — width/font-keyed `sizeHint` cache + Fluent active indicator
* :class:`ModelListView` (`QListView`) — drop-in view supporting whole-row height fitting
"""
from __future__ import annotations

from collections.abc import Hashable, Sequence
from dataclasses import dataclass, replace
from typing import Any

from PySide6.QtCore import (
    QAbstractListModel,
    QEvent,
    QItemSelectionModel,
    QModelIndex,
    QPoint,
    QRect,
    QSize,
    QSortFilterProxyModel,
    Qt,
    Signal,
)
from PySide6.QtGui import QColor, QIcon, QPainter
from PySide6.QtWidgets import QListView, QStyle, QStyledItemDelegate, QWidget

from .. import theme
from . import review_states

AUX_ROLE = int(Qt.ItemDataRole.UserRole) + 1
# Entries in one delegate's size-hint cache. A 2000-segment manuscript has 4002
# term-group rows, each measured once per row width and font: the old limit of 4096
# sat just under that and an eviction wiped the whole table, so the next layout
# re-measured everything. Sized to hold a 4000-row list twice over, and evicted
# incrementally (oldest first) instead of all at once when it is finally exceeded.
_MAX_SIZE_CACHE = 8192
_SIZE_CACHE_EVICT = 512


@dataclass(frozen=True)
class ReviewRow:
    """One display row in a review list model."""

    text: str
    state: str | None = None
    state_label: str | None = None
    tooltip: str = ""
    user_data: Any = None
    aux_data: Any = None
    selectable: bool = True
    filter_keys: frozenset[str] = frozenset({"all"})
    row_id: Hashable | None = None
    group_id: Hashable | None = None
    priority: int | None = None

    def resolved_tooltip(self) -> str:
        if self.state is None:
            return self.tooltip
        valid_state = self.state if self.state in review_states.STATES else review_states.UNEVALUATED
        name = self.state_label or review_states.LABELS[valid_state]
        return f"{name}\n{self.tooltip}" if self.tooltip else name


class ReviewListModel(QAbstractListModel):
    """Lightweight QAbstractListModel storing immutable ReviewRow items."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._rows: list[ReviewRow] = []
        self._row_id_to_index: dict[Hashable, int] = {}

    def _rebuild_id_index(self) -> None:
        self._row_id_to_index.clear()
        for idx, row in enumerate(self._rows):
            if row.row_id is not None:
                self._row_id_to_index.setdefault(row.row_id, idx)

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: N802
        return 0 if parent.isValid() else len(self._rows)

    def row_at(self, row: int) -> ReviewRow | None:
        return self._rows[row] if 0 <= row < len(self._rows) else None

    def row_for_id(self, row_id: Hashable | None) -> int:
        if row_id is None:
            return -1
        return self._row_id_to_index.get(row_id, -1)

    def set_rows(self, rows: Sequence[ReviewRow]) -> None:
        self.beginResetModel()
        self._rows = list(rows)
        self._rebuild_id_index()
        self.endResetModel()

    @staticmethod
    def _validate_unique_ids(rows: Sequence[ReviewRow]) -> list[Hashable] | None:
        ids: list[Hashable] = []
        seen: set[Hashable] = set()
        for row in rows:
            rid = row.row_id
            if rid is None or rid in seen:
                return None
            seen.add(rid)
            ids.append(rid)
        return ids

    @staticmethod
    def _group_contiguous_runs(indices: Sequence[int]) -> list[tuple[int, int]]:
        if not indices:
            return []
        runs: list[tuple[int, int]] = []
        start = prev = indices[0]
        for idx in indices[1:]:
            if idx == prev + 1:
                prev = idx
            else:
                runs.append((start, prev))
                start = prev = idx
        runs.append((start, prev))
        return runs

    def _emit_changed_ranges(self, indices: Sequence[int]) -> None:
        for start, end in self._group_contiguous_runs(indices):
            self.dataChanged.emit(self.index(start, 0), self.index(end, 0))

    def apply_rows(self, rows: Sequence[ReviewRow]) -> None:
        """Incrementally update rows by stable ``row_id``, falling back to reset when needed."""
        new_rows = list(rows)
        old_rows = self._rows
        if not old_rows and not new_rows:
            return

        old_ids = self._validate_unique_ids(old_rows)
        new_ids = self._validate_unique_ids(new_rows)
        if old_ids is None or new_ids is None:
            self.set_rows(new_rows)
            return

        if old_ids == new_ids:
            changed: list[int] = []
            for idx, (old_row, new_row) in enumerate(zip(old_rows, new_rows)):
                if old_row != new_row:
                    self._rows[idx] = new_row
                    changed.append(idx)
            self._emit_changed_ranges(changed)
            return

        old_len = len(old_ids)
        new_len = len(new_ids)
        old_pos = self._row_id_to_index
        if len(old_pos) != old_len:
            old_pos = {rid: idx for idx, rid in enumerate(old_ids)}

        last_old_idx = -1
        common_count = 0
        for rid in new_ids:
            old_idx = old_pos.get(rid)
            if old_idx is not None:
                if old_idx < last_old_idx:
                    self.set_rows(new_rows)
                    return
                last_old_idx = old_idx
                common_count += 1

        if common_count == 0 and old_len > 0 and new_len > 0:
            self.set_rows(new_rows)
            return

        new_id_set = set(new_ids)
        remove_indices = [idx for idx, rid in enumerate(old_ids) if rid not in new_id_set]
        for start, end in reversed(self._group_contiguous_runs(remove_indices)):
            self.beginRemoveRows(QModelIndex(), start, end)
            del self._rows[start : end + 1]
            self._rebuild_id_index()
            self.endRemoveRows()

        insert_indices = [idx for idx, rid in enumerate(new_ids) if rid not in old_pos]
        for start, end in self._group_contiguous_runs(insert_indices):
            self.beginInsertRows(QModelIndex(), start, end)
            self._rows[start:start] = new_rows[start : end + 1]
            self._rebuild_id_index()
            self.endInsertRows()

        changed_indices: list[int] = []
        for idx, new_row in enumerate(new_rows):
            if self._rows[idx] != new_row:
                self._rows[idx] = new_row
                changed_indices.append(idx)
        self._emit_changed_ranges(changed_indices)

    def clear(self) -> None:
        if not self._rows:
            return
        self.beginResetModel()
        self._rows = []
        self._row_id_to_index.clear()
        self.endResetModel()

    def append_rows(self, rows: Sequence[ReviewRow]) -> None:
        if not rows:
            return
        start = len(self._rows)
        self.beginInsertRows(QModelIndex(), start, start + len(rows) - 1)
        self._rows.extend(rows)
        for offset, row in enumerate(rows):
            if row.row_id is not None:
                self._row_id_to_index.setdefault(row.row_id, start + offset)
        self.endInsertRows()

    def update_row(self, row: int, item: ReviewRow) -> None:
        if not 0 <= row < len(self._rows):
            return
        previous = self._rows[row]
        self._rows[row] = item
        if previous.row_id != item.row_id:
            self._rebuild_id_index()
        idx = self.index(row, 0)
        self.dataChanged.emit(idx, idx)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or not 0 <= index.row() < len(self._rows):
            return None
        row = self._rows[index.row()]
        if role == Qt.ItemDataRole.DisplayRole:
            return row.text
        if role == Qt.ItemDataRole.DecorationRole:
            return review_states.icon(row.state) if row.state is not None else None
        if role == Qt.ItemDataRole.ToolTipRole:
            return row.resolved_tooltip()
        if role == review_states.STATE_ROLE:
            return row.state if row.state in review_states.STATES else (
                review_states.UNEVALUATED if row.state is not None else None
            )
        if role == Qt.ItemDataRole.UserRole:
            return row.user_data
        if role == AUX_ROLE:
            return row.aux_data
        return None

    def flags(self, index: QModelIndex) -> Qt.ItemFlag:
        if not index.isValid() or not 0 <= index.row() < len(self._rows):
            return Qt.ItemFlag.NoItemFlags
        if self._rows[index.row()].selectable:
            return Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
        return Qt.ItemFlag.ItemIsEnabled


class ReviewFilterProxyModel(QSortFilterProxyModel):
    """Non-destructive key filter over a ReviewListModel."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._filter_key: str | None = None
        self._sorted = False
        self._review_source: ReviewListModel | None = None
        self.setDynamicSortFilter(True)

    def setSourceModel(self, sourceModel) -> None:  # noqa: N802
        self._review_source = sourceModel if isinstance(sourceModel, ReviewListModel) else None
        super().setSourceModel(sourceModel)

    def sort(self, column: int, order: Qt.SortOrder = Qt.SortOrder.AscendingOrder) -> None:
        self._sorted = column >= 0
        super().sort(column, order)

    def is_identity_mapping(self) -> bool:
        return type(self) is ReviewFilterProxyModel and self._filter_key is None and not self._sorted

    def filter_key(self) -> str | None:
        return self._filter_key

    def set_filter_key(self, key: str | None) -> None:
        normalized = None if key in (None, "all") else key
        if normalized == self._filter_key:
            return
        if hasattr(self, "beginFilterChange") and hasattr(self, "endFilterChange"):
            self.beginFilterChange()
            self._filter_key = normalized
            self.endFilterChange(QSortFilterProxyModel.Direction.Rows)
        else:
            self._filter_key = normalized
            self.invalidateFilter()

    def filterAcceptsRow(self, source_row: int, source_parent: QModelIndex) -> bool:  # noqa: N802
        key = self._filter_key
        if key is None:
            return True
        source = self._review_source
        if source is None:
            raw = self.sourceModel()
            if not isinstance(raw, ReviewListModel):
                return True
            source = raw
        rows = source._rows
        return 0 <= source_row < len(rows) and key in rows[source_row].filter_keys


class CachedRowDelegate(QStyledItemDelegate):
    """Word-wrapping item delegate with width-keyed size-hint cache and Fluent active bar."""

    def __init__(self, parent: QListView) -> None:
        super().__init__(parent)
        self._size_cache: dict[tuple[int, str, float, bool, str], QSize] = {}
        self._last_width = -1
        self._last_font_key: tuple[str, float] | None = None

    def clear_cache(self) -> None:
        self._size_cache.clear()

    def _measure(self, view: QListView, font_metrics, font_key: tuple[str, float], text: str, has_icon: bool) -> QSize:
        width = view.viewport().width()
        if width <= 40:
            width = max(180, view.width() - 2 * view.frameWidth())
        if width != self._last_width or font_key != self._last_font_key:
            self._size_cache.clear()
            self._last_width = width
            self._last_font_key = font_key
        cache_key = (width, font_key[0], font_key[1], has_icon, text)
        cached = self._size_cache.get(cache_key)
        if cached is not None:
            return cached
        icon_width = 0
        if has_icon:
            size = view.iconSize()
            icon_width = (size.width() if size.isValid() else 16) + 10
        rect = font_metrics.boundingRect(
            0, 0, max(20, width - 22 - icon_width), 10_000, Qt.TextFlag.TextWordWrap, text
        )
        result = QSize(width, rect.height() + 14)
        if len(self._size_cache) >= _MAX_SIZE_CACHE:
            # Oldest first, not the whole table: a full clear re-measures every row
            # on the next layout, which is what made crossing the limit visible.
            for stale in list(self._size_cache)[:_SIZE_CACHE_EVICT]:
                del self._size_cache[stale]
        self._size_cache[cache_key] = result
        return result

    def size_for_index(self, index: QModelIndex) -> QSize:
        view = self.parent()
        if not isinstance(view, QListView) or not index.isValid():
            return QSize(0, 0)
        text = index.data(Qt.ItemDataRole.DisplayRole)
        if not isinstance(text, str) or not text:
            return QSize(max(40, view.viewport().width()), 28)
        decoration = index.data(Qt.ItemDataRole.DecorationRole)
        has_icon = isinstance(decoration, QIcon) and not decoration.isNull()
        font = view.font()
        font_key = (font.family(), float(font.pointSizeF()))
        return self._measure(view, view.fontMetrics(), font_key, text, has_icon)

    def sizeHint(self, option, index: QModelIndex) -> QSize:  # noqa: N802
        view = self.parent()
        if not isinstance(view, QListView):
            return super().sizeHint(option, index)
        text = index.data(Qt.ItemDataRole.DisplayRole)
        if not isinstance(text, str) or not text:
            return super().sizeHint(option, index)
        decoration = index.data(Qt.ItemDataRole.DecorationRole)
        has_icon = isinstance(decoration, QIcon) and not decoration.isNull()
        font_key = (option.font.family(), float(option.font.pointSizeF()))
        return self._measure(view, option.fontMetrics, font_key, text, has_icon)

    def paint(self, painter: QPainter, option, index: QModelIndex) -> None:
        super().paint(painter, option, index)
        if option.state & QStyle.StateFlag.State_Selected:
            tokens = theme.TOKENS_BY_SCHEME.get(theme.current_scheme(), theme.LIGHT_TOKENS)
            painter.save()
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(tokens["accent"]))
            bar = QRect(option.rect.left() + 1, option.rect.top() + 4, 3, max(8, option.rect.height() - 8))
            painter.drawRoundedRect(bar, 1.5, 1.5)
            painter.restore()


class _ModelRowProxy:
    """Lightweight value accessor over one row of a ModelListView."""

    __slots__ = ("_view", "_row")

    def __init__(self, view: "ModelListView", row: int) -> None:
        self._view = view
        self._row = row

    def _index(self) -> QModelIndex:
        return self._view.model().index(self._row, 0)

    def text(self) -> str:
        val = self._index().data(Qt.ItemDataRole.DisplayRole)
        return val if isinstance(val, str) else ""

    def toolTip(self) -> str:  # noqa: N802
        val = self._index().data(Qt.ItemDataRole.ToolTipRole)
        return val if isinstance(val, str) else ""

    def icon(self) -> QIcon:
        val = self._index().data(Qt.ItemDataRole.DecorationRole)
        return val if isinstance(val, QIcon) else QIcon()

    def data(self, role: int = Qt.ItemDataRole.UserRole) -> Any:
        return self._index().data(role)

    def flags(self) -> Qt.ItemFlag:
        return self._view.model().flags(self._index())

    def setText(self, text: str) -> None:  # noqa: N802
        src_row = self._view._source_row(self._row)
        existing = self._view.source_model.row_at(src_row)
        if existing is not None:
            self._view.source_model.update_row(src_row, replace(existing, text=text))

    def setToolTip(self, tooltip: str) -> None:  # noqa: N802
        src_row = self._view._source_row(self._row)
        existing = self._view.source_model.row_at(src_row)
        if existing is not None:
            self._view.source_model.update_row(src_row, replace(existing, tooltip=tooltip))


class ModelListView(QListView):
    """QListView backed by ReviewListModel + ReviewFilterProxyModel + CachedRowDelegate."""

    currentRowChanged = Signal(int)
    itemClicked = Signal(object)

    def __init__(self, parent: QWidget | None = None, *, fit_rows: int | None = None) -> None:
        super().__init__(parent)
        self.source_model = ReviewListModel(self)
        self.proxy_model = ReviewFilterProxyModel(self)
        self.proxy_model.setSourceModel(self.source_model)
        self.setModel(self.proxy_model)
        self.row_delegate = CachedRowDelegate(self)
        self.setItemDelegate(self.row_delegate)
        self.fit_rows = fit_rows
        self._emitted_row = -1
        self._suppress_current_signal = False
        self._structural_depth = 0
        self.setWordWrap(True)
        self.setTextElideMode(Qt.TextElideMode.ElideNone)
        self.setUniformItemSizes(False)
        self.setResizeMode(QListView.ResizeMode.Adjust)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollMode(QListView.ScrollMode.ScrollPerPixel)
        self.selectionModel().currentChanged.connect(self._on_current_changed)
        self.clicked.connect(self._on_clicked)
        self.proxy_model.rowsAboutToBeRemoved.connect(self._on_proxy_about_to_change)
        self.proxy_model.rowsAboutToBeInserted.connect(self._on_proxy_about_to_change)
        self.proxy_model.modelAboutToBeReset.connect(self._on_proxy_about_to_change)
        self.proxy_model.rowsRemoved.connect(self._on_proxy_changed)
        self.proxy_model.rowsInserted.connect(self._on_proxy_changed)
        self.proxy_model.modelReset.connect(self._on_proxy_changed)
        self.proxy_model.dataChanged.connect(self._on_proxy_data_changed)

    def _is_identity_proxy(self) -> bool:
        return self.proxy_model.is_identity_mapping()

    def source_row_for_proxy(self, proxy_row: int) -> int:
        if self._is_identity_proxy():
            return proxy_row if 0 <= proxy_row < len(self.source_model._rows) else -1
        if not 0 <= proxy_row < self.proxy_model.rowCount():
            return -1
        idx = self.proxy_model.index(proxy_row, 0)
        if not idx.isValid():
            return -1
        src = self.proxy_model.mapToSource(idx)
        return src.row() if src.isValid() else -1

    def _source_row(self, proxy_row: int) -> int:
        return self.source_row_for_proxy(proxy_row)

    def proxy_row_for_source(self, source_row: int) -> int:
        if self._is_identity_proxy():
            return source_row if 0 <= source_row < len(self.source_model._rows) else -1
        if not 0 <= source_row < self.source_model.rowCount():
            return -1
        src_idx = self.source_model.index(source_row, 0)
        if not src_idx.isValid():
            return -1
        proxy_idx = self.proxy_model.mapFromSource(src_idx)
        return proxy_idx.row() if proxy_idx.isValid() else -1

    def current_source_row(self) -> int:
        return self.source_row_for_proxy(self.currentRow())

    def row_at_proxy(self, proxy_row: int) -> ReviewRow | None:
        return self.source_model.row_at(self.source_row_for_proxy(proxy_row))

    def current_row_data(self) -> ReviewRow | None:
        return self.row_at_proxy(self.currentRow())

    def current_row_id(self) -> Hashable | None:
        row = self.current_row_data()
        return None if row is None else row.row_id

    def proxy_row_for_id(self, row_id: Hashable | None) -> int:
        src_row = self.source_model.row_for_id(row_id)
        return -1 if src_row < 0 else self.proxy_row_for_source(src_row)

    def row_for_id(self, row_id: Hashable | None) -> ReviewRow | None:
        return self.source_model.row_at(self.source_model.row_for_id(row_id))

    def select_row_id(self, row_id: Hashable | None) -> bool:
        proxy_row = self.proxy_row_for_id(row_id)
        if proxy_row < 0:
            return False
        self.setCurrentRow(proxy_row)
        return True

    def scroll_to_row_id(self, row_id: Hashable | None) -> bool:
        proxy_row = self.proxy_row_for_id(row_id)
        if proxy_row < 0:
            return False
        idx = self.proxy_model.index(proxy_row, 0)
        if not idx.isValid():
            return False
        self.scrollTo(idx)
        return True

    def is_row_id_visible(self, row_id: Hashable | None) -> bool:
        proxy_row = self.proxy_row_for_id(row_id)
        return proxy_row >= 0 and not self.isRowHidden(proxy_row)

    def _on_proxy_about_to_change(self, *_args) -> None:
        self._structural_depth += 1

    def _on_proxy_changed(self, *_args) -> None:
        self._structural_depth = max(0, self._structural_depth - 1)
        if self._structural_depth == 0 and not self._suppress_current_signal:
            self._reconcile_current_row()
        if self.fit_rows:
            self.fit_height()

    def _on_proxy_data_changed(self, _top_left: QModelIndex, _bottom_right: QModelIndex, _roles=None) -> None:
        # The base view already repaints the changed rows; heights can change with
        # the text, so the layout is re-scheduled and coalesced rather than forced
        # for every single changed row.
        self.scheduleDelayedItemsLayout()
        if self.fit_rows:
            self.fit_height()

    def _reconcile_current_row(self) -> None:
        row = self.currentRow()
        if row != self._emitted_row:
            self._emitted_row = row
            if not self.signalsBlocked():
                self.currentRowChanged.emit(row)

    def _on_current_changed(self, current: QModelIndex, _previous: QModelIndex) -> None:
        if self._suppress_current_signal or self._structural_depth > 0:
            return
        row = current.row() if current.isValid() else -1
        if self.signalsBlocked():
            self._emitted_row = row
            return
        if row != self._emitted_row:
            self._emitted_row = row
            self.currentRowChanged.emit(row)

    def _on_clicked(self, index: QModelIndex) -> None:
        if index.isValid():
            self.itemClicked.emit(_ModelRowProxy(self, index.row()))

    def _capture_scroll_anchor(self) -> tuple[Hashable | None, int, int, bool]:
        sb = self.verticalScrollBar()
        scroll_val = sb.value() if sb is not None else 0
        if not self.isVisible() or self.count() == 0:
            return (None, 0, scroll_val, False)
        vp_rect = self.viewport().rect()
        cur_row = self.currentRow()
        if 0 <= cur_row < self.count():
            cur_idx = self.proxy_model.index(cur_row, 0)
            cur_rect = self.visualRect(cur_idx)
            if cur_rect.isValid() and cur_rect.intersects(vp_rect):
                cur_data = self.row_at_proxy(cur_row)
                if cur_data is not None and cur_data.row_id is not None:
                    return (cur_data.row_id, cur_rect.top(), scroll_val, True)
        anchor_idx = self.indexAt(QPoint(4, 4))
        if anchor_idx.isValid():
            anchor_row = self.row_at_proxy(anchor_idx.row())
            if anchor_row is not None and anchor_row.row_id is not None:
                return (anchor_row.row_id, self.visualRect(anchor_idx).top(), scroll_val, False)
        return (None, 0, scroll_val, False)

    def _restore_scroll_anchor(self, anchor: tuple[Hashable | None, int, int, bool]) -> None:
        anchor_id, anchor_top, scroll_val, is_selected_anchor = anchor
        sb = self.verticalScrollBar()
        if sb is None:
            return
        if anchor_id is not None:
            proxy_row = self.proxy_row_for_id(anchor_id)
            if proxy_row >= 0:
                idx = self.proxy_model.index(proxy_row, 0)
                new_rect = self.visualRect(idx)
                delta = new_rect.top() - anchor_top
                if delta != 0:
                    sb.setValue(sb.value() + delta)
                if is_selected_anchor:
                    vp_rect = self.viewport().rect()
                    final_rect = self.visualRect(idx)
                    if final_rect.isValid() and not final_rect.intersects(vp_rect):
                        self.scrollTo(idx)
                return
        if scroll_val > 0 or sb.value() != scroll_val:
            sb.setValue(min(scroll_val, sb.maximum()))

    def _select_proxy_row_without_scroll(self, proxy_row: int) -> None:
        if 0 <= proxy_row < self.count():
            idx = self.proxy_model.index(proxy_row, 0)
            self.selectionModel().setCurrentIndex(
                idx,
                QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Current,
            )
        else:
            self.clearSelection()
            self.setCurrentIndex(QModelIndex())

    # -- Model/View bulk API ------------------------------------------------

    def set_rows(self, rows: Sequence[ReviewRow]) -> None:
        prev_suppress = self._suppress_current_signal
        self._suppress_current_signal = True
        try:
            self._emitted_row = -1
            self.source_model.set_rows(rows)
            self.clearSelection()
            self.setCurrentIndex(QModelIndex())
        finally:
            self._suppress_current_signal = prev_suppress
        if self.fit_rows:
            self.fit_height()

    def apply_rows(self, rows: Sequence[ReviewRow]) -> None:
        """Apply rows incrementally, preserving selected row identity and scroll anchor."""
        prev_row_id = self.current_row_id()
        prev_emitted = self._emitted_row
        anchor = self._capture_scroll_anchor()
        prev_suppress = self._suppress_current_signal
        self._suppress_current_signal = True
        try:
            self.source_model.apply_rows(rows)
            if prev_row_id is not None:
                self._select_proxy_row_without_scroll(self.proxy_row_for_id(prev_row_id))
            else:
                self.clearSelection()
                self.setCurrentIndex(QModelIndex())
            self._restore_scroll_anchor(anchor)
        finally:
            self._suppress_current_signal = prev_suppress
        if self.fit_rows:
            self.fit_height()
        final_row = self.currentRow()
        self._emitted_row = final_row
        if final_row != prev_emitted and not self.signalsBlocked():
            self.currentRowChanged.emit(final_row)

    def update_row(self, row: int, item: ReviewRow) -> None:
        self.source_model.update_row(row, item)

    def set_filter_key(self, key: str | None) -> None:
        normalized = None if key in (None, "all") else key
        if normalized == self.proxy_model.filter_key():
            return
        prev_row_id = self.current_row_id()
        prev_row = self.currentRow()
        prev_emitted = self._emitted_row
        anchor = self._capture_scroll_anchor()
        prev_suppress = self._suppress_current_signal
        self._suppress_current_signal = True
        try:
            self.proxy_model.set_filter_key(key)
            if prev_row_id is not None:
                self._select_proxy_row_without_scroll(self.proxy_row_for_id(prev_row_id))
            elif prev_row < 0:
                self.clearSelection()
                self.setCurrentIndex(QModelIndex())
            self._restore_scroll_anchor(anchor)
        finally:
            self._suppress_current_signal = prev_suppress
        if self.fit_rows:
            self.fit_height()
        final_row = self.currentRow()
        self._emitted_row = final_row
        if final_row != prev_emitted and not self.signalsBlocked():
            self.currentRowChanged.emit(final_row)

    # -- Convenience row API (compatible with existing view & test callers) -

    def count(self) -> int:
        return self.proxy_model.rowCount()

    def currentRow(self) -> int:  # noqa: N802
        idx = self.currentIndex()
        return idx.row() if idx.isValid() else -1

    def setCurrentRow(self, row: int) -> None:  # noqa: N802
        if 0 <= row < self.count():
            idx = self.proxy_model.index(row, 0)
            if self.currentRow() == row and self.selectionModel().isSelected(idx):
                if self.signalsBlocked():
                    self._emitted_row = row
                elif self._emitted_row != row:
                    self._emitted_row = row
                    self.currentRowChanged.emit(row)
                return
            self.setCurrentIndex(idx)
            if self.signalsBlocked():
                self._emitted_row = row
        else:
            self.clearSelection()
            self.setCurrentIndex(QModelIndex())
            if self.signalsBlocked():
                self._emitted_row = -1
            elif self._emitted_row != -1:
                self._emitted_row = -1
                self.currentRowChanged.emit(-1)

    def item(self, row: int) -> _ModelRowProxy | None:
        if not 0 <= row < self.count():
            return None
        return _ModelRowProxy(self, row)

    def scrollToItem(self, item: _ModelRowProxy | None) -> None:  # noqa: N802
        if item is None:
            return
        idx = self.proxy_model.index(item._row, 0)
        if idx.isValid():
            self.scrollTo(idx)

    def visualItemRect(self, item: _ModelRowProxy | None) -> QRect:  # noqa: N802
        if item is None:
            return QRect()
        idx = self.proxy_model.index(item._row, 0)
        if not idx.isValid():
            return QRect()
        return self.visualRect(idx)

    def clear(self) -> None:
        had_current = self._emitted_row != -1 or self.currentRow() != -1
        self.set_rows(())
        if had_current and not self.signalsBlocked():
            self.currentRowChanged.emit(-1)

    def addItem(self, item: str | ReviewRow) -> None:  # noqa: N802
        row = item if isinstance(item, ReviewRow) else ReviewRow(text=str(item))
        self.source_model.append_rows((row,))
        if self.fit_rows:
            self.fit_height()

    def addItems(self, texts: Sequence[str]) -> None:  # noqa: N802
        self.source_model.append_rows([ReviewRow(text=str(t)) for t in texts])
        if self.fit_rows:
            self.fit_height()

    def sizeHintForRow(self, row: int) -> int:  # noqa: N802
        if not 0 <= row < self.count():
            return -1
        return self.row_delegate.size_for_index(self.proxy_model.index(row, 0)).height()

    def fit_height(self) -> None:
        if not self.fit_rows or not self.count():
            return
        rows = sum(self.sizeHintForRow(i) for i in range(min(self.count(), self.fit_rows)))
        height = max(self.minimumHeight(), rows + 2 * self.frameWidth())
        if self.maximumHeight() != height:
            self.setMaximumHeight(height)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self.scheduleDelayedItemsLayout()
        self.fit_height()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if event.size().width() != event.oldSize().width():
            self.row_delegate.clear_cache()
            self.scheduleDelayedItemsLayout()
            self.fit_height()

    def changeEvent(self, event) -> None:  # noqa: N802
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange, QEvent.Type.PaletteChange):
            self.row_delegate.clear_cache()
            self.viewport().update()
