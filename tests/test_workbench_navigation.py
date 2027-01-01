"""Keyboard navigation, scroll sync, caret following, the five review states
and the status bar of the manuscript workbench (offscreen Qt).

What these cannot show: a real input method's candidate window and a drag
between monitors with different scaling. Those stay owner checks on Windows.
"""
from __future__ import annotations

import copy
import hashlib
import json

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from wuwaterm_client import document_edits as de
from wuwaterm_client import strings
from wuwaterm_client.api import ApiClient
from wuwaterm_client.manuscript import empty_workfile
from wuwaterm_client.recovery import load_recovery, save_recovery
from wuwaterm_client.ui import review_states
from wuwaterm_client.ui.manuscript_view import TRACK_SEGMENTS, TRACK_TERMS, ManuscriptView
from wuwaterm_client.document.ownership import Document
from wuwaterm_client.ui.shortcut_sheet import SHORTCUTS, registered_sequences


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


# Eight paragraphs of very different lengths on the two sides, so a ratio of
# the scroll bars lands in the wrong paragraph and only the anchors land right.
# Each is one segment: no sentence ends inside it, and every paragraph is long
# enough that segmentation-v1 never merges two neighbours.
SOURCE_PARAGRAPHS = [f"第{n:02d}段" + "原文" * (520 if n % 2 else 800) for n in range(8)]
TARGET_PARAGRAPHS = [f"Paragraph {n:02d} " + "word " * (330 if n % 2 else 210) for n in range(8)]
SOURCE = "\n\n".join(SOURCE_PARAGRAPHS)
TARGET = "\n\n".join(TARGET_PARAGRAPHS)


def _view(source: str = SOURCE, target: str = TARGET, *, alignments=None) -> ManuscriptView:
    view = ManuscriptView(ApiClient(None))
    value = empty_workfile()
    value.update(source=source, target=target, direction="en", alignments=alignments)
    view._replace_document(value)
    # As if opened from a file (a long one already holds its segment records):
    # nothing unsaved, so any edit would show.
    view._controller.edits.records(view._term_basis)
    view._controller.edits.mark_saved()
    view._update_controls()
    view.resize(1200, 760)
    view.show()
    QApplication.processEvents()
    return view


def _caret(editor) -> int:
    return editor.raw_offset_at_position(editor.textCursor().position())


# -- scroll sync ----------------------------------------------------------------

def test_reading_follows_the_selected_occurrence_across_a_reorder_without_a_review_pass(qapp) -> None:
    def locate(side, paragraph):
        start = side.index(paragraph)
        return {"start": start, "end": start + len(paragraph.rstrip())}

    def pair(i, j):
        return {"source": locate(SOURCE, SOURCE_PARAGRAPHS[i]), "target": locate(TARGET, TARGET_PARAGRAPHS[j])}

    view = ManuscriptView(ApiClient(None))
    doc = Document.reopen(SOURCE, TARGET).change("align", action="align", pairs=[pair(2, 5), pair(5, 2)])
    try:
        view.set_inspector_visible(False)
        view._replace_document(dict(empty_workfile(), source=SOURCE, target=TARGET, direction="en"), read=doc)
        view.resize(1200, 760)
        view.show()
        QApplication.processEvents()
        view.source_edit.scroll_to_raw_offset(SOURCE.index(SOURCE_PARAGRAPHS[2]))
        QApplication.processEvents()
        assert view.target_edit.raw_offset_at_top() == TARGET.index(TARGET_PARAGRAPHS[5])
        view.target_edit.scroll_to_raw_offset(TARGET.index(TARGET_PARAGRAPHS[2]))
        QApplication.processEvents()
        assert view.source_edit.raw_offset_at_top() == SOURCE.index(SOURCE_PARAGRAPHS[5])
        view.target_edit.setFocus()
        view.target_edit.set_raw_cursor_offset(0)
        for step, index in ((1, 2), (1, 5), (-1, 2)):
            view._jump_segment(step)
            assert _caret(view.target_edit) == TARGET.index(TARGET_PARAGRAPHS[index])
        assert view._controller.edits.cached_pairs() is None
        assert not view._payload.get("segments")
    finally:
        view.close()


def test_browsing_leaves_no_checks_and_the_saved_place_moves_with_the_text(qapp, tmp_path) -> None:
    path = tmp_path / "read.json"
    draft = tmp_path / "draft.json"
    view = ManuscriptView(ApiClient(None), recovery_path=draft)
    other = ManuscriptView(ApiClient(None))
    try:
        view.resize(1200, 760)
        view.show()
        view._replace_document(dict(empty_workfile(), source=SOURCE, target=TARGET, direction="en"))
        view._path = path
        assert view.save_document()
        original = path.read_bytes()
        view._show_track(TRACK_SEGMENTS)
        assert view.segments_page.segment_list.count() == 8
        assert not view.document_dirty and not view._payload.get("segments")
        assert view.save_document() and path.read_bytes() == original

        view.segments_page.segment_list.setCurrentRow(3)
        view.set_inspector_visible(False)
        for editor, lead in ((view.source_edit, "🐉" * 1200), (view.target_edit, "intro " * 200)):
            editor.set_raw_cursor_offset(0)
            editor.insertPlainText(lead + "\n\n")
            view._refresh_derived()
            assert not view._payload.get("segments")
            assert view._controller.edits.cached_pairs() is None
        view.set_inspector_visible(True)
        assert view.segments_page.segment_list.currentRow() == 4
        assert view._save_recovery_snapshot() and view._drafts.wait()
        saved = load_recovery(draft).payload
        row, = saved["segments"]
        assert saved["source"][row["source_start"]:row["source_end"]] == SOURCE_PARAGRAPHS[3]
        assert view.save_document() and not view._payload.get("segments")

        other.set_inspector_visible(False)
        assert other.open_path(path)
        assert other.bookmarked_segment() == 4
        other.target_edit.set_raw_cursor_offset(len(other.target_edit.raw_text()))
        other.target_edit.insertPlainText("!")
        other._refresh_derived()
        assert other._controller.edits.cached_pairs() is None
        assert not other._payload.get("segments")
        other._show_track(TRACK_SEGMENTS)
        assert other.segments_page.segment_list.count() == 9
        assert other.segments_page.segment_list.currentRow() == 4
    finally:
        for window in (view, other):
            window.cancel_background_work(clear_recovery_draft=True)
            window.close()


def test_scrolling_one_editor_brings_the_same_segment_to_the_top_of_the_other(qapp) -> None:
    view = _view()
    try:
        # With the inspector closed, fewer wrapped lines follow paragraph seven.
        # Leave enough text below it for Qt to put it at the top in both panes.
        view.resize(view.width(), 480)
        qapp.processEvents()
        pairs = view._controller.edits.current_pairs()
        assert len(pairs) == 8 and all(pair.status == "ready" for pair in pairs)
        assert view.scroll_sync.is_enabled(), "on by default"
        pair = pairs[6]
        view.source_edit.scroll_to_raw_offset(pair.source.start)
        QApplication.processEvents()
        assert view.target_edit.raw_offset_at_top() == pair.target.start
        # And back the other way.
        pair = pairs[3]
        view.target_edit.scroll_to_raw_offset(pair.target.start)
        QApplication.processEvents()
        assert view.source_edit.raw_offset_at_top() == pair.source.start

        view.scroll_sync.set_enabled(False)
        before = view.target_edit.verticalScrollBar().value()
        view.source_edit.scroll_to_raw_offset(pairs[2].source.start)
        QApplication.processEvents()
        assert view.target_edit.verticalScrollBar().value() == before, "switched off, the target stays"
    finally:
        view.close()


def test_an_undo_restores_both_editors_scroll_positions_without_the_sync_moving_them(qapp) -> None:
    view = _view()
    try:
        view._controller.edits.current_pairs()
        with view.scroll_sync.suspended():
            view.source_edit.verticalScrollBar().setValue(3)
            view.target_edit.verticalScrollBar().setValue(17)
        recorded = (view.source_edit.verticalScrollBar().value(), view.target_edit.verticalScrollBar().value())
        cursor = view.target_edit.cursorForPosition(view.target_edit.viewport().rect().center())
        cursor.insertText("x")
        # Somewhere else entirely, synced.
        view.source_edit.verticalScrollBar().setValue(view.source_edit.verticalScrollBar().maximum())
        QApplication.processEvents()
        view._undo_replace()
        QApplication.processEvents()
        assert view._payload["target"] == TARGET
        assert (view.source_edit.verticalScrollBar().value(),
                view.target_edit.verticalScrollBar().value()) == recorded
    finally:
        view.close()


# -- keyboard shortcuts -----------------------------------------------------------

def test_alt_up_and_alt_down_jump_segments_in_the_editor_that_has_the_focus(qapp) -> None:
    view = _view()
    try:
        pairs = view._controller.edits.current_pairs()
        view.target_edit.setFocus()
        QApplication.processEvents()
        view.target_edit.set_raw_cursor_offset(pairs[2].target.core_start + 3)
        QTest.keyClick(view.target_edit, Qt.Key.Key_Down, Qt.KeyboardModifier.AltModifier)
        assert _caret(view.target_edit) == pairs[3].target.core_start
        QTest.keyClick(view.target_edit, Qt.Key.Key_Up, Qt.KeyboardModifier.AltModifier)
        assert _caret(view.target_edit) == pairs[2].target.core_start
        QTest.keyClick(view.target_edit, Qt.Key.Key_Up, Qt.KeyboardModifier.AltModifier)
        assert _caret(view.target_edit) == pairs[1].target.core_start
        assert QApplication.focusWidget() is view.target_edit
        assert not view.document_dirty, "navigating never edits"
        view.target_edit.set_raw_cursor_offset(pairs[7].target.core_start)
        QTest.keyClick(view.target_edit, Qt.Key.Key_Down, Qt.KeyboardModifier.AltModifier)
        assert view.status_label.text() == strings.MANUSCRIPT_SEGMENT_LAST
    finally:
        view.close()


def test_alt_left_and_alt_right_move_the_focus_between_the_editors(qapp) -> None:
    view = _view()
    try:
        view.source_edit.setFocus()
        QApplication.processEvents()
        QTest.keyClick(view.source_edit, Qt.Key.Key_Right, Qt.KeyboardModifier.AltModifier)
        assert QApplication.focusWidget() is view.target_edit
        QTest.keyClick(view.target_edit, Qt.Key.Key_Left, Qt.KeyboardModifier.AltModifier)
        assert QApplication.focusWidget() is view.source_edit
    finally:
        view.close()


def _term_report(source: str, target: str, verdicts: list[str]) -> dict:
    findings = []
    for n, verdict in enumerate(verdicts):
        marker = f"第{n:02d}段"
        start = source.index(marker)
        t_marker = f"Paragraph {n:02d}"
        t_start = target.index(t_marker)
        finding = {"id": f"f{n}", "rule_id": "term", "verdict": verdict,
                   "source_span": {"start": start, "end": start + len(marker), "text": marker},
                   "target_span": {"start": t_start, "end": t_start + len(t_marker), "text": t_marker},
                   "candidates": [], "candidates_truncated": False}
        if verdict == "not_evaluated":
            finding["reason"] = "ordinary_word"
        findings.append(finding)
    digest = hashlib.sha256(b"x").hexdigest()
    return {"request_id": "nav", "source_revision": digest, "target_revision": digest,
            "rule_version": "review-v2", "matcher_revision": "a" * 64,
            "dictionary": {"schema_version": "1", "source_commit": "b" * 40, "term_count": 1, "revision": "a" * 64},
            "coverage": {"evaluated": len(findings), "not_evaluated": 0, "rules": ["term"]},
            "findings": findings, "truncated": False}


def test_f7_steps_through_conflicts_and_checks_only_and_wraps(qapp, monkeypatch) -> None:
    view = _view()
    try:
        verdicts = ["verified_constraint", "confirmed_conflict", "not_evaluated", "needs_review", "verified_constraint"]
        view._controller.host.show_term_report(_term_report(SOURCE, TARGET, verdicts))
        view.terms_page.term_filter_combo.setCurrentIndex(view.terms_page.term_filter_combo.findData("all"))
        view.terms_page.term_view_combo.setCurrentIndex(view.terms_page.term_view_combo.findData("order"))
        view.terms_page.findings.setCurrentRow(0)
        view.source_edit.setFocus()
        QApplication.processEvents()
        report_renders = []
        monkeypatch.setattr(view, "_render_review_state", lambda: report_renders.append(True))
        scroll = view.inspector_scroll
        scroll.verticalScrollBar().setValue(scroll.verticalScrollBar().maximum())
        QTest.keyClick(view.source_edit, Qt.Key.Key_F7)
        assert view.terms_page.findings.currentRow() == 1
        assert scroll.viewport().rect().intersects(view.terms_page.findings.rect().translated(
            view.terms_page.findings.mapTo(scroll.viewport(), view.terms_page.findings.rect().topLeft())))
        assert view.current_finding_index() == 1
        QTest.keyClick(view.source_edit, Qt.Key.Key_F7)
        assert view.terms_page.findings.currentRow() == 3
        assert view.current_finding_index() == 3
        QTest.keyClick(view.source_edit, Qt.Key.Key_F7)
        assert view.terms_page.findings.currentRow() == 1, "wraps to the first problem"
        assert view.current_finding_index() == 1
        QTest.keyClick(view.source_edit, Qt.Key.Key_F7, Qt.KeyboardModifier.ShiftModifier)
        assert view.terms_page.findings.currentRow() == 3
        assert view.current_finding_index() == 3
        assert view.track_group.checkedId() == TRACK_TERMS
        assert view.status_label.text().startswith(strings.MANUSCRIPT_TERM_PROBLEM_AT.format(current=2, count=2))

        # Under default "unhandled" proxy filter, proxy rows shift (finding 1 -> row 0, finding 3 -> row 2)
        # while F7 / Shift+F7 still cycle between business finding indices 1 and 3 cleanly.
        view.terms_page.term_filter_combo.setCurrentIndex(view.terms_page.term_filter_combo.findData("unhandled"))
        QApplication.processEvents()
        assert view.terms_page.findings.count() == 3
        assert view.current_finding_index() == 3
        assert view.terms_page.findings.currentRow() == 2
        QTest.keyClick(view.source_edit, Qt.Key.Key_F7)
        assert view.current_finding_index() == 1
        assert view.terms_page.findings.currentRow() == 0
        QTest.keyClick(view.source_edit, Qt.Key.Key_F7)
        assert view.current_finding_index() == 3
        assert view.terms_page.findings.currentRow() == 2
        assert not report_renders
    finally:
        view.close()


def test_inspector_follows_explicit_actions_and_the_first_review_result(qapp) -> None:
    view = _view("第00段", "Paragraph 00")
    try:
        tabs = view.inspector
        assert tabs.isHidden()
        assert [tabs.tabText(i) for i in range(tabs.count())] == ["审校", "参考", "记忆"]
        view.source_edit.selectAll()
        assert view.lookup_selection_in_terms()
        assert view.my_terms.isVisible() and not view.tm_panel.isVisible()
        tabs.setCurrentIndex(2)
        assert view.tm_panel.isVisible() and not view.my_terms.isVisible()
        view.inspector_button.click()
        view._controller.host.show_term_report(_term_report("第00段", "Paragraph 00", ["needs_review"]))
        assert view.terms_page.findings.isVisible()
        tabs.setCurrentIndex(1)
        view.source_edit.setFocus()
        QTest.keyClick(view.source_edit, Qt.Key.Key_F7)
        assert view.terms_page.findings.isVisible() and view.terms_page.findings.currentRow() == 0
    finally:
        view.close()


def test_closed_inspector_keeps_only_latest_report_until_navigation(qapp, monkeypatch) -> None:
    view = _view()
    try:
        listing = view.terms_page.findings
        built = []
        apply = listing.apply_rows

        def render(rows):
            built.append(len(rows))
            return apply(rows)

        monkeypatch.setattr(listing, "apply_rows", render)
        view.set_inspector_visible(False)
        view._show_term_report(_term_report(SOURCE, TARGET, ["needs_review"]))
        report = _term_report(SOURCE, TARGET, ["verified_constraint", "confirmed_conflict"])
        view._show_term_report(report)
        assert not built and not listing.source_model.rowCount()
        assert len(view._report["findings"]) == 2
        view._step_term_problem(1)
        assert not view.inspector.isHidden() and built == [2]
        assert view.current_finding_index() == 1
        view.set_inspector_visible(False)
        view._show_term_report(report)
        assert not listing.source_model.rowCount()
        view.set_inspector_visible(True)
        view.set_inspector_visible(True)
        assert built == [2, 2] and view.current_finding_index() == 1
    finally:
        view.close()


def test_ctrl_alt_digits_switch_tracks_and_leave_an_absent_track_closed(qapp) -> None:
    view = _view()
    try:
        view.source_edit.setFocus()
        QApplication.processEvents()
        QTest.keyClick(view.source_edit, Qt.Key.Key_3,
                       Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)
        assert view.track_group.checkedId() == TRACK_SEGMENTS
        assert view.segments_page.segment_list.isVisible()
        assert view.semantic_track_button.isHidden(), "no semantic capability on this service"
        QTest.keyClick(view.source_edit, Qt.Key.Key_2,
                       Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)
        assert view.track_group.checkedId() == TRACK_SEGMENTS
        assert view.status_label.text() == strings.MANUSCRIPT_SEMANTIC_TRACK_UNAVAILABLE
        QTest.keyClick(view.source_edit, Qt.Key.Key_1,
                       Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier)
        assert view.track_group.checkedId() == TRACK_TERMS
        assert view._payload["source"] == SOURCE, "no character was typed"
    finally:
        view.close()


def test_a_character_typed_with_altgr_goes_to_the_editor_not_to_a_shortcut(qapp) -> None:
    """Windows reports AltGr as Ctrl+Alt: AltGr+2 types "²" on a German layout."""
    view = _view()
    try:
        both = Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier
        typed = QKeyEvent(QEvent.Type.ShortcutOverride, Qt.Key.Key_2, both, "²")
        assert view.source_edit.event(typed) and typed.isAccepted()
        shortcut = QKeyEvent(QEvent.Type.ShortcutOverride, Qt.Key.Key_2, both, "")
        shortcut.ignore()
        view.source_edit.event(shortcut)
        assert not shortcut.isAccepted(), "no character: the shortcut keeps the key"
        same = QKeyEvent(QEvent.Type.ShortcutOverride, Qt.Key.Key_2, both, "2")
        same.ignore()
        view.source_edit.event(same)
        assert not same.isAccepted(), "the key's own digit is not AltGr text"
        # The inspector's own text fields: "#" is AltGr+3 on a French layout.
        for field in (view.terms_page.replacement_edit, view.semantic_page.adjust_edit):
            hash_key = QKeyEvent(QEvent.Type.ShortcutOverride, Qt.Key.Key_3, both, "#")
            hash_key.ignore()
            QApplication.sendEvent(field, hash_key)
            assert hash_key.isAccepted(), field
    finally:
        view.close()


# -- caret following ----------------------------------------------------------------

def test_typing_updates_only_the_edited_segment_and_keeps_the_caret_highlight(qapp, monkeypatch) -> None:
    view = _view()
    try:
        view._show_track(TRACK_SEGMENTS)
        editor = view.target_edit
        editor.setFocus()
        editor.set_raw_cursor_offset(view._controller.edits.current_pairs()[3].target.core_start + 5)
        view._follow_caret()
        model = view.segments_page.segment_list.model()
        # Equal rows suppress dataChanged even if the view rebuilt the whole list.
        built = []
        make_row = view._segment_row

        def record_row(pair, records, state):
            built.append(pair.index)
            return make_row(pair, records, state)

        monkeypatch.setattr(view, "_segment_row", record_row)
        resets, changed, selections = [], [], []
        model.modelReset.connect(lambda: resets.append(True))
        model.dataChanged.connect(lambda first, last: changed.append((first.row(), last.row())))
        view.segments_page.segment_list.selectionModel().currentChanged.connect(lambda *_: selections.append(True))
        windows = type(view._controller.edits.current_pairs())
        read = windows._read

        reads = []

        def record_read(table, start, stop):
            reads.append(stop - start)
            read(table, start, stop)

        for key in "abc":
            previous = model.index(3, 0).data()
            with monkeypatch.context() as guard:
                guard.setattr(windows, "_read", record_read)
                QTest.keyClick(editor, key)
            assert max(reads) < model.rowCount()
            view._refresh_derived()
            assert not resets and not selections
            assert model.index(3, 0).data() != previous
            assert view._current_segment() is view._controller.edits.current_pairs()[3]
            assert view.bookmarked_segment() is None
        assert changed == [(3, 3)] * 3
        assert built == [3, 3, 3]
        view._replace_document(dict(empty_workfile(), source="甲", target="A"))
        assert resets and view.segments_page.segment_list.count() == 1
    finally:
        view.close()


def test_a_resting_caret_selects_its_segment_row_without_moving_the_caret_or_the_focus(qapp) -> None:
    view = _view()
    try:
        pairs = view._controller.edits.current_pairs()
        view._show_track(TRACK_SEGMENTS)
        view.target_edit.setFocus()
        QApplication.processEvents()
        view.target_edit.set_raw_cursor_offset(pairs[5].target.core_start + 5)
        caret = view.target_edit.textCursor().position()
        assert view._caret_timer.isActive() and view._caret_timer.interval() == 300
        QTest.qWait(400)
        assert view.segments_page.segment_list.currentRow() == 5
        assert view.target_edit.textCursor().position() == caret
        assert QApplication.focusWidget() is view.target_edit
        assert view.bookmarked_segment() is None, "following never records a selection"
        assert not view.document_dirty
    finally:
        view.close()


def test_a_resting_caret_inside_a_finding_makes_it_current_without_selecting_text(qapp) -> None:
    view = _view()
    try:
        view._controller.host.show_term_report(_term_report(SOURCE, TARGET, ["confirmed_conflict", "needs_review", "needs_review"]))
        view.terms_page.findings.setCurrentRow(0)
        view.source_edit.setFocus()
        QApplication.processEvents()
        finding = view._report["findings"][2]
        view.source_edit.set_raw_cursor_offset(finding["source_span"]["start"] + 1)
        cursor = view.source_edit.textCursor()
        view._follow_caret()
        assert view.terms_page.findings.currentRow() == 2
        assert view.source_edit.textCursor().position() == cursor.position()
        assert not view.source_edit.textCursor().hasSelection()
        assert QApplication.focusWidget() is view.source_edit
    finally:
        view.close()


def _adjacent_report(source: str, target: str) -> dict:
    """Two findings that touch: A ends where B starts, on both sides."""
    def finding(n: int, zh: str, en: str) -> dict:
        return {"id": f"adj{n}", "rule_id": "term", "verdict": "needs_review",
                "source_span": {"start": n, "end": n + 1, "text": source[n]},
                "target_span": {"start": n, "end": n + 1, "text": target[n]},
                "candidates": [{"zh": zh, "en": en, "category": "example", "sources": [],
                                "candidate_id": hashlib.sha256(en.encode()).hexdigest()}],
                "candidates_truncated": False}
    digest = hashlib.sha256(b"adj").hexdigest()
    return {"request_id": "adj", "source_revision": digest, "target_revision": digest,
            "rule_version": "review-v2", "matcher_revision": "a" * 64,
            "dictionary": {"schema_version": "1", "source_commit": "b" * 40, "term_count": 2, "revision": "a" * 64},
            "coverage": {"evaluated": 2, "not_evaluated": 0, "rules": ["term"]},
            "findings": [finding(0, "甲", "Alpha"), finding(1, "乙", "Beta")], "truncated": False}


def test_a_chosen_finding_stays_current_when_its_start_touches_the_previous_one(qapp) -> None:
    view = _view("甲乙 rest of the source", "甲乙 rest of the target")
    try:
        view._controller.host.show_term_report(_adjacent_report(view._payload["source"], view._payload["target"]))
        view.terms_page.findings.setCurrentRow(1)
        assert view.terms_page.replacement_edit.text() == "Beta"
        QTest.qWait(400)
        assert view.terms_page.findings.currentRow() == 1, "the caret at B's start is inside B, not at A's end"
        assert view.terms_page.replacement_edit.text() == "Beta"
    finally:
        view.close()


def test_following_the_caret_into_another_finding_offers_that_findings_replacement(qapp) -> None:
    view = _view("甲乙 rest of the source", "甲乙 rest of the target")
    try:
        view._controller.host.show_term_report(_adjacent_report(view._payload["source"], view._payload["target"]))
        view.terms_page.findings.setCurrentRow(0)
        assert view.terms_page.replacement_edit.text() == "Alpha"
        view.source_edit.setFocus()
        view.source_edit.set_raw_cursor_offset(1)
        view._caret_side = "source"
        view._follow_caret()
        assert view.terms_page.findings.currentRow() == 1
        assert view.terms_page.replacement_edit.text() == "Beta", "never the previous finding's candidate"
        assert _caret(view.source_edit) == 1
    finally:
        view.close()


# -- the five states -------------------------------------------------------------------

def test_every_row_carries_one_of_the_five_states_and_a_saved_result_is_never_verified(qapp) -> None:
    view = _view()
    try:
        view._show_track(TRACK_SEGMENTS)
        assert view.segments_page.segment_list.count() == 8
        assert all(view.segments_page.segment_list.model().index(i, 0).data(review_states.STATE_ROLE) in review_states.STATES
                   for i in range(view.segments_page.segment_list.count()))
        report = _term_report(SOURCE, TARGET, ["verified_constraint", "confirmed_conflict"])
        view._show_term_report(report, state="saved")
        assert not view.terms_page.findings.source_model.rowCount()
        view.terms_track_button.click()
        states = [view.terms_page.findings.model().index(i, 0).data(review_states.STATE_ROLE) for i in range(2)]
        assert states == [review_states.STALE, review_states.STALE]
        assert not view.terms_page.findings.model().index(0, 0).data(Qt.ItemDataRole.DecorationRole).isNull()
        assert view.terms_page.findings.model().index(0, 0).data(Qt.ItemDataRole.ToolTipRole).startswith(strings.REVIEW_STATE_STALE)
        view.terms_page.findings.setCurrentRow(0)
        assert view.terms_page.finding_verdict.property("reviewState") == review_states.STALE
        view._show_term_report(report)
        view.terms_page.term_filter_combo.setCurrentIndex(view.terms_page.term_filter_combo.findData("all"))
        states = [view.terms_page.findings.model().index(i, 0).data(review_states.STATE_ROLE) for i in range(2)]
        assert states == [review_states.CONFLICT, review_states.VERIFIED]
        view.terms_page.term_view_combo.setCurrentIndex(view.terms_page.term_view_combo.findData("order"))
        assert [view.terms_page.findings.model().index(i, 0).data(review_states.STATE_ROLE) for i in range(2)] == [review_states.VERIFIED, review_states.CONFLICT]
    finally:
        view.close()


def test_the_five_states_map_every_source_vocabulary() -> None:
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


# -- the status bar and the shortcut sheet ---------------------------------------------------

def test_copy_shortcut_uses_only_the_active_translation(qapp) -> None:
    from wuwaterm_client.config import ClientConfig
    from wuwaterm_client.ui.main_window import (
        PAGE_STATUS,
        PAGE_TERMS,
        PAGE_TRANSLATE,
        MainWindow,
    )

    window = MainWindow(ClientConfig())
    try:
        value = empty_workfile()
        value.update(source="甲", target="Manuscript A", direction="en")
        window.manuscript_view._replace_document(value)
        window.show()
        window.activateWindow()
        qapp.processEvents()
        modifiers = Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier
        qapp.clipboard().setText("untouched")
        for key, page in ((Qt.Key.Key_2, PAGE_TERMS), (Qt.Key.Key_3, PAGE_STATUS), (Qt.Key.Key_1, PAGE_TRANSLATE)):
            QTest.keyClick(window, key, Qt.KeyboardModifier.ControlModifier)
            assert window.stack.currentIndex() == page
            QTest.keyClick(window, Qt.Key.Key_C, modifiers)
            assert qapp.clipboard().text() == ("Manuscript A" if page == PAGE_TRANSLATE else "untouched")
    finally:
        window.manuscript_view._controller.edits.mark_saved()
        window.close()


def test_narrow_status_notice_elides_only_the_painted_text(qapp):
    from PySide6.QtWidgets import QLabel

    view = _view("甲", "A")
    notice = view.status_label
    message = "稿件保存失败，请检查目标目录。" * 8
    notice.setFixedWidth(150)
    notice.setText(message)
    qapp.processEvents()
    assert QLabel.text(notice).endswith("…")
    assert notice.toolTip() == notice.accessibleName() == message
    assert view._controller.host.current_status() == message
    notice.setFixedWidth(notice.fontMetrics().horizontalAdvance(message) + 10)
    qapp.processEvents()
    assert QLabel.text(notice) == message


def test_the_status_bar_counts_the_manuscript_switches_scroll_sync_and_opens_the_sheet(qapp) -> None:
    from wuwaterm_client.ui import main_window as main_window_module
    from wuwaterm_client.config import ClientConfig

    window = main_window_module.MainWindow(ClientConfig())
    try:
        window.show()
        value = empty_workfile()
        value.update(source="甲 乙\n\n丙", target="One two\n\nThree", direction="en")
        window.manuscript_view._replace_document(value)
        text = window.document_stats_label.full_text()
        assert strings.STATUS_BAR_CHARS.format(source="3", target="11") in text
        # Default mode is direct: uninitialized local dictionary reports its direct status.
        assert window.mode_switch_button.text() == strings.WORKBENCH_MODE_DIRECT
        assert window.dictionary_label.full_text() == strings.STATUS_BAR_LOCAL_DICT_UNREADY
        # Remote mode keeps the remote unqueried dictionary wording.
        assert window.switch_mode("remote") is True
        assert window.mode_switch_button.text() == strings.WORKBENCH_MODE_REMOTE
        assert window.dictionary_label.full_text() == strings.STATUS_BAR_DICTIONARY_UNKNOWN
        assert window.scroll_sync_button.text() == strings.STATUS_BAR_SCROLL_SYNC_ON
        window.scroll_sync_button.click()
        assert not window.manuscript_view.scroll_sync.is_enabled()
        assert window.scroll_sync_button.text() == strings.STATUS_BAR_SCROLL_SYNC_OFF
        window.shortcuts_action.trigger()
        assert window._shortcut_sheet is not None and window._shortcut_sheet.isVisible()
        table = window._shortcut_sheet.table
        assert table.rowCount() == len(SHORTCUTS)
        window._shortcut_sheet.resize(640, 300)
        qapp.processEvents()
        assert table.hasFocus()
        bar = table.verticalScrollBar()
        assert bar.maximum() > 0
        QTest.keyClick(table, Qt.Key.Key_End, Qt.KeyboardModifier.ControlModifier)
        assert bar.value() == bar.maximum()
        # Another page: the manuscript's counts and its switch leave the bar.
        window.show_page(main_window_module.PAGE_TERMS)
        assert window.document_stats_label.isHidden() and window.scroll_sync_button.isHidden()
    finally:
        window.manuscript_view._controller.edits.document_revision = 0
        window.manuscript_view._controller.edits.mark_saved()
        window.close()


def test_the_shortcut_sheet_lists_exactly_the_shortcuts_that_are_registered(qapp) -> None:
    from PySide6.QtGui import QAction, QShortcut
    from wuwaterm_client.ui import main_window as main_window_module
    from wuwaterm_client.config import ClientConfig

    window = main_window_module.MainWindow(ClientConfig())
    try:
        bound = {shortcut.key().toString() for shortcut in window.findChildren(QShortcut)}
        bound |= {action.shortcut().toString() for action in window.findChildren(QAction)
                  if not action.shortcut().isEmpty()}
        assert bound == registered_sequences()
        for keys, _sequences, zh, en in SHORTCUTS:
            assert keys and zh and en and en.isascii(), keys
    finally:
        window.close()


def test_recovery_retains_the_manuscript_without_reviving_retired_invalidation_lists(tmp_path) -> None:
    payload = empty_workfile()
    payload.update(source="Alpha  Gamma", target="甲 乙 丙", direction="en")
    path = tmp_path / "draft.json"
    save_recovery(path, payload)
    envelope = json.loads(path.read_text(encoding="utf-8"))
    envelope["alignment_invalidations"] = [{"reason": "source_emptied", "original_index": 1}]
    path.write_text(json.dumps(envelope), encoding="utf-8")
    state = load_recovery(path)
    assert state.payload == json.loads(envelope["workfile_json"])
    assert state.payload["source"] == payload["source"] and state.payload["target"] == payload["target"]
    save_recovery(path, state.payload)
    assert "alignment_invalidations" not in json.loads(path.read_text(encoding="utf-8"))


# -- undo steps the workbench commands make ------------------------------------------------

class _Host:
    def editor_state(self) -> dict:
        return {}

    def __getattr__(self, name):
        return lambda *args, **kwargs: None


def test_a_line_break_and_a_command_are_steps_of_their_own_inside_a_typing_run() -> None:
    from wuwaterm_client import document_controller as dc

    now = [0.0]
    controller = dc.DocumentRunController(object(), _Host(), clock=lambda: now[0])
    payload = empty_workfile()
    payload.update(source="ab", target="", direction="en")
    controller.edits.open_document(payload)

    def type_at(ms: float, text: str) -> None:
        now[0] = ms
        controller.edits.edit_text("source", text)

    type_at(0, "abc")
    type_at(100, "abcd")
    assert len(controller.edits.history.undo) == 1, "a typing run is one step"
    type_at(200, "abcd\n")
    assert len(controller.edits.history.undo) == 2, "a paragraph break is its own step"
    type_at(300, "abcd\ne")
    assert len(controller.edits.history.undo) == 3
    value = controller.edits.draft_snapshot()
    value["target"] = "译"
    controller.edits.apply_edit(value)
    type_at(400, "abcd\nef")
    assert len(controller.edits.history.undo) == 5, "a command splits the run on both sides"
    controller.undo()
    assert controller.edits.payload["source"] == "abcd\ne" and controller.edits.payload["target"] == "译"
    assert de.HISTORY_LIMIT == 50


def test_first_jump_uses_units_without_opening_review_windows(qapp, monkeypatch):
    from wuwaterm_client.document.ownership import ManuscriptSession

    view = ManuscriptView(ApiClient(None))
    try:
        view.set_inspector_visible(False)
        source = "\r\n".join(["甲🌙" * 21] * 3200)
        view._replace_document({**empty_workfile(), "source": source, "direction": "en"})
        view.show()
        view.source_edit.setFocus()
        qapp.processEvents()
        edits = view._controller.edits
        assert edits.ownership.info["count"] == 3200 and edits.cached_pairs() is None

        def unexpected(*args):
            pytest.fail("ordinary navigation opened the review table")

        monkeypatch.setattr(ManuscriptSession, "review_slice", unexpected)
        view._jump_segment(1)
        assert _caret(view.source_edit) == 44
        view.source_edit.set_raw_cursor_offset(46)
        view._jump_segment(-1)
        assert _caret(view.source_edit) == 44
        view._jump_segment(-1)
        view._jump_segment(-1)
        assert _caret(view.source_edit) == 0
        assert view.status_label.text() == strings.MANUSCRIPT_SEGMENT_FIRST
        view.source_edit.set_raw_cursor_offset(len(source))
        view._jump_segment(1)
        assert _caret(view.source_edit) == len(source)
        assert view.status_label.text() == strings.MANUSCRIPT_SEGMENT_LAST
        assert edits.cached_pairs() is None
        assert "review" not in edits.ownership.native.fork().edit_text("source", 1, 1, "字")
    finally:
        view.close()
