"""What the lossless editor can and cannot display.

``can_display`` has a fast pure-Python path for ordinary text and a
``QTextDocument`` probe for everything else. The probe is the authority; the
fast path only exists so a long ordinary manuscript never builds a document, so
it must never approve a character Qt rewrites there. U+FEFF and the
noncharacters U+FDD0/U+FDD1 slipped through it and ``set_raw_text`` then refused
the text (measured on this Qt build: a leading U+FEFF is dropped, U+FDD0 and
U+FDD1 become a newline anywhere).
"""
from __future__ import annotations

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QInputMethodEvent, QKeyEvent, QTextCharFormat
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from wuwaterm_client.api import ApiClient
from wuwaterm_client.manuscript import empty_workfile
from wuwaterm_client.ui.editor_widget import LosslessEditor, _is_safe_bmp
from wuwaterm_client.ui.manuscript_view import ManuscriptView

# One sample per character and position: leading, interior and trailing, because
# Qt only drops a byte-order mark at the very start of a document.
REWRITTEN = [
    "\ufeffa", "a\ufeffb", "ab\ufeff",
    "\ufdd0a", "a\ufdd0b", "ab\ufdd0",
    "\ufdd1a", "a\ufdd1b", "ab\ufdd1",
    "\ufffea", "a\ufffeb",
]


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.mark.parametrize("text", REWRITTEN)
def test_can_display_never_approves_a_text_set_raw_text_refuses(qapp, text: str) -> None:
    editor = LosslessEditor()
    if editor.can_display(text):
        # Whatever Qt does with the character here, the editor keeps the text.
        editor.set_raw_text(text)
        assert editor.raw_text() == text
    else:
        with pytest.raises(ValueError):
            editor.set_raw_text(text)


@pytest.mark.parametrize("text", ["\ufeffa", "\ufdd0a", "\ufdd1a", "a\ufdd1b", "\ufffea"])
def test_a_character_qt_rewrites_is_refused_where_it_is_rewritten(qapp, text: str) -> None:
    assert not LosslessEditor().can_display(text)


@pytest.mark.parametrize("text", [
    "今汐站在今州城头",
    "a\r\nb",          # CRLF, mapped by _display_map
    "a\xa0b",          # NBSP, mapped by _display_map
    "line\n\nbreak",
    "😀 emoji",
    "",
])
def test_ordinary_text_stays_displayable_and_round_trips(qapp, text: str) -> None:
    editor = LosslessEditor()
    assert editor.can_display(text)
    editor.set_raw_text(text)
    assert editor.raw_text() == text


def test_a_caret_and_its_composition_stay_with_their_paragraph_when_one_is_inserted_before_it(qapp) -> None:
    # Both paragraphs start with "P": the shortest splice would cut the line after it.
    editor = LosslessEditor()
    editor.set_raw_text("P1 one.\n\nP4 four.")
    cursor = editor.textCursor()
    cursor.setPosition(editor.toPlainText().index("P4"))
    editor.setTextCursor(cursor)
    QApplication.sendEvent(editor, QInputMethodEvent("zhong", []))
    editor.set_raw_text("P1 one.\n\nP2 two.\n\nP4 four.", keep_view=True)
    assert editor.textCursor().position() == editor.toPlainText().index("P4")
    assert editor.textCursor().block().layout().preeditAreaText() == "zhong"


def test_undoing_a_deletion_that_started_with_a_byte_order_mark_keeps_screen_and_manuscript_together(qapp) -> None:
    # Qt drops a U+FEFF that starts an inserted piece, so putting only the deleted piece back falls short.
    view = ManuscriptView(ApiClient("https://example.invalid", token_provider=lambda: "t"))
    value = empty_workfile()
    value.update(source="今汐站在这里。", target="Jinhsi \ufeffstood here.", direction="en")
    view._replace_document(value)
    editor = view.target_edit
    try:
        cursor = editor.textCursor()
        cursor.setPosition(editor.toPlainText().index("\ufeff"))
        cursor.setPosition(cursor.position() + len("\ufeffstood "), cursor.MoveMode.KeepAnchor)
        editor.setTextCursor(cursor)
        QTest.keyClick(editor, Qt.Key.Key_Delete)
        QTest.keyClick(editor, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
        assert editor.toPlainText() == view._payload["target"] == "Jinhsi \ufeffstood here."
        cursor = editor.textCursor()
        cursor.setPosition(len(editor.toPlainText()))
        editor.setTextCursor(cursor)
        QTest.keyClick(editor, "!")
        assert editor.toPlainText() == view._payload["target"] == "Jinhsi \ufeffstood here.!"
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


def test_fast_bmp_typing_backspace_and_fallback_stay_exact(qapp) -> None:
    """Fast BMP edit path handles typing/backspace without toPlainText and falls back on astral/CRLF."""
    editor = LosslessEditor()
    editor.set_raw_text("第一段。\n\n第二段。")
    assert editor._safe_bmp
    cur = editor.textCursor()
    cur.setPosition(3)
    editor.setTextCursor(cur)
    editor.keyPressEvent(QKeyEvent(QKeyEvent.Type.KeyPress, 0, Qt.KeyboardModifier.NoModifier, "新"))
    assert editor.raw_text() == editor.toPlainText() == "第一段新。\n\n第二段。"
    assert editor.last_edit == (3, 3, 1)
    QTest.keyClick(editor, Qt.Key.Key_Backspace)
    assert editor.raw_text() == editor.toPlainText() == "第一段。\n\n第二段。"
    assert editor.last_edit == (3, 4, 0)
    # Astral emoji drops out of BMP fast path and recovers once removed.
    editor.insertPlainText("😀")
    assert not editor._safe_bmp
    assert editor.raw_text() == editor.toPlainText() == "第一段😀。\n\n第二段。"
    QTest.keyClick(editor, Qt.Key.Key_Backspace)
    assert editor._safe_bmp
    assert editor.raw_text() == editor.toPlainText() == "第一段。\n\n第二段。"
    # CR is display-mapped to LF and must not pass _is_safe_bmp.
    assert not _is_safe_bmp("a\rb") and not _is_safe_bmp("a\r\nb")
    # Format-only changes or replacing text with itself must not emit rawChanged or alter last_edit.
    editor.set_raw_text("hello world")
    editor.last_edit = None
    fired: list[int] = []
    editor.rawChanged.connect(lambda: fired.append(1))
    sel = editor.textCursor()
    sel.setPosition(0)
    sel.setPosition(5, sel.MoveMode.KeepAnchor)
    fmt = QTextCharFormat()
    fmt.setFontItalic(True)
    sel.mergeCharFormat(fmt)
    assert fired == [] and editor.last_edit is None
    sel.insertText("hello")
    assert fired == [] and editor.last_edit is None


def test_mixed_line_ends_and_adjacent_astral_characters_keep_exact_selection(qapp):
    editor = LosslessEditor()
    for raw in ("壹\r\n🐉🐉今汐", "🐉甲\r\n乙🐉今汐", "今汐"):
        editor.set_raw_text(raw, keep_view=True)
        shown = raw.replace("\r\n", "\n")
        valid = {len(shown[:i].encode("utf-16-le")) // 2: i for i in range(len(shown) + 1)}
        for pos in range(max(valid) + 2):
            assert editor._boundary_at(pos) == valid.get(pos)
        start = raw.index("今汐")
        assert editor.select_raw_span({"start": start, "end": start + 2, "text": "今汐"})
        assert editor.selected_raw_text() == editor.createMimeDataFromSelection().text() == "今汐"
        if "\r" in raw:
            split = raw.index("\n")
            assert not editor.select_raw_span({"start": split, "end": split + 1, "text": "\n"})
