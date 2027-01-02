"""My terms (reference): the local user termbase, in the workbench and as a dialog.

Two widgets, one store (``termbase.TermbaseStore``):

* ``MyTermsPanel`` sits in the manuscript inspector. It lists which of the
  person's own terms occur in the open source text, for the current
  direction, and opens the dialog.
* ``TermbaseDialog`` adds, edits and deletes entries and imports and exports
  ``wuwaterm-termbase-v1`` files. Every change is saved to the local file
  atomically before the list shows it.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QSize, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QTableView,
    QVBoxLayout,
    QWidget,
)

from .. import consistency_lqa as clqa
from .. import strings
from .. import termbase as tb
from .components import Banner, ChevronComboBox, FieldError
from .error_presentation import SEVERITY_DANGER, SEVERITY_WARN
from .icons import icon

# Hits listed in the inspector; the rest are counted, not drawn.
MAX_LISTED_HITS = 5

_REFUSALS = {
    "termbase_not_json": strings.TERMBASE_ERROR_NOT_JSON,
    "termbase_too_large": strings.TERMBASE_ERROR_TOO_LARGE,
    "termbase_too_many_entries": strings.TERMBASE_ERROR_TOO_MANY,
    "termbase_duplicate_key": strings.TERMBASE_ERROR_DUPLICATE_KEY,
    "termbase_forbidden_key": strings.TERMBASE_ERROR_FORBIDDEN_KEY,
    "termbase_nul": strings.TERMBASE_ERROR_NUL,
    "termbase_surrogate": strings.TERMBASE_ERROR_SURROGATE,
    "termbase_non_finite": strings.TERMBASE_ERROR_NON_FINITE,
    "termbase_invalid_content": strings.TERMBASE_ERROR_INVALID_CONTENT,
}
_KIND_LABELS = {
    "community_term": strings.TERMBASE_KIND_COMMUNITY,
    "preferred_term": strings.TERMBASE_KIND_PREFERRED,
    "do_not_translate": strings.TERMBASE_KIND_DO_NOT_TRANSLATE,
}
_DIRECTION_LABELS = {"en": strings.TERMBASE_DIRECTION_EN, "zh": strings.TERMBASE_DIRECTION_ZH}
_TABLE_HEADERS = (
    strings.TERMBASE_FIELD_SOURCE,
    strings.TERMBASE_FIELD_TARGET,
    strings.TERMBASE_FIELD_DIRECTION,
    strings.TERMBASE_FIELD_KIND,
    strings.TERMBASE_FIELD_NOTE_SHORT,
)
_CELL_TEXT: tuple[Callable[[tb.TermbaseEntry], str], ...] = (
    lambda e: e["source"],
    lambda e: e["target"],
    lambda e: direction_label(e["direction"]),
    lambda e: kind_label(e["kind"]),
    lambda e: e["note"],
)


def kind_label(kind: str) -> str:
    return _KIND_LABELS.get(kind, kind)


def direction_label(direction: str) -> str:
    return _DIRECTION_LABELS.get(direction, direction)


def refusal_text(error: BaseException) -> str:
    """What a refused or unreadable termbase file means for the person."""
    if isinstance(error, tb.TermbaseError):
        text = _REFUSALS.get(error.code, strings.TERMBASE_ERROR_INVALID_CONTENT)
        if error.detail and error.code == "termbase_invalid_content":
            text += " " + strings.TERMBASE_ERROR_LOCATION.format(detail=error.detail)
        return text
    return strings.TERMBASE_FILE_UNREADABLE_IO


def _os_reason(error: OSError) -> str:
    # Reason without the path: the message is shown on screen and may be photographed.
    return error.strerror or type(error).__name__


def _collision_note(source: str, direction: str, official_terms: clqa.OfficialTermIndex | None) -> str:
    collision = clqa.find_official_term_collision(source, direction, official_terms)
    if collision is None:
        return ""
    official_target = clqa.official_target_for_direction(collision, direction)
    if official_target:
        return strings.TERMBASE_OFFICIAL_COLLISION_NOTE_WITH_TARGET.format(official=official_target)
    return strings.TERMBASE_OFFICIAL_COLLISION_NOTE


def _row_layout(*items: QWidget | tuple[QWidget, int] | None, spacing: int = 8) -> QHBoxLayout:
    row = QHBoxLayout()
    row.setContentsMargins(0, 0, 0, 0)
    row.setSpacing(spacing)
    for item in items:
        if item is None:
            row.addStretch(1)
        elif isinstance(item, tuple):
            row.addWidget(item[0], item[1])
        else:
            row.addWidget(item)
    return row


class MyTermsPanel(QFrame):
    """The inspector section: the person's own terms found in the source text."""

    manage_requested = Signal()

    def __init__(
        self,
        store: tb.TermbaseStore,
        parent: QWidget | None = None,
        *,
        official_terms: clqa.OfficialTermIndex | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("termbasePanel")
        self._store = store
        self._text = ""
        self._direction = "en"
        self._last_inputs = None
        self._official_terms = official_terms

        self.title_label = QLabel(strings.TERMBASE_TITLE, self, objectName="sectionTitle", wordWrap=True)
        self.manage_button = QPushButton(strings.TERMBASE_MANAGE, self, objectName="commandButton")
        self.manage_button.setToolTip(strings.TERMBASE_DIALOG_TITLE)
        self.manage_button.clicked.connect(self.manage_requested.emit)
        self.toggle_button = QPushButton(self, objectName="commandButton")
        self.toggle_button.setCheckable(True)
        self.toggle_button.setChecked(True)
        self.toggle_button.setFixedWidth(34)
        self.toggle_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.toggle_button.setAccessibleName(strings.TERMBASE_TITLE)
        self.toggle_button.setIconSize(QSize(16, 16))
        self.toggle_button.toggled.connect(self.set_expanded)

        self.count_label = QLabel(self, objectName="secondaryText", wordWrap=True)
        self.reference_label = QLabel(strings.TERMBASE_HIT_BADGE, self, objectName="secondaryText", wordWrap=True)
        self.basis_label = QLabel(self, objectName="secondaryText", wordWrap=True)
        self.notice_label = QLabel(self, objectName="secondaryText", wordWrap=True)
        for label in (self.count_label, self.reference_label, self.basis_label, self.notice_label):
            label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

        self._hits_host = QWidget(self, objectName="inspectorBody")
        self._hits_layout = QVBoxLayout(self._hits_host)
        self._hits_layout.setContentsMargins(0, 0, 0, 0)
        self._hits_layout.setSpacing(6)

        self._body = QWidget(self, objectName="inspectorBody")
        body = QVBoxLayout(self._body)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(6)
        for w in (self.reference_label, self.basis_label, self._hits_host, self.notice_label):
            body.addWidget(w)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 8, 0, 8)
        layout.setSpacing(6)
        layout.addLayout(_row_layout(self.toggle_button, (self.title_label, 1), self.manage_button))
        layout.addWidget(self.count_label)
        layout.addWidget(self._body)
        self.set_expanded(True)
        self.refresh()

    def set_expanded(self, expanded: bool) -> None:
        self._body.setVisible(expanded)
        self.toggle_button.setIcon(icon("chevron-down" if expanded else "chevron-right"))
        self.toggle_button.setToolTip(strings.TERMBASE_COLLAPSE if expanded else strings.TERMBASE_EXPAND)
        if self.toggle_button.isChecked() != expanded:
            self.toggle_button.setChecked(expanded)

    def is_expanded(self) -> bool:
        return self.toggle_button.isChecked()

    @property
    def matches(self) -> tb.TermbaseMatches:
        return self._matches

    def hit_texts(self) -> list[str]:
        out = []
        for index in range(self._hits_layout.count()):
            widget = self._hits_layout.itemAt(index).widget()
            if widget is not None and widget.objectName() == "termbaseHit":
                out.append("\n".join(label.text() for label in widget.findChildren(QLabel)))
        return out

    def clear_context(self) -> None:
        self._text = ""
        self._last_inputs = self._official_terms = None
        self._matches = tb.TermbaseMatches((), False)
        self._clear_hits()

    def set_context(self, text: str, direction: str) -> None:
        self.set_context_and_official_terms(text, direction, self._official_terms)

    def set_context_and_official_terms(
        self, source: object, direction: str, official_terms: clqa.OfficialTermIndex | None, *, text_key: object = None,
    ) -> None:
        self._direction = direction if direction in tb.TERMBASE_DIRECTION_VALUES else "en"
        self._official_terms = official_terms
        is_str = isinstance(source, str)
        self._text = source[:tb.MATCH_TEXT_LIMIT + 1] if is_str else ""
        self.refresh(source=None if is_str else source, text_key=text_key)

    def refresh(self, *, source: object = None, text_key: object = None) -> None:
        inputs = (self._text if text_key is None else text_key, self._direction,
                  self._official_terms, self._store.version, self._store.error)
        if inputs == self._last_inputs:
            return
        entries = self._store.raw_entries
        sample = "" if not entries else (
            source.read_slice("source", 0, min(source.text_len("source"), tb.MATCH_TEXT_LIMIT + 1))
            if source is not None else self._text
        )
        self._matches = tb.match_termbase(entries, sample, self._direction) if sample else tb.TermbaseMatches((), False)
        self._last_inputs = inputs
        self.count_label.setText(
            strings.TERMBASE_ENTRY_COUNT.format(n=len(entries))
            + (" · " + strings.TERMBASE_HIT_COUNT.format(n=len(self._matches.matches)) if self._matches.matches else "")
        )
        self.basis_label.setText(strings.TERMBASE_MATCH_BASIS.format(direction=direction_label(self._direction)))
        self._clear_hits()
        if not self._store.usable:
            self.notice_label.setText(strings.TERMBASE_FILE_UNREADABLE.format(reason=refusal_text(self._store.error)))
            return
        if not entries:
            self.notice_label.setText(strings.TERMBASE_HITS_EMPTY_BASE)
            return
        if not self._matches.matches:
            self.notice_label.setText(strings.TERMBASE_HITS_NONE)
        else:
            self.notice_label.setText("")
            for match in self._matches.matches[:MAX_LISTED_HITS]:
                self._hits_layout.addWidget(self._hit_card(match))
            if (rest := len(self._matches.matches) - MAX_LISTED_HITS) > 0:
                self.notice_label.setText(strings.TERMBASE_HITS_MORE.format(n=rest))
        if self._matches.truncated:
            more = self.notice_label.text()
            truncated = strings.TERMBASE_HITS_TRUNCATED.format(n=tb.MATCH_TEXT_LIMIT)
            self.notice_label.setText(f"{more}\n{truncated}" if more else truncated)

    def _clear_hits(self) -> None:
        while self._hits_layout.count():
            if (widget := self._hits_layout.takeAt(0).widget()) is not None:
                widget.setParent(None)
                widget.deleteLater()

    def _hit_card(self, match: tb.TermbaseMatch) -> QFrame:
        entry = match.entry
        card = QFrame(self._hits_host, objectName="termbaseHit")
        card.setToolTip(strings.TERMBASE_HIT_BADGE)
        lines = QVBoxLayout(card)
        lines.setContentsMargins(10, 6, 10, 6)
        lines.setSpacing(2)
        specs = [
            (f"{entry['source']} → {entry['target']}", "", True),
            (f"{kind_label(entry['kind'])} · " + strings.TERMBASE_HIT_OCCURRENCES.format(n=match.count), "secondaryText", False),
        ]
        if collision_text := _collision_note(entry["source"], entry["direction"], self._official_terms):
            specs.append((collision_text, "noticeText", True))
        if entry["note"]:
            specs.append((entry["note"], "secondaryText", True))
        for text, name, plain in specs:
            lbl = QLabel(text, card, wordWrap=True)
            if name:
                lbl.setObjectName(name)
            if plain:
                lbl.setTextFormat(Qt.TextFormat.PlainText)
            lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            lines.addWidget(lbl)
        return card


class _TermbaseTableModel(QAbstractTableModel):
    """Lightweight viewport-rendered model over local termbase entries."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._entries: list[tb.TermbaseEntry] = []
        self._collisions: dict[str, str] = {}

    def rowCount(self, parent: QModelIndex | None = None) -> int:
        return 0 if parent is not None and parent.isValid() else len(self._entries)

    def columnCount(self, parent: QModelIndex | None = None) -> int:
        return 0 if parent is not None and parent.isValid() else len(_TABLE_HEADERS)

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole):
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal and 0 <= section < len(_TABLE_HEADERS):
            return _TABLE_HEADERS[section]
        return None

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or not (0 <= index.row() < len(self._entries) and 0 <= index.column() < len(_TABLE_HEADERS)):
            return None
        entry = self._entries[index.row()]
        if role == Qt.ItemDataRole.UserRole:
            return entry["id"]
        if role not in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
            return None
        text = _CELL_TEXT[index.column()](entry)
        if role == Qt.ItemDataRole.ToolTipRole and (collision := self._collisions.get(entry["id"])):
            return f"{text}\n{collision}"
        return text

    def entry_at(self, row: int) -> tb.TermbaseEntry | None:
        return self._entries[row] if 0 <= row < len(self._entries) else None

    def reset_rows(self, entries: list[tb.TermbaseEntry], collisions: dict[str, str]) -> None:
        self.beginResetModel()
        self._entries = entries
        self._collisions = collisions
        self.endResetModel()


class TermbaseDialog(QDialog):
    """Manage the person's own terms: add, edit, delete, import and export."""

    changed = Signal()

    def __init__(
        self,
        store: tb.TermbaseStore,
        parent: QWidget | None = None,
        *,
        official_terms: clqa.OfficialTermIndex | None = None,
        official_query_requester: Callable[[str, str], None] | None = None,
        on_save_and_preview: Callable[[tb.TermbaseEntry], None] | None = None,
    ) -> None:
        super().__init__(parent)
        self._store = store
        self._editing: str | None = None
        self._official_terms = official_terms
        self._official_query_requester = official_query_requester
        self._on_save_and_preview = on_save_and_preview
        self._colliding_entries: dict[str, str] = {}
        self.setWindowTitle(strings.TERMBASE_DIALOG_TITLE)
        self.resize(QSize(720, 640))

        def button(text: str, slot, style: str = "secondaryButton", *, compact: bool = False) -> QPushButton:
            btn = QPushButton(text, self, objectName=style)
            if compact:
                btn.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
            btn.clicked.connect(slot)
            return btn

        def labelled(text: str, field: QWidget) -> QWidget:
            host = QWidget(self)
            col = QVBoxLayout(host)
            col.setContentsMargins(0, 0, 0, 0)
            col.setSpacing(2)
            lbl = QLabel(text, host)
            lbl.setBuddy(field)
            col.addWidget(lbl)
            col.addWidget(field)
            return host

        title = QLabel(strings.TERMBASE_DIALOG_TITLE, self, objectName="pageTitle")
        self.reference_label = QLabel(
            f"{strings.TERMBASE_HIT_BADGE}\n{strings.TERMBASE_REFERENCE_NOTE}\n{strings.TERMBASE_FILE_NOTE}",
            self, objectName="secondaryText", wordWrap=True,
        )
        self.banner = Banner(self)

        self.table = QTableView(self)
        self._model = _TermbaseTableModel(self.table)
        self.table.setModel(self._model)
        self.table.setAccessibleName(strings.TERMBASE_LIST_TITLE)
        self.table.verticalHeader().hide()
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setWordWrap(False)
        self.table.setAlternatingRowColors(True)
        self.table.setMinimumHeight(150)
        header = self.table.horizontalHeader()
        header.setStretchLastSection(True)
        metrics = self.table.fontMetrics()
        widths = (
            (0, 150),
            (1, 150),
            (2, max(metrics.horizontalAdvance(t) for t in (strings.TERMBASE_FIELD_DIRECTION, *_DIRECTION_LABELS.values())) + 28),
            (3, max(metrics.horizontalAdvance(t) for t in (strings.TERMBASE_FIELD_KIND, *_KIND_LABELS.values())) + 28),
        )
        for column, width in widths:
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Interactive)
            self.table.setColumnWidth(column, width)
        self.table.selectionModel().selectionChanged.connect(self._update_row_actions)
        self.table.doubleClicked.connect(lambda _index: self._edit_selected())

        self.empty_label = QLabel(strings.TERMBASE_LIST_EMPTY, self, objectName="secondaryText", wordWrap=True)
        self.count_label = QLabel(self, objectName="secondaryText")
        self.edit_button = button(strings.TERMBASE_EDIT, self._edit_selected)
        self.remove_button = button(strings.TERMBASE_REMOVE, self._remove_selected)

        self.form_title = QLabel(strings.TERMBASE_ADD_TITLE, self, objectName="sectionTitle")
        self.source_edit, self.target_edit, self.note_edit = QLineEdit(self), QLineEdit(self), QLineEdit(self)
        self.direction_combo = ChevronComboBox(self)
        self.direction_combo.addItem(strings.TERMBASE_DIRECTION_OPTION_EN, "en")
        self.direction_combo.addItem(strings.TERMBASE_DIRECTION_OPTION_ZH, "zh")
        self.kind_combo = ChevronComboBox(self)
        for kind in tb.TERMBASE_KIND_VALUES:
            self.kind_combo.addItem(kind_label(kind), kind)

        self.list_collision_hint = QLabel(self, objectName="noticeText", textFormat=Qt.TextFormat.PlainText, wordWrap=True)
        self.form_collision_hint = QLabel(self, objectName="noticeText", textFormat=Qt.TextFormat.PlainText, wordWrap=True)
        self.list_collision_hint.hide()
        self.form_collision_hint.hide()
        self.form_error = FieldError(self)
        self._lookup = QTimer(self, singleShot=True, interval=250)
        self._lookup.timeout.connect(self._check_current_term)
        self.source_edit.textChanged.connect(self._update_form_collision_hint)
        self.direction_combo.currentIndexChanged.connect(self._update_form_collision_hint)
        for field in (self.source_edit, self.target_edit, self.note_edit):
            field.returnPressed.connect(self._submit)

        self.submit_button = button(strings.TERMBASE_ADD, self._submit, "primaryButton", compact=True)
        self.submit_and_preview_button = button(strings.TERMBASE_SAVE_AND_PREVIEW, self._submit_and_preview, compact=True)
        self.submit_and_preview_button.setToolTip(strings.TERMBASE_SAVE_AND_PREVIEW_TOOLTIP)
        self.submit_and_preview_button.setVisible(self._on_save_and_preview is not None)
        self.cancel_edit_button = button(strings.TERMBASE_CANCEL_EDIT, self._cancel_edit, compact=True)

        self.import_button = button(strings.TERMBASE_IMPORT, self.import_file)
        self.import_button.setAccessibleName(strings.TERMBASE_IMPORT)
        self.export_button = button(strings.TERMBASE_EXPORT, self.export_file)
        self.reset_button = button(strings.TERMBASE_RESET, self._reset)
        self.notice_label = QLabel(self, objectName="secondaryText", wordWrap=True)
        self.close_button = button(strings.TERMBASE_CLOSE, self.accept, "primaryButton")

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 12)
        layout.setSpacing(8)
        layout.addWidget(title)
        layout.addWidget(self.reference_label)
        layout.addWidget(self.banner)
        layout.addWidget(self.table, 1)
        layout.addWidget(self.empty_label)
        layout.addLayout(_row_layout((self.count_label, 1), self.edit_button, self.remove_button))
        layout.addWidget(self.list_collision_hint)
        layout.addWidget(self.form_title)
        layout.addLayout(_row_layout(
            (labelled(strings.TERMBASE_FIELD_SOURCE, self.source_edit), 1),
            (labelled(strings.TERMBASE_FIELD_TARGET, self.target_edit), 1),
        ))
        layout.addLayout(_row_layout(
            (labelled(strings.TERMBASE_FIELD_DIRECTION, self.direction_combo), 3),
            (labelled(strings.TERMBASE_FIELD_KIND, self.kind_combo), 2),
            (labelled(strings.TERMBASE_FIELD_NOTE, self.note_edit), 3),
        ))
        layout.addWidget(self.form_collision_hint)
        layout.addWidget(self.form_error)
        layout.addLayout(_row_layout(self.cancel_edit_button, None, self.submit_and_preview_button, self.submit_button))
        layout.addWidget(self.notice_label)
        layout.addLayout(_row_layout(self.import_button, self.export_button, self.reset_button, None, self.close_button))

        self._reload_rows()
        self._show_file_state()
        self._set_mode(None)
        for btn in self.findChildren(QPushButton):
            btn.setAutoDefault(False)
            btn.setDefault(False)

    # -- state ------------------------------------------------------------------

    @property
    def store(self) -> tb.TermbaseStore:
        return self._store

    def set_official_terms(self, official_terms: clqa.OfficialTermIndex | None) -> None:
        if self._official_terms != official_terms:
            self._official_terms = official_terms
            self._reload_rows(select_id=self._selected_id())
        self._update_form_collision_hint()

    def _check_current_term(self) -> None:
        if self.isVisible() and self._official_query_requester is not None:
            self._official_query_requester(self.source_edit.text().strip(), self.direction_combo.currentData())

    def _update_form_collision_hint(self) -> None:
        self._lookup.stop()
        source = self.source_edit.text().strip()
        direction = self.direction_combo.currentData()
        msg = _collision_note(source, direction, self._official_terms) if source else ""
        self.form_collision_hint.setText(msg)
        self.form_collision_hint.setVisible(bool(msg))
        if source and not msg and self._official_query_requester and direction in tb.TERMBASE_DIRECTION_VALUES:
            self._lookup.start()

    def _update_list_collision_hint(self) -> None:
        selected_id = self._selected_id()
        if selected_id and selected_id in self._colliding_entries:
            self.list_collision_hint.setText(self._colliding_entries[selected_id])
            self.list_collision_hint.show()
        elif self._colliding_entries:
            self.list_collision_hint.setText(strings.TERMBASE_OFFICIAL_COLLISION_TABLE_COUNT.format(n=len(self._colliding_entries)))
            self.list_collision_hint.show()
        else:
            self.list_collision_hint.clear()
            self.list_collision_hint.hide()

    def _show_file_state(self) -> None:
        usable = self._store.usable
        if usable:
            self.banner.clear()
        else:
            self.banner.show_message(
                strings.TERMBASE_FILE_UNREADABLE.format(reason=refusal_text(self._store.error)),
                SEVERITY_DANGER, closable=False,
            )
        for widget in (self.source_edit, self.target_edit, self.note_edit, self.direction_combo,
                       self.kind_combo, self.submit_button, self.submit_and_preview_button, self.cancel_edit_button):
            widget.setEnabled(usable)
        self.reset_button.setVisible(not usable)
        self.export_button.setEnabled(usable)
        self._update_row_actions()

    def _reload_rows(self, select_id: str | None = None) -> None:
        entries = list(self._store.raw_entries)
        selected_row = -1
        collisions: dict[str, str] = {}
        check_official = bool(self._official_terms and self._official_terms.terms)
        for row, entry in enumerate(entries):
            if check_official and (msg := _collision_note(entry["source"], entry["direction"], self._official_terms)):
                collisions[entry["id"]] = msg
            if select_id is not None and entry["id"] == select_id:
                selected_row = row
        self._colliding_entries = collisions
        self._model.reset_rows(entries, collisions)
        self.empty_label.setVisible(not entries)
        self.count_label.setText(strings.TERMBASE_ENTRY_COUNT.format(n=len(entries)))
        if selected_row >= 0:
            self.table.selectRow(selected_row)
        self._update_row_actions()

    def _selected_entry(self) -> tb.TermbaseEntry | None:
        rows = self.table.selectionModel().selectedRows() if self.table.selectionModel() else []
        return self._model.entry_at(rows[0].row()) if rows else None

    def _selected_id(self) -> str | None:
        entry = self._selected_entry()
        return None if entry is None else entry["id"]

    def _update_row_actions(self) -> None:
        has_selection = self._selected_id() is not None and self._store.usable
        self.edit_button.setEnabled(has_selection)
        self.remove_button.setEnabled(has_selection)
        self._update_list_collision_hint()

    def _set_mode(self, entry_id: str | None) -> None:
        self._editing = entry_id
        editing = entry_id is not None
        self.form_title.setText(strings.TERMBASE_EDIT_TITLE.format(id=entry_id) if editing else strings.TERMBASE_ADD_TITLE)
        self.submit_button.setText(strings.TERMBASE_UPDATE if editing else strings.TERMBASE_ADD)
        self.cancel_edit_button.setVisible(editing)

    def _say(self, text: str) -> None:
        self.notice_label.setText(text)

    # -- the form -----------------------------------------------------------------

    def _form_fields(self) -> tuple[tuple[QLineEdit, str, str, tuple[int, int]], ...]:
        return (
            (self.source_edit, "source", strings.TERMBASE_FIELD_SOURCE, tb.SOURCE_SCALARS),
            (self.target_edit, "target", strings.TERMBASE_FIELD_TARGET, tb.TARGET_SCALARS),
            (self.note_edit, "note", strings.TERMBASE_FIELD_NOTE_SHORT, tb.NOTE_SCALARS),
        )

    def _read_form(self) -> dict | None:
        values: dict[str, str] = {}
        for edit, key, name, (low, high) in self._form_fields():
            text = edit.text().strip()
            if low > 0 and not text:
                self.form_error.show_error(strings.TERMBASE_FIELD_REQUIRED.format(field=name))
                edit.setFocus()
                return None
            if len(text) > high:
                self.form_error.show_error(strings.TERMBASE_FIELD_TOO_LONG.format(field=name, max=high))
                edit.setFocus()
                edit.selectAll()
                return None
            if "\u0000" in text or tb._has_lone_surrogate(text):
                self.form_error.show_error(strings.TERMBASE_FIELD_INVALID.format(field=name))
                edit.setFocus()
                return None
            values[key] = text
        self.form_error.clear()
        return {**values, "direction": self.direction_combo.currentData(), "kind": self.kind_combo.currentData()}

    def _clear_form(self) -> None:
        for edit in (self.source_edit, self.target_edit, self.note_edit):
            edit.clear()
        self.form_error.clear()
        self._update_form_collision_hint()

    def _has_unsaved_draft(self) -> bool:
        return self._editing is not None or any(e.text() for e in (self.source_edit, self.target_edit, self.note_edit))

    def prefill(
        self,
        *,
        source: str = "",
        target: str = "",
        direction: str | None = None,
        kind: str | None = "preferred_term",
        note: str = "",
    ) -> None:
        """Pre-fill the add-entry form without truncating over-limit drafts or replacing unsaved edits."""
        if self._has_unsaved_draft():
            self.banner.show_message(strings.TERMBASE_PREFILL_KEPT_DRAFT, SEVERITY_WARN)
            return
        self._cancel_edit()
        cleaned = {"source": source.strip(), "target": target.strip(), "note": note.strip()}
        for edit, key, _, _ in self._form_fields():
            edit.setText(cleaned[key])
        for combo, val, allowed in (
            (self.direction_combo, direction, tb.TERMBASE_DIRECTION_VALUES),
            (self.kind_combo, kind, tb.TERMBASE_KIND_VALUES),
        ):
            if val in allowed and (idx := combo.findData(val)) >= 0:
                combo.setCurrentIndex(idx)
        for edit, key, field_name, (_, maximum) in self._form_fields():
            if len(cleaned[key]) > maximum:
                self.form_error.show_error(
                    strings.TERMBASE_PREFILL_TOO_LONG.format(field=field_name, current=len(cleaned[key]), max=maximum)
                )
                edit.setFocus()
                edit.selectAll()
                self._update_form_collision_hint()
                return
        if self._store.usable:
            (self.target_edit if self.source_edit.text() and not self.target_edit.text() else self.source_edit).setFocus()
        self._update_form_collision_hint()

    def _save_form_entry(self) -> tb.TermbaseEntry | None:
        if not self._store.usable or (values := self._read_form()) is None:
            return None
        editing = self._editing
        if editing is None and len(self._store) >= tb.MAX_TERMBASE_ENTRIES:
            self.form_error.show_error(strings.TERMBASE_LIST_FULL)
            return None
        try:
            entry = self._store.add(**values) if editing is None else self._store.update(editing, **values)
        except tb.TermbaseError as error:
            self.form_error.show_error(
                strings.TERMBASE_LIST_TOO_LARGE if error.code == "termbase_too_large" else refusal_text(error)
            )
            return None
        except OSError as error:
            self.form_error.show_error(strings.TERMBASE_SAVE_FAILED.format(reason=_os_reason(error)))
            return None
        self._clear_form()
        self._set_mode(None)
        self._reload_rows(select_id=entry["id"])
        self._say(strings.TERMBASE_NOTICE_UPDATED if editing else strings.TERMBASE_NOTICE_ADDED)
        self.changed.emit()
        return entry

    def _submit(self) -> None:
        self._save_form_entry()

    def _submit_and_preview(self) -> None:
        if self._on_save_and_preview is not None and (entry := self._save_form_entry()) is not None:
            self.accept()
            self._on_save_and_preview(dict(entry))  # type: ignore[arg-type]

    def _edit_selected(self) -> None:
        entry = self._selected_entry()
        if entry is None or not self._store.usable:
            return
        for edit, key, _, _ in self._form_fields():
            edit.setText(entry[key])  # type: ignore[literal-required]
        self.direction_combo.setCurrentIndex(self.direction_combo.findData(entry["direction"]))
        self.kind_combo.setCurrentIndex(self.kind_combo.findData(entry["kind"]))
        self.form_error.clear()
        self._set_mode(entry["id"])
        self._update_form_collision_hint()
        self.source_edit.setFocus()

    def _cancel_edit(self) -> None:
        self._clear_form()
        self._set_mode(None)

    def _remove_selected(self) -> None:
        entry = self._selected_entry()
        if entry is None or not self._store.usable:
            return
        if not self._ask(strings.TERMBASE_REMOVE_CONFIRM.format(source=entry["source"]),
                         strings.TERMBASE_REMOVE, strings.TERMBASE_REPLACE_KEEP):
            return
        try:
            self._store.remove(entry["id"])
        except OSError as error:
            self.banner.show_message(strings.TERMBASE_SAVE_FAILED.format(reason=_os_reason(error)), SEVERITY_DANGER)
            return
        if self._editing == entry["id"]:
            self._cancel_edit()
        self._reload_rows()
        self._say(strings.TERMBASE_NOTICE_REMOVED)
        self.changed.emit()

    # -- files the person picks -----------------------------------------------------

    def _ask(self, text: str, confirm_label: str, keep_label: str) -> bool:
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle(strings.TERMBASE_DIALOG_TITLE)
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

    def import_file(self, _checked: bool = False) -> bool:
        name, _ = QFileDialog.getOpenFileName(self, strings.TERMBASE_IMPORT_TITLE, "", strings.TERMBASE_FILE_FILTER)
        return self.import_path(Path(name)) if name else False

    def import_path(self, path: Path) -> bool:
        try:
            incoming = tb.import_termbase_file(path)
        except tb.TermbaseError as error:
            self.banner.show_message(f"{strings.TERMBASE_IMPORT_FAILED} {refusal_text(error)}", SEVERITY_DANGER)
            return False
        except OSError:
            self.banner.show_message(f"{strings.TERMBASE_IMPORT_FAILED} {strings.TERMBASE_IMPORT_UNREADABLE}", SEVERITY_DANGER)
            return False
        if len(self._store) or not self._store.usable:
            prompt = (strings.TERMBASE_REPLACE_PROMPT.format(n=len(self._store)) if self._store.usable
                      else strings.TERMBASE_REPLACE_UNUSABLE_PROMPT.format(n=len(incoming["entries"])))
            if not self._ask(prompt, strings.TERMBASE_REPLACE_CONFIRM, strings.TERMBASE_REPLACE_KEEP):
                return False
        try:
            self._store.replace(incoming)
        except tb.TermbaseError as error:
            self.banner.show_message(f"{strings.TERMBASE_IMPORT_FAILED} {refusal_text(error)}", SEVERITY_DANGER)
            return False
        except OSError as error:
            self.banner.show_message(strings.TERMBASE_SAVE_FAILED.format(reason=_os_reason(error)), SEVERITY_DANGER)
            return False
        self._cancel_edit()
        self._reload_rows()
        self._show_file_state()
        self._say(strings.TERMBASE_NOTICE_IMPORTED.format(n=len(incoming["entries"])))
        self.changed.emit()
        return True

    def export_file(self, _checked: bool = False) -> bool:
        name, _ = QFileDialog.getSaveFileName(
            self, strings.TERMBASE_EXPORT_TITLE, strings.TERMBASE_EXPORT_DEFAULT_NAME, strings.TERMBASE_FILE_FILTER,
        )
        return self.export_path(Path(name)) if name else False

    def export_path(self, path: Path) -> bool:
        try:
            tb.export_termbase_file(self._store.termbase, path)
        except OSError as error:
            self.banner.show_message(strings.TERMBASE_EXPORT_FAILED.format(reason=_os_reason(error)), SEVERITY_DANGER)
            return False
        self.banner.clear()
        self._say(strings.TERMBASE_NOTICE_EXPORTED.format(n=len(self._store)))
        return True

    def _reset(self) -> None:
        if not self._ask(strings.TERMBASE_RESET_PROMPT, strings.TERMBASE_REPLACE_CONFIRM, strings.TERMBASE_REPLACE_KEEP):
            return
        try:
            self._store.reset()
        except OSError as error:
            self.banner.show_message(strings.TERMBASE_SAVE_FAILED.format(reason=_os_reason(error)), SEVERITY_DANGER)
            return
        self._reload_rows()
        self._show_file_state()
        self.changed.emit()
