"""Collapsible in-editor Find & Scoped Replace bar (Ctrl+F / Ctrl+H)."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QSignalBlocker, QSize, Qt
from PySide6.QtWidgets import QCheckBox, QFrame, QHBoxLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout, QWidget

from .. import strings
from ..search_replace import SearchMatch, find_matches, next_match_index, replace_matches
from .components import ChevronComboBox
from .icons import icon


class FindReplaceBar(QFrame):
    """Self-contained Find & Scoped Replace bar operating over the two editors."""

    def __init__(
        self,
        parent: QWidget,
        *,
        get_editor: Callable[[str], Any],
        get_last_side: Callable[[], str],
        segment: Callable[[str, int], tuple[int, int] | None],
        is_composing: Callable[[], bool],
        is_input_ready: Callable[[], bool],
        suspend_scroll_sync: Callable[[], Any],
        set_status: Callable[[str], None],
        apply_edit: Callable[..., None],
    ) -> None:
        super().__init__(parent)
        self.setObjectName("findBar")
        self.hide()
        self.matches: list[SearchMatch] | None = []
        self.current_index: int | None = None
        self._get_editor = get_editor
        self._get_last_side = get_last_side
        self._segment = segment
        self._is_composing = is_composing
        self._is_input_ready = is_input_ready
        self._suspend_scroll_sync = suspend_scroll_sync
        self._set_status = set_status
        self._apply_edit = apply_edit

        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 6, 10, 6)
        outer.setSpacing(6)

        find_row = QHBoxLayout()
        find_row.setContentsMargins(0, 0, 0, 0)
        find_row.setSpacing(6)

        self.find_query_edit = QLineEdit(self)
        self.find_query_edit.setObjectName("searchField")
        self.find_query_edit.setPlaceholderText(strings.FIND_BAR_QUERY_PLACEHOLDER)
        self.find_query_edit.setAccessibleName(strings.FIND_BAR_QUERY_LABEL)
        self.find_query_edit.textChanged.connect(lambda _t: self.refresh_matches())

        self.find_side_combo = ChevronComboBox(self)
        self.find_side_combo.addItem(strings.FIND_BAR_SIDE_TARGET, "target")
        self.find_side_combo.addItem(strings.FIND_BAR_SIDE_SOURCE, "source")
        self.find_side_combo.setAccessibleName(strings.FIND_BAR_SIDE_LABEL)
        self.find_side_combo.currentIndexChanged.connect(lambda _i: self.refresh_matches())

        self.find_case_check = QCheckBox(strings.FIND_BAR_CASE_SENSITIVE, self)
        self.find_case_check.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.find_case_check.toggled.connect(lambda _c: self.refresh_matches())

        self.find_scope_check = QCheckBox(strings.FIND_BAR_SCOPE_SEGMENT, self)
        self.find_scope_check.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.find_scope_check.toggled.connect(lambda _c: self.refresh_matches())

        self.find_count_label = QLabel(strings.FIND_BAR_COUNT_NONE, self)
        self.find_count_label.setObjectName("secondaryText")

        self.find_prev_button = QPushButton(self)
        self.find_prev_button.setObjectName("commandButton")
        self.find_prev_button.setIcon(icon("chevron-up"))
        self.find_prev_button.setIconSize(QSize(16, 16))
        self.find_prev_button.setFixedWidth(34)
        self.find_prev_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.find_prev_button.setToolTip(strings.FIND_BAR_PREV)
        self.find_prev_button.setAccessibleName(strings.FIND_BAR_PREV)
        self.find_prev_button.clicked.connect(lambda: self.step(False))

        self.find_next_button = QPushButton(self)
        self.find_next_button.setObjectName("commandButton")
        self.find_next_button.setIcon(icon("chevron-down"))
        self.find_next_button.setIconSize(QSize(16, 16))
        self.find_next_button.setFixedWidth(34)
        self.find_next_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.find_next_button.setToolTip(strings.FIND_BAR_NEXT)
        self.find_next_button.setAccessibleName(strings.FIND_BAR_NEXT)
        self.find_next_button.clicked.connect(lambda: self.step(True))

        self.find_replace_toggle = QPushButton(strings.FIND_BAR_TOGGLE_REPLACE, self)
        self.find_replace_toggle.setObjectName("commandButton")
        self.find_replace_toggle.setCheckable(True)
        self.find_replace_toggle.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.find_replace_toggle.toggled.connect(self.set_replace_visible)

        self.find_close_button = QPushButton(self)
        self.find_close_button.setObjectName("commandButton")
        self.find_close_button.setIcon(icon("x"))
        self.find_close_button.setIconSize(QSize(16, 16))
        self.find_close_button.setFixedWidth(34)
        self.find_close_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.find_close_button.setToolTip(strings.FIND_BAR_CLOSE)
        self.find_close_button.setAccessibleName(strings.FIND_BAR_CLOSE)
        self.find_close_button.clicked.connect(lambda: self.close_bar())

        find_row.addWidget(self.find_query_edit, 1)
        find_row.addWidget(self.find_side_combo)
        find_row.addWidget(self.find_case_check)
        find_row.addWidget(self.find_scope_check)
        find_row.addWidget(self.find_count_label)
        find_row.addWidget(self.find_prev_button)
        find_row.addWidget(self.find_next_button)
        find_row.addWidget(self.find_replace_toggle)
        find_row.addWidget(self.find_close_button)
        outer.addLayout(find_row)

        self.find_replace_row = QWidget(self)
        self.find_replace_row.setObjectName("inspectorBody")
        replace_layout = QHBoxLayout(self.find_replace_row)
        replace_layout.setContentsMargins(0, 0, 0, 0)
        replace_layout.setSpacing(6)

        self.find_replace_edit = QLineEdit(self.find_replace_row)
        self.find_replace_edit.setPlaceholderText(strings.FIND_BAR_REPLACE_PLACEHOLDER)
        self.find_replace_edit.setAccessibleName(strings.FIND_BAR_REPLACE_LABEL)
        self.find_replace_edit.returnPressed.connect(self.replace_current)

        self.find_replace_one_button = QPushButton(strings.FIND_BAR_REPLACE_ONE, self.find_replace_row)
        self.find_replace_one_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.find_replace_one_button.clicked.connect(self.replace_current)

        self.find_replace_segment_button = QPushButton(strings.FIND_BAR_REPLACE_SEGMENT, self.find_replace_row)
        self.find_replace_segment_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.find_replace_segment_button.setToolTip(strings.FIND_BAR_REPLACE_SEGMENT_TOOLTIP)
        self.find_replace_segment_button.clicked.connect(lambda: self.replace_current(segment=True))

        replace_layout.addWidget(self.find_replace_edit, 1)
        replace_layout.addWidget(self.find_replace_one_button)
        replace_layout.addWidget(self.find_replace_segment_button)
        self.find_replace_row.hide()
        outer.addWidget(self.find_replace_row)

    def guarded_widgets(self) -> tuple[QWidget, ...]:
        return (
            self,
            self.find_side_combo,
            self.find_case_check,
            self.find_scope_check,
            self.find_prev_button,
            self.find_next_button,
            self.find_replace_toggle,
            self.find_close_button,
            self.find_replace_one_button,
            self.find_replace_segment_button,
        )

    def set_replace_visible(self, visible: bool) -> None:
        self.find_replace_row.setVisible(visible)
        self.update_controls()

    def open_bar(self, *, replace: bool = False, side: str | None = None) -> None:
        if not self._is_input_ready():
            return
        if side is None:
            side = self._get_last_side()
            if self._get_editor("source").hasFocus():
                side = "source"
            elif self._get_editor("target").hasFocus():
                side = "target"
            elif self.isVisible():
                side = self.find_side_combo.currentData()

        editor = self._get_editor(side)
        selected = editor.raw_selection()
        if selected:
            query = editor.selected_raw_text()
            with QSignalBlocker(self.find_query_edit):
                self.find_query_edit.setText(query if "\n" not in query and "\r" not in query else "")
        with QSignalBlocker(self.find_side_combo):
            self.find_side_combo.setCurrentIndex(self.find_side_combo.findData(side))
        self.show()
        if replace:
            self.find_replace_toggle.setChecked(True)
        self.refresh_matches(selected_start=selected[0] if selected else None)
        self.find_query_edit.setFocus()
        self.find_query_edit.selectAll()

    def close_bar(self, *, restore_focus: bool = True) -> None:
        self.hide()
        self.matches = []
        self.current_index = None
        self._get_editor("source").setExtraSelections([])
        self._get_editor("target").setExtraSelections([])
        if restore_focus:
            self._get_editor(self._get_last_side()).setFocus()

    def current_match(self) -> SearchMatch | None:
        if not self.matches or self.current_index is None:
            return None
        return self.matches[self.current_index]

    def invalidate(self) -> None:
        """An edit disarms replacement immediately. It never starts navigation."""
        if self.isHidden() or self.matches is None:
            return
        match = self.current_match()
        if match:
            self._get_editor(match.side).setExtraSelections([])
        self.matches = None
        self.current_index = None
        self.find_count_label.clear()

    def refresh_pending(self) -> None:
        if self.matches is None and self.isVisible():
            self.refresh_matches(navigate=False)

    def refresh_matches(self, *, cursor_offset: int | None = None, selected_start: int | None = None,
                        navigate: bool = True) -> None:
        side = self.find_side_combo.currentData()
        editor = self._get_editor(side)
        anchor = selected_start if selected_start is not None else cursor_offset
        if anchor is None:
            anchor = editor.raw_cursor_offset()
        scoped = self.find_scope_check.isChecked()
        bounds = self._segment(side, anchor) if scoped else None
        self.matches = [] if scoped and bounds is None else find_matches(
            editor.raw_text(), self.find_query_edit.text(), side=side,
            case_sensitive=self.find_case_check.isChecked(), scope=bounds, selected_start=selected_start,
        )
        self.current_index = next_match_index(self.matches, cursor_offset=anchor) if navigate else None
        self._show_match()

    def _show_match(self) -> None:
        match = self.current_match()
        if match is not None:
            editor = self._get_editor(match.side)
            self._get_editor("target" if match.side == "source" else "source").setExtraSelections([])
            with self._suspend_scroll_sync():
                editor.select_raw_span(match.span())
                editor.ensureCursorVisible()
        else:
            self._get_editor(self.find_side_combo.currentData()).setExtraSelections([])
        self.find_count_label.setText(strings.FIND_BAR_COUNT.format(
            current=self.current_index + 1 if self.current_index is not None else 0,
            total=len(self.matches or ()),
        ))
        self.update_controls()

    def update_controls(self) -> None:
        ready = not self._is_composing()
        can_step = ready and (bool(self.matches) or (self.matches is None and bool(self.find_query_edit.text())))
        self.find_prev_button.setEnabled(can_step)
        self.find_next_button.setEnabled(can_step)
        self.find_replace_one_button.setEnabled(ready and self.current_match() is not None)
        self.find_replace_segment_button.setEnabled(ready and self.current_match() is not None)

    def step(self, forward: bool) -> None:
        if not self.isVisible():
            return
        self.refresh_pending()
        self.current_index = next_match_index(
            self.matches or (), forward=forward, current_index=self.current_index,
            cursor_offset=self._get_editor(self.find_side_combo.currentData()).raw_cursor_offset(),
        )
        self._show_match()

    def replace_current(self, *, segment: bool = False) -> None:
        if not self._is_input_ready():
            return
        match = self.current_match()
        if match is None:
            self._set_status(strings.FIND_BAR_NO_MATCH)
            return
        side = match.side
        editor = self._get_editor(side)
        raw = editor.raw_text()
        matches = [match]
        if segment:
            bounds = self._segment(side, match.start)
            if not bounds or not bounds[0] <= match.start < match.end <= bounds[1]:
                self._set_status(strings.FIND_BAR_NO_SEGMENT)
                return
            matches = find_matches(raw, self.find_query_edit.text(), side=side, scope=bounds,
                                   case_sensitive=self.find_case_check.isChecked(), selected_start=match.start)
        try:
            result = replace_matches(raw, matches, self.find_replace_edit.text())
        except ValueError:
            self.refresh_matches(navigate=False)
            return
        if result is None:
            self.refresh_matches(cursor_offset=match.end)
            return
        if not editor.can_display(result.text):
            self._set_status(strings.MANUSCRIPT_EDIT_REJECTED)
            return
        self._apply_edit({side: result.text}, edits=result.edits)
        editor.set_raw_cursor_offset(result.new_cursor_offset)
        self._set_status(strings.FIND_BAR_REPLACED_SEGMENT.format(count=len(result.edits)) if segment
                         else strings.FIND_BAR_REPLACED_ONE)
        self.refresh_matches(cursor_offset=result.new_cursor_offset)