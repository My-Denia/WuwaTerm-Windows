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
from PySide6.QtCore import QMimeData, Qt
from PySide6.QtGui import QInputMethodEvent, QKeyEvent, QTextCharFormat
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from wuwaterm_client.api import ApiClient
from wuwaterm_client.manuscript import empty_workfile
from wuwaterm_client.ui.editor_widget import LosslessEditor
from wuwaterm_client.ui.manuscript_view import ManuscriptView

# One sample per character and position: leading, interior and trailing, because
# Qt only drops a byte-order mark at the very start of a document.
REWRITTEN = [
    "\ufeffa", "a\ufeffb", "ab\ufeff",
    "\ufdd0a", "a\ufdd0b", "ab\ufdd0",
    "\ufdd1a", "a\ufdd1b", "ab\ufdd1",
    "\ufffea", "a\ufffeb",
]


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
    "a\r\nb",          # CRLF, mapped by _display
    "a\xa0b",          # NBSP, mapped by _display
    "line\n\nbreak",
    "😀 emoji",
    "",
])
def test_ordinary_text_stays_displayable_and_round_trips(qapp, text: str) -> None:
    editor = LosslessEditor()
    assert editor.can_display(text)
    editor.set_raw_text(text)
    assert editor.raw_text() == text


def test_coordinates_follow_local_edits_jumps_and_history_across_crlf_and_astral_text(qapp):
    view = ManuscriptView(ApiClient(None))
    editor = view.target_edit
    raw = "甲😀\r\n\r\nab🌙\r\ncd🐉\r\nef"

    def check(text):
        assert editor.raw_text() == text
        assert editor.toPlainText() == text.replace("\r\n", "\n")
        for offset in range(len(text) + 1):
            boundary = offset - int(text[offset - 1:offset + 1] == "\r\n")
            prefix = text[:boundary].replace("\r\n", "\n")
            position = len(prefix.encode("utf-16-le")) // 2
            assert editor.position_of_raw_offset(offset) == position
            assert editor.raw_offset_at_position(position) == boundary
            if offset < len(text) and ord(text[offset]) > 0xFFFF:
                assert editor.raw_offset_at_position(position + 1) == offset

    try:
        view._replace_document(dict(empty_workfile(), source="甲", target=raw))
        for marker, added in (("b", "xy"), ("😀", "🐋"), ("e", "🐋"), ("a", "z")):
            at = raw.index(marker)
            editor.set_raw_cursor_offset(at)
            editor.insertPlainText(added)
            raw = raw[:at] + added + raw[at:]
            check(raw)
        at = raw.index("c")
        editor.set_raw_cursor_offset(at)
        QTest.keyClick(editor, Qt.Key.Key_Backspace)
        deleted = raw[:at - 2] + raw[at:]
        check(deleted)
        view.undo_button.click()
        check(raw)
        view.redo_button.click()
        check(deleted)
        editor.set_raw_text("😀\r\nend")
        check("😀\r\nend")
    finally:
        view.close()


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


def test_writing_the_other_side_preserves_a_selection_being_composed(qapp) -> None:
    view = ManuscriptView(ApiClient(None))
    source = "甲\r\n乙😀\xa0遇到今汐。🌙"
    view._replace_document(dict(empty_workfile(), source=source, target="A", direction="en"))
    editor = view.source_edit
    try:
        assert editor.select_raw_span({"start": 3, "end": 5, "text": "乙😀"})
        QApplication.sendEvent(editor, QInputMethodEvent("piao", []))
        view._apply_edit({"target": "Another"}, edits=[("target", 0, 1, 7)])
        assert editor.textCursor().position() == 2
        assert editor.textCursor().block().layout().preeditAreaText() == "piao"
        for part, more in (("漂", "bo"), ("泊", "zhe"), ("者", "")):
            event = QInputMethodEvent(more, [])
            event.setCommitString(part)
            QApplication.sendEvent(editor, event)
        expected = "甲\r\n漂泊者\xa0遇到今汐。🌙"
        assert editor.raw_text() == view._payload["source"] == expected
        assert view._controller.edits.ownership.query("text", side="source") == expected
        view.undo_button.click()
        assert editor.raw_text() == source and view.target_edit.raw_text() == "Another"
        view.redo_button.click()
        assert editor.raw_text() == expected
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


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


def test_native_typing_backspace_and_format_changes_stay_exact(qapp) -> None:
    editor = LosslessEditor()
    editor.set_raw_text("第一段。\n\n第二段。")
    cur = editor.textCursor()
    cur.setPosition(3)
    editor.setTextCursor(cur)
    editor.keyPressEvent(QKeyEvent(QKeyEvent.Type.KeyPress, 0, Qt.KeyboardModifier.NoModifier, "新"))
    assert editor.raw_text() == editor.toPlainText() == "第一段新。\n\n第二段。"
    assert editor.last_edit == (3, 3, 1)
    QTest.keyClick(editor, Qt.Key.Key_Backspace)
    assert editor.raw_text() == editor.toPlainText() == "第一段。\n\n第二段。"
    assert editor.last_edit == (3, 4, 0)
    editor.insertPlainText("😀")
    assert editor.raw_text() == editor.toPlainText() == "第一段😀。\n\n第二段。"
    QTest.keyClick(editor, Qt.Key.Key_Backspace)
    assert editor.raw_text() == editor.toPlainText() == "第一段。\n\n第二段。"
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


def test_local_edits_keep_raw_whitespace_without_rereading_the_document(qapp, monkeypatch) -> None:
    editor = LosslessEditor()
    raw = "甲\r\n🙂乙\xa0🌙\r\n丙"
    editor.set_raw_text(raw)
    reads = []
    read = editor.toPlainText
    monkeypatch.setattr(editor, "toPlainText", lambda: reads.append(True) or read())
    editor.set_raw_cursor_offset(4)
    QTest.keyClick(editor, Qt.Key.Key_A)
    assert editor.raw_text() == raw[:4] + "a" + raw[4:]
    QTest.keyClick(editor, Qt.Key.Key_Backspace)
    assert editor.raw_text() == raw
    assert editor.select_raw_span({"start": 4, "end": 7, "text": "乙\xa0🌙"})
    assert editor.createMimeDataFromSelection().text() == "乙\xa0🌙"
    data = QMimeData()
    data.setText("🧪\r\n新")
    editor.insertFromMimeData(data)
    assert editor.raw_text() == "甲\r\n🙂🧪\r\n新\r\n丙"
    assert editor.last_edit == (4, 7, 4)
    assert editor.select_raw_span({"start": 7, "end": 11, "text": "新\r\n丙"})
    assert editor.selected_raw_text() == "新\r\n丙"
    assert reads == []
    assert read() == "甲\n🙂🧪\n新\n丙"


def test_reading_position_survives_a_batch_that_straddles_it(qapp) -> None:
    editor = LosslessEditor()
    raw = "甲\r\n🐉乙丙"
    editor.set_raw_text(raw)
    editor.bookmark = raw.index("乙"), raw.index("丙")
    editor.set_raw_cursor_offset(0)
    updated = "今州\r\n🐉乙南岸"
    editor.set_raw_text(updated, keep_view=True, changes=[(0, 1, 2), (5, 6, 2)])
    assert editor.bookmark == (updated.index("乙"), updated.index("南"))
    assert editor.raw_cursor_offset() != editor.bookmark[0]
    editor.set_raw_text("another document")
    assert editor.bookmark is None


def test_overlap_of_unchanged_edges_is_safe_when_the_raw_characters_agree(qapp) -> None:
    editor = LosslessEditor()
    editor.set_raw_text("f\xa0 🌙\r\nfl🌟里")
    editor.selectAll()
    editor.textCursor().insertText("fl🌟里")
    assert editor.raw_text() == editor.toPlainText() == "fl🌟里"


def test_mixed_line_ends_and_adjacent_astral_characters_keep_exact_selection(qapp):
    editor = LosslessEditor()
    for raw in ("壹\r\n🐉🐉今汐", "🐉甲\r\n乙🐉今汐", "今汐"):
        editor.set_raw_text(raw, keep_view=True)
        shown = raw.replace("\r\n", "\n")
        valid = {len(raw[:i].replace("\r\n", "\n").encode("utf-16-le")) // 2: i
                 for i in range(len(raw) + 1) if not i or raw[i-1:i+1] != "\r\n"}
        assert editor.toPlainText() == shown
        for pos in range(max(valid) + 2):
            assert editor._boundary_at(pos) == valid.get(pos)
        start = raw.index("今汐")
        assert editor.select_raw_span({"start": start, "end": start + 2, "text": "今汐"})
        assert editor.selected_raw_text() == editor.createMimeDataFromSelection().text() == "今汐"
        if "\r" in raw:
            split = raw.index("\n")
            assert not editor.select_raw_span({"start": split, "end": split + 1, "text": "\n"})


def test_set_raw_text_applies_newline_and_multi_splices_without_to_plain_text(qapp, monkeypatch) -> None:
    """Undo/redo splices containing plain LF or multiple sequential edits must apply
    directly to QTextDocument without falling back to whole-document toPlainText()."""
    editor = LosslessEditor()
    try:
        initial = "Alpha one.\n\nBeta two.\n\nGamma three."
        editor.set_raw_text(initial)
        plain_calls: list[int] = []
        orig_plain = editor.toPlainText

        def tracked_plain():
            plain_calls.append(1)
            return orig_plain()

        monkeypatch.setattr(editor, "toPlainText", tracked_plain)

        # Single splice with an ordinary newline.
        with_nl = "Alpha one.\nExtra line.\n\nBeta two.\n\nGamma three."
        editor.set_raw_text(with_nl, keep_view=True, splices=[(10, 10, "\nExtra line.")])
        assert editor.raw_text() == with_nl
        assert orig_plain() == with_nl
        assert plain_calls == []

        # Multiple sequential splices (e.g. multi-unit undo/redo).
        multi = "Alpha 1.\nExtra line.\n\nBeta 2.\n\nGamma three."
        after_first = with_nl[:6] + "1" + with_nl[9:]
        two_at = after_first.index("two")
        editor.set_raw_text(
            multi,
            keep_view=True,
            splices=[
                (6, 9, "1"),
                (two_at, two_at + 3, "2"),
            ],
        )
        assert editor.raw_text() == multi
        assert orig_plain() == multi
        assert plain_calls == []
    finally:
        editor.close()


def test_session_backed_editor_direct_utf16_emoji_undo_redo_and_fallback_transitions(qapp, monkeypatch) -> None:
    view = ManuscriptView(ApiClient(None))
    try:
        view._replace_document(dict(empty_workfile(), source="甲😀\n乙", target="A😀\nB", direction="en"))
        editor = view.target_edit
        assert editor._direct and editor._raw == "" and editor._points is None
        assert editor.position_of_raw_offset(2) == 3
        assert editor._boundary_at(2) is None
        assert editor.raw_offset_at_position(2) == 1

        # Typing and Emoji insert/backspace stay in direct mode with 0 _raw copies.
        editor.set_raw_cursor_offset(2)
        editor.insertPlainText("🐋")
        assert editor._direct and editor._raw == "" and editor._points is None
        QTest.keyClick(editor, Qt.Key.Key_X)
        assert editor._direct and editor.raw_length() == 6

        # Undo/redo via Rust utf16_splices uses 0 setPlainText and 0 read_text.
        set_plain_calls: list[int] = []
        read_text_calls: list[int] = []
        orig_set_plain = editor.setPlainText
        orig_read_text = type(view._controller.edits.ownership.session).read_text
        monkeypatch.setattr(editor, "setPlainText", lambda s: (set_plain_calls.append(1), orig_set_plain(s))[1])
        monkeypatch.setattr(
            type(view._controller.edits.ownership.session),
            "read_text",
            lambda self, side: (read_text_calls.append(1), orig_read_text(self, side))[1],
        )
        view.undo_button.click()
        view.redo_button.click()
        assert set_plain_calls == [] and read_text_calls == []
        assert editor._direct
        monkeypatch.undo()
        assert editor.raw_text() == view._payload["target"] == "A😀🐋x\nB"

        # Pasting CRLF + NBSP transitions seamlessly to lossless fallback.
        mime = QMimeData()
        mime.setText("\r\n\xa0end")
        editor.insertFromMimeData(mime)
        assert not editor._direct
        assert editor.raw_text() == view._payload["target"] == "A😀🐋x\r\n\xa0end\nB"

        # Clean IME commit on a clean document re-enters direct mode after preedit finishes.
        view._replace_document(dict(empty_workfile(), source="甲", target="乙", direction="en"))
        assert editor._direct
        QApplication.sendEvent(editor, QInputMethodEvent("piao", []))
        assert not editor._direct
        commit = QInputMethodEvent("", [])
        commit.setCommitString("漂")
        QApplication.sendEvent(editor, commit)
        assert editor._direct and editor._raw == "" and editor.raw_text() == "漂乙"

        # Active IME receiving NBSP via set_raw_text(..., from_session=True) must not re-enter direct mode on cancel.
        QApplication.sendEvent(editor, QInputMethodEvent("pre", []))
        assert editor._ime_active and not editor._direct
        view._apply_edit({"target": "a\xa0b"})
        assert editor._ime_active and not editor._direct
        QApplication.sendEvent(editor, QInputMethodEvent("", []))
        assert not editor._ime_active and not editor._direct
        editor.set_raw_cursor_offset(3)
        QTest.keyClick(editor, Qt.Key.Key_C)
        assert editor.raw_text() == view._payload["target"] == "a\xa0bc"

        # Active IME receiving direct-safe text via set_raw_text(..., from_session=True) stays _direct=False during IME.
        view._replace_document(dict(empty_workfile(), source="甲", target="乙", direction="en"))
        assert editor._direct
        QApplication.sendEvent(editor, QInputMethodEvent("pre", []))
        assert editor._ime_active and not editor._direct
        editor.set_raw_text("safe text", keep_view=True, from_session=True)
        assert editor._ime_active and not editor._direct
        QApplication.sendEvent(editor, QInputMethodEvent("", []))
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


def test_500k_keystroke_stays_under_16kib_with_zero_full_text_copy(qapp, monkeypatch) -> None:
    import tracemalloc

    view = ManuscriptView(ApiClient(None))
    big_src = ("今汐站在今州城头眺望远方。\n\n" * 35_000)[:500_000]
    big_tgt = ("Jinhsi stood atop Jinzhou wall looking out. 😀\n\n" * 11_000)[:500_000]
    try:
        view._replace_document(dict(empty_workfile(), source=big_src, target=big_tgt, direction="en"))
        read_calls: list[str] = []
        session_cls = type(view._controller.edits.ownership.session)
        orig_read_text = session_cls.read_text
        monkeypatch.setattr(session_cls, "read_text", lambda self, side: (read_calls.append(side), orig_read_text(self, side))[1])

        for editor in (view.target_edit, view.source_edit):
            editor.set_raw_cursor_offset(250_000)
            QTest.keyClick(editor, Qt.Key.Key_A)
            tracemalloc.start()
            try:
                tracemalloc.reset_peak()
                QTest.keyClick(editor, Qt.Key.Key_B)
                _cur, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            assert editor._direct and editor._raw == "" and editor._points is None
            assert peak <= 16 * 1024, f"{editor.side} single keystroke peak {peak} bytes > 16 KiB"
        assert read_calls == [], f"unexpected full-text read_text calls during 500k typing: {read_calls}"
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()
