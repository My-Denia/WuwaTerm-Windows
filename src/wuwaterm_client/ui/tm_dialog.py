"""Translation memory (confirmed): the local store, as a manager dialog.

``TranslationMemoryDialog`` lists, searches, adds, edits and deletes confirmed
pairs and imports and exports ``wuwaterm-tm-v1`` files. Every change is saved
to the local SQLite file before the list shows it.

The dialog reads and writes nothing but the memory file and the files the
person picks, and it calls no service. The workbench reads the same store for
the segment at the caret (``tm_panel``); this is the manager for every entry.
Nothing here is machine translation: only confirmed pairs are stored, a match
is a reference, and provenance (terms revision, game version, use count) is
shown next to it rather than folded into it.
"""

from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event, Lock

from PySide6.QtCore import (
    QAbstractTableModel,
    QObject,
    QSize,
    Qt,
    Signal,
    Slot,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from .. import strings
from .. import translation_memory as tm
from .components import Banner, ChevronComboBox, FieldError
from .error_presentation import SEVERITY_DANGER, SEVERITY_WARN

_REFUSALS = {
    "tm_not_json": strings.TM_ERROR_NOT_JSON,
    "tm_too_large": strings.TM_ERROR_TOO_LARGE,
    "tm_too_many_entries": strings.TM_ERROR_TOO_MANY,
    "tm_duplicate_key": strings.TM_ERROR_DUPLICATE_KEY,
    "tm_forbidden_key": strings.TM_ERROR_FORBIDDEN_KEY,
    "tm_nul": strings.TM_ERROR_NUL,
    "tm_surrogate": strings.TM_ERROR_SURROGATE,
    "tm_non_finite": strings.TM_ERROR_NON_FINITE,
    "tm_invalid_content": strings.TM_ERROR_INVALID_CONTENT,
    "tm_unconfirmed_origin": strings.TM_ERROR_UNCONFIRMED_ORIGIN,
    "tm_schema_mismatch": strings.TM_ERROR_SCHEMA_MISMATCH,
    "tm_unreadable": strings.TM_ERROR_UNREADABLE,
    "tm_unavailable": strings.TM_ERROR_UNAVAILABLE,
    "tm_store_error": strings.TM_ERROR_STORE_ERROR,
}
_ORIGIN_LABELS = {"human_confirmed": strings.TM_ORIGIN_HUMAN, "imported_confirmed": strings.TM_ORIGIN_IMPORTED}
_DIRECTION_LABELS = {"en": strings.TM_DIRECTION_EN, "zh": strings.TM_DIRECTION_ZH}


def direction_label(direction: str) -> str:
    return _DIRECTION_LABELS.get(direction, direction)


def origin_label(origin: str) -> str:
    return _ORIGIN_LABELS.get(origin, origin)


def refusal_text(error: BaseException) -> str:
    """What a refused or unreadable memory file means for the person.

    The location (``entries[3].source_text``) is kept, the file's content never
    is: a ``TmError`` carries none.
    """
    if isinstance(error, tm.TmError):
        text = _REFUSALS.get(error.code, strings.TM_ERROR_INVALID_CONTENT)
        if error.detail and error.code in ("tm_invalid_content", "tm_unconfirmed_origin", "tm_duplicate_entry"):
            text += " " + strings.TM_ERROR_LOCATION.format(detail=error.detail)
        return text
    return strings.TM_FILE_UNREADABLE_IO


def _os_reason(error: OSError) -> str:
    # The reason without the path: the message is shown on screen and may be photographed.
    return error.strerror or type(error).__name__


class _Reader(QObject):
    """Serialize all SQLite work, including connection teardown, off the GUI."""

    page_ready = Signal(object, int, object, object)
    entry_ready = Signal(object, object)
    stale = Signal(object)
    write_done = Signal(object, object, object)
    failed = Signal(object, object)

    def __init__(self, memory, *, max_pending_pages: int = 8):
        super().__init__()
        self.memory = memory
        self.stopped = False
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tm-reader")
        self.rows = None
        self.cancel = Event()
        self.selection = Event()
        self._max_pending = max_pending_pages
        self._page_lock = Lock()
        self._want_pages: OrderedDict[int, None] = OrderedDict()
        self._page_drain_scheduled = False

    def _clear_pages(self) -> None:
        with self._page_lock:
            self._want_pages.clear()
            self._page_drain_scheduled = False

    def reset(self):
        self.cancel.set()
        self.selection.set()
        self._clear_pages()
        if self.rows is not None:
            self.pool.submit(self.rows.close)
            self.rows = None

    @Slot()
    def stop(self):
        if self.stopped:
            return
        self.stopped = True
        self.reset()
        self.pool.shutdown(wait=False)

    def search(self, *filters):
        if self.stopped:
            return
        self.cancel.set()
        self.selection.set()
        self._clear_pages()
        prev = self.rows
        self.rows = tm.ManagerRows(self.memory)
        self.cancel = Event()
        self.pool.submit(self._read, self.rows, self.cancel, filters=filters, prev=prev)

    def request_page(self, page_index: int) -> list[int]:
        if self.rows is None or self.stopped:
            return []
        dropped: list[int] = []
        with self._page_lock:
            self._want_pages[page_index] = None
            self._want_pages.move_to_end(page_index)
            while len(self._want_pages) > self._max_pending:
                dropped.append(self._want_pages.popitem(last=False)[0])
            if not self._page_drain_scheduled:
                self._page_drain_scheduled = True
                self.pool.submit(self._drain_pages, self.rows, self.cancel)
        return dropped

    def select(self, entry_id):
        self.selection.set()
        if entry_id is not None and self.rows is not None and not self.stopped:
            self.selection = Event()
            self.pool.submit(self._read, self.rows, self.cancel, selection=self.selection, entry_id=entry_id)

    def write(self, fn):
        if self.stopped:
            return None
        token = object()
        self.pool.submit(self._write, token, fn)
        return token

    def _write(self, token, fn):
        # Always finish an accepted write even if the dialog closed afterward.
        try:
            result, error = fn(), None
        except (tm.TmError, KeyError, OSError) as exc:
            result, error = None, exc
        if not self.stopped:
            self.write_done.emit(token, result, error)

    def _drain_pages(self, rows, cancel):
        while True:
            with self._page_lock:
                if cancel.is_set() or self.stopped or rows is not self.rows or not self._want_pages:
                    if rows is self.rows:
                        self._page_drain_scheduled = False
                    return
                page_index, _ = self._want_pages.popitem(last=True)
            try:
                with tm._sqlite_guard():
                    page = rows.page(page_index)
            except (tm.TmError, OSError) as error:
                rows.close()
                with self._page_lock:
                    if rows is self.rows:
                        self._want_pages.clear()
                        self._page_drain_scheduled = False
                if not cancel.is_set():
                    cancel.set()
                    self.failed.emit(rows, error)
                return
            if cancel.is_set():
                return
            if rows.stale:
                with self._page_lock:
                    if rows is self.rows:
                        self._want_pages.clear()
                        self._page_drain_scheduled = False
                self.stale.emit(rows)
                return
            self.page_ready.emit(rows, page_index, page, None)

    def _read(self, rows, cancel, *, filters=None, selection=None, entry_id=None, prev=None):
        if prev is not None:
            if cancel.is_set():
                prev.close()
                return
            rows.adopt(prev)
        if cancel.is_set() or (selection and selection.is_set()):
            return
        try:
            with tm._sqlite_guard():
                if selection:
                    entry = rows.detail(entry_id)
                    if not cancel.is_set() and not selection.is_set():
                        self.entry_ready.emit(selection, entry)
                    return
                if filters is not None:
                    page_index, page, count, total, selected = rows.load(*filters, cancel.is_set)
                    if not cancel.is_set():
                        self.page_ready.emit(rows, page_index, page, (count, total, selected))
                    return
        except (tm.TmError, OSError) as error:
            rows.close()
            if not cancel.is_set():
                cancel.set()
                self.failed.emit(rows, error)


class _MemoryTable(QAbstractTableModel):
    MAX_CACHED_PAGES = 8
    headers = (
        strings.TM_TABLE_SOURCE, strings.TM_TABLE_TARGET, strings.TM_TABLE_DIRECTION,
        strings.TM_TABLE_USE, strings.TM_TABLE_NOTE,
    )

    def __init__(self, memory: tm.TranslationMemory, parent: QWidget) -> None:
        super().__init__(parent)
        self.reader = _Reader(memory, max_pending_pages=self.MAX_CACHED_PAGES)
        self.destroyed.connect(self.reader.stop)
        self._row_count = 0
        self._page_size = tm.ManagerRows.PAGE
        self._pages: OrderedDict[int, list] = OrderedDict()
        self._pending_pages: set[int] = set()
        self._fetching_enabled = False

    @property
    def resident_page_count(self) -> int:
        return len(self._pages)

    def rowCount(self, parent=None):
        return 0 if parent is not None and parent.isValid() else self._row_count

    def columnCount(self, parent=None):
        return 0 if parent is not None and parent.isValid() else len(self.headers)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.headers[section]
        return super().headerData(section, orientation, role)

    def _request_page(self, page_index: int) -> None:
        if (
            not self._fetching_enabled
            or page_index < 0
            or page_index * self._page_size >= self._row_count
            or page_index in self._pages
            or page_index in self._pending_pages
        ):
            return
        self._pending_pages.add(page_index)
        for dropped in self.reader.request_page(page_index):
            self._pending_pages.discard(dropped)

    def ensure_row_loaded(self, row: int) -> None:
        if 0 <= row < self._row_count:
            self._request_page(row // self._page_size)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or role not in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
            return None
        row = index.row()
        if not 0 <= row < self._row_count:
            return None
        page_index, offset = divmod(row, self._page_size)
        page = self._pages.get(page_index)
        if page is None:
            self._request_page(page_index)
            return "" if role == Qt.ItemDataRole.DisplayRole else None
        self._pages.move_to_end(page_index)
        if offset >= len(page):
            return "" if role == Qt.ItemDataRole.DisplayRole else None
        entry = page[offset]
        return (entry["source_text"], entry["target_text"], direction_label(entry["direction"]),
                str(entry["use_count"]), entry["note"])[index.column()]

    def entry_id_at(self, row: int) -> int | None:
        if not 0 <= row < self._row_count:
            return None
        page_index, offset = divmod(row, self._page_size)
        page = self._pages.get(page_index)
        if page is None or offset >= len(page):
            return None
        self._pages.move_to_end(page_index)
        return page[offset]["id"]

    def stop_fetching(self) -> None:
        self._fetching_enabled = False
        self._pending_pages.clear()

    def clear(self):
        self.beginResetModel()
        self._row_count = 0
        self._pages.clear()
        self._pending_pages.clear()
        self._fetching_enabled = False
        self.endResetModel()

    def reset_rows(self, row_count: int, page_index: int, page: list) -> None:
        self.beginResetModel()
        self._page_size = tm.ManagerRows.PAGE
        self._row_count = max(0, int(row_count))
        self._pages.clear()
        self._pending_pages.clear()
        self._fetching_enabled = self._row_count > 0
        if page:
            self._pages[page_index] = page
        self.endResetModel()

    def set_page(self, page_index: int, page: list) -> None:
        self._pending_pages.discard(page_index)
        if not self._fetching_enabled:
            return
        start = page_index * self._page_size
        if start >= self._row_count:
            return
        self._pages[page_index] = page
        self._pages.move_to_end(page_index)
        while len(self._pages) > self.MAX_CACHED_PAGES:
            self._pages.popitem(last=False)
        end = min(self._row_count - 1, start + max(len(page), self._page_size) - 1)
        if end >= start:
            self.dataChanged.emit(
                self.index(start, 0),
                self.index(end, len(self.headers) - 1),
                [Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole],
            )


class TranslationMemoryDialog(QDialog):
    """Manage confirmed translations: search, add, edit, delete, import and export."""

    changed = Signal()

    def __init__(self, memory: tm.TranslationMemory, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._memory = memory
        self._editing: int | None = None
        self.setWindowTitle(strings.TM_DIALOG_TITLE)
        self.resize(QSize(820, 700))

        title = QLabel(strings.TM_DIALOG_TITLE, self)
        title.setObjectName("pageTitle")
        note = QLabel(f"{strings.TM_BADGE}\n{strings.TM_FILE_NOTE}", self)
        note.setObjectName("secondaryText")
        note.setWordWrap(True)
        self.banner = Banner(self)

        self.search_edit = QLineEdit(self)
        self.search_edit.setPlaceholderText(strings.TM_SEARCH_PLACEHOLDER)
        self.search_edit.setMaxLength(400)
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(lambda _text: self._reload_rows())
        self.direction_filter = ChevronComboBox(self)
        self.direction_filter.addItem(strings.TM_DIRECTION_ANY, None)
        self.direction_filter.addItem(strings.TM_DIRECTION_EN, "en")
        self.direction_filter.addItem(strings.TM_DIRECTION_ZH, "zh")
        self.direction_filter.currentIndexChanged.connect(lambda _index: self._reload_rows())
        filters = self._hbox(
            (self._labelled(strings.TM_SEARCH_LABEL, self.search_edit), 2),
            (self._labelled(strings.TM_FIELD_DIRECTION, self.direction_filter), 1),
        )

        self.table = QTableView(self)
        self._model = _MemoryTable(memory, self.table)
        self.table.setModel(self._model)
        self.table.setAccessibleName(strings.TM_LIST_TITLE)
        vheader = self.table.verticalHeader()
        vheader.hide()
        vheader.setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setWordWrap(False)
        self.table.setAlternatingRowColors(True)
        self.table.setMinimumHeight(160)
        header = self.table.horizontalHeader()
        header.setStretchLastSection(True)
        fm = self.table.fontMetrics()
        # Interactive widths avoid QHeaderView.ResizeToContents scanning every loaded row.
        widths = (
            200,
            200,
            max(fm.horizontalAdvance(t) for t in (strings.TM_TABLE_DIRECTION, *_DIRECTION_LABELS.values())) + 24,
            max(fm.horizontalAdvance(t) for t in (strings.TM_TABLE_USE, "99999")) + 24,
        )
        for column, width in enumerate(widths):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Interactive)
            self.table.setColumnWidth(column, width)
        self.table.selectionModel().selectionChanged.connect(self._on_selection_changed)
        self.table.doubleClicked.connect(lambda _item: self._edit_selected())

        self.empty_label = QLabel(strings.TM_LIST_EMPTY, self)
        self.empty_label.setObjectName("secondaryText")
        self.empty_label.setWordWrap(True)
        self.details_label = QLabel(strings.TM_DETAILS_NONE, self)
        self.details_label.setObjectName("secondaryText")
        self.details_label.setWordWrap(True)
        self.count_label = QLabel(self)
        self.count_label.setObjectName("secondaryText")

        self.edit_button = QPushButton(strings.TM_EDIT, self)
        self.edit_button.setObjectName("secondaryButton")
        self.edit_button.clicked.connect(self._edit_selected)
        self.remove_button = QPushButton(strings.TM_REMOVE, self)
        self.remove_button.setObjectName("secondaryButton")
        self.remove_button.clicked.connect(self._remove_selected)
        row_actions = self._hbox((self.count_label, 1), self.edit_button, self.remove_button)

        self.form_title = QLabel(strings.TM_ADD_TITLE, self)
        self.form_title.setObjectName("sectionTitle")
        self.source_edit = QLineEdit(self)
        self.target_edit = QLineEdit(self)
        self.terms_edit = QLineEdit(self)
        self.game_edit = QLineEdit(self)
        self.note_edit = QLineEdit(self)
        self.direction_combo = ChevronComboBox(self)
        self.direction_combo.addItem(strings.TM_DIRECTION_OPTION_EN, "en")
        self.direction_combo.addItem(strings.TM_DIRECTION_OPTION_ZH, "zh")
        self.source_edit.setMaxLength(tm.SOURCE_SCALARS[1])
        self.target_edit.setMaxLength(tm.TARGET_SCALARS[1])
        self.terms_edit.setMaxLength(tm.REVISION_SCALARS[1])
        self.game_edit.setMaxLength(tm.REVISION_SCALARS[1])
        self.note_edit.setMaxLength(tm.NOTE_SCALARS[1])
        self.terms_edit.setPlaceholderText(strings.TM_REVISION_PLACEHOLDER)
        self.game_edit.setPlaceholderText(strings.TM_REVISION_PLACEHOLDER)
        self.form_error = FieldError(self)

        fields = self._hbox(
            (self._labelled(strings.TM_FIELD_SOURCE, self.source_edit), 1),
            (self._labelled(strings.TM_FIELD_TARGET, self.target_edit), 1),
        )
        options = self._hbox(
            (self._labelled(strings.TM_FIELD_DIRECTION, self.direction_combo), 2),
            (self._labelled(strings.TM_FIELD_TERMS_REVISION, self.terms_edit), 2),
            (self._labelled(strings.TM_FIELD_GAME_VERSION, self.game_edit), 2),
            (self._labelled(strings.TM_FIELD_NOTE, self.note_edit), 3),
        )

        self.submit_button = QPushButton(strings.TM_ADD, self)
        self.submit_button.setObjectName("primaryButton")
        self.submit_button.clicked.connect(self._submit)
        self.cancel_edit_button = QPushButton(strings.TM_CANCEL_EDIT, self)
        self.cancel_edit_button.setObjectName("secondaryButton")
        self.cancel_edit_button.clicked.connect(self._cancel_edit)
        for field in (self.source_edit, self.target_edit, self.terms_edit, self.game_edit, self.note_edit):
            field.returnPressed.connect(self._submit)
        form_actions = self._hbox(self.cancel_edit_button, None, self.submit_button)

        self.import_button = QPushButton(strings.TM_IMPORT, self)
        self.import_button.setObjectName("secondaryButton")
        self.import_button.clicked.connect(self.import_file)
        self.export_button = QPushButton(strings.TM_EXPORT, self)
        self.export_button.setObjectName("secondaryButton")
        self.export_button.clicked.connect(self.export_file)
        self.clear_button = QPushButton(strings.TM_CLEAR, self)
        self.clear_button.setObjectName("secondaryButton")
        self.clear_button.clicked.connect(self._clear)
        self.notice_label = QLabel(self)
        self.notice_label.setObjectName("secondaryText")
        self.notice_label.setWordWrap(True)
        self.close_button = QPushButton(strings.TM_CLOSE, self)
        self.close_button.setObjectName("primaryButton")
        self.close_button.clicked.connect(self.accept)
        footer = self._hbox(self.import_button, self.export_button, self.clear_button, None, self.close_button)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 12)
        layout.setSpacing(8)
        layout.addWidget(title)
        layout.addWidget(note)
        layout.addWidget(self.banner)
        layout.addLayout(filters)
        layout.addWidget(self.table, 1)
        layout.addWidget(self.empty_label)
        layout.addWidget(self.details_label)
        layout.addLayout(row_actions)
        layout.addWidget(self.form_title)
        layout.addLayout(fields)
        layout.addLayout(options)
        layout.addWidget(self.form_error)
        layout.addLayout(form_actions)
        layout.addWidget(self.notice_label)
        layout.addLayout(footer)

        self._reader = self._model.reader
        self._reader.page_ready.connect(self._receive)
        self._reader.entry_ready.connect(self._receive_entry)
        self._reader.stale.connect(self._on_stale)
        self._reader.write_done.connect(self._on_write_done)
        self._reader.failed.connect(self._read_failed)
        self.finished.connect(self._teardown)
        QApplication.instance().aboutToQuit.connect(self._reader.stop)
        self._selected = None
        self._selected_id: int | None = None
        self._pending_selection_row: int | None = None
        self._edit_pending = False
        self._pending_write: dict | None = None
        self._total_count: int | None = None
        self._reload_rows()
        self._show_file_state()
        self._set_mode(None)
        # Return in a field submits the form (returnPressed) and nothing else.
        # Every push button in a QDialog starts out auto-default, so Return
        # would go on to press whichever one Qt had made the default.
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)
            button.setDefault(False)

    @Slot()
    def _teardown(self) -> None:
        self._reader.stop()
        self._selected_id = None
        self._pending_selection_row = None
        self._model.clear()

    def closeEvent(self, event):
        # A never-shown QDialog accepts close without emitting finished.
        self._teardown()
        super().closeEvent(event)

    @staticmethod
    def _hbox(*items) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        for item in items:
            if item is None:
                row.addStretch(1)
            elif isinstance(item, tuple):
                row.addWidget(*item)
            else:
                row.addWidget(item)
        return row

    def _labelled(self, text: str, field: QWidget) -> QWidget:
        host = QWidget(self)
        column = QVBoxLayout(host)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(2)
        label = QLabel(text, host)
        label.setBuddy(field)
        column.addWidget(label)
        column.addWidget(field)
        return host

    # -- state ------------------------------------------------------------------

    @property
    def memory(self) -> tm.TranslationMemory:
        return self._memory

    def _show_file_state(self) -> None:
        usable = self._memory.usable
        if usable:
            self.banner.clear()
        else:
            error = self._memory.error
            reason = _os_reason(error) if isinstance(error, OSError) else refusal_text(error)
            self.banner.show_message(
                strings.TM_FILE_UNREADABLE.format(reason=reason), SEVERITY_DANGER, closable=False
            )
        for widget in (self.search_edit, self.direction_filter):
            widget.setEnabled(usable)
        self._update_row_actions()

    def _reload_rows(self, select_id: int | None = None) -> None:
        if self._reader.stopped:
            return
        direction = self.direction_filter.currentData()
        search = self.search_edit.text().strip()
        self._model.clear()
        self.empty_label.hide()
        self.count_label.setText(strings.STATUS_LOADING)
        self._on_selection_changed()
        self._reader.search(search, direction, select_id)

    @Slot(object, object)
    def _read_failed(self, rows, error):
        if rows is self._reader.rows:
            self._total_count = None
            self._reader.reset()
            self._model.clear()
            self._on_selection_changed()
            self.count_label.setText(refusal_text(error))

    @Slot(object)
    def _on_stale(self, rows):
        if rows is not self._reader.rows:
            return
        self._model.stop_fetching()
        if self._pending_write is None:
            self._reload_rows()
        else:
            self._pending_write["stale"] = True

    @Slot(object, object)
    def _receive_entry(self, selection, entry):
        if selection.is_set():
            return
        if entry is not None:
            sel_row = self._selected_row()
            if sel_row is None or self._selected_id != entry.id:
                self._show_entry(None)
                return
        self._show_entry(entry)
        if self._edit_pending and entry:
            self._edit_selected()

    @Slot(object, int, object, object)
    def _receive(self, rows, page_index, page, summary):
        if rows is not self._reader.rows:
            return
        if summary is not None:
            count, total, selected = summary
            self._model.reset_rows(count, page_index, page)
            self._total_count = total
            self.empty_label.setVisible(not count)
            filtered = self.search_edit.text().strip() or self.direction_filter.currentData()
            text = strings.TM_FILTERED_COUNT.format(n=count, total=total) if filtered else strings.TM_ENTRY_COUNT.format(n=total)
            if self._pending_write is not None and self._pending_write["rows"] is rows:
                self._pending_write["count_text"] = text
            else:
                self.count_label.setText(text)
            if selected is not None:
                self.table.selectRow(selected)
                self.table.scrollTo(self._model.index(selected, 0), QAbstractItemView.ScrollHint.PositionAtCenter)
            return
        self._model.set_page(page_index, page)
        if self._pending_selection_row is not None:
            sel_row = self._selected_row()
            if sel_row == self._pending_selection_row:
                entry_id = self._model.entry_id_at(sel_row)
                if entry_id is not None:
                    self._pending_selection_row = None
                    self._selected_id = entry_id
                    self._reader.select(entry_id)
                else:
                    self._model.ensure_row_loaded(sel_row)
            else:
                self._pending_selection_row = None

    def _selected_row(self):
        rows = self.table.selectionModel().selectedRows()
        return rows[0].row() if rows else None

    def _on_selection_changed(self) -> None:
        self._edit_pending = False
        self._show_entry(None)
        self._selected_id = None
        self._pending_selection_row = None
        row = self._selected_row()
        if row is None:
            self._reader.select(None)
            return
        entry_id = self._model.entry_id_at(row)
        if entry_id is None:
            self._pending_selection_row = row
            self._reader.select(None)
            self._model.ensure_row_loaded(row)
            return
        self._selected_id = entry_id
        self._reader.select(entry_id)

    def _show_entry(self, entry):
        self._selected = entry
        if entry is None:
            self.details_label.setText(strings.TM_DETAILS_NONE)
        else:
            context = strings.TM_DETAILS_CONTEXT if entry.prev_source_hash or entry.next_source_hash else ""
            self.details_label.setText(strings.TM_DETAILS.format(
                id=entry.id,
                origin=origin_label(entry.origin),
                revision=entry.terms_db_revision or strings.TM_NOT_RECORDED,
                game=entry.game_version or strings.TM_NOT_RECORDED,
                count=entry.use_count,
                updated_at=entry.updated_at,
                context=context,
            ))
        self._update_row_actions()

    def _update_row_actions(self) -> None:
        usable = self._memory.usable and self._pending_write is None
        has_selection = self._selected is not None and usable
        self.edit_button.setEnabled(has_selection)
        self.remove_button.setEnabled(has_selection)
        for widget in (self.source_edit, self.target_edit, self.terms_edit, self.game_edit, self.note_edit,
                       self.direction_combo, self.cancel_edit_button, self.import_button, self.export_button,
                       self.clear_button):
            widget.setEnabled(usable)
        if self._editing is not None:
            self.submit_button.setEnabled(has_selection and self._selected.id == self._editing)
        else:
            self.submit_button.setEnabled(usable)

    def _set_mode(self, entry_id: int | None) -> None:
        self._editing = entry_id
        editing = entry_id is not None
        self.form_title.setText(
            strings.TM_EDIT_TITLE.format(id=entry_id) if editing else strings.TM_ADD_TITLE)
        self.submit_button.setText(strings.TM_UPDATE if editing else strings.TM_ADD)
        self.cancel_edit_button.setVisible(editing)
        self._update_row_actions()

    def _say(self, text: str) -> None:
        self.notice_label.setText(text)

    # -- the form -----------------------------------------------------------------

    def _read_form(self) -> dict | None:
        """The values the form describes, or None after showing why not."""
        specs = (
            (self.source_edit, strings.TM_FIELD_SOURCE, "source_text", tm.SOURCE_SCALARS, False),
            (self.target_edit, strings.TM_FIELD_TARGET, "target_text", tm.TARGET_SCALARS, False),
            (self.note_edit, strings.TM_FIELD_NOTE_SHORT, "note", tm.NOTE_SCALARS, False),
            (self.terms_edit, strings.TM_FIELD_TERMS_REVISION, "terms_db_revision", (0, tm.REVISION_SCALARS[1]), True),
            (self.game_edit, strings.TM_FIELD_GAME_VERSION, "game_version", (0, tm.REVISION_SCALARS[1]), True),
        )
        values: dict[str, object] = {"direction": self.direction_combo.currentData()}
        for edit, label, key, (low, high), nullable in specs:
            text = edit.text().strip()
            if low > 0 and not text:
                err = strings.TM_FIELD_REQUIRED.format(field=label)
            elif len(text) > high:
                err = strings.TM_FIELD_TOO_LONG.format(field=label, max=high)
            elif "\u0000" in text or any(0xD800 <= ord(ch) <= 0xDFFF for ch in text):
                err = strings.TM_FIELD_INVALID.format(field=label)
            else:
                values[key] = (text or None) if nullable else text
                continue
            self.form_error.show_error(err)
            edit.setFocus()
            return None
        self.form_error.clear()
        return values

    def _form_snapshot(self) -> tuple[str, ...]:
        return (
            self.source_edit.text(), self.target_edit.text(), self.terms_edit.text(),
            self.game_edit.text(), self.note_edit.text(), str(self.direction_combo.currentData()),
        )

    def _clear_form(self) -> None:
        for edit in (self.source_edit, self.target_edit, self.terms_edit, self.game_edit, self.note_edit):
            edit.clear()
        self.form_error.clear()

    def _start_write(self, kind: str, fn, *, entry_id: int | None = None,
                     form: tuple[str, ...] | None = None) -> None:
        count_text = self.count_label.text()
        self._pending_write = {
            "kind": kind, "entry_id": entry_id, "rows": self._reader.rows, "form": form,
            "count_text": None if count_text == strings.STATUS_LOADING else count_text,
        }
        token = self._reader.write(fn)
        if token is None:
            self._pending_write = None
            return
        self._pending_write["token"] = token
        self.count_label.setText(strings.STATUS_LOADING)
        self._update_row_actions()

    @staticmethod
    def _write_error_text(kind: str, error: tm.TmError | OSError) -> str:
        if isinstance(error, OSError):
            return strings.TM_SAVE_FAILED.format(reason=_os_reason(error))
        if kind in ("add", "update"):
            if error.code == "tm_duplicate_entry":
                return strings.TM_NOTICE_DUPLICATE
            return strings.TM_LIST_FULL if error.code == "tm_too_many_entries" else refusal_text(error)
        return strings.TM_SAVE_FAILED.format(reason=refusal_text(error))

    @Slot(object, object, object)
    def _on_write_done(self, token, result, error) -> None:
        pending = self._pending_write
        if pending is None or pending.get("token") is not token:
            return
        self._pending_write = None
        self._update_row_actions()
        kind = pending["kind"]
        if error is not None:
            if isinstance(error, KeyError):
                if kind == "update":
                    self._cancel_edit()
                    self._reload_rows()
                    self._say(strings.TM_NOTICE_REMOVED)
                elif kind == "remove":
                    self._reload_rows()
                return
            message = self._write_error_text(kind, error)
            if kind in ("add", "update"):
                self.form_error.show_error(message)
            else:
                self.banner.show_message(message, SEVERITY_DANGER)
            if pending["rows"] is not None and self._reader.rows is pending["rows"] and (
                pending.get("stale") or self._reader.rows.stale
            ):
                self._reload_rows()
            elif (pending["count_text"] is not None and self._reader.rows is pending["rows"]
                    and self.count_label.text() == strings.STATUS_LOADING):
                self.count_label.setText(pending["count_text"])
            return
        if kind in ("add", "update"):
            if pending["form"] == self._form_snapshot():
                self._clear_form()
            self._set_mode(None)
            self._reload_rows(select_id=result.id)
            self._say(strings.TM_NOTICE_UPDATED if kind == "update" else strings.TM_NOTICE_ADDED)
        elif kind == "remove":
            if self._editing == pending["entry_id"]:
                self._cancel_edit()
            self._reload_rows()
            self._say(strings.TM_NOTICE_REMOVED)
        elif kind == "clear":
            self._cancel_edit()
            self._reload_rows()
            self._say(strings.TM_NOTICE_CLEARED)
        self.changed.emit()

    def _submit(self) -> None:
        if self._reader.stopped or not self.submit_button.isEnabled() or self._pending_write is not None:
            return
        values = self._read_form()
        if values is None:
            return
        editing = self._editing

        def run():
            if editing is None:
                if len(self._memory) >= tm.MAX_TM_ENTRIES:
                    raise tm.TmError("tm_too_many_entries")
                return self._memory.add(**values)
            return self._memory.update(editing, **values)

        self._start_write("add" if editing is None else "update", run,
                          entry_id=editing, form=self._form_snapshot())

    def _edit_selected(self) -> None:
        if self._pending_write is not None:
            return
        entry = self._selected
        self._edit_pending = entry is None and self._selected_row() is not None
        if entry is None or not self._memory.usable:
            return
        self.source_edit.setText(entry.source_text)
        self.target_edit.setText(entry.target_text)
        self.terms_edit.setText(entry.terms_db_revision or "")
        self.game_edit.setText(entry.game_version or "")
        self.note_edit.setText(entry.note)
        self.direction_combo.setCurrentIndex(self.direction_combo.findData(entry.direction))
        self.form_error.clear()
        self._set_mode(entry.id)
        self.source_edit.setFocus()

    def _cancel_edit(self) -> None:
        self._clear_form()
        self._set_mode(None)

    def _remove_selected(self) -> None:
        if self._reader.stopped or self._pending_write is not None:
            return
        entry = self._selected
        if entry is None or not self._memory.usable:
            return
        if not self._ask(strings.TM_REMOVE_CONFIRM.format(source=entry.source_text),
                         strings.TM_REMOVE, strings.TM_CLEAR_KEEP):
            return
        if entry is not self._selected or self._reader.rows is None or self._pending_write is not None:
            return
        self._start_write("remove", lambda: self._memory.remove(entry.id), entry_id=entry.id)

    # -- files the person picks -----------------------------------------------------

    def _ask(self, text: str, confirm_label: str, keep_label: str) -> bool:
        """A yes/no question whose default is to change nothing."""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle(strings.TM_DIALOG_TITLE)
        box.setText(text)
        confirm = box.addButton(confirm_label, QMessageBox.ButtonRole.AcceptRole)
        keep = box.addButton(keep_label, QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(keep)
        box.setEscapeButton(keep)
        try:
            box.exec()
            return box.clickedButton() is confirm
        finally:
            box.deleteLater()

    def _report_transfer(self, result: tm.TmTransfer, *, exporting: bool) -> bool:
        notice = strings.TM_NOTICE_EXPORTED if exporting else strings.TM_NOTICE_IMPORTED
        if not result.skipped:
            self.banner.clear()
            self._say(notice.format(n=result.count))
            return True

        summary = notice.format(n=result.count) if result.count else (
            strings.TM_NO_EXPORTABLE if exporting else strings.TM_NO_IMPORTABLE
        )
        warning = strings.TM_EXPORT_SKIPPED if exporting else strings.TM_IMPORT_SKIPPED

        def show_skipped():
            row = strings.TM_SKIPPED_ID if exporting else strings.TM_SKIPPED_POSITION
            dialog = QDialog(self)
            dialog.setWindowTitle(strings.TM_SHOW_SKIPPED)
            details = QPlainTextEdit(dialog)
            details.setReadOnly(True)
            details.setPlainText("\n".join(row.format(number=item.number, preview=item.preview)
                                           for item in result.skipped))
            QVBoxLayout(dialog).addWidget(details)
            dialog.resize(520, 320)
            try:
                dialog.exec()
            finally:
                dialog.deleteLater()

        self.banner.show_message(summary + warning.format(n=len(result.skipped)),
                                 SEVERITY_WARN if result.count else SEVERITY_DANGER,
                                 actions=[(strings.TM_SHOW_SKIPPED, show_skipped)])
        return bool(result.count)

    def import_file(self, _checked: bool = False) -> bool:
        if self._reader.stopped or self._pending_write is not None:
            return False
        name, _ = QFileDialog.getOpenFileName(self, strings.TM_IMPORT_TITLE, "", strings.TM_FILE_FILTER)
        if not name:
            return False
        return self.import_path(Path(name))

    def import_path(self, path: Path) -> bool:
        """Merges the file's confirmed pairs into the memory, or changes nothing."""
        if self._reader.stopped or self._pending_write is not None:
            return False
        self.notice_label.clear()
        try:
            data = tm.read_tm_file_bytes(path)
            result = self._memory.import_tm_json_bytes(data)
        except tm.TmError as error:
            self.banner.show_message(f"{strings.TM_IMPORT_FAILED} {refusal_text(error)}", SEVERITY_DANGER)
            return False
        except OSError:
            self.banner.show_message(
                f"{strings.TM_IMPORT_FAILED} {strings.TM_IMPORT_UNREADABLE}", SEVERITY_DANGER)
            return False
        if not self._report_transfer(result, exporting=False):
            return False
        self._cancel_edit()
        self._reload_rows()
        self.changed.emit()
        return True

    def export_file(self, _checked: bool = False) -> bool:
        if self._reader.stopped or self._pending_write is not None:
            return False
        name, _ = QFileDialog.getSaveFileName(
            self, strings.TM_EXPORT_TITLE, strings.TM_EXPORT_DEFAULT_NAME, strings.TM_FILE_FILTER)
        if not name:
            return False
        return self.export_path(Path(name))

    def export_path(self, path: Path) -> bool:
        if self._reader.stopped or self._pending_write is not None:
            return False
        self.notice_label.clear()
        try:
            result = tm.export_tm_file(self._memory, path)
        except tm.TmError as error:
            self.banner.show_message(strings.TM_EXPORT_FAILED.format(reason=refusal_text(error)), SEVERITY_DANGER)
            return False
        except OSError as error:
            self.banner.show_message(strings.TM_EXPORT_FAILED.format(reason=_os_reason(error)), SEVERITY_DANGER)
            return False
        return self._report_transfer(result, exporting=True)

    def _clear(self) -> None:
        if self._reader.stopped or not self._memory.usable or self._pending_write is not None:
            return
        count = self._total_count if self._total_count is not None else len(self._memory)
        if not count:
            return
        if not self._ask(strings.TM_CLEAR_PROMPT.format(n=count),
                         strings.TM_CLEAR_CONFIRM, strings.TM_CLEAR_KEEP):
            return
        if self._reader.stopped or self._pending_write is not None:
            return
        self._start_write("clear", self._memory.clear)
