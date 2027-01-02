"""Lossless plain-text editor widget for bilingual manuscripts.

A QTextDocument normalises several characters (CRLF, bare CR, NBSP, Unicode line
and paragraph separators). When bound to a native ``ManuscriptSession`` and the
document contains no Qt-normalised or rewritten characters, LosslessEditor
delegates UTF-16 <-> scalar coordinates directly to the Rust kernel without
retaining a Python ``_raw`` text copy or jump table. Standalone widgets and
documents containing CRLF, NBSP, BOM, or active IME preedit use a thin fallback.
"""
from __future__ import annotations

import bisect
import os
import re
from collections.abc import Callable, Sequence
from operator import itemgetter
from typing import Any
from uuid import uuid4

from PySide6.QtCore import QEvent, QMimeData, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QKeySequence, QPalette, QTextCursor, QTextDocument
from PySide6.QtWidgets import QPlainTextEdit, QTextEdit, QWidget

from ..document_edits import compute_minimal_splice, move_span

_CUT_MIME = "application/x-wuwaterm-cut"
_PAIRS = re.compile(r"\r\n|[\U00010000-\U0010FFFF]")
_RAW, _QT = itemgetter(0), itemgetter(1)
# U+FEFF (dropped at start) and Unicode noncharacters (U+FDD0-U+FDEF, U+xFFFE/xFFFF).
_QT_REWRITES = (
    r"\ufeff\ufdd0-\ufdef"
    + "".join(
        f"\\U{0x10000 * plane + 0xFFFE:08x}-\\U{0x10000 * plane + 0xFFFF:08x}"
        for plane in range(17)
    )
)
# Stored verbatim by QTextDocument (exact 1:1 UTF-16 parity with Rust Rope).
_DIRECT_SAFE_CHARS = re.compile(
    r"^[^\x00-\x08\x0b-\x1f\x7f-\x9f\xa0\u2028\u2029\ud800-\udfff\ufffc-\uffff"
    + _QT_REWRITES
    + r"]*$"
)
# Never stripped or altered beyond _display() (includes \r).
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


def _jumps(text: str):
    """Raw and Qt offsets *after* each CRLF (-1 Qt) or astral (+1 Qt) jump."""
    qt = 0
    for match in _PAIRS.finditer(text):
        qt += -1 if match[0] == "\r\n" else 1
        end = match.end()
        yield end, end + qt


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
    edit.document().documentLayout().blockBoundingRect(block)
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
        self._doc_provider: Callable[[], Any] | None = None
        self._direct = False
        self._synced_revision: object | None = None
        self._ime_direct_eligible = False
        self._raw = ""
        self._points: list[tuple[int, int]] | None = None
        self._bookmark: QTextCursor | None = None
        self._setting = self._ime_active = self.composition_continues = self._ignore_ime_changes = self.pasting = False
        self._pending = self.transfer = None
        self._pending_range = self._ime_origin = self._pending_view = self._ime_view = self._rejected_view = None
        self._placeholder_text = self.placeholderText()
        self.last_edit_view: dict | None = None
        self.last_edit: tuple[int, int, int] | None = None
        self.last_utf16_edit: tuple[int, int, str] | None = None
        self._probe_doc: QTextDocument | None = None
        self._locate_pulse_timer = QTimer(self)
        self._locate_pulse_timer.setSingleShot(True)
        self._locate_pulse_timer.setInterval(180)
        self._locate_pulse_timer.timeout.connect(self._settle_locate_selection)
        self._locate_span_cursor: QTextCursor | None = None
        self.setUndoRedoEnabled(False)
        self.document().contentsChange.connect(self._content_changed)

    def bind_document(self, provider: Callable[[], Any] | None) -> None:
        if provider is None:
            self._ime_direct_eligible = False
            self._exit_direct()
        self._doc_provider = provider

    def _enter_direct(self, revision: object) -> None:
        self._direct, self._raw, self._points, self._synced_revision = True, "", None, revision

    def _exit_direct(self) -> None:
        if self._direct:
            self._set_fallback_raw(getattr(self._doc_provider(), self.side))

    def _set_fallback_raw(self, raw: str) -> None:
        self._direct, self._raw, self._points, self._synced_revision = False, raw, None, None

    def raw_text(self) -> str:
        return getattr(self._doc_provider(), self.side) if self._direct else self._raw

    def raw_length(self) -> int:
        return self._doc_provider().text_len(self.side) if self._direct else len(self._raw)

    def _qt_length(self) -> int:
        return self._doc_provider().text_len_utf16(self.side) if self._direct else self._position_of(len(self._raw))

    def _raw_slice(self, start: int, end: int) -> str:
        return self._doc_provider().read_slice(self.side, start, end) if self._direct else self._raw[start:end]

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
        if self._ime_active:
            return False
        return (_DIRECT_SAFE_CHARS.fullmatch(inserted) is not None
                if self._direct else self._safe_local_splice(self._raw, start, end, inserted))

    def can_display(self, raw: str, *, splice: tuple[int, int, str] | None = None) -> bool:
        """Check whether Qt represents ``raw`` losslessly without building a widget."""
        if splice and self._simple_splice(*splice):
            return True
        if not raw or _FAST_SAFE_CHARS.match(raw) is not None:
            return True
        shown = _display(raw)
        if self._probe_doc is None:
            self._probe_doc = QTextDocument(self)
            self._probe_doc.setUndoRedoEnabled(False)
        self._probe_doc.setPlainText(raw)
        ok = self._probe_doc.toPlainText() == shown
        self._probe_doc.clear()
        return ok

    def _apply_qt_splices(self, ops: Sequence[tuple[int, int, str]]) -> None:
        """Apply sequential UTF-16 splices directly to QTextDocument and remap caret/scroll/bookmark."""
        cursor = self.textCursor()
        anchor, head = cursor.anchor(), cursor.position()
        top = top_position(self)
        top_u16 = self.document().characterCount() - 1 if top is None else top
        mapped: list[tuple[int, ...]] = [(min(anchor, head), max(anchor, head)), (top_u16, top_u16)]
        if self._bookmark is not None:
            mapped.append((self._bookmark.selectionStart(), self._bookmark.selectionEnd()))
        for a, b, text in ops:
            mapped = [move_span(span[:2], [(a, b, _width(text))]) for span in mapped]
        if len(ops) > 1:
            cursor.beginEditBlock()
        try:
            for a, b, text in ops:
                cursor.setPosition(a)
                cursor.setPosition(b, QTextCursor.MoveMode.KeepAnchor)
                cursor.insertText(text)
        finally:
            if len(ops) > 1:
                cursor.endEditBlock()
        (start, end, _), (new_top, _, _), *rest = mapped
        if rest:
            bm = self.textCursor()
            bm.setPosition(rest[0][0])
            bm.setPosition(rest[0][1], QTextCursor.MoveMode.KeepAnchor)
            self._bookmark = bm
        if anchor == head:
            start = end
        elif anchor > head:
            start, end = end, start
        cursor.setPosition(start)
        cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
        self.setTextCursor(cursor)
        scroll_to_position(self, new_top)

    def apply_session_utf16_splices(self, utf16_splices: Sequence[dict]) -> bool:
        """Apply sequential Rust UTF-16 splices in direct mode with 0 read_text / 0 setPlainText."""
        if not (self._direct and utf16_splices) or self._ime_active or len(utf16_splices) > 32:
            return False
        doc = self._doc_provider()
        cur_len = self.document().characterCount() - 1
        ops: list[tuple[int, int, str]] = []
        for item in utf16_splices:
            a, b, text = int(item["from_u16"]), int(item["to_u16"]), item["text"]
            if not (0 <= a <= b <= cur_len) or _DIRECT_SAFE_CHARS.fullmatch(text) is None:
                return False
            cur_len = cur_len - (b - a) + _width(text)
            ops.append((a, b, text))
        if cur_len != doc.text_len_utf16(self.side):
            return False
        self._setting = True
        try:
            self._apply_qt_splices(ops)
            self._synced_revision = doc.revision
            return True
        finally:
            self._setting = False

    def _try_apply_sequential_splices(self, raw: str, splices: Sequence[tuple[int, int, str]]) -> bool:
        """Apply sequential native splices in fallback mode when all are local-safe."""
        if self._direct or not splices or self._ime_active or len(splices) > 32:
            return False
        cur = self._raw
        for a, b, inserted in splices:
            if not (0 <= a <= b <= len(cur)) or not self._safe_local_splice(cur, a, b, inserted):
                return False
            cur = cur[:a] + inserted + cur[b:]
        if cur != raw:
            return False
        ops: list[tuple[int, int, str]] = []
        cur = self._raw
        for a, b, inserted in splices:
            self._set_fallback_raw(cur)
            ops.append((self.position_of_raw_offset(a), self.position_of_raw_offset(b), inserted))
            cur = cur[:a] + inserted + cur[b:]
        self._apply_qt_splices(ops)
        self._set_fallback_raw(raw)
        return True

    def set_raw_text(
        self,
        raw: str,
        *,
        keep_view: bool = False,
        changes=(),
        splices=(),
        from_session: bool = False,
    ) -> None:
        """Show ``raw``. ``keep_view`` replaces only what differs so caret and scroll stay."""
        if not keep_view:
            self._bookmark = None
        if keep_view:
            if self._direct:
                if from_session and self._synced_revision is self._doc_provider().revision:
                    return
            elif raw == self._raw:
                return
        raw_direct_safe = _DIRECT_SAFE_CHARS.match(raw) is not None
        if not raw_direct_safe and (not keep_view or from_session or raw != self._raw):
            self._ime_direct_eligible = False
        direct_ok = from_session and not self._ime_active and self._doc_provider is not None and raw_direct_safe
        local = False
        self._setting = True
        try:
            if keep_view and splices and self._try_apply_sequential_splices(raw, splices):
                if direct_ok:
                    self._enter_direct(self._doc_provider().revision)
                return
            mapped = None
            if keep_view and changes and not self._ime_active:
                if self._direct:
                    self._set_fallback_raw(self.toPlainText())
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
            if not local:
                shown = raw if direct_ok else _display(raw)
                if keep_view and mapped is None:
                    self._replace_changed(shown)
                if not keep_view or self.toPlainText() != shown:
                    super().setPlainText(raw)
                    if not direct_ok and self.toPlainText() != shown:
                        raise ValueError("text cannot be represented by Qt")
            if direct_ok:
                self._enter_direct(self._doc_provider().revision)
            else:
                self._set_fallback_raw(raw)
            if mapped:
                (start, end, _), (new_top, _, _), *rest = mapped
                if rest:
                    self.bookmark = tuple(rest[0][:2])
                if anchor == head:
                    start = end
                elif anchor > head:
                    start, end = end, start
                cursor.setPosition(self.position_of_raw_offset(start))
                cursor.setPosition(self.position_of_raw_offset(end), QTextCursor.MoveMode.KeepAnchor)
                self.setTextCursor(cursor)
                self.scroll_to_raw_offset(new_top)
        finally:
            self._setting = False

    def _replace_changed(self, shown: str) -> None:
        old = self.toPlainText() if (self._ime_active or self._direct) else _display(self._raw)
        change = compute_minimal_splice(old, shown)
        if change is None:
            return
        start, end, _ = change
        kept = len(old) - end
        line, added = old.rfind("\n", 0, start) + 1, len(shown) - len(old)
        if added > 0 and shown[line + added - 1] == "\n" and shown.startswith(old[line:], line + added):
            start, kept = max(line - 1, 0), len(old) - max(line - 1, 0)
        top = QTextCursor(self.document())
        top.setPosition(top_position(self) or 0)
        top.setKeepPositionOnInsert(True)
        cursor = QTextCursor(self.document())
        left = _width(old[:start])
        cursor.setPosition(left)
        cursor.setPosition(left + _width(old[start:len(old) - kept]), QTextCursor.MoveMode.KeepAnchor)
        cursor.insertText(shown[start:len(shown) - kept])
        scroll_to_position(self, top.position())

    def _remember_cursor(self) -> None:
        cursor = self.textCursor()
        self._pending_range = (cursor.selectionStart(), cursor.selectionEnd())
        self._pending_view = self.view_state()

    @staticmethod
    def local_files(mime) -> list[str]:
        return [url.toLocalFile() for url in mime.urls() if url.isLocalFile()] if mime and mime.hasUrls() else []

    def dragEnterEvent(self, event) -> None:  # noqa: N802
        event.acceptProposedAction() if self.local_files(event.mimeData()) else super().dragEnterEvent(event)

    def dragMoveEvent(self, event) -> None:  # noqa: N802
        event.acceptProposedAction() if self.local_files(event.mimeData()) else super().dragMoveEvent(event)

    def dropEvent(self, event) -> None:  # noqa: N802
        if files := self.local_files(event.mimeData()):
            event.acceptProposedAction()
            self.filesDropped.emit(files, self.side)
        else:
            super().dropEvent(event)

    def focusInEvent(self, event) -> None:  # noqa: N802
        self.focused.emit()
        super().focusInEvent(event)

    @property
    def bookmark(self) -> tuple[int, int] | None:
        if self._bookmark is None:
            return None
        return (self.raw_offset_at_position(self._bookmark.selectionStart()),
                self.raw_offset_at_position(self._bookmark.selectionEnd()))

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

    def _fallback_points(self) -> list[tuple[int, int]]:
        if self._points is None:
            self._points = list(_jumps(self._raw))
        return self._points

    def _boundary_at(self, position: int) -> int | None:
        """A UTF-16 cursor inside a surrogate pair is not a raw boundary."""
        if position < 0:
            return None
        if self._direct:
            try:
                return self._doc_provider().utf16_to_scalar(self.side, position)
            except ValueError:
                return None
        pts = self._fallback_points()
        i = bisect.bisect_right(pts, position, key=_QT)
        a, b = pts[i - 1] if i else (0, 0)
        raw = position + a - b
        if i < len(pts) and raw == pts[i][0]:
            return None
        return raw if 0 <= raw <= len(self._raw) else None

    def _position_of(self, raw: int) -> int:
        if self._direct:
            return self._doc_provider().scalar_to_utf16(self.side, raw)
        pts = self._fallback_points()
        i = bisect.bisect_right(pts, raw, key=_RAW)
        a, b = pts[i - 1] if i else (0, 0)
        return raw + b - a

    def raw_offset_at_position(self, position: int) -> int:
        raw = self._boundary_at(position)
        if raw is not None:
            return raw
        return self.raw_length() if position >= self._qt_length() else (self._boundary_at(position - 1) or 0)

    def position_of_raw_offset(self, offset: int) -> int:
        offset = max(0, min(offset, self.raw_length()))
        if not self._direct and offset and self._raw[offset - 1:offset + 1] == "\r\n":
            offset -= 1
        return self._position_of(offset)

    def raw_offset_at_top(self) -> int | None:
        position = top_position(self)
        return self.raw_length() if position is None else self.raw_offset_at_position(position)

    def scroll_to_raw_offset(self, offset: int) -> None:
        scroll_to_position(self, self.position_of_raw_offset(offset))

    def set_raw_cursor_offset(self, offset: int) -> None:
        cursor = self.textCursor()
        cursor.setPosition(self.position_of_raw_offset(offset))
        self.setTextCursor(cursor)

    def _finalize_pending(self) -> None:
        rejected = self._rejected_view
        self._pending = self._pending_range = self._pending_view = self._rejected_view = None
        if rejected is not None:
            raw = self.raw_text()
            if self.toPlainText() != _display(raw):
                self.set_raw_text(raw)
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
        if files := self.local_files(source):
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
        cursor = self.textCursor()
        if not cursor.hasSelection():
            return None
        start, end = self._boundary_at(cursor.selectionStart()), self._boundary_at(cursor.selectionEnd())
        return (start, end) if start is not None and end is not None else None

    def selected_raw_text(self) -> str:
        span = self.raw_selection()
        return self._raw_slice(*span) if span else self.textCursor().selectedText()

    def createMimeDataFromSelection(self) -> QMimeData:  # noqa: N802
        cursor = self.textCursor()
        start, end = self._boundary_at(cursor.selectionStart()), self._boundary_at(cursor.selectionEnd())
        if start is None or end is None:
            return super().createMimeDataFromSelection()
        data = QMimeData()
        data.setText(self._raw_slice(start, end))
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
                    action.triggered.connect(lambda _c=False, selected_lang=lang: self.lookupRequested.emit(selected_lang))
            else:
                action = menu.addAction(self._lookup_label)
                action.setEnabled(has_selection)
                action.triggered.connect(lambda _c=False: self.lookupRequested.emit(None))
        if self.side == "source" and self._lookup_label:
            if has_selection:
                menu.addAction("翻译选区").triggered.connect(lambda: self.translateRequested.emit(False))
            menu.addAction("重新翻译整篇").triggered.connect(lambda: self.translateRequested.emit(True))
        if self._promote_label:
            if not added_separator:
                menu.addSeparator()
            menu.addAction(self._promote_label).triggered.connect(self.promoteRequested.emit)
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
        return text.casefold() != (chr(key) if 0x20 < key < 0x7F else "").casefold()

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
        if (event.key() == Qt.Key.Key_Z
                and event.modifiers() == (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)):
            self.redoRequested.emit()
            return
        for key, handler in ((QKeySequence.StandardKey.Cut, self.cut),
                             (QKeySequence.StandardKey.Undo, self.undoRequested.emit),
                             (QKeySequence.StandardKey.Redo, self.redoRequested.emit)):
            if event.matches(key):
                handler()
                return
        text = event.text()
        cmd_mods = (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier
                    | Qt.KeyboardModifier.MetaModifier)
        if text == "\r" or (event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
                            and not (event.modifiers() & cmd_mods)):
            text = "\n"
        self._pending = text or None
        self._remember_cursor()
        try:
            super().keyPressEvent(event)
        finally:
            self._finalize_pending()

    def inputMethodQuery(self, query):  # noqa: N802
        if query in (Qt.InputMethodQuery.ImCursorRectangle, Qt.InputMethodQuery.ImAnchorRectangle):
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
        safe_commit = _DIRECT_SAFE_CHARS.fullmatch(event.commitString()) is not None
        if self._direct and (preedit or self._ime_active or event.replacementStart()
                             or event.replacementLength() or not safe_commit):
            self._ime_direct_eligible = safe_commit
            self._exit_direct()
        elif self._ime_active and not safe_commit:
            self._ime_direct_eligible = False
        if not committed:
            if preedit and not self._ime_active:
                self._remember_cursor()
                self._ime_origin, self._ime_view, self._ime_active = self._pending_range, self._pending_view, True
                self.compositionChanged.emit()
            self._ignore_ime_changes = True
            try:
                super().inputMethodEvent(event)
            finally:
                self._ignore_ime_changes = False
                self._pending_range = self._pending_view = None
            if not preedit and self._ime_active:
                position = self.textCursor().position()
                if self.toPlainText() != _display(self._raw):
                    self.set_raw_text(self._raw)
                    cursor = self.textCursor()
                    cursor.setPosition(min(position, self.document().characterCount() - 1))
                    self.setTextCursor(cursor)
                self._ime_active, self._ime_origin, self._ime_view = False, None, None
                self.compositionChanged.emit()
                self._maybe_reenter_direct_after_ime()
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
            self._ime_origin, self._ime_view, self._ime_active = self._pending_range, self._pending_view, True
            self._pending_range = self._pending_view = None
        else:
            self._ime_active, self._ime_origin, self._ime_view = False, None, None
            self.compositionChanged.emit()
            self._maybe_reenter_direct_after_ime()

    def _maybe_reenter_direct_after_ime(self) -> None:
        if (self._ime_direct_eligible and not self._direct and self._doc_provider is not None
                and self._doc_provider().text_len_utf16(self.side) == self.document().characterCount() - 1):
            self._enter_direct(self._doc_provider().revision)
        self._ime_direct_eligible = False

    def _slice_document(self, position: int, added: int) -> str:
        if added <= 0:
            return ""
        cur = QTextCursor(self.document())
        cur.setPosition(position)
        cur.setPosition(position + added, QTextCursor.MoveMode.KeepAnchor)
        return cur.selectedText().replace("\u2029", "\n")

    def _commit(self, start: int, end: int, inserted: str, *, u16: tuple[int, int] | None = None) -> None:
        safe_insert = _DIRECT_SAFE_CHARS.fullmatch(inserted) is not None
        if not safe_insert:
            self._ime_direct_eligible = False
        direct = self._direct and not self._ime_active and u16 is not None and safe_insert
        if not direct:
            self._exit_direct()
            old = self._raw
            if start and old[start - 1] == "\r" and (inserted or old[end:end + 1]).startswith("\n"):
                inserted = "\n" + inserted
            if inserted.endswith("\r") and old[end:end + 1] == "\n":
                inserted += "\n"
            self._set_fallback_raw(old[:start] + inserted + old[end:])
        self.last_edit = (start, end, len(inserted))
        self.last_utf16_edit = (*u16, inserted) if direct else None
        self.last_edit_view = self._pending_view
        self._pending = self._pending_range = None
        try:
            self.rawChanged.emit()
        finally:
            self.last_edit_view = self.last_utf16_edit = None
        if direct and self._direct and self._doc_provider is not None:
            self._synced_revision = self._doc_provider().revision

    def _content_changed(self, position: int, removed: int, added: int) -> None:
        if self._setting or self._ignore_ime_changes:
            return
        a, b = self._boundary_at(position), self._boundary_at(position + removed)
        local = (a is not None and b is not None
                 and self.document().characterCount() - 1 == self._qt_length() - removed + added)
        if local:
            actual = _display(self._slice_document(position, added))
        else:
            self._exit_direct()
            a, b, actual = 0, len(self._raw), self.toPlainText()
        if self._pending is not None and self._pending_range is not None:
            p_left, p_right = self._pending_range
            left, right = self._boundary_at(p_left), self._boundary_at(p_right)
            if left is not None and right is not None and a <= left <= right <= b:
                prefix_old = self._raw_slice(a, left) if a < left else ""
                suffix_old = self._raw_slice(right, b) if right < b else ""
                if _display(prefix_old) + _display(self._pending) + _display(suffix_old) == actual:
                    self._commit(left, right, self._pending, u16=(p_left, p_right))
                    return
        part = self._raw_slice(a, b) if a < b else ""
        shown = part if self._direct else _display(part)
        if shown == actual:
            return
        if local:
            if not actual or not part:
                self._commit(a, b, actual, u16=(position, position + removed))
                return
            prefix = len(os.path.commonprefix((shown, actual)))
            suffix = len(os.path.commonprefix((shown[::-1], actual[::-1])))
            common = min(len(shown), len(actual))
            tail = min(suffix, common - prefix)
            if shown == part:
                u16_left = position + _width(part[:prefix])
                u16_right = position + removed - _width(part[len(part) - tail:])
                self._commit(a + prefix, b - tail, actual[prefix:len(actual) - tail], u16=(u16_left, u16_right))
                return

            def left_at(n: int) -> int | None:
                return self._boundary_at(position + _width(shown[:n]))

            def right_at(n: int) -> int | None:
                return self._boundary_at(position + removed - _width(shown[len(shown) - n:]))

            start, end = left_at(prefix), right_at(tail)
            if start is not None and end is not None and (
                suffix == tail or self._raw[left_at(common - suffix):start] == self._raw[right_at(suffix):end]
            ):
                self._commit(start, end, actual[prefix:len(actual) - tail])
                return
        self._ime_direct_eligible = False
        self._exit_direct()
        saved_view = dict(self._pending_view) if self._pending_view is not None else None
        if saved_view is None:
            cur_pos = self.textCursor().position()
            restored_pos = max(0, min(
                cur_pos - added + removed if cur_pos >= position + added else position,
                self._position_of(len(self._raw)),
            ))
            saved_view = {
                "position": restored_pos, "anchor": restored_pos,
                "vertical": self.verticalScrollBar().value(),
                "horizontal": self.horizontalScrollBar().value(),
            }
        self._rejected_view = saved_view
        self.set_raw_text(self._raw)
        self.restore_view_state(saved_view)
        self.editRejected.emit()

    def cancel_locate_pulse(self) -> None:
        self._locate_pulse_timer.stop()
        self._locate_span_cursor = None

    def setExtraSelections(self, selections) -> None:  # noqa: N802
        self.cancel_locate_pulse()
        super().setExtraSelections(selections)

    def _apply_locate_highlight(self, cursor: QTextCursor, *, pulse: bool) -> None:
        selection = QTextEdit.ExtraSelection()
        selection.cursor = cursor
        bg = self.palette().color(QPalette.ColorRole.Highlight)
        if pulse:
            bg = QColor(bg)
            bg.setAlpha(210)
        selection.format.setBackground(bg)
        selection.format.setForeground(self.palette().color(QPalette.ColorRole.HighlightedText))
        super().setExtraSelections([selection])

    def _settle_locate_selection(self) -> None:
        cursor, self._locate_span_cursor = self._locate_span_cursor, None
        if cursor is not None:
            self._apply_locate_highlight(cursor, pulse=False)

    def matches_span(self, span: object) -> bool:
        if not isinstance(span, dict):
            return False
        start, end, value = span.get("start"), span.get("end"), span.get("text")
        if not (type(start) is int and type(end) is int and isinstance(value, str)):
            return False
        if not (0 <= start < end <= self.raw_length()) or self._raw_slice(start, end) != value:
            return False
        return True if self._direct else all(not i or self._raw[i - 1:i + 1] != "\r\n" for i in (start, end))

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
        self._apply_locate_highlight(cursor, pulse=pulse)
        if pulse:
            self._locate_span_cursor = cursor
            self._locate_pulse_timer.start()
        return True
