"""Lossless plain-text editor widget for bilingual manuscripts.

A QTextDocument normalises several characters (CRLF, bare CR, NBSP, Unicode line
and paragraph separators). LosslessEditor retains the raw text and maps each
real edit through UTF-16 offsets so opening and saving without editing never
rewrites a manuscript.

Unlike constructing a throwaway QPlainTextEdit for every ``can_display`` probe,
this module uses a fast pure-Python check for ordinary text and reuses a single
lightweight child QTextDocument when edge-case characters are present.
"""
from __future__ import annotations

import bisect
import os
import re
from collections.abc import Sequence
from operator import itemgetter
from uuid import uuid4

from PySide6.QtCore import QEvent, QMimeData, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QKeySequence, QPalette, QTextCursor, QTextDocument
from PySide6.QtWidgets import QPlainTextEdit, QTextEdit, QWidget

from ..document_edits import move_span
from ..document_edits import compute_minimal_splice

_CUT_MIME = "application/x-wuwaterm-cut"
_PAIRS = re.compile(r"\r\n|[\U00010000-\U0010FFFF]")
_RAW, _QT = itemgetter(0), itemgetter(1)
# U+FEFF (dropped) and the Unicode noncharacters: U+FDD0-U+FDEF, and U+xFFFE /
# U+xFFFF of every plane. They look ordinary, so the fast path used to pass them
# and ``set_raw_text`` then refused the text (measured: U+FEFF is dropped,
# U+FDD0/U+FDD1 become a newline). They now take the query-document probe below,
# which is the authority for whatever Qt does with them.
_QT_REWRITES = (
    r"\ufeff\ufdd0-\ufdef"
    + "".join(
        f"\\U{0x10000 * plane + 0xFFFE:08x}-\\U{0x10000 * plane + 0xFFFF:08x}"
        for plane in range(17)
    )
)
# Characters that Qt's QTextDocument never strips, alters or splits beyond
# what _display accounts for: everything except C0/C1 controls (other than
# \t, \n, \r), NBSP, Unicode line/paragraph separators, surrogates, specials
# and the characters listed above.
_FAST_SAFE_CHARS = re.compile(
    r"^[^\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\xa0\u2028\u2029\ud800-\udfff\ufffc-\uffff"
    + _QT_REWRITES
    + r"]*$"
)


def _display(text: str) -> str:
    """QTextDocument.toPlainText() normalisations, preserving the original elsewhere."""
    return (text.replace("\r\n", "\n").replace("\r", "\n").replace("\xa0", " ")
            .replace("\u2028", "\n").replace("\u2029", "\n"))


def _width(text: str) -> int:
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _jumps(text: str, raw: int = 0, qt: int = 0):
    """Raw and Qt offsets *after* each change in their difference.

    A CRLF takes two raw scalars and one Qt unit. An astral character
    takes one raw scalar and two Qt units. All other positions run 1:1.
    """
    for match in _PAIRS.finditer(text):
        qt += -1 if match[0] == "\r\n" else 1
        yield raw + match.end(), qt + match.end()


def top_position(edit: QPlainTextEdit) -> int | None:
    """The document position that starts the first visible line."""
    value = edit.verticalScrollBar().value()
    block = edit.document().findBlockByLineNumber(value)
    if not block.isValid():
        return None
    position = block.position()
    layout = block.layout()
    line = value - block.firstLineNumber()
    if layout is not None and 0 <= line < layout.lineCount():
        position += layout.lineAt(line).textStart()
    return position


def scroll_to_position(edit: QPlainTextEdit, position: int) -> None:
    """Make the line that holds ``position`` the first visible one."""
    block = edit.document().findBlock(position)
    if not block.isValid():
        return
    edit.document().documentLayout().blockBoundingRect(block)  # a changed block has no lines until laid out
    value = block.firstLineNumber()
    layout = block.layout()
    if layout is not None and layout.lineCount() > 0:
        line = layout.lineForTextPosition(position - block.position())
        if line.isValid():
            value += line.lineNumber()
    edit.verticalScrollBar().setValue(value)


class LosslessEditor(QPlainTextEdit):
    """Use document edits to preserve characters Qt cannot display distinctly."""

    rawChanged = Signal()
    editRejected = Signal()
    undoRequested = Signal()
    redoRequested = Signal()
    compositionChanged = Signal()
    filesDropped = Signal(object, str)
    focused = Signal()
    promoteRequested = Signal()
    lookupRequested = Signal(object)
    translateRequested = Signal(bool)
    selectionMenu = Signal(object)

    side = "source"

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        promote_label: str = "",
        lookup_label: str = "",
        lookup_options: Sequence[tuple[str, str | None]] = (),
    ) -> None:
        super().__init__(parent)
        self._promote_label = promote_label
        self._lookup_label = lookup_label
        self._lookup_options = tuple(lookup_options)
        self._raw = ""
        self._points: list[tuple[int, int]] = []
        # Entries before the gap are absolute. The suffix shares one raw/Qt
        # displacement, so typing between two jumps only changes two numbers.
        self._point_gap = (0, 0, 0)
        self._bookmark: QTextCursor | None = None
        self._setting = False
        self._pending: str | None = None
        self._pending_range: tuple[int, int] | None = None
        self._ime_active = False
        # A commit that leaves preedit behind: the composition is not over.
        self.composition_continues = False
        self._ime_origin: tuple[int, int] | None = None
        self._ignore_ime_changes = False
        self._placeholder_text = self.placeholderText()
        self._pending_view: dict | None = None
        self._ime_view: dict | None = None
        self._rejected_view: dict | None = None
        self.last_edit_view: dict | None = None
        self.last_edit: tuple[int, int, int] | None = None
        self.transfer: str | None = None
        self.pasting = False
        # Reused lightweight probe document for edge-case can_display() checks.
        self._probe_doc: QTextDocument | None = None
        # Brief subtle highlight pulse when jumping to a finding; owned by self.
        self._locate_pulse_timer = QTimer(self)
        self._locate_pulse_timer.setSingleShot(True)
        self._locate_pulse_timer.setInterval(180)
        self._locate_pulse_timer.timeout.connect(self._settle_locate_selection)
        self._locate_span_cursor: QTextCursor | None = None
        self.setUndoRedoEnabled(False)
        self.document().contentsChange.connect(self._content_changed)

    def raw_text(self) -> str:
        return self._raw

    def setPlaceholderText(self, text: str) -> None:  # noqa: N802
        self._placeholder_text = text
        super().setPlaceholderText("" if self._ime_active else text)

    def view_state(self) -> dict:
        """Transient Qt positions: UTF-16 units, never manuscript offsets."""
        cursor = self.textCursor()
        return {
            "position": cursor.position(),
            "anchor": cursor.anchor(),
            "vertical": self.verticalScrollBar().value(),
            "horizontal": self.horizontalScrollBar().value(),
        }

    def restore_view_state(self, state: dict) -> None:
        cursor = self.textCursor()
        end = self.document().characterCount() - 1
        cursor.setPosition(max(0, min(state["anchor"], end)))
        cursor.setPosition(max(0, min(state["position"], end)), QTextCursor.MoveMode.KeepAnchor)
        self.setTextCursor(cursor)
        self.verticalScrollBar().setValue(state["vertical"])
        self.horizontalScrollBar().setValue(state["horizontal"])

    @staticmethod
    def _safe_local_splice(raw: str, start: int, end: int, inserted: str) -> bool:
        around = raw[max(0, start - 1):end + 1]
        return ("\r" not in around and "\r" not in inserted
                and _FAST_SAFE_CHARS.fullmatch(around) is not None
                and _FAST_SAFE_CHARS.fullmatch(inserted) is not None)

    def _simple_splice(self, start: int, end: int, inserted: str) -> bool:
        # Keep Qt's full verification for composition, rewritten characters
        # and CR breaks that may fold across either boundary; plain LF is 1:1.
        return not self._ime_active and self._safe_local_splice(self._raw, start, end, inserted)

    def can_display(self, raw: str, *, splice: tuple[int, int, str] | None = None) -> bool:
        """Check whether Qt represents ``raw`` losslessly without building a widget."""
        if splice and self._simple_splice(*splice):
            return True
        if not raw or _FAST_SAFE_CHARS.match(raw) is not None:
            return True
        shown = _display(raw)
        doc = self._probe_doc
        if doc is None:
            doc = QTextDocument(self)
            doc.setUndoRedoEnabled(False)
            self._probe_doc = doc
        doc.setPlainText(raw)
        ok = doc.toPlainText() == shown
        doc.clear()
        return ok

    def _try_apply_sequential_splices(self, raw: str, splices: Sequence[tuple[int, int, str]]) -> bool:
        """Apply sequential native splices directly to QTextDocument when all are local-safe."""
        if not splices or self._ime_active:
            return False
        if len(splices) == 1:
            a, b, inserted = splices[0]
            if (not (0 <= a <= b <= len(self._raw))
                    or not self._safe_local_splice(self._raw, a, b, inserted)
                    or len(self._raw) - (b - a) + len(inserted) != len(raw)
                    or raw[a:a + len(inserted)] != inserted):
                return False
            cursor = self.textCursor()
            anchor, head = map(self.raw_offset_at_position, (cursor.anchor(), cursor.position()))
            top = self.raw_offset_at_top()
            ranges = [(min(anchor, head), max(anchor, head)), (top, top)]
            if (mark := self.bookmark) is not None:
                ranges.append(mark)
            mapped = [move_span(span, [(a, b, len(inserted))]) for span in ranges]
            cursor.setPosition(self.position_of_raw_offset(a))
            cursor.setPosition(self.position_of_raw_offset(b), QTextCursor.MoveMode.KeepAnchor)
            cursor.insertText(inserted)
            self._update_raw(raw, a, b)
            self._restore_mapped_view(cursor, anchor, head, mapped)
            return True
        if len(splices) > 32:
            return False
        # Validate all sequential splices on intermediate states before touching Qt.
        steps: list[tuple[int, int, str, str]] = []
        cur = self._raw
        for a, b, inserted in splices:
            if not (0 <= a <= b <= len(cur)) or not self._safe_local_splice(cur, a, b, inserted):
                return False
            cur = cur[:a] + inserted + cur[b:]
            steps.append((a, b, inserted, cur))
        if cur != raw:
            return False
        cursor = self.textCursor()
        anchor, head = map(self.raw_offset_at_position, (cursor.anchor(), cursor.position()))
        top = self.raw_offset_at_top()
        ranges = [(min(anchor, head), max(anchor, head)), (top, top)]
        if (mark := self.bookmark) is not None:
            ranges.append(mark)
        mapped = ranges
        for a, b, inserted, _ in steps:
            mapped = [move_span(span[:2], [(a, b, len(inserted))]) for span in mapped]
        cursor.beginEditBlock()
        try:
            for a, b, inserted, next_raw in steps:
                cursor.setPosition(self.position_of_raw_offset(a))
                cursor.setPosition(self.position_of_raw_offset(b), QTextCursor.MoveMode.KeepAnchor)
                cursor.insertText(inserted)
                self._update_raw(next_raw, a, b)
        finally:
            cursor.endEditBlock()
        self._restore_mapped_view(cursor, anchor, head, mapped)
        return True

    def _restore_mapped_view(self, cursor: QTextCursor, anchor: int, head: int, mapped: list) -> None:
        (start, end, _), (top, _, _), *rest = mapped
        if rest:
            self.bookmark = tuple(rest[0][:2])
        if anchor == head:
            start = end
        elif anchor > head:
            start, end = end, start
        cursor.setPosition(self.position_of_raw_offset(start))
        cursor.setPosition(self.position_of_raw_offset(end), QTextCursor.MoveMode.KeepAnchor)
        self.setTextCursor(cursor)
        self.scroll_to_raw_offset(top)

    def set_raw_text(self, raw: str, *, keep_view: bool = False, changes=(), splices=()) -> None:
        """Show ``raw``. ``keep_view`` is for an edit of the open document: only
        what differs is replaced, so the reading position and the caret stay."""
        if not keep_view:
            self._bookmark = None
        # Refreshing the other side must not reinsert a selection Qt has
        # temporarily removed for input-method composition.
        if keep_view and raw == self._raw:
            return
        local = False
        self._setting = True
        try:
            if keep_view and splices and self._try_apply_sequential_splices(raw, splices):
                return
            mapped = change = None
            if keep_view and changes and not self._ime_active:
                # One document mutation, even when hundreds of passages change.
                # Preserve the actual occurrence at each end of the selection.
                cursor = self.textCursor()
                anchor, head = map(self.raw_offset_at_position, (cursor.anchor(), cursor.position()))
                top = self.raw_offset_at_top()
                ranges = [(min(anchor, head), max(anchor, head)), (top, top)]
                if (mark := self.bookmark) is not None:
                    ranges.append(mark)
                mapped = [move_span(span, changes) for span in ranges]
                a, b = changes[0][0], changes[-1][1]
                cursor.setPosition(self.position_of_raw_offset(a))
                cursor.setPosition(self.position_of_raw_offset(b), QTextCursor.MoveMode.KeepAnchor)
                inserted = raw[a:b + len(raw) - len(self._raw)]
                local = len(changes) == 1 and self._simple_splice(a, b, inserted)
                cursor.insertText(_display(inserted))
                if local:
                    change = changes[0]
            if not local:
                shown = _display(raw)
                if keep_view and mapped is None:
                    change = self._replace_changed(shown, raw)
                # Qt drops a U+FEFF that starts an inserted piece.
                if not keep_view or self.toPlainText() != shown:
                    super().setPlainText(raw)
                    if self.toPlainText() != shown:
                        raise ValueError("text cannot be represented by Qt")
            if change is None:
                self._raw = raw
                self._points = list(_jumps(raw))
                self._point_gap = (0, 0, 0)
            else:
                self._update_raw(raw, *change[:2])
            if mapped:
                self._restore_mapped_view(cursor, anchor, head, mapped)
        finally:
            self._setting = False

    def _replace_changed(self, shown: str, raw: str) -> tuple[int, int, int] | None:
        old = self.toPlainText() if self._ime_active else _display(self._raw)
        change = compute_minimal_splice(old, shown)
        if change is None:
            return None
        start, end, _ = change
        kept = len(old) - end
        line, added = old.rfind("\n", 0, start) + 1, len(shown) - len(old)
        if added > 0 and shown[line + added - 1] == "\n" and shown.startswith(old[line:], line + added):
            # Whole lines went in. Splice them ahead of the line break before this one, so
            # a caret or an open composition at its start stays with it.
            start = max(line - 1, 0)
            kept = len(old) - start
        top = QTextCursor(self.document())
        top.setPosition(top_position(self) or 0)
        top.setKeepPositionOnInsert(True)
        cursor = QTextCursor(self.document())
        left = _width(old[:start])
        cursor.setPosition(left)
        end = len(old) - kept
        cursor.setPosition(left + _width(old[start:end]), QTextCursor.MoveMode.KeepAnchor)
        cursor.insertText(shown[start:len(shown) - kept])
        scroll_to_position(self, top.position())
        # Display offsets are raw scalar offsets unless a CRLF was folded or
        # the input method temporarily removed text under composition.
        if self._ime_active or len(old) != len(self._raw) or len(shown) != len(raw):
            return compute_minimal_splice(self._raw, raw)
        return change

    def _remember_cursor(self) -> None:
        cursor = self.textCursor()
        self._pending_range = (cursor.selectionStart(), cursor.selectionEnd())
        self._pending_view = self.view_state()

    @staticmethod
    def local_files(mime) -> list[str]:
        if mime is None or not mime.hasUrls():
            return []
        return [url.toLocalFile() for url in mime.urls() if url.isLocalFile()]

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if self.local_files(event.mimeData()):
            event.acceptProposedAction()
            return
        super().dragEnterEvent(event)

    def dragMoveEvent(self, event) -> None:  # noqa: N802
        if self.local_files(event.mimeData()):
            event.acceptProposedAction()
            return
        super().dragMoveEvent(event)

    def dropEvent(self, event) -> None:  # noqa: N802
        files = self.local_files(event.mimeData())
        if not files:
            super().dropEvent(event)
            return
        event.acceptProposedAction()
        self.filesDropped.emit(files, self.side)

    def focusInEvent(self, event) -> None:  # noqa: N802
        self.focused.emit()
        super().focusInEvent(event)

    @property
    def bookmark(self) -> tuple[int, int] | None:
        """Track a passage through edits without moving the visible selection."""
        if self._bookmark is None:
            return None
        start = self.raw_offset_at_position(self._bookmark.selectionStart())
        return start, self.raw_offset_at_position(self._bookmark.selectionEnd())

    @bookmark.setter
    def bookmark(self, span: tuple[int, int] | None) -> None:
        if span is None:
            self._bookmark = None
        else:
            self._bookmark = self.textCursor()
            self._bookmark.setPosition(self.position_of_raw_offset(span[0]))
            self._bookmark.setPosition(self.position_of_raw_offset(span[1]), QTextCursor.MoveMode.KeepAnchor)

    def raw_cursor_offset(self) -> int:
        return self.raw_offset_at_position(self.textCursor().position())

    def _point_right(self, value: int, key) -> int:
        gap, raw, qt = self._point_gap
        points = self._points
        if gap and value < key(points[gap - 1]):
            return bisect.bisect_right(points, value, hi=gap, key=key)
        return bisect.bisect_right(points, value - key((raw, qt)), lo=gap, key=key)

    def _point(self, index: int) -> tuple[int, int]:
        a, b = self._points[index]
        gap, raw, qt = self._point_gap
        return (a, b) if index < gap else (a + raw, b + qt)

    def _boundary_at(self, position: int) -> int | None:
        """A UTF-16 cursor inside a surrogate pair is not a raw boundary."""
        i = self._point_right(position, _QT)
        a, b = self._point(i - 1) if i else (0, 0)
        raw = position + a - b
        if i < len(self._points) and raw == self._point(i)[0]:
            return None
        return raw if 0 <= raw <= len(self._raw) else None

    def _position_of(self, raw: int) -> int:
        i = self._point_right(raw, _RAW)
        a, b = self._point(i - 1) if i else (0, 0)
        return raw + b - a

    def raw_offset_at_position(self, position: int) -> int:
        raw = self._boundary_at(position)
        if raw is not None:
            return raw
        if position >= self._position_of(len(self._raw)):
            return len(self._raw)
        return self._boundary_at(position - 1) or 0

    def position_of_raw_offset(self, offset: int) -> int:
        offset = max(0, min(offset, len(self._raw)))
        if offset and self._raw[offset - 1:offset + 1] == "\r\n":
            offset -= 1
        return self._position_of(offset)

    def raw_offset_at_top(self) -> int | None:
        position = top_position(self)
        return len(self._raw) if position is None else self.raw_offset_at_position(position)

    def scroll_to_raw_offset(self, offset: int) -> None:
        scroll_to_position(self, self.position_of_raw_offset(offset))

    def set_raw_cursor_offset(self, offset: int) -> None:
        cursor = self.textCursor()
        cursor.setPosition(self.position_of_raw_offset(offset))
        self.setTextCursor(cursor)

    def _finalize_pending(self) -> None:
        rejected = self._rejected_view
        self._pending = None
        self._pending_range = None
        self._pending_view = None
        self._rejected_view = None
        if rejected is not None:
            if self.toPlainText() != _display(self._raw):
                self.set_raw_text(self._raw)
            self.restore_view_state(rejected)

    def cut(self) -> None:
        if self.isReadOnly() or not self.textCursor().hasSelection():
            return
        self._remember_cursor()
        self.transfer = uuid4().hex
        try:
            super().cut()
        finally:
            self.transfer = None

    def insertFromMimeData(self, source) -> None:  # noqa: N802
        files = self.local_files(source)
        if files:
            self.filesDropped.emit(files, self.side)
            return
        self.pasting = True
        raw = source.data(_CUT_MIME)
        self.transfer = bytes(raw).decode("ascii", "replace") if raw.size() == 32 else None
        self._pending = source.text() if source.hasText() else None
        self._remember_cursor()
        try:
            super().insertFromMimeData(source)
        finally:
            self._finalize_pending()
            self.transfer = None
            self.pasting = False

    def raw_selection(self) -> tuple[int, int] | None:
        """Absolute manuscript coordinates, excluding split UTF-16 characters."""
        cursor = self.textCursor()
        if not cursor.hasSelection():
            return None
        start = self._boundary_at(cursor.selectionStart())
        end = self._boundary_at(cursor.selectionEnd())
        if start is None or end is None:
            return None
        return start, end

    def selected_raw_text(self) -> str:
        span = self.raw_selection()
        return self._raw[slice(*span)] if span else self.textCursor().selectedText()

    def createMimeDataFromSelection(self) -> QMimeData:  # noqa: N802
        cursor = self.textCursor()
        start = self._boundary_at(cursor.selectionStart())
        end = self._boundary_at(cursor.selectionEnd())
        if start is None or end is None:
            return super().createMimeDataFromSelection()
        data = QMimeData()
        data.setText(self._raw[start:end])
        if self.transfer:
            data.setData(_CUT_MIME, self.transfer.encode("ascii"))
        return data

    def contextMenuEvent(self, event) -> None:  # noqa: N802
        menu = self.createStandardContextMenu()
        for item in menu.actions():
            if item.objectName() == "edit-cut":
                item.triggered.disconnect()
                item.triggered.connect(self.cut)
        has_selection = bool(self.selected_raw_text().strip())
        added_separator = False
        if self._lookup_label:
            menu.addSeparator()
            added_separator = True
            if self._lookup_options:
                lookup_menu = menu.addMenu(self._lookup_label)
                lookup_menu.setEnabled(has_selection)
                for label, lang in self._lookup_options:
                    action = lookup_menu.addAction(label)
                    action.setEnabled(has_selection)
                    action.triggered.connect(lambda _checked=False, selected_lang=lang: self.lookupRequested.emit(selected_lang))
            else:
                lookup_action = menu.addAction(self._lookup_label)
                lookup_action.setEnabled(has_selection)
                lookup_action.triggered.connect(lambda _checked=False: self.lookupRequested.emit(None))
        if self.side == "source" and self._lookup_label:
            if has_selection:
                menu.addAction("翻译选区").triggered.connect(lambda: self.translateRequested.emit(False))
            menu.addAction("重新翻译整篇").triggered.connect(lambda: self.translateRequested.emit(True))
        if self._promote_label:
            if not added_separator:
                menu.addSeparator()
            promote = menu.addAction(self._promote_label)
            promote.triggered.connect(self.promoteRequested.emit)
        self.selectionMenu.emit(menu)
        menu.exec(event.globalPos())
        menu.deleteLater()

    @staticmethod
    def typed_with_altgr(event) -> bool:
        both = Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier
        text = event.text()
        if (event.modifiers() & both) != both or not text or not text.isprintable() or text.isspace():
            return False
        key = event.key()
        own = chr(key) if 0x20 < key < 0x7F else ""
        return text.casefold() != own.casefold()

    def event(self, event) -> bool:  # noqa: N802
        if event.type() == QEvent.Type.ShortcutOverride and self.typed_with_altgr(event):
            event.accept()
            return True
        return super().event(event)

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if self._ime_active and (
            event.matches(QKeySequence.StandardKey.Undo) or event.matches(QKeySequence.StandardKey.Redo)
        ):
            super().keyPressEvent(event)
            return
        if (
            event.key() == Qt.Key.Key_Z
            and event.modifiers() == (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)
        ):
            self.redoRequested.emit()
            return
        if event.matches(QKeySequence.StandardKey.Cut):
            self.cut()
            return
        if event.matches(QKeySequence.StandardKey.Undo):
            self.undoRequested.emit()
            return
        if event.matches(QKeySequence.StandardKey.Redo):
            self.redoRequested.emit()
            return
        text = event.text()
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            no_cmd_mods = not (
                event.modifiers()
                & (
                    Qt.KeyboardModifier.ControlModifier
                    | Qt.KeyboardModifier.AltModifier
                    | Qt.KeyboardModifier.MetaModifier
                )
            )
            if no_cmd_mods or text == "\r":
                text = "\n"
        elif text == "\r":
            text = "\n"
        self._pending = text or None
        self._remember_cursor()
        try:
            super().keyPressEvent(event)
        finally:
            self._finalize_pending()

    def inputMethodQuery(self, query):  # noqa: N802
        if query in (Qt.InputMethodQuery.ImCursorRectangle, Qt.InputMethodQuery.ImAnchorRectangle):
            # cursorRect() stays in viewport coordinates across Qt versions; map
            # directly to self instead of adding viewport().pos() to super().
            cursor = self.textCursor()
            if query == Qt.InputMethodQuery.ImAnchorRectangle and cursor.hasSelection():
                cursor.setPosition(cursor.anchor())
            rect = self.cursorRect(cursor)
            return QRectF(QRect(self.viewport().mapTo(self, rect.topLeft()), rect.size()))
        return super().inputMethodQuery(query)

    def inputMethodEvent(self, event) -> None:  # noqa: N802
        committed = bool(event.commitString()) or bool(event.replacementLength())
        preedit = event.preeditString()
        super().setPlaceholderText("" if preedit else self._placeholder_text)
        if not committed:
            if preedit and not self._ime_active:
                self._remember_cursor()
                self._ime_origin = self._pending_range
                self._ime_view = self._pending_view
                self._ime_active = True
                self.compositionChanged.emit()
            self._ignore_ime_changes = True
            try:
                super().inputMethodEvent(event)
            finally:
                self._ignore_ime_changes = False
                self._pending_range = None
                self._pending_view = None
            if not preedit and self._ime_active:
                position = self.textCursor().position()
                if self.toPlainText() != _display(self._raw):
                    self.set_raw_text(self._raw)
                    cursor = self.textCursor()
                    cursor.setPosition(min(position, self.document().characterCount() - 1))
                    self.setTextCursor(cursor)
                self._ime_active, self._ime_origin = False, None
                self._ime_view = None
                self.compositionChanged.emit()
            return
        self._pending = event.commitString()
        self._remember_cursor()
        if self._ime_active and self._ime_origin is not None:
            self._pending_view = self._ime_view
            start, end = self._ime_origin
            if event.replacementStart() or event.replacementLength():
                relative = self.textCursor().position() + event.replacementStart()
                relative_end = relative + event.replacementLength()
                removed = end - start
                start = relative if relative <= start else relative + removed
                end = relative_end + removed if relative_end >= self._ime_origin[0] else relative_end
            self._pending_range = (start, end)
        elif event.replacementStart() or event.replacementLength():
            start = self.textCursor().position() + event.replacementStart()
            self._pending_range = (start, start + event.replacementLength())
        self.composition_continues = bool(preedit)
        try:
            super().inputMethodEvent(event)
        finally:
            self._finalize_pending()
            self.composition_continues = False
        if preedit:
            self._remember_cursor()
            self._ime_origin = self._pending_range
            self._ime_view = self._pending_view
            self._pending_range = None
            self._pending_view = None
            self._ime_active = True
        else:
            self._ime_active, self._ime_origin = False, None
            self._ime_view = None
            self.compositionChanged.emit()

    def _slice_document(self, position: int, added: int) -> str:
        if added <= 0:
            return ""
        cur = QTextCursor(self.document())
        cur.setPosition(position)
        cur.setPosition(position + added, QTextCursor.MoveMode.KeepAnchor)
        return cur.selectedText().replace("\u2029", "\n")

    def _update_raw(self, raw: str, start: int, end: int) -> None:
        """Maintain the same offset map for typing, undo and programmatic edits."""
        old = self._raw
        # Either splice boundary can split or join a CRLF.
        if start and old[start - 1] == "\r":
            start -= 1
        if old[end:end + 1] == "\n":
            end += 1
        first = self._point_right(start, _RAW)
        last = self._point_right(end, _RAW)
        delta = len(raw) - len(old)
        shift = self.document().characterCount() - 1 - self._position_of(len(old))
        changed = list(_jumps(raw[start:end + delta], start, self._position_of(start)))
        gap, dr, dq = self._point_gap
        # Only surviving jumps crossed by the gap change coordinate systems.
        if dr or dq:
            for i in range(gap, first):
                self._points[i] = self._point(i)
            for i in range(last, gap):
                a, b = self._points[i]
                self._points[i] = a - dr, b - dq
        self._points[first:last] = changed
        self._point_gap = first + len(changed), dr + delta, dq + shift
        self._raw = raw

    def _commit(self, start: int, end: int, inserted: str) -> None:
        old = self._raw
        # Two independently displayed breaks must not become one CRLF at
        # the join. An existing CR can now be the first half of a new pair.
        if start and old[start - 1] == "\r" and (inserted or old[end:end + 1]).startswith("\n"):
            inserted = "\n" + inserted
        if inserted.endswith("\r") and old[end:end + 1] == "\n":
            inserted += "\n"
        self._update_raw(old[:start] + inserted + old[end:], start, end)
        self.last_edit = (start, end, len(inserted))
        self.last_edit_view = self._pending_view
        self._pending = self._pending_range = None
        # A checkpoint requested by this signal belongs to the selection
        # before the edit. A later command must read the live cursor.
        try:
            self.rawChanged.emit()
        finally:
            self.last_edit_view = None

    def _content_changed(self, position: int, removed: int, added: int) -> None:
        if self._setting or self._ignore_ime_changes:
            return
        old = self._raw
        a = self._boundary_at(position)
        b = self._boundary_at(position + removed)
        local = (a is not None and b is not None
                 and self.document().characterCount() - 1 == self._position_of(len(old)) - removed + added)
        if local:
            actual = _display(self._slice_document(position, added))
        else:
            # An IME can remove the selection during preedit, before its
            # commit signal. Accept only the recorded replacement in that case.
            a, b = 0, len(old)
            actual = self.toPlainText()
        if self._pending is not None and self._pending_range is not None:
            left, right = map(self._boundary_at, self._pending_range)
            if (left is not None and right is not None and a <= left <= right <= b
                    and _display(old[a:left]) + _display(self._pending) + _display(old[right:b]) == actual):
                self._commit(left, right, self._pending)
                return
        part = old[a:b]
        shown = _display(part)
        if shown == actual:
            return
        if local:
            # For a direct cursor edit Qt can report an entire block.
            # Preserve the unchanged raw edges of any normalised whitespace.
            if not actual or shown == part:
                self._commit(a, b, actual)
                return
            prefix = len(os.path.commonprefix((shown, actual)))
            suffix = len(os.path.commonprefix((shown[::-1], actual[::-1])))
            common = min(len(shown), len(actual))
            # Two possible trims matter only if the repeated *raw* edges
            # differ (e.g. a nonbreaking space next to an ordinary space).
            def left(n):
                return self._boundary_at(position + _width(shown[:n]))

            def right(n):
                return self._boundary_at(position + removed - _width(shown[len(shown) - n:]))

            tail = min(suffix, common - prefix)
            start, end = left(prefix), right(tail)
            if start is not None and end is not None and (
                suffix == tail or old[left(common - suffix):start] == old[right(suffix):end]
            ):
                self._commit(start, end, actual[prefix:len(actual) - tail])
                return
        saved_view = dict(self._pending_view) if self._pending_view is not None else None
        if saved_view is None:
            cur = self.textCursor()
            doc_limit = self._position_of(len(self._raw))
            cur_pos = cur.position()
            if cur_pos >= position + added:
                restored_pos = max(0, min(cur_pos - added + removed, doc_limit))
            else:
                restored_pos = max(0, min(position, doc_limit))
            saved_view = {
                "position": restored_pos,
                "anchor": restored_pos,
                "vertical": self.verticalScrollBar().value(),
                "horizontal": self.horizontalScrollBar().value(),
            }
        self._rejected_view = saved_view
        raw = self._raw
        self.set_raw_text(raw)
        self.restore_view_state(saved_view)
        self.editRejected.emit()

    def cancel_locate_pulse(self) -> None:
        """Stop any pending locate-highlight settle timer so cleared highlights stay cleared."""
        self._locate_pulse_timer.stop()
        self._locate_span_cursor = None

    def setExtraSelections(self, selections) -> None:  # noqa: N802
        self.cancel_locate_pulse()
        super().setExtraSelections(selections)

    def _settle_locate_selection(self) -> None:
        cursor = self._locate_span_cursor
        self._locate_span_cursor = None
        if cursor is None:
            return
        selection = QTextEdit.ExtraSelection()
        selection.cursor = cursor
        selection.format.setBackground(self.palette().color(QPalette.ColorRole.Highlight))
        selection.format.setForeground(self.palette().color(QPalette.ColorRole.HighlightedText))
        super().setExtraSelections([selection])

    def matches_span(self, span: object) -> bool:
        if not isinstance(span, dict):
            return False
        start, end, value = span.get("start"), span.get("end"), span.get("text")
        return (type(start) is int and type(end) is int and isinstance(value, str)
                and 0 <= start < end <= len(self._raw) and self._raw[start:end] == value
                and all(not i or self._raw[i-1:i+1] != "\r\n" for i in (start, end)))

    def select_raw_span(self, span: dict | None, *, move_cursor: bool = True, pulse: bool = False) -> bool:
        self.setExtraSelections([])
        if not self.matches_span(span):
            return False
        cursor = self.textCursor()
        cursor.setPosition(self._position_of(span["end"]))
        if move_cursor:
            self.setTextCursor(cursor)
        cursor.setPosition(self._position_of(span["start"]), QTextCursor.MoveMode.KeepAnchor)
        if move_cursor:
            self.setTextCursor(cursor)
        selection = QTextEdit.ExtraSelection()
        selection.cursor = cursor
        base_bg = self.palette().color(QPalette.ColorRole.Highlight)
        if pulse:
            accent = QColor(base_bg)
            accent.setAlpha(210)
            selection.format.setBackground(accent)
            selection.format.setForeground(self.palette().color(QPalette.ColorRole.HighlightedText))
            super().setExtraSelections([selection])
            self._locate_span_cursor = cursor
            self._locate_pulse_timer.start()
        else:
            selection.format.setBackground(base_bg)
            selection.format.setForeground(self.palette().color(QPalette.ColorRole.HighlightedText))
            super().setExtraSelections([selection])
        return True
