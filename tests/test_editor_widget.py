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
from PySide6.QtGui import QInputMethodEvent
from PySide6.QtWidgets import QApplication

from wuwaterm_client.ui.editor_widget import LosslessEditor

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
