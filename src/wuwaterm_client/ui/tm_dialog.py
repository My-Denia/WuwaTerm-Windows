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
from threading import Event

from PySide6.QtCore import (
    QAbstractTableModel,
    QModelIndex,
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

    def __init__(self, memory):
        super().__init__()
        self.memory = memory
        self.stopped = False
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tm-reader")
        self.rows = None
        self.cancel = Event()
        self.selection = Event()

    def reset(self):
        self.cancel.set()
        self.selection.set()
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
        prev = self.rows
        self.rows = tm.ManagerRows(self.memory)
        self.cancel = Event()
        self.pool.submit(self._read, self.rows, self.cancel, 0, filters, prev=prev)

    def request(self, start):
        if self.rows is not None:
            self.pool.submit(self._read, self.rows, self.cancel, start)

    def select(self, row, *, entry_id=None):
        self.selection.set()
        if row is not None and self.rows is not None:
            self.selection = Event()
            self.pool.submit(
                self._read, self.rows, self.cancel, row, selection=self.selection, entry_id=entry_id,
            )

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

    def _read(self, rows, cancel, start, filters=None, selection=None, entry_id=None, prev=None):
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
                    entry = rows.detail(start, entry_id=entry_id)
                    if rows.stale:
                        self.stale.emit(rows)
                    else:
                        self.entry_ready.emit(selection, entry)
                    return
                counts = None
                if filters:
                    counts = rows.load(*filters, cancel.is_set,
                                       lambda page: self.page_ready.emit(rows, 0, page, (len(page), None, None)))
                if not cancel.is_set():
                    page = rows.page(start)
                    if rows.stale:
                        self.stale.emit(rows)
                    else:
                        self.page_ready.emit(rows, start, page, counts)
        except (tm.TmError, OSError) as error:
            rows.close()
            if not cancel.is_set():
                cancel.set()
                self.failed.emit(rows, error)


class _MemoryTable(QAbstractTableModel):
    headers = (
        strings.TM_TABLE_SOURCE, strings.TM_TABLE_TARGET, strings.TM_TABLE_DIRECTION,
        strings.TM_TABLE_USE, strings.TM_TABLE_NOTE,
    )

    def __init__(self, memory: tm.TranslationMemory, parent: QWidget) -> None:
        super().__init__(parent)
        self.reader = _Reader(memory)
        self.destroyed.connect(self.reader.stop)
        self.count = 0
        self.pages = OrderedDict()
        self.pending = set()

    def rowCount(self, parent=None):
        return 0 if parent is not None and parent.isValid() else self.count

    def columnCount(self, parent=None):
        return 0 if parent is not None and parent.isValid() else len(self.headers)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.headers[section]
        return super().headerData(section, orientation, role)

    def ensure_page(self, row: int) -> None:
        start = row - row % tm.ManagerRows.PAGE
        if start not in self.pages and start not in self.pending:
            self.pending.add(start)
            self.reader.request(start)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or role not in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
            return None
        row = index.row()
        start = row - row % tm.ManagerRows.PAGE
        if start not in self.pages:
            self.ensure_page(row)
            return None
        self.pages.move_to_end(start)
        page = self.pages[start]
        offset = row - start
        if offset >= len(page) or page[offset]["id"] is None:
            return None
        entry = page[offset]
        return (entry["source_text"], entry["target_text"], direction_label(entry["direction"]),
                str(entry["use_count"]), entry["note"])[index.column()]

    def cached_entry_id(self, row: int) -> tuple[bool, int | None]:
        start = row - row % tm.ManagerRows.PAGE
        page = self.pages.get(start)
        if page is None or row - start >= len(page):
            return False, None
        return True, page[row - start]["id"]

    def clear(self):
        self.beginResetModel()
        self.count = 0
        self.pages.clear()
        self.pending.clear()
        self.endResetModel()

    def receive(self, start, page, count):
        previous = self.count
        old_page = self.pages.get(start)
        growing = count is not None and count > previous
        if growing:
            self.beginInsertRows(QModelIndex(), self.count, count - 1)
            self.count = count
        self.pending.discard(start)
        if page:
            self.pages[start] = page
            if len(self.pages) > 4:
                self.pages.popitem(last=False)
        if growing:
            self.endInsertRows()
        # Existing preview rows can change between snapshot and page fetch.
        end = min(previous, start + len(page))
        if start < end and old_page != page[:end - start]:
            self.dataChanged.emit(self.index(start, 0), self.index(end - 1, len(self.headers) - 1))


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
        filters = QHBoxLayout()
        filters.setContentsMargins(0, 0, 0, 0)
        filters.setSpacing(8)
        filters.addWidget(self._labelled(strings.TM_SEARCH_LABEL, self.search_edit), 2)
        filters.addWidget(self._labelled(strings.TM_FIELD_DIRECTION, self.direction_filter), 1)

        self.table = QTableView(self)
        self._model = _MemoryTable(memory, self.table)
        self.table.setModel(self._model)
        self.table.setAccessibleName(strings.TM_LIST_TITLE)
        self.table.verticalHeader().hide()
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setWordWrap(False)
        self.table.setAlternatingRowColors(True)
        self.table.setMinimumHeight(160)
        header = self.table.horizontalHeader()
        header.setStretchLastSection(True)
        fm = self.table.fontMetrics()
        # Interactive widths avoid QHeaderView.ResizeToContents scanning all rows and thrashing the 4-page LRU cache.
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
        row_actions = QHBoxLayout()
        row_actions.setContentsMargins(0, 0, 0, 0)
        row_actions.setSpacing(8)
        row_actions.addWidget(self.count_label, 1)
        row_actions.addWidget(self.edit_button)
        row_actions.addWidget(self.remove_button)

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

        fields = QHBoxLayout()
        fields.setContentsMargins(0, 0, 0, 0)
        fields.setSpacing(8)
        fields.addWidget(self._labelled(strings.TM_FIELD_SOURCE, self.source_edit), 1)
        fields.addWidget(self._labelled(strings.TM_FIELD_TARGET, self.target_edit), 1)
        options = QHBoxLayout()
        options.setContentsMargins(0, 0, 0, 0)
        options.setSpacing(8)
        options.addWidget(self._labelled(strings.TM_FIELD_DIRECTION, self.direction_combo), 2)
        options.addWidget(self._labelled(strings.TM_FIELD_TERMS_REVISION, self.terms_edit), 2)
        options.addWidget(self._labelled(strings.TM_FIELD_GAME_VERSION, self.game_edit), 2)
        options.addWidget(self._labelled(strings.TM_FIELD_NOTE, self.note_edit), 3)

        self.submit_button = QPushButton(strings.TM_ADD, self)
        self.submit_button.setObjectName("primaryButton")
        self.submit_button.clicked.connect(self._submit)
        self.cancel_edit_button = QPushButton(strings.TM_CANCEL_EDIT, self)
        self.cancel_edit_button.setObjectName("secondaryButton")
        self.cancel_edit_button.clicked.connect(self._cancel_edit)
        for field in (self.source_edit, self.target_edit, self.terms_edit, self.game_edit, self.note_edit):
            field.returnPressed.connect(self._submit)
        form_actions = QHBoxLayout()
        form_actions.setContentsMargins(0, 0, 0, 0)
        form_actions.setSpacing(8)
        form_actions.addWidget(self.cancel_edit_button)
        form_actions.addStretch(1)
        form_actions.addWidget(self.submit_button)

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
        footer = QHBoxLayout()
        footer.setContentsMargins(0, 0, 0, 0)
        footer.setSpacing(8)
        footer.addWidget(self.import_button)
        footer.addWidget(self.export_button)
        footer.addWidget(self.clear_button)
        footer.addStretch(1)
        footer.addWidget(self.close_button)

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
        self.finished.connect(self._reader.stop)
        QApplication.instance().aboutToQuit.connect(self._reader.stop)
        self._selected = None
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

    def closeEvent(self, event):
        # A never-shown QDialog accepts close without emitting finished.
        self._reader.stop()
        super().closeEvent(event)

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
            if sel_row is None:
                self._show_entry(None)
                return
            cached, entry_id = self._model.cached_entry_id(sel_row)
            if cached and entry_id != entry.id:
                self.table.clearSelection()
                self._show_entry(None)
                return
        self._show_entry(entry)
        if self._edit_pending and entry:
            self._edit_selected()

    @Slot(object, int, object, object)
    def _receive(self, rows, start, page, result):
        if rows is not self._reader.rows:
            return
        count, total, selected = result or (None, None, None)
        self._model.receive(start, page, count)
        sel_row = self._selected_row()
        if sel_row is not None and start <= sel_row < start + tm.ManagerRows.PAGE:
            cached, entry_id = self._model.cached_entry_id(sel_row)
            if self._selected is not None:
                if not cached or entry_id != self._selected.id:
                    self.table.clearSelection()
            elif cached and entry_id is not None:
                self._reader.select(sel_row, entry_id=entry_id)
        if total is not None:
            self._total_count = total
            self.empty_label.setVisible(not count)
            filtered = self.search_edit.text().strip() or self.direction_filter.currentData()
            text = (
                strings.TM_FILTERED_COUNT.format(n=count, total=total) if filtered
                else strings.TM_ENTRY_COUNT.format(n=total)
            )
            if self._pending_write is not None and self._pending_write["rows"] is rows:
                self._pending_write["count_text"] = text
            else:
                self.count_label.setText(text)
            if selected is not None:
                self.table.selectRow(selected)

    def _selected_row(self):
        rows = self.table.selectionModel().selectedRows()
        return rows[0].row() if rows else None

    def _on_selection_changed(self) -> None:
        self._edit_pending = False
        self._show_entry(None)
        row = self._selected_row()
        if row is None:
            self._reader.select(None)
            return
        cached, entry_id = self._model.cached_entry_id(row)
        if cached:
            self._reader.select(None if entry_id is None else row, entry_id=entry_id)
        else:
            self._reader.select(None)
            self._model.ensure_page(row)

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
        fields = (
            (self.source_edit, strings.TM_FIELD_SOURCE, "source", tm.SOURCE_SCALARS),
            (self.target_edit, strings.TM_FIELD_TARGET, "target", tm.TARGET_SCALARS),
            (self.note_edit, strings.TM_FIELD_NOTE_SHORT, "note", tm.NOTE_SCALARS),
        )
        values: dict[str, str] = {}
        for edit, label, key, (low, high) in fields:
            text = edit.text().strip()
            if low > 0 and not text:
                self.form_error.show_error(strings.TM_FIELD_REQUIRED.format(field=label))
                edit.setFocus()
                return None
            if len(text) > high:
                self.form_error.show_error(strings.TM_FIELD_TOO_LONG.format(field=label, max=high))
                edit.setFocus()
                return None
            if "\u0000" in text or any(0xD800 <= ord(ch) <= 0xDFFF for ch in text):
                self.form_error.show_error(strings.TM_FIELD_INVALID.format(field=label))
                edit.setFocus()
                return None
            values[key] = text
        optional: dict[str, str | None] = {}
        for edit, label, key in ((self.terms_edit, strings.TM_FIELD_TERMS_REVISION, "terms_db_revision"),
                                 (self.game_edit, strings.TM_FIELD_GAME_VERSION, "game_version")):
            text = edit.text().strip()
            if len(text) > tm.REVISION_SCALARS[1]:
                self.form_error.show_error(
                    strings.TM_FIELD_TOO_LONG.format(field=label, max=tm.REVISION_SCALARS[1]))
                edit.setFocus()
                return None
            if "\u0000" in text or any(0xD800 <= ord(ch) <= 0xDFFF for ch in text):
                self.form_error.show_error(strings.TM_FIELD_INVALID.format(field=label))
                edit.setFocus()
                return None
            optional[key] = text or None
        self.form_error.clear()
        return {
            "source_text": values["source"],
            "target_text": values["target"],
            "note": values["note"],
            "direction": self.direction_combo.currentData(),
            "terms_db_revision": optional["terms_db_revision"],
            "game_version": optional["game_version"],
        }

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
