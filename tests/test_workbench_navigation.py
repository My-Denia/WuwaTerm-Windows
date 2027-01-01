"""Keyboard navigation, scroll sync, caret following, the five review states
and the status bar of the manuscript workbench (offscreen Qt)."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QAction, QKeyEvent, QShortcut
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel

from wuwaterm_client import document_controller as dc, document_edits as de, manuscript, strings
from wuwaterm_client.api import ApiClient
from wuwaterm_client.config import ClientConfig
from wuwaterm_client.document.ownership import Document, ManuscriptSession
from wuwaterm_client.document.state import encode
from wuwaterm_client.manuscript import empty_workfile
from wuwaterm_client.recovery import load_recovery, save_recovery
from wuwaterm_client.ui import main_window as main_window_module, review_states
from wuwaterm_client.ui.main_window import PAGE_STATUS, PAGE_TERMS, PAGE_TRANSLATE, MainWindow
from wuwaterm_client.ui.manuscript_view import TRACK_SEGMENTS, TRACK_TERMS, ManuscriptView
from wuwaterm_client.ui.shortcut_sheet import SHORTCUTS, ShortcutSheet, registered_sequences

SOURCE_PARAGRAPHS = [f"第{n:02d}段" + "原文" * (520 if n % 2 else 800) for n in range(8)]
TARGET_PARAGRAPHS = [f"Paragraph {n:02d} " + "word " * (330 if n % 2 else 210) for n in range(8)]
SOURCE = "\n\n".join(SOURCE_PARAGRAPHS)
TARGET = "\n\n".join(TARGET_PARAGRAPHS)


def _open_view(
    tmp_path: Path,
    source: str = SOURCE,
    target: str = TARGET,
    *,
    doc: Document | None = None,
    recovery_path: Path | None = None,
    inspector_visible: bool | None = None,
) -> ManuscriptView:
    view = ManuscriptView(ApiClient(None), recovery_path=recovery_path)
    if inspector_visible is not None:
        view.set_inspector_visible(inspector_visible)
    value = {**empty_workfile(), "source": source, "target": target, "direction": "en"}
    if doc is not None:
        value["translation_state"] = encode(doc)
    path = tmp_path / f"nav-{abs(hash((source[:32], target[:32], doc is not None))) % 100000}.wuwaterm"
    manuscript.save_workfile(path, value)
    assert view.open_path(path)
    view.resize(1200, 760)
    view.show()
    QApplication.processEvents()
    return view


def _caret(editor) -> int:
    return editor.raw_offset_at_position(editor.textCursor().position())


def _term_report(source: str, target: str, verdicts: list[str]) -> dict:
    findings = []
    for n, verdict in enumerate(verdicts):
        marker, t_marker = f"第{n:02d}段", f"Paragraph {n:02d}"
        start, t_start = source.index(marker), target.index(t_marker)
        finding = {
            "id": f"f{n}", "rule_id": "term", "verdict": verdict,
            "source_span": {"start": start, "end": start + len(marker), "text": marker},
            "target_span": {"start": t_start, "end": t_start + len(t_marker), "text": t_marker},
            "candidates": [], "candidates_truncated": False,
        }
        if verdict == "not_evaluated":
            finding["reason"] = "ordinary_word"
        findings.append(finding)
    digest = hashlib.sha256(b"x").hexdigest()
    return {
        "request_id": "nav", "source_revision": digest, "target_revision": digest,
        "rule_version": "review-v2", "matcher_revision": "a" * 64,
        "dictionary": {"schema_version": "1", "source_commit": "b" * 40, "term_count": 1, "revision": "a" * 64},
        "coverage": {"evaluated": len(findings), "not_evaluated": 0, "rules": ["term"]},
        "findings": findings, "truncated": False,
    }


def _adjacent_report(source: str, target: str) -> dict:
    def finding(n: int, zh: str, en: str) -> dict:
        return {
            "id": f"adj{n}", "rule_id": "term", "verdict": "needs_review",
            "source_span": {"start": n, "end": n + 1, "text": source[n]},
            "target_span": {"start": n, "end": n + 1, "text": target[n]},
            "candidates": [{"zh": zh, "en": en, "category": "example", "sources": [],
                            "candidate_id": hashlib.sha256(en.encode()).hexdigest()}],
            "candidates_truncated": False,
        }

    digest = hashlib.sha256(b"adj").hexdigest()
    return {
        "request_id": "adj", "source_revision": digest, "target_revision": digest,
        "rule_version": "review-v2", "matcher_revision": "a" * 64,
        "dictionary": {"schema_version": "1", "source_commit": "b" * 40, "term_count": 2, "revision": "a" * 64},
        "coverage": {"evaluated": 2, "not_evaluated": 0, "rules": ["term"]},
        "findings": [finding(0, "甲", "Alpha"), finding(1, "乙", "Beta")], "truncated": False,
    }


# -- scroll sync & navigation -----------------------------------------------


def test_scroll_sync_reordered_anchors_disable_and_undo_restore(qapp, tmp_path) -> None:
    def locate(side: str, paragraph: str) -> dict[str, int]:
        start = side.index(paragraph)
        return {"start": start, "end": start + len(paragraph.rstrip())}

    def pair(i: int, j: int) -> dict:
        return {"source": locate(SOURCE, SOURCE_PARAGRAPHS[i]), "target": locate(TARGET, TARGET_PARAGRAPHS[j])}

    doc = Document.reopen(SOURCE, TARGET).change("align", action="align", pairs=[pair(2, 5), pair(5, 2)])
    view = _open_view(tmp_path, doc=doc, inspector_visible=False)
    try:
        view.source_edit.scroll_to_raw_offset(SOURCE.index(SOURCE_PARAGRAPHS[2]))
        QApplication.processEvents()
        assert view.target_edit.raw_offset_at_top() == TARGET.index(TARGET_PARAGRAPHS[5])
        view.target_edit.scroll_to_raw_offset(TARGET.index(TARGET_PARAGRAPHS[2]))
        QApplication.processEvents()
        assert view.source_edit.raw_offset_at_top() == SOURCE.index(SOURCE_PARAGRAPHS[5])
        view.target_edit.setFocus()
        view.target_edit.set_raw_cursor_offset(0)
        for key, index in ((Qt.Key.Key_Down, 2), (Qt.Key.Key_Down, 5), (Qt.Key.Key_Up, 2)):
            QTest.keyClick(view.target_edit, key, Qt.KeyboardModifier.AltModifier)
            assert _caret(view.target_edit) == TARGET.index(TARGET_PARAGRAPHS[index])
    finally:
        view.close()

    # Standard document scroll sync, disable toggle, and undo scroll restoration.
    v2 = _open_view(tmp_path)
    try:
        v2.resize(v2.width(), 480)
        qapp.processEvents()
        assert v2.scroll_sync.is_enabled()
        v2.source_edit.scroll_to_raw_offset(SOURCE.index(SOURCE_PARAGRAPHS[6]))
        QApplication.processEvents()
        assert v2.target_edit.raw_offset_at_top() == TARGET.index(TARGET_PARAGRAPHS[6])
        v2.target_edit.scroll_to_raw_offset(TARGET.index(TARGET_PARAGRAPHS[3]))
        QApplication.processEvents()
        assert v2.source_edit.raw_offset_at_top() == SOURCE.index(SOURCE_PARAGRAPHS[3])

        v2.scroll_sync.set_enabled(False)
        before = v2.target_edit.verticalScrollBar().value()
        v2.source_edit.scroll_to_raw_offset(SOURCE.index(SOURCE_PARAGRAPHS[2]))
        QApplication.processEvents()
        assert v2.target_edit.verticalScrollBar().value() == before
        v2.scroll_sync.set_enabled(True)

        with v2.scroll_sync.suspended():
            v2.source_edit.verticalScrollBar().setValue(3)
            v2.target_edit.verticalScrollBar().setValue(17)
        recorded = (v2.source_edit.verticalScrollBar().value(), v2.target_edit.verticalScrollBar().value())
        cursor = v2.target_edit.cursorForPosition(v2.target_edit.viewport().rect().center())
        cursor.insertText("x")
        v2.source_edit.verticalScrollBar().setValue(v2.source_edit.verticalScrollBar().maximum())
        QApplication.processEvents()
        v2.undo_button.click()
        QApplication.processEvents()
        assert v2.target_edit.raw_text() == TARGET
        assert (v2.source_edit.verticalScrollBar().value(), v2.target_edit.verticalScrollBar().value()) == recorded
    finally:
        v2.close()


def test_browsing_leaves_no_checks_and_saved_bookmark_moves_with_text(qapp, tmp_path) -> None:
    path = tmp_path / "read.json"
    draft = tmp_path / "draft.json"
    manuscript.save_workfile(path, {**empty_workfile(), "source": SOURCE, "target": TARGET, "direction": "en"})
    view = ManuscriptView(ApiClient(None), recovery_path=draft)
    other = ManuscriptView(ApiClient(None))
    try:
        view.resize(1200, 760)
        view.show()
        assert view.open_path(path)
        original = path.read_bytes()
        view.segments_track_button.click()
        assert view.segments_page.segment_list.count() == 8 and not view.document_dirty
        assert view.save_document() and path.read_bytes() == original

        view.segments_page.segment_list.setCurrentRow(3)
        view.set_inspector_visible(False)
        for editor, lead in ((view.source_edit, "🐉" * 1200), (view.target_edit, "intro " * 200)):
            editor.set_raw_cursor_offset(0)
            editor.insertPlainText(lead + "\n\n")
            qapp.processEvents()
        view.set_inspector_visible(True)
        assert view.segments_page.segment_list.currentRow() == 4
        assert view.save_document()
        saved_doc = manuscript.load_workfile(path)
        (row,) = saved_doc["segments"]
        assert row["status"] == "pending"
        assert saved_doc["source"][row["source_start"]:row["source_end"]] == SOURCE_PARAGRAPHS[3]

        other.set_inspector_visible(False)
        assert other.open_path(path) and other.bookmarked_segment() == 4
        other.target_edit.set_raw_cursor_offset(len(other.target_edit.raw_text()))
        other.target_edit.insertPlainText("!")
        other.segments_track_button.click()
        assert other.segments_page.segment_list.count() == 9 and other.segments_page.segment_list.currentRow() == 4
    finally:
        for w in (view, other):
            w.cancel_background_work(clear_recovery_draft=True)
            w.close()


def test_keyboard_shortcuts_alt_arrows_altgr_and_track_switching(qapp, tmp_path) -> None:
    view = _open_view(tmp_path)
    try:
        # Alt+Up/Down jump segments in focused editor without dirtying; Alt+Left/Right switch focus.
        view.target_edit.setFocus()
        QApplication.processEvents()
        view.target_edit.set_raw_cursor_offset(TARGET.index(TARGET_PARAGRAPHS[2]) + 3)
        QTest.keyClick(view.target_edit, Qt.Key.Key_Down, Qt.KeyboardModifier.AltModifier)
        assert _caret(view.target_edit) == TARGET.index(TARGET_PARAGRAPHS[3])
        QTest.keyClick(view.target_edit, Qt.Key.Key_Up, Qt.KeyboardModifier.AltModifier)
        assert _caret(view.target_edit) == TARGET.index(TARGET_PARAGRAPHS[2])
        QTest.keyClick(view.target_edit, Qt.Key.Key_Up, Qt.KeyboardModifier.AltModifier)
        assert _caret(view.target_edit) == TARGET.index(TARGET_PARAGRAPHS[1])
        assert QApplication.focusWidget() is view.target_edit and not view.document_dirty
        view.target_edit.set_raw_cursor_offset(TARGET.index(TARGET_PARAGRAPHS[7]))
        QTest.keyClick(view.target_edit, Qt.Key.Key_Down, Qt.KeyboardModifier.AltModifier)
        assert view.status_label.text() == strings.MANUSCRIPT_SEGMENT_LAST

        view.source_edit.setFocus()
        QApplication.processEvents()
        QTest.keyClick(view.source_edit, Qt.Key.Key_Right, Qt.KeyboardModifier.AltModifier)
        assert QApplication.focusWidget() is view.target_edit
        QTest.keyClick(view.target_edit, Qt.Key.Key_Left, Qt.KeyboardModifier.AltModifier)
        assert QApplication.focusWidget() is view.source_edit

        # Ctrl+Alt+1/2/3 track switching leaves absent semantic track closed.
        both = Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier
        QTest.keyClick(view.source_edit, Qt.Key.Key_3, both)
        assert view.track_group.checkedId() == TRACK_SEGMENTS and view.segments_page.segment_list.isVisible()
        assert view.semantic_track_button.isHidden()
        QTest.keyClick(view.source_edit, Qt.Key.Key_2, both)
        assert view.track_group.checkedId() == TRACK_SEGMENTS
        assert view.status_label.text() == strings.MANUSCRIPT_SEMANTIC_TRACK_UNAVAILABLE
        QTest.keyClick(view.source_edit, Qt.Key.Key_1, both)
        assert view.track_group.checkedId() == TRACK_TERMS and view.source_edit.raw_text() == SOURCE

        # AltGr printable character goes to editor, non-text/digit stays shortcut.
        typed = QKeyEvent(QEvent.Type.ShortcutOverride, Qt.Key.Key_2, both, "²")
        assert view.source_edit.event(typed) and typed.isAccepted()
        for ch in ("", "2"):
            ev = QKeyEvent(QEvent.Type.ShortcutOverride, Qt.Key.Key_2, both, ch)
            ev.ignore()
            view.source_edit.event(ev)
            assert not ev.isAccepted()
        for field in (view.terms_page.replacement_edit, view.semantic_page.adjust_edit):
            hash_key = QKeyEvent(QEvent.Type.ShortcutOverride, Qt.Key.Key_3, both, "#")
            hash_key.ignore()
            QApplication.sendEvent(field, hash_key)
            assert hash_key.isAccepted()
    finally:
        view.close()


def test_f7_navigation_inspector_tabs_and_closed_inspector_lazy_render(qapp, tmp_path, monkeypatch) -> None:
    view = _open_view(tmp_path)
    try:
        verdicts = ["verified_constraint", "confirmed_conflict", "not_evaluated", "needs_review", "verified_constraint"]
        view._show_term_report(_term_report(SOURCE, TARGET, verdicts))
        view.terms_page.term_filter_combo.setCurrentIndex(view.terms_page.term_filter_combo.findData("all"))
        view.terms_page.term_view_combo.setCurrentIndex(view.terms_page.term_view_combo.findData("order"))
        view.terms_page.findings.setCurrentRow(0)
        view.source_edit.setFocus()
        QApplication.processEvents()
        scroll = view.inspector_scroll
        scroll.verticalScrollBar().setValue(scroll.verticalScrollBar().maximum())

        QTest.keyClick(view.source_edit, Qt.Key.Key_F7)
        assert (view.terms_page.findings.currentRow(), view.current_finding_index()) == (1, 1)
        assert scroll.viewport().rect().intersects(view.terms_page.findings.rect().translated(
            view.terms_page.findings.mapTo(scroll.viewport(), view.terms_page.findings.rect().topLeft())))
        QTest.keyClick(view.source_edit, Qt.Key.Key_F7)
        assert (view.terms_page.findings.currentRow(), view.current_finding_index()) == (3, 3)
        QTest.keyClick(view.source_edit, Qt.Key.Key_F7)
        assert (view.terms_page.findings.currentRow(), view.current_finding_index()) == (1, 1)
        QTest.keyClick(view.source_edit, Qt.Key.Key_F7, Qt.KeyboardModifier.ShiftModifier)
        assert (view.terms_page.findings.currentRow(), view.current_finding_index()) == (3, 3)
        assert view.track_group.checkedId() == TRACK_TERMS
        assert view.status_label.text().startswith(strings.MANUSCRIPT_TERM_PROBLEM_AT.format(current=2, count=2))

        view.terms_page.term_filter_combo.setCurrentIndex(view.terms_page.term_filter_combo.findData("unhandled"))
        QApplication.processEvents()
        assert (view.terms_page.findings.count(), view.current_finding_index(), view.terms_page.findings.currentRow()) == (3, 3, 2)
        QTest.keyClick(view.source_edit, Qt.Key.Key_F7)
        assert (view.current_finding_index(), view.terms_page.findings.currentRow()) == (1, 0)
        QTest.keyClick(view.source_edit, Qt.Key.Key_F7)
        assert (view.current_finding_index(), view.terms_page.findings.currentRow()) == (3, 2)

        # Closed inspector skips rendering until F7 or explicit open.
        listing = view.terms_page.findings
        built: list[int] = []
        apply = listing.apply_rows
        monkeypatch.setattr(listing, "apply_rows", lambda rows: (built.append(len(rows)), apply(rows))[1])
        view.set_inspector_visible(False)
        view._show_term_report(_term_report(SOURCE, TARGET, ["needs_review"]))
        report = _term_report(SOURCE, TARGET, ["verified_constraint", "confirmed_conflict"])
        view._show_term_report(report)
        assert not built and not listing.source_model.rowCount()
        QTest.keyClick(view.source_edit, Qt.Key.Key_F7)
        assert not view.inspector.isHidden() and built == [2] and view.current_finding_index() == 1
        view.set_inspector_visible(False)
        view._show_term_report(report)
        assert not listing.source_model.rowCount()
        view.set_inspector_visible(True)
        view.set_inspector_visible(True)
        assert built == [2, 2] and view.current_finding_index() == 1
    finally:
        view.close()

    # Inspector tabs follow explicit actions and first review result.
    v_tabs = _open_view(tmp_path, "第00段", "Paragraph 00", inspector_visible=False)
    try:
        tabs = v_tabs.inspector
        assert tabs.isHidden() and [tabs.tabText(i) for i in range(tabs.count())] == ["审校", "参考", "记忆"]
        v_tabs.source_edit.selectAll()
        assert v_tabs.lookup_selection_in_terms()
        assert v_tabs.my_terms.isVisible() and not v_tabs.tm_panel.isVisible()
        tabs.setCurrentIndex(2)
        assert v_tabs.tm_panel.isVisible() and not v_tabs.my_terms.isVisible()
        v_tabs.inspector_button.click()
        v_tabs.set_inspector_visible(True)
        v_tabs._show_term_report(_term_report("第00段", "Paragraph 00", ["needs_review"]))
        v_tabs.terms_track_button.click()
        assert v_tabs.terms_page.findings.isVisible()
        tabs.setCurrentIndex(1)
        v_tabs.source_edit.setFocus()
        QTest.keyClick(v_tabs.source_edit, Qt.Key.Key_F7)
        assert v_tabs.terms_page.findings.isVisible() and v_tabs.terms_page.findings.currentRow() == 0
    finally:
        v_tabs.close()


# -- caret following & five review states -----------------------------------


def test_caret_following_typing_updates_single_segment_and_adjacent_findings(qapp, tmp_path, monkeypatch) -> None:
    view = _open_view(tmp_path)
    try:
        view.segments_track_button.click()
        editor = view.target_edit
        editor.setFocus()
        editor.set_raw_cursor_offset(TARGET.index(TARGET_PARAGRAPHS[3]) + 5)
        QTest.qWait(400)
        assert view.segments_page.segment_list.currentRow() == 3
        assert QApplication.focusWidget() is editor and view.bookmarked_segment() is None and not view.document_dirty

        model = view.segments_page.segment_list.model()
        resets, changed, selections = [], [], []
        model.modelReset.connect(lambda: resets.append(True))
        model.dataChanged.connect(lambda first, last: changed.append((first.row(), last.row())))
        view.segments_page.segment_list.selectionModel().currentChanged.connect(lambda *_: selections.append(True))
        for key in "abc":
            previous = model.index(3, 0).data()
            QTest.keyClick(editor, key)
            QTest.qWait(350)
            assert not resets and not selections and model.index(3, 0).data() != previous
            assert view.bookmarked_segment() is None
        assert changed == [(3, 3)] * 3

        # Resting caret inside a finding selects it without selecting text.
        view._show_term_report(_term_report(SOURCE, view.target_edit.raw_text(), ["confirmed_conflict", "needs_review", "needs_review"]))
        view.terms_track_button.click()
        view.terms_page.findings.setCurrentRow(0)
        view.source_edit.setFocus()
        QApplication.processEvents()
        view.source_edit.set_raw_cursor_offset(SOURCE.index("第02段") + 1)
        pos = view.source_edit.textCursor().position()
        QTest.qWait(400)
        assert view.terms_page.findings.currentRow() == 2
        assert view.source_edit.textCursor().position() == pos and not view.source_edit.textCursor().hasSelection()
        assert QApplication.focusWidget() is view.source_edit
    finally:
        view.close()

    # Adjacent touching findings keep chosen B and switch replacement when moving A -> B.
    v_adj = _open_view(tmp_path, "甲乙 rest of the source", "甲乙 rest of the target", inspector_visible=True)
    try:
        v_adj._show_term_report(_adjacent_report(v_adj.source_edit.raw_text(), v_adj.target_edit.raw_text()))
        v_adj.terms_track_button.click()
        v_adj.terms_page.findings.setCurrentRow(1)
        assert v_adj.terms_page.replacement_edit.text() == "Beta"
        QTest.qWait(400)
        assert v_adj.terms_page.findings.currentRow() == 1 and v_adj.terms_page.replacement_edit.text() == "Beta"

        v_adj.terms_page.findings.setCurrentRow(0)
        assert v_adj.terms_page.replacement_edit.text() == "Alpha"
        v_adj.source_edit.setFocus()
        v_adj.source_edit.set_raw_cursor_offset(1)
        QTest.qWait(400)
        assert v_adj.terms_page.findings.currentRow() == 1 and v_adj.terms_page.replacement_edit.text() == "Beta"
        assert _caret(v_adj.source_edit) == 1
    finally:
        v_adj.close()


def test_five_review_states_and_saved_result_is_never_verified(qapp, tmp_path) -> None:
    assert review_states.for_verdict("verified_constraint") == review_states.VERIFIED
    assert review_states.for_verdict("verified_constraint", saved=True) == review_states.STALE
    assert review_states.for_verdict("confirmed_conflict") == review_states.CONFLICT
    assert review_states.for_verdict("needs_review") == review_states.NEEDS_CHECK
    assert review_states.for_verdict("not_evaluated") == review_states.UNEVALUATED
    assert review_states.for_segment("reviewed") == review_states.VERIFIED
    assert review_states.for_segment("stale") == review_states.STALE
    assert review_states.for_segment("untranslated") == review_states.UNEVALUATED
    assert review_states.for_segment("needs_manual_split") == review_states.NEEDS_CHECK
    assert review_states.for_issue("pending") == review_states.NEEDS_CHECK
    assert review_states.for_issue("accepted") == review_states.VERIFIED
    assert review_states.for_issue("needs_reconfirm") == review_states.STALE
    assert set(review_states.LABELS) == set(review_states.STATES)

    view = _open_view(tmp_path)
    try:
        view.segments_track_button.click()
        assert view.segments_page.segment_list.count() == 8
        assert all(view.segments_page.segment_list.model().index(i, 0).data(review_states.STATE_ROLE) in review_states.STATES
                   for i in range(view.segments_page.segment_list.count()))
        report = _term_report(SOURCE, TARGET, ["verified_constraint", "confirmed_conflict"])
        view._show_term_report(report, state="saved")
        assert not view.terms_page.findings.source_model.rowCount()
        view.terms_track_button.click()
        assert [view.terms_page.findings.model().index(i, 0).data(review_states.STATE_ROLE) for i in range(2)] == [
            review_states.STALE, review_states.STALE,
        ]
        assert not view.terms_page.findings.model().index(0, 0).data(Qt.ItemDataRole.DecorationRole).isNull()
        assert view.terms_page.findings.model().index(0, 0).data(Qt.ItemDataRole.ToolTipRole).startswith(strings.REVIEW_STATE_STALE)
        view.terms_page.findings.setCurrentRow(0)
        assert view.terms_page.finding_verdict.property("reviewState") == review_states.STALE
        view._show_term_report(report)
        view.terms_page.term_filter_combo.setCurrentIndex(view.terms_page.term_filter_combo.findData("all"))
        assert [view.terms_page.findings.model().index(i, 0).data(review_states.STATE_ROLE) for i in range(2)] == [
            review_states.CONFLICT, review_states.VERIFIED,
        ]
        view.terms_page.term_view_combo.setCurrentIndex(view.terms_page.term_view_combo.findData("order"))
        assert [view.terms_page.findings.model().index(i, 0).data(review_states.STATE_ROLE) for i in range(2)] == [
            review_states.VERIFIED, review_states.CONFLICT,
        ]
    finally:
        view.close()


# -- status bar, shortcuts, copy, recovery & lazy jump ----------------------


def test_copy_shortcut_status_bar_elide_and_shortcut_sheet(qapp, tmp_path, monkeypatch) -> None:
    window = MainWindow(ClientConfig())
    monkeypatch.setattr(window.manuscript_view, "confirm_discard", lambda: True)
    try:
        path = tmp_path / "bar.wuwaterm"
        manuscript.save_workfile(path, {**empty_workfile(), "source": "甲 乙\n\n丙", "target": "One two\n\nThree", "direction": "en"})
        assert window.manuscript_view.open_path(path)
        window.show()
        window.activateWindow()
        qapp.processEvents()

        # Copy shortcut only copies when on Translate page.
        modifiers = Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier
        qapp.clipboard().setText("untouched")
        for key, page in ((Qt.Key.Key_2, PAGE_TERMS), (Qt.Key.Key_3, PAGE_STATUS), (Qt.Key.Key_1, PAGE_TRANSLATE)):
            QTest.keyClick(window, key, Qt.KeyboardModifier.ControlModifier)
            assert window.stack.currentIndex() == page
            QTest.keyClick(window, Qt.Key.Key_C, modifiers)
            assert qapp.clipboard().text() == ("One two\n\nThree" if page == PAGE_TRANSLATE else "untouched")

        # Status bar counts, mode switch, scroll sync toggle, and shortcut sheet.
        assert strings.STATUS_BAR_CHARS.format(source="3", target="11") in window.document_stats_label.full_text()
        assert window.mode_switch_button.text() == strings.WORKBENCH_MODE_DIRECT
        assert window.dictionary_label.full_text() == strings.STATUS_BAR_LOCAL_DICT_UNREADY
        assert window.switch_mode("remote") is True
        assert window.mode_switch_button.text() == strings.WORKBENCH_MODE_REMOTE
        assert window.dictionary_label.full_text() == strings.STATUS_BAR_DICTIONARY_UNKNOWN
        assert window.scroll_sync_button.text() == strings.STATUS_BAR_SCROLL_SYNC_ON
        window.scroll_sync_button.click()
        assert not window.manuscript_view.scroll_sync.is_enabled()
        assert window.scroll_sync_button.text() == strings.STATUS_BAR_SCROLL_SYNC_OFF

        # Narrow notice elides painted text while preserving tooltip/accessibleName.
        notice = window.manuscript_view.status_label
        message = "稿件保存失败，请检查目标目录。" * 8
        notice.setFixedWidth(150)
        notice.setText(message)
        qapp.processEvents()
        assert QLabel.text(notice).endswith("…") and notice.toolTip() == notice.accessibleName() == message
        notice.setFixedWidth(notice.fontMetrics().horizontalAdvance(message) + 10)
        qapp.processEvents()
        assert QLabel.text(notice) == message

        # Shortcut sheet lists exactly every registered shortcut and scrolls.
        window.shortcuts_action.trigger()
        sheet = window.findChild(ShortcutSheet)
        assert sheet is not None and sheet.isVisible() and sheet.table.rowCount() == len(SHORTCUTS)
        sheet.resize(640, 300)
        qapp.processEvents()
        assert sheet.table.hasFocus() and sheet.table.verticalScrollBar().maximum() > 0
        QTest.keyClick(sheet.table, Qt.Key.Key_End, Qt.KeyboardModifier.ControlModifier)
        assert sheet.table.verticalScrollBar().value() == sheet.table.verticalScrollBar().maximum()

        bound = {s.key().toString() for s in window.findChildren(QShortcut)}
        bound |= {a.shortcut().toString() for a in window.findChildren(QAction) if not a.shortcut().isEmpty()}
        assert bound == registered_sequences()
        assert all(keys and zh and en and en.isascii() for keys, _seq, zh, en in SHORTCUTS)

        window.show_page(main_window_module.PAGE_TERMS)
        assert window.document_stats_label.isHidden() and window.scroll_sync_button.isHidden()
    finally:
        window.close()


def test_recovery_drops_retired_invalidations_and_typing_run_undo_steps(tmp_path) -> None:
    payload = {**empty_workfile(), "source": "Alpha  Gamma", "target": "甲 乙 丙", "direction": "en"}
    path = tmp_path / "draft.json"
    save_recovery(path, payload)
    envelope = json.loads(path.read_text(encoding="utf-8"))
    envelope["alignment_invalidations"] = [{"reason": "source_emptied", "original_index": 1}]
    path.write_text(json.dumps(envelope), encoding="utf-8")
    state = load_recovery(path)
    assert state.payload == json.loads(envelope["workfile_json"])
    save_recovery(path, state.payload)
    assert "alignment_invalidations" not in json.loads(path.read_text(encoding="utf-8"))

    class _Host:
        def editor_state(self) -> dict:
            return {}

        def __getattr__(self, _name):
            return lambda *args, **kwargs: None

    now = [0.0]
    controller = dc.DocumentRunController(object(), _Host(), clock=lambda: now[0])
    controller.edits.open_document({**empty_workfile(), "source": "ab", "target": "", "direction": "en"})

    def type_at(ms: float, text: str) -> None:
        now[0] = ms
        controller.edits.edit_text("source", text)

    type_at(0, "abc")
    type_at(100, "abcd")
    assert len(controller.edits.history.undo) == 1
    type_at(200, "abcd\n")
    assert len(controller.edits.history.undo) == 2
    type_at(300, "abcd\ne")
    assert len(controller.edits.history.undo) == 3
    controller.edits.apply_edit({**controller.edits.draft_snapshot(), "target": "译"})
    type_at(400, "abcd\nef")
    assert len(controller.edits.history.undo) == 5
    controller.undo()
    assert controller.edits.payload["source"] == "abcd\ne" and controller.edits.payload["target"] == "译"
    assert de.HISTORY_LIMIT == 50


def test_first_jump_uses_units_without_opening_review_windows(qapp, tmp_path, monkeypatch) -> None:
    source = "\r\n".join(["甲🌙" * 21] * 3200)
    view = _open_view(tmp_path, source, "", inspector_visible=False)
    try:
        view.source_edit.setFocus()
        qapp.processEvents()
        monkeypatch.setattr(ManuscriptSession, "review_slice", lambda *_a: pytest.fail("ordinary navigation opened review table"))
        QTest.keyClick(view.source_edit, Qt.Key.Key_Down, Qt.KeyboardModifier.AltModifier)
        assert _caret(view.source_edit) == 44
        view.source_edit.set_raw_cursor_offset(46)
        QTest.keyClick(view.source_edit, Qt.Key.Key_Up, Qt.KeyboardModifier.AltModifier)
        assert _caret(view.source_edit) == 44
        for _ in range(2):
            QTest.keyClick(view.source_edit, Qt.Key.Key_Up, Qt.KeyboardModifier.AltModifier)
        assert _caret(view.source_edit) == 0 and view.status_label.text() == strings.MANUSCRIPT_SEGMENT_FIRST
        view.source_edit.set_raw_cursor_offset(len(source))
        QTest.keyClick(view.source_edit, Qt.Key.Key_Down, Qt.KeyboardModifier.AltModifier)
        assert _caret(view.source_edit) == len(source) and view.status_label.text() == strings.MANUSCRIPT_SEGMENT_LAST
    finally:
        view.close()
