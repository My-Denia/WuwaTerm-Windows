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

from collections import OrderedDict, deque
from pathlib import Path
import sqlite3
from threading import Condition, Event, Lock, Thread
from time import monotonic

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
    """Serialize all SQLite work on one worker thread with priority merging.

    Priority order:
      stop > serialized writes > latest search (with adaptive debounce)
      > viewport page requests (LIFO coalesced, max 4 + next-page prefetch)
      > selected row detail (latest-wins) > background scan / sparse landmarks.
    """

    MAX_PENDING_PAGES = 4

    page_ready = Signal(object, int, object, object)
    entry_ready = Signal(object, object)
    failed = Signal(object, object)
    write_done = Signal(int, str, object, object)
    clear_count_ready = Signal(int)

    def __init__(self, memory: tm.TranslationMemory) -> None:
        super().__init__()
        self.memory = memory
        self.stopped = False
        self.rows: tm.ManagerRows | None = None
        self.cancel = Event()
        self.selection = Event()

        self._lock = Lock()
        self._cond = Condition(self._lock)
        self._stop_requested = False
        self._db: sqlite3.Connection | None = None
        self._cache = tm._ReaderCache()

        self._write_seq = 0
        self._pending_writes: deque[tuple[int, str, tuple, dict]] = deque()
        self._pending_search: tuple[tm.ManagerRows, Event, tuple, float] | None = None
        self._pending_pages: list[tuple[tm.ManagerRows, Event, int]] = []
        self._pending_selection: tuple[tm.ManagerRows, Event, Event, int] | None = None
        self._pending_prefetch: tuple[tm.ManagerRows, Event, int] | None = None
        self._prefetched_pages: set[int] = set()
        self._bg_rows: tuple[tm.ManagerRows, Event] | None = None
        self._active_rows: tm.ManagerRows | None = None

        self._thread = Thread(target=self._run, name="tm-reader", daemon=True)
        self._thread.start()

    def _ensure_db(self) -> sqlite3.Connection | None:
        if self._db is not None:
            return self._db
        if not self.memory.usable or not self.memory.path.exists():
            return None
        self._db = self.memory._open_manager_connection()
        self._cache = tm._ReaderCache()
        return self._db

    def _close_db(self) -> None:
        db = self._db
        if db is not None:
            self._db = None
            tm._close_manager_connection(db)

    def reset(self) -> None:
        with self._lock:
            self.cancel.set()
            self.selection.set()
            self.rows = None
            self._pending_search = None
            self._pending_pages.clear()
            self._pending_selection = None
            self._pending_prefetch = None
            self._prefetched_pages.clear()
            self._bg_rows = None
            self._cond.notify_all()

    @Slot()
    def stop(self) -> None:
        with self._lock:
            if self.stopped:
                return
            self.stopped = True
            self._stop_requested = True
            self.cancel.set()
            self.selection.set()
            self.rows = None
            self._pending_writes.clear()
            self._pending_search = None
            self._pending_pages.clear()
            self._pending_selection = None
            self._pending_prefetch = None
            self._prefetched_pages.clear()
            self._bg_rows = None
            self._cond.notify_all()

    def search(self, query: str, direction: str | None, select_id: int | None, *, delay_s: float = 0.0) -> None:
        with self._lock:
            if self.stopped:
                return
            self.cancel.set()
            self.selection.set()
            rows = tm.ManagerRows(self.memory)
            rows.incremental = True
            cancel = Event()
            self.rows = rows
            self.cancel = cancel
            due_at = monotonic() + delay_s if delay_s > 0.0 else 0.0
            self._pending_search = (rows, cancel, (query, direction, select_id), due_at)
            self._pending_pages.clear()
            self._pending_selection = None
            self._pending_prefetch = None
            self._prefetched_pages.clear()
            self._bg_rows = None
            self._cond.notify_all()

    def request(self, start: int) -> list[int]:
        dropped: list[int] = []
        with self._lock:
            if self.stopped or self.rows is None:
                return dropped
            rows = self.rows
            cancel = self.cancel
            # Coalesce duplicates and promote to top (LIFO: newest viewport page wins).
            self._pending_pages = [
                item for item in self._pending_pages if not (item[0] is rows and item[2] == start)
            ]
            self._pending_pages.append((rows, cancel, start))
            while len(self._pending_pages) > self.MAX_PENDING_PAGES:
                old_rows, _old_cancel, old_start = self._pending_pages.pop(0)
                if old_rows is rows:
                    dropped.append(old_start)
            self._cond.notify_all()
        return dropped

    def select(self, entry_id: int | None) -> None:
        with self._lock:
            self.selection.set()
            if entry_id is None or self.stopped or self.rows is None:
                self._pending_selection = None
                return
            sel = Event()
            self.selection = sel
            self._pending_selection = (self.rows, self.cancel, sel, entry_id)
            self._cond.notify_all()

    def submit_write(self, op_name: str, *args, **kwargs) -> int:
        with self._lock:
            if self.stopped:
                return 0
            self._write_seq += 1
            op_id = self._write_seq
            self._pending_writes.append((op_id, op_name, args, kwargs))
            self._cond.notify_all()
            return op_id

    def request_clear_count(self) -> None:
        with self._lock:
            if self.stopped:
                return
            self._pending_writes.append((0, "clear_count", (), {}))
            self._cond.notify_all()

    def _run(self) -> None:
        try:
            while True:
                task = self._next_task()
                if task is None:
                    break
                kind = task[0]
                if kind == "write":
                    self._do_write(task[1], task[2], task[3], task[4])
                elif kind == "search":
                    self._do_search(task[1], task[2], task[3])
                elif kind == "page":
                    self._do_page(task[1], task[2], task[3], prefetch=True)
                elif kind == "select":
                    self._do_select(task[1], task[2], task[3], task[4])
                elif kind == "prefetch":
                    self._do_page(task[1], task[2], task[3], prefetch=False)
                elif kind == "bg":
                    self._do_background(task[1], task[2])
        finally:
            if self._active_rows is not None:
                self._active_rows.close()
                self._active_rows = None
            self._close_db()

    def _next_task(self) -> tuple | None:
        with self._lock:
            while True:
                if self._stop_requested:
                    return None
                if self._pending_writes:
                    op_id, op_name, args, kwargs = self._pending_writes.popleft()
                    return ("write", op_id, op_name, args, kwargs)
                if self._pending_search is not None:
                    rows, cancel, filters, due_at = self._pending_search
                    if cancel.is_set():
                        self._pending_search = None
                        continue
                    now = monotonic()
                    if due_at > now:
                        self._cond.wait(timeout=due_at - now)
                        continue
                    self._pending_search = None
                    return ("search", rows, cancel, filters)
                if self._pending_pages:
                    rows, cancel, start = self._pending_pages.pop()  # LIFO
                    if cancel.is_set():
                        continue
                    return ("page", rows, cancel, start)
                if self._pending_selection is not None:
                    rows, cancel, sel, entry_id = self._pending_selection
                    self._pending_selection = None
                    if cancel.is_set() or sel.is_set():
                        continue
                    return ("select", rows, cancel, sel, entry_id)
                if self._pending_prefetch is not None:
                    rows, cancel, start = self._pending_prefetch
                    self._pending_prefetch = None
                    if cancel.is_set():
                        continue
                    return ("prefetch", rows, cancel, start)
                if self._bg_rows is not None:
                    rows, cancel = self._bg_rows
                    if cancel.is_set() or (rows.stream_done and not rows.needs_landmarks):
                        self._bg_rows = None
                        continue
                    return ("bg", rows, cancel)
                self._cond.wait()

    def _do_write(self, op_id: int, op_name: str, args: tuple, kwargs: dict) -> None:
        if op_name == "clear_count":
            try:
                db = self._ensure_db()
                if db is None:
                    count = 0
                else:
                    self._cache.sync(db)
                    count = tm._count_entries(db, None, self._cache)
            except (tm.TmError, sqlite3.Error, OSError):
                self._close_db()
                count = 0
            if not self.stopped:
                self.clear_count_ready.emit(count)
            return
        try:
            result = getattr(self.memory, op_name)(*args, **kwargs)
            error = None
        except (tm.TmError, KeyError, OSError) as exc:
            result = None
            error = exc
        if not self.stopped:
            self.write_done.emit(op_id, op_name, result, error)

    def _handle_read_error(self, rows: tm.ManagerRows, cancel: Event, error: BaseException) -> None:
        if isinstance(error, sqlite3.OperationalError) and error.sqlite_errorcode == sqlite3.SQLITE_INTERRUPT:
            if self._db is not None:
                try:
                    if self._db.in_transaction:
                        self._db.rollback()
                    self._db.set_progress_handler(None, 0)
                except sqlite3.Error:
                    self._close_db()
            return
        self._close_db()
        rows.close()
        with self._lock:
            if self._bg_rows is not None and self._bg_rows[0] is rows:
                self._bg_rows = None
        if not cancel.is_set():
            cancel.set()
            wrapped = (
                tm.TmError("tm_store_error", type(error).__name__)
                if isinstance(error, sqlite3.Error)
                else error
            )
            self.failed.emit(rows, wrapped)

    def _do_search(self, rows: tm.ManagerRows, cancel: Event, filters: tuple) -> None:
        if cancel.is_set():
            return
        try:
            if self._active_rows is not None and self._active_rows is not rows:
                self._active_rows.close()
            self._active_rows = rows
            db = self._ensure_db()
            if db is not None:
                rows.attach(db, self._cache)
            counts = rows.load(*filters, cancel.is_set, None)
            if cancel.is_set():
                return
            if self._db is not None:
                self._db.set_progress_handler(cancel.is_set, tm.ManagerRows._PROGRESS_STEPS)
            try:
                page0 = rows.page(0)
            finally:
                if self._db is not None:
                    self._db.set_progress_handler(None, 0)
            if cancel.is_set():
                return
            if rows.stream_done:
                self.page_ready.emit(rows, 0, page0, counts)
                if rows.needs_landmarks:
                    with self._lock:
                        if not cancel.is_set():
                            self._bg_rows = (rows, cancel)
            else:
                # Path 3 Batch 1: paint exact Page 0 immediately; keep count_label loading until done.
                self.page_ready.emit(rows, 0, page0, (rows.count, None, rows.selected))
                with self._lock:
                    if not cancel.is_set():
                        self._bg_rows = (rows, cancel)
        except (tm.TmError, sqlite3.Error, OSError) as error:
            self._handle_read_error(rows, cancel, error)

    def _do_page(self, rows: tm.ManagerRows, cancel: Event, start: int, *, prefetch: bool) -> None:
        if cancel.is_set():
            return
        try:
            db = self._ensure_db()
            if db is not None and rows.db is None:
                rows.attach(db, self._cache)
            if self._db is not None:
                self._db.set_progress_handler(cancel.is_set, tm.ManagerRows._PROGRESS_STEPS)
            try:
                page = rows.page(start)
            finally:
                if self._db is not None:
                    self._db.set_progress_handler(None, 0)
            if cancel.is_set():
                return
            self.page_ready.emit(rows, start, page, None)
            if prefetch:
                next_start = start + rows.PAGE
                if next_start < rows.count and (rows.stream_done or next_start + rows.PAGE <= rows.count):
                    with self._lock:
                        if not cancel.is_set() and next_start not in self._prefetched_pages:
                            self._prefetched_pages.add(next_start)
                            self._pending_prefetch = (rows, cancel, next_start)
        except (tm.TmError, sqlite3.Error, OSError) as error:
            self._handle_read_error(rows, cancel, error)

    def _do_select(self, rows: tm.ManagerRows, cancel: Event, sel: Event, entry_id: int) -> None:
        if cancel.is_set() or sel.is_set():
            return
        try:
            db = self._ensure_db()
            if db is not None and rows.db is None:
                rows.attach(db, self._cache)
            if self._db is not None:
                self._db.set_progress_handler(cancel.is_set, tm.ManagerRows._PROGRESS_STEPS)
            try:
                detail = rows.detail_by_id(entry_id)
            finally:
                if self._db is not None:
                    self._db.set_progress_handler(None, 0)
            if not cancel.is_set() and not sel.is_set():
                self.entry_ready.emit(sel, detail)
        except (tm.TmError, sqlite3.Error, OSError) as error:
            self._handle_read_error(rows, cancel, error)

    def _do_background(self, rows: tm.ManagerRows, cancel: Event) -> None:
        if cancel.is_set():
            return
        try:
            if not rows.stream_done:
                prev_count = rows.count
                prev_selected = rows.selected
                done = rows.step_scan(cancel.is_set)
                if cancel.is_set():
                    return
                if done:
                    with self._lock:
                        if self._bg_rows is not None and self._bg_rows[0] is rows:
                            self._bg_rows = None
                    self.page_ready.emit(rows, -1, None, (rows.count, rows.total, rows.selected))
                elif rows.count != prev_count or rows.selected != prev_selected:
                    self.page_ready.emit(rows, -1, None, (rows.count, None, rows.selected))
            elif rows.needs_landmarks:
                done = rows.step_landmarks(cancel.is_set)
                if done:
                    with self._lock:
                        if self._bg_rows is not None and self._bg_rows[0] is rows:
                            self._bg_rows = None
            else:
                with self._lock:
                    if self._bg_rows is not None and self._bg_rows[0] is rows:
                        self._bg_rows = None
        except (tm.TmError, sqlite3.Error, OSError) as error:
            self._handle_read_error(rows, cancel, error)


class _MemoryTable(QAbstractTableModel):
    MAX_CACHED_PAGES = 64
    headers = (
        strings.TM_TABLE_SOURCE, strings.TM_TABLE_TARGET, strings.TM_TABLE_DIRECTION,
        strings.TM_TABLE_USE, strings.TM_TABLE_NOTE,
    )

    def __init__(self, memory: tm.TranslationMemory, parent: QWidget) -> None:
        super().__init__(parent)
        self.reader = _Reader(memory)
        self.destroyed.connect(self.reader.stop)
        self.count = 0
        self.pages: OrderedDict[int, list] = OrderedDict()
        self.pending: set[int] = set()

    def rowCount(self, parent=None):
        return 0 if parent is not None and parent.isValid() else self.count

    def columnCount(self, parent=None):
        return 0 if parent is not None and parent.isValid() else len(self.headers)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.headers[section]
        return super().headerData(section, orientation, role)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or role not in (
            Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole, Qt.ItemDataRole.UserRole,
        ):
            return None
        row = index.row()
        start = row - row % tm.ManagerRows.PAGE
        if start not in self.pages:
            if start not in self.pending:
                self.pending.add(start)
                for dropped in self.reader.request(start):
                    self.pending.discard(dropped)
            return None
        self.pages.move_to_end(start)
        page = self.pages[start]
        offset = row - start
        if offset >= len(page):
            return None
        entry = page[offset]
        if entry is None or entry["id"] is None:
            return None
        if role == Qt.ItemDataRole.UserRole:
            return entry["id"]
        return (entry["source_text"], entry["target_text"], direction_label(entry["direction"]),
                str(entry["use_count"]), entry["note"])[index.column()]

    def clear(self):
        self.beginResetModel()
        self.count = 0
        self.pages.clear()
        self.pending.clear()
        self.endResetModel()

    def receive(self, start, page, count):
        previous = self.count
        old_page = self.pages.get(start) if page is not None and start >= 0 else None
        growing = count is not None and count > previous
        size = tm.ManagerRows.PAGE
        invalidated = None
        if growing:
            self.beginInsertRows(QModelIndex(), self.count, count - 1)
            self.count = count
            tail = previous - previous % size
            if previous and tail in self.pages and len(self.pages[tail]) < size:
                del self.pages[tail]
                invalidated = tail
        if start >= 0:
            self.pending.discard(start)
            if page is not None and len(page) < size and start + len(page) < self.count:
                # A delayed partial page cannot satisfy the newly visible rows.
                page = None
                invalidated = start
        if page is not None and start >= 0:
            # Cache empty / all-None pages too so external deletions never re-query in a loop.
            self.pages[start] = page
            self.pages.move_to_end(start)
            while len(self.pages) > self.MAX_CACHED_PAGES:
                self.pages.popitem(last=False)
        if growing:
            self.endInsertRows()
        if invalidated is not None:
            last = min(invalidated + size, self.count) - 1
            self.dataChanged.emit(self.index(invalidated, 0), self.index(last, len(self.headers) - 1))
        if page is not None and start >= 0:
            # Existing cached rows can change between snapshot and page fetch.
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
        self.search_edit.textChanged.connect(self._on_search_text_changed)
        self.search_edit.returnPressed.connect(lambda: self._reload_rows(delay_s=0.0))
        self.direction_filter = ChevronComboBox(self)
        self.direction_filter.addItem(strings.TM_DIRECTION_ANY, None)
        self.direction_filter.addItem(strings.TM_DIRECTION_EN, "en")
        self.direction_filter.addItem(strings.TM_DIRECTION_ZH, "zh")
        self.direction_filter.currentIndexChanged.connect(lambda _index: self._reload_rows(delay_s=0.0))
        filters = QHBoxLayout()
        filters.setContentsMargins(0, 0, 0, 0)
        filters.setSpacing(8)
        filters.addWidget(self._labelled(strings.TM_SEARCH_LABEL, self.search_edit), 2)
        filters.addWidget(self._labelled(strings.TM_FIELD_DIRECTION, self.direction_filter), 1)

        self.table = QTableView(self)
        self._model = _MemoryTable(memory, self.table)
        self.table.setModel(self._model)
        self.table.setAccessibleName(strings.TM_LIST_TITLE)
        vheader = self.table.verticalHeader()
        vheader.hide()
        vheader.setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        vheader.setDefaultSectionSize(vheader.defaultSectionSize())
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setWordWrap(False)
        self.table.setAlternatingRowColors(True)
        self.table.setMinimumHeight(160)
        header = self.table.horizontalHeader()
        header.setStretchLastSection(True)
        for column in (0, 1):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Interactive)
            self.table.setColumnWidth(column, 200)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        header.setResizeContentsPrecision(0)  # Size from visible rows only.
        self.table.selectionModel().selectionChanged.connect(self._on_selection_changed)
        self._model.dataChanged.connect(self._on_rows_changed)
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
        self._reader.failed.connect(self._read_failed)
        self._reader.write_done.connect(self._on_write_done)
        self._reader.clear_count_ready.connect(self._on_clear_count_ready)
        self.finished.connect(self._reader.stop)
        QApplication.instance().aboutToQuit.connect(self._reader.stop)
        self._selected = None
        self._edit_pending = False
        self._total_count: int | None = None
        self._clear_count_pending = False
        self._active_write_op: tuple[int, str, int | None] | None = None
        self._count_label_before_write: str = ""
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
        for widget in (self.search_edit, self.direction_filter, self.source_edit, self.target_edit,
                       self.terms_edit, self.game_edit, self.note_edit, self.direction_combo,
                       self.submit_button, self.cancel_edit_button, self.edit_button, self.remove_button,
                       self.import_button, self.export_button, self.clear_button):
            widget.setEnabled(usable)
        self._update_row_actions()

    def _on_search_text_changed(self, _text: str) -> None:
        text = self.search_edit.text().strip()
        if not text:
            delay_s = 0.0
        elif len(text) >= 3:
            delay_s = 0.08
        else:
            delay_s = 0.15
        self._reload_rows(delay_s=delay_s)

    def _reload_rows(self, select_id: int | None = None, *, delay_s: float = 0.0) -> None:
        if self._reader.stopped:
            return
        direction = self.direction_filter.currentData()
        search = self.search_edit.text().strip()
        self._model.clear()
        self._total_count = None
        self._count_label_before_write = strings.STATUS_LOADING
        self.empty_label.hide()
        self.count_label.setText(strings.STATUS_LOADING)
        self._on_selection_changed()
        self._reader.search(search, direction, select_id, delay_s=delay_s)

    @Slot(object, object)
    def _read_failed(self, rows, error):
        if rows is self._reader.rows:
            self._reader.reset()
            self._model.clear()
            self._on_selection_changed()
            self.count_label.setText(refusal_text(error))

    @Slot(object, object)
    def _receive_entry(self, selection, entry):
        if selection.is_set():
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
        if total is not None:
            self._total_count = total
            self.empty_label.setVisible(not count)
            filtered = self.search_edit.text().strip() or self.direction_filter.currentData()
            self.count_label.setText(
                strings.TM_FILTERED_COUNT.format(n=count, total=total) if filtered
                else strings.TM_ENTRY_COUNT.format(n=total)
            )
            if selected is not None:
                self.table.selectRow(selected)
        elif selected is not None and self._selected_row() != selected:
            self.table.selectRow(selected)

    def _selected_row(self):
        rows = self.table.selectionModel().selectedRows()
        return rows[0].row() if rows else None

    def _on_selection_changed(self) -> None:
        self._edit_pending = False
        self._load_selected_entry(self._selected_row())

    def _on_rows_changed(self, first, last) -> None:
        row = self._selected_row()
        if row is not None and first.row() <= row <= last.row():
            self._load_selected_entry(row)

    def _load_selected_entry(self, row: int | None) -> None:
        # Reading UserRole requests a missing page. Its dataChanged retries with the displayed ID.
        entry_id = self._model.index(row, 0).data(Qt.ItemDataRole.UserRole) if row is not None else None
        self._show_entry(None)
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
        busy = self._active_write_op is not None
        has_selection = self._selected is not None and self._memory.usable and not busy
        self.edit_button.setEnabled(has_selection)
        self.remove_button.setEnabled(has_selection)
        self.clear_button.setEnabled(self._memory.usable and not busy)
        if self._editing is not None:
            self.submit_button.setEnabled(has_selection and self._selected.id == self._editing)
        else:
            self.submit_button.setEnabled(self._memory.usable and not busy)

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

    def _clear_form(self) -> None:
        for edit in (self.source_edit, self.target_edit, self.terms_edit, self.game_edit, self.note_edit):
            edit.clear()
        self.form_error.clear()

    def _begin_write(self, op_name: str, target_id: int | None, *args, **kwargs) -> None:
        self._count_label_before_write = self.count_label.text()
        op_id = self._reader.submit_write(op_name, *args, **kwargs)
        if not op_id:
            return
        self._active_write_op = (op_id, op_name, target_id)
        self.count_label.setText(strings.STATUS_LOADING)
        self._update_row_actions()

    @Slot(int, str, object, object)
    def _on_write_done(self, op_id: int, op_name: str, result: object, error: BaseException | None) -> None:
        active = self._active_write_op
        if active is None or active[0] != op_id:
            return
        _, _, target_id = active
        self._active_write_op = None
        if self._reader.stopped:
            return
        self._update_row_actions()

        if error is not None and self.count_label.text() == strings.STATUS_LOADING:
            self.count_label.setText(self._count_label_before_write)

        if op_name in ("add", "update"):
            if isinstance(error, tm.TmError):
                if error.code == "tm_duplicate_entry":
                    self.form_error.show_error(strings.TM_NOTICE_DUPLICATE)
                elif error.code == "tm_too_many_entries":
                    self.form_error.show_error(strings.TM_LIST_FULL)
                else:
                    self.form_error.show_error(refusal_text(error))
                return
            if isinstance(error, KeyError):
                self._cancel_edit()
                self._reload_rows()
                self._say(strings.TM_NOTICE_REMOVED)
                return
            if isinstance(error, OSError):
                self.form_error.show_error(strings.TM_SAVE_FAILED.format(reason=_os_reason(error)))
                return
            self._clear_form()
            self._set_mode(None)
            self._reload_rows(select_id=result.id)
            self._say(strings.TM_NOTICE_UPDATED if op_name == "update" else strings.TM_NOTICE_ADDED)
            self.changed.emit()
            return

        if op_name == "remove":
            if isinstance(error, KeyError):
                self._reload_rows()
                return
            if isinstance(error, tm.TmError):
                self.banner.show_message(strings.TM_SAVE_FAILED.format(reason=refusal_text(error)), SEVERITY_DANGER)
                return
            if isinstance(error, OSError):
                self.banner.show_message(strings.TM_SAVE_FAILED.format(reason=_os_reason(error)), SEVERITY_DANGER)
                return
            if self._editing == target_id:
                self._cancel_edit()
            self._reload_rows()
            self._say(strings.TM_NOTICE_REMOVED)
            self.changed.emit()
            return

        if op_name == "clear":
            if isinstance(error, tm.TmError):
                self.banner.show_message(strings.TM_SAVE_FAILED.format(reason=refusal_text(error)), SEVERITY_DANGER)
                return
            if isinstance(error, OSError):
                self.banner.show_message(strings.TM_SAVE_FAILED.format(reason=_os_reason(error)), SEVERITY_DANGER)
                return
            self._cancel_edit()
            self._reload_rows()
            self._say(strings.TM_NOTICE_CLEARED)
            self.changed.emit()

    def _submit(self) -> None:
        if self._reader.stopped or not self.submit_button.isEnabled() or self._active_write_op is not None:
            return
        values = self._read_form()
        if values is None:
            return
        editing = self._editing
        if editing is None:
            self._begin_write("add", None, **values)
        else:
            self._begin_write("update", editing, editing, **values)

    def _edit_selected(self) -> None:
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
        if self._reader.stopped or self._active_write_op is not None:
            return
        entry = self._selected
        if entry is None or not self._memory.usable:
            return
        if not self._ask(strings.TM_REMOVE_CONFIRM.format(source=entry.source_text),
                         strings.TM_REMOVE, strings.TM_CLEAR_KEEP):
            return
        if entry is not self._selected or self._reader.rows is None or self._reader.stopped:
            return
        self._begin_write("remove", entry.id, entry.id)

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
        if self._reader.stopped:
            return False
        name, _ = QFileDialog.getOpenFileName(self, strings.TM_IMPORT_TITLE, "", strings.TM_FILE_FILTER)
        if not name:
            return False
        return self.import_path(Path(name))

    def import_path(self, path: Path) -> bool:
        """Merges the file's confirmed pairs into the memory, or changes nothing."""
        if self._reader.stopped:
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
        if self._reader.stopped:
            return False
        name, _ = QFileDialog.getSaveFileName(
            self, strings.TM_EXPORT_TITLE, strings.TM_EXPORT_DEFAULT_NAME, strings.TM_FILE_FILTER)
        if not name:
            return False
        return self.export_path(Path(name))

    def export_path(self, path: Path) -> bool:
        if self._reader.stopped:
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
        if self._reader.stopped or not self._memory.usable or self._active_write_op is not None:
            return
        if self._clear_count_pending:
            return
        if self._total_count is not None:
            self._confirm_and_clear(self._total_count)
            return
        self._clear_count_pending = True
        self._reader.request_clear_count()

    @Slot(int)
    def _on_clear_count_ready(self, count: int) -> None:
        self._clear_count_pending = False
        if self._reader.stopped or not self._memory.usable or self._active_write_op is not None:
            return
        self._total_count = count
        self._confirm_and_clear(count)

    def _confirm_and_clear(self, count: int) -> None:
        if not count:
            return
        if not self._ask(strings.TM_CLEAR_PROMPT.format(n=count),
                         strings.TM_CLEAR_CONFIRM, strings.TM_CLEAR_KEEP):
            return
        if self._reader.stopped or self._active_write_op is not None:
            return
        self._begin_write("clear", None)
