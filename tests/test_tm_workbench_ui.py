"""The translation memory inside the workbench, on real widgets, offscreen.

The store is a real SQLite file in a temporary folder. What these tests hold
the wiring to is the part a later change could quietly break:

* the panel lists what was confirmed for the segment at the caret, with the
  kind of match and with the reasons it may no longer hold;
* adopting a candidate is one edit, and Ctrl+Z puts the text back;
* nothing reaches the memory until the person confirms the segment - a
  translated or edited segment never stores itself;
* the Edit menu opens the manager;
* the reuse check counts fresh, stale and unmatched segments and fills only the
  empty targets, as one undoable edit.

The pairing is explicit alignments: a segment with no translation is a segment
of its own (a ready pair and an untranslated one never merge), so a test's
boundaries are its own.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
from unittest.mock import patch

import document_stream as ds
import httpx
import pytest
from PySide6.QtCore import Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QFrame,
    QLabel,
    QPlainTextEdit,
    QPushButton,
)
from segment_fixture import alignment_rows

from wuwaterm_client import strings
from wuwaterm_client import translation_memory as tm
from wuwaterm_client.api import ApiClient, DictionaryIdentityResult, MetaResult
from wuwaterm_client.config import ClientConfig
from wuwaterm_client.manuscript import empty_workfile, load_workfile
from wuwaterm_client.semantic_session import SegmentResult
from wuwaterm_client.ui.main_window import MainWindow
from wuwaterm_client.ui.manuscript_view import TRACK_SEGMENTS, ManuscriptView
from wuwaterm_client.ui.tm_dialog import TranslationMemoryDialog

STAMP = "2026-11-30T00:00:00Z"
# The dictionary revision a review names; the memory compares entries with it.
REVISION = hashlib.sha256(b"dictionary").hexdigest()
OTHER_REVISION = hashlib.sha256(b"other dictionary").hexdigest()


@pytest.fixture
def memory(tmp_path) -> tm.TranslationMemory:
    return tm.TranslationMemory(tmp_path / "tm.sqlite3", clock=lambda: STAMP)


def alignments_for(source: str, target: str, pairs: list[tuple[str, str]]) -> list[dict]:
    """Explicit alignments, so a test's segment boundaries are its own."""
    out = []
    for source_text, target_text in pairs:
        source_start = source.index(source_text)
        span = None
        if target_text:
            target_start = target.index(target_text)
            span = {"start": target_start, "end": target_start + len(target_text), "text": target_text}
        out.append({
            "source": {"start": source_start, "end": source_start + len(source_text), "text": source_text},
            "target": span,
        })
    return out


def install(view: ManuscriptView, source: str, target: str, *, direction: str = "en",
            alignments: list[dict] | None = None, list_segments: bool = True) -> None:
    """Put a document in the view. ``list_segments`` False leaves the segment
    list unbuilt, as it is while the terms track is the one showing."""
    value = empty_workfile()
    value.update(source=source, target=target, direction=direction, alignments=alignments)
    view._replace_document(value)
    view._open_inspector(view.memory_scroll)
    view._update_controls()
    if list_segments:
        view._refresh_segments()
    view._refresh_tm_panel()


def first_hit_text(panel) -> str:
    card = panel.findChild(QFrame, "tmMatch")
    return "\n".join(label.text() for label in card.findChildren(QLabel))


def apply_first_hit(panel) -> None:
    panel.findChild(QFrame, "tmMatch").findChild(QPushButton).click()


def two_segments() -> tuple[str, str, list[dict]]:
    """The first line translated, the second not: two segments of their own."""
    source = "First line. Second line."
    target = "甲句。"
    return source, target, alignments_for(source, target, [("First line.", "甲句。"), ("Second line.", "")])


# -- the panel: what the memory holds for the active segment ----------------------


def test_the_panel_lists_the_confirmed_pair_for_the_segment_at_the_caret(qapp, memory) -> None:
    source, target, alignments = two_segments()
    memory.add("First line.", "首句。", "en", next_source="Second line.", origin="human_confirmed",
               terms_db_revision=REVISION)
    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        view.provenance.record_live_review_dictionary({"revision": REVISION})
        install(view, source, target, alignments=alignments)
        view.segments_page.segment_list.setCurrentRow(0)
        view._refresh_tm_panel()
        panel = view.tm_panel
        assert len(panel.matches) == 1
        card = first_hit_text(panel)
        # Same text, same neighbour, matching dictionary revision: trusted reuse, no warning.
        assert strings.TM_MATCH_CONTEXT_EXACT in card
        assert strings.TM_BADGE_TRUSTED_REUSE in card
        assert "首句。" in card
        assert strings.TM_STALE_TERMS not in card and strings.TM_STALE_NUMERIC not in card
        assert panel.matches[0].freshness == tm.TM_FRESHNESS_VERIFIED
        assert panel.matches[0].needs_recheck is False
        assert panel.confirm_button.isEnabled()
    finally:
        view.close()


def test_a_changed_number_is_shown_as_a_reference_to_check(qapp, memory) -> None:
    source = "First line, +7 ATK. Second line."
    target = "首句，攻击 +7。"
    alignments = alignments_for(source, target, [("First line, +7 ATK.", "首句，攻击 +7。"), ("Second line.", "")])
    memory.add("First line, +5 ATK.", "首句，攻击 +5。", "en", next_source="Second line.", origin="human_confirmed")
    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        install(view, source, target, alignments=alignments)
        view.segments_page.segment_list.setCurrentRow(0)
        view._refresh_tm_panel()
        match = view.tm_panel.matches[0]
        assert match.match_kind == tm.TM_MATCH_NUMERIC_VARIANT
        card = first_hit_text(view.tm_panel)
        assert strings.TM_MATCH_NUMERIC in card
        assert strings.TM_STALE_NUMERIC in card
        assert strings.TM_MATCH_RECHECK.format(reasons=strings.TM_STALE_NUMERIC) in card
        assert match.needs_recheck is True
    finally:
        view.close()


def test_an_entry_confirmed_under_another_dictionary_says_the_revision_moved(qapp, memory) -> None:
    source, target, alignments = two_segments()
    memory.add("First line.", "首句。", "en", origin="human_confirmed", terms_db_revision=OTHER_REVISION)
    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        install(view, source, target, alignments=alignments)
        view.segments_page.segment_list.setCurrentRow(0)
        # Nothing known yet: no revision to compare against.
        view._refresh_tm_panel()
        assert strings.TM_STALE_TERMS not in first_hit_text(view.tm_panel)
        # The live review dictionary names REVISION; the entry says another.
        view.provenance.record_live_review_dictionary({"revision": REVISION})
        assert strings.TM_STALE_TERMS in first_hit_text(view.tm_panel)
    finally:
        view.close()


def test_adopting_a_candidate_is_one_edit_that_ctrl_z_takes_back(qapp, memory) -> None:
    source, target, alignments = two_segments()
    memory.add("First line.", "首句。", "en", next_source="Second line.", origin="human_confirmed",
               terms_db_revision=REVISION)
    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        view.provenance.record_live_review_dictionary({"revision": REVISION})
        install(view, source, target, alignments=alignments)
        view.segments_page.segment_list.setCurrentRow(0)
        view._refresh_tm_panel()
        # Listed, and nothing has changed: a match never replaces text by itself.
        assert view.target_edit.raw_text() == target
        apply_first_hit(view.tm_panel)
        assert view.target_edit.raw_text() == "首句。"
        assert view._payload["target"] == "首句。"
        assert view.status_label.text() == strings.TM_PANEL_APPLIED
        view.target_edit.setFocus()
        QTest.keyClick(view.target_edit, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
        assert view.target_edit.raw_text() == target
        assert view._payload["target"] == target
    finally:
        view.close()


# -- the one way into the memory -------------------------------------------------


def test_review_rescans_after_confirmation_in_memory_without_text_changes(qapp, memory):
    source, target, alignments = two_segments()
    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    install(view, source, target, alignments=alignments)
    view._open_inspector(view.inspector_scroll)
    before = view._consistency_scan.snapshot
    assert before is not None and not view._consistency_scan.issues
    view._open_inspector(view.memory_scroll)
    view.segments_page.segment_list.setCurrentRow(0)
    view.tm_panel.confirm_button.click()
    current = view._controller.consistency_snapshot()
    assert len(memory) == 1 and current.revision[0] is not before.revision[0]
    assert current.revision[1] == before.revision[1]
    view._open_inspector(view.inspector_scroll)
    assert view._consistency_scan.snapshot == current
    assert view.layers_card.l1_run_button.isEnabled()


def test_nothing_is_stored_until_the_person_confirms_the_segment(qapp, memory) -> None:
    source, target, alignments = two_segments()
    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        install(view, source, target, alignments=alignments)
        view.segments_page.segment_list.setCurrentRow(0)
        # Typing a translation is not a confirmation.
        view.target_edit.textCursor().insertText("。")
        view._refresh_derived()
        view._refresh_tm_panel()
        assert len(memory) == 0
        assert strings.TM_PANEL_NO_MATCH in view.tm_panel.notice_label.text()

        # Only the explicit button writes, and it writes what is on screen now.
        view._refresh_segments()
        view.segments_page.segment_list.setCurrentRow(0)
        pair = view._current_segment()
        assert pair is not None
        shown = view._payload["target"][pair.target.core_start:pair.target.core_end]
        view.tm_panel.confirm_button.click()
        assert len(memory) == 1
        entry = memory.entries()[0]
        assert entry.origin == "human_confirmed"
        assert entry.source_text == "First line."
        assert entry.target_text == shown
        assert view.status_label.text() == strings.TM_PANEL_CONFIRMED.format(count=entry.use_count)
        # The panel now lists it for the segment.
        assert view.tm_panel.matches and view.tm_panel.matches[0].entry.id == entry.id
    finally:
        view.close()


def test_a_segment_without_a_translation_is_never_confirmed(qapp, memory) -> None:
    source, target, alignments = two_segments()
    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        install(view, source, target, alignments=alignments)
        view.segments_page.segment_list.setCurrentRow(1)
        view._refresh_tm_panel()
        assert view._active_segment_context().target == ""
        # Nothing to confirm: the button is off, and the refusal behind it says why.
        assert view.tm_panel.confirm_button.isEnabled() is False
        view._confirm_segment_to_memory()
        assert len(memory) == 0
        assert view.status_label.text() == strings.TM_PANEL_CONFIRM_EMPTY
    finally:
        view.close()


def test_without_a_memory_the_panel_says_so_and_writes_nothing(qapp, tmp_path) -> None:
    view = ManuscriptView(ApiClient(None))
    try:
        assert view.tm_panel.memory is None
        install(view, *two_segments()[:2], alignments=two_segments()[2])
        view.segments_page.segment_list.setCurrentRow(0)
        view._refresh_tm_panel()
        assert view.tm_panel.notice_label.text() == strings.TM_PANEL_NO_MEMORY
        assert view.tm_panel.confirm_button.isEnabled() is False
        view._confirm_segment_to_memory()
        assert view.status_label.text() == strings.TM_PANEL_NO_MEMORY
        assert list(tmp_path.iterdir()) == []
    finally:
        view.close()


def test_a_confirmed_pair_stays_out_of_the_saved_manuscript(qapp, memory, tmp_path, monkeypatch) -> None:
    source, target, alignments = two_segments()
    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        install(view, source, target, alignments=alignments)
        view.segments_page.segment_list.setCurrentRow(0)
        view.tm_panel.confirm_button.click()
        assert len(memory) == 1
        path = tmp_path / "draft.json"
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(path), ""))
        assert view.save_document()
        text = path.read_text(encoding="utf-8")
        # The manuscript keeps its own keys and its own text; the memory is a
        # separate file beside config.json and nothing of it is written here.
        load_workfile(path)  # refuses any key that is not a manuscript's
        assert "tm_entries" not in text and "tm_schema" not in text
        assert memory.entries()[0].created_at not in text
    finally:
        view.close()


def test_confirm_button_stores_and_protects_only_caret_paragraph_in_short_and_aligned_drafts(
    qapp, memory, tmp_path
) -> None:
    """Short unaligned draft (1 review chunk): confirming at paragraph 3 stores
    only paragraph 3, protects only paragraph 3 with undo/redo/recovery/save
    round-trip, skips it in unify, and prompts only when retranslating it.
    In a 1-to-2 alignment, confirming follows the aligned pair."""
    from wuwaterm_client import consistency_lqa as clqa
    from wuwaterm_client import manuscript as ms
    from wuwaterm_client import recovery as rc
    from wuwaterm_client.document.ownership import Document
    from wuwaterm_client.document.state import encode

    s_paras = [f"秧秧：第{i}句，请看这里。" for i in range(1, 6)]
    t_paras = [
        "Yanyang: line 1, look.", "Yangyang: line 2, look.", "Yanyang: line 3, look.",
        "Yanyang: line 4, look.", "Yanyang: line 5, look.",
    ]
    source, target = "\n\n".join(s_paras), "\n\n".join(t_paras)
    units, a, x = [], 0, 0
    for sp, tp in zip(s_paras, t_paras):
        units.append({"start": a, "end": a + len(sp), "left": x, "right": x + len(tp), "drafted": True})
        a += len(sp) + 2
        x += len(tp) + 2
    path = tmp_path / "short.v8.json"
    payload = {
        **empty_workfile(), "source": source, "target": target, "direction": "en",
        "translation_state": encode(Document.seed(source, target, units), draft=False),
    }
    path.write_text(ms.serialize_workfile(payload), encoding="utf-8")

    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        view.provenance.record_live_review_dictionary({"revision": REVISION})
        assert view.open_path(path)
        assert len(view._controller.edits.current_pairs()) == 1
        caret = view._controller.edits.memory_units()[2]["target"][0] + 1
        view._caret_side = "target"
        view.target_edit.set_raw_cursor_offset(caret)
        view._follow_caret()
        view.tm_panel.confirm_button.click()

        assert [e.source_text for e in memory.entries()] == [s_paras[2]]
        assert memory.entries()[0].target_text == t_paras[2]
        assert {r["target_index"] for r in view._controller.edits.ownership.protection()} == {2}
        assert view.document_dirty is True
        entries = view._controller.edits.ownership.protection()
        assert len(entries) == 1 and entries[0]["origin"] == "confirmed"
        assert entries[0]["source_hash"] == hashlib.sha256(s_paras[2].encode()).hexdigest()

        # Undo reverts confirmed protection and dirty state; redo restores both.
        view._undo_replace()
        assert {r["target_index"] for r in view._controller.edits.ownership.protection()} == set() and view.document_dirty is False
        view._redo_edit()
        assert {r["target_index"] for r in view._controller.edits.ownership.protection()} == {2} and view.document_dirty is True

        # Crash recovery and save/reopen preserve confirmed protection.
        draft_path = tmp_path / "crash.json"
        view._recovery_path = draft_path
        assert view._save_recovery_snapshot() and view._drafts.wait()
        rec_view = ManuscriptView(ApiClient(None))
        try:
            rec_view._restore_recovery_draft(rc.load_recovery(draft_path))
            assert {r["target_index"] for r in rec_view._controller.edits.ownership.protection()} == {2}
            assert rec_view._controller.edits.ownership.protection()[0]["origin"] == "confirmed"
        finally:
            rec_view.cancel_background_work(clear_recovery_draft=True)
            rec_view.close()

        saved_path = tmp_path / "saved.v8.json"
        view._path = saved_path
        assert view.save_document()
        reopened = ManuscriptView(ApiClient(None))
        try:
            assert reopened.open_path(saved_path)
            assert {r["target_index"] for r in reopened._controller.edits.ownership.protection()} == {2}
            assert reopened._controller.edits.ownership.protection()[0]["origin"] == "confirmed"
        finally:
            reopened.cancel_background_work(clear_recovery_draft=True)
            reopened.close()

        # Retranslate prompts on confirmed paragraph 3, not on unprotected paragraph 2.
        prompts: list[int] = []
        launched: list[tuple] = []
        view._confirm_retranslate_protected = lambda n: (prompts.append(n), False)[1]
        view._controller.translator._launch = lambda run: launched.append(run)
        s_spans = view._controller.edits.memory_units()
        view._controller.translator.translate_range(*s_spans[2]["source"])
        assert prompts == [1] and not launched
        prompts.clear()
        view._controller.translator.translate_range(*s_spans[1]["source"])
        assert prompts == [] and len(launched) == 1

        # Consistency unify skips paragraph 3 and updates paragraphs 1, 4, 5.
        req = clqa.ConsistencyPropagationRequest(
            kind="source_rendering_inconsistency", source="秧秧", chosen_target="Yangyang",
        )
        view._open_consistency_preview(req, "秧秧", "Yangyang")
        preview = view.consistency_card.active_preview
        assert preview is not None
        assert [i.segment_index for i in preview.patches] == [0, 3, 4]
        assert (2, "protected") in {(s.segment_index, s.reason) for s in preview.skipped_segments}
        view._apply_active_consistency_preview(tuple(i.segment_index for i in preview.patches))
        assert view._payload["target"].split("\n\n")[2] == t_paras[2]
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()

    # 1-to-2 explicit alignment: confirming protects both target paragraphs of that pair only.
    s3 = "秧秧：甲。\n\n秧秧：乙。\n\n秧秧：丙。"
    t4 = "Yangyang: A.\n\nYanyang: B1.\n\nYanyang: B2.\n\nYanyang: C."
    al = alignments_for(s3, t4, [
        ("秧秧：甲。", "Yangyang: A."),
        ("秧秧：乙。", "Yanyang: B1.\n\nYanyang: B2."),
        ("秧秧：丙。", "Yanyang: C."),
    ])
    al_view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        install(al_view, s3, t4, alignments=al)
        al_view._caret_side = "target"
        al_view.target_edit.set_raw_cursor_offset(t4.index("B1."))
        al_view._follow_caret()
        al_view.tm_panel.confirm_button.click()
        assert {r["target_index"] for r in al_view._controller.edits.ownership.protection()} == {1, 2}
        assert any(e.source_text == "秧秧：乙。" and e.target_text == "Yanyang: B1.\n\nYanyang: B2."
                   for e in memory.entries())
    finally:
        al_view.cancel_background_work(clear_recovery_draft=True)
        al_view.close()


def test_confirm_button_protects_single_paragraph_in_long_draft_and_hits_tm_reuse(
    qapp, memory, tmp_path
) -> None:
    """Long draft crossing the 1,800-char review boundary: confirming paragraph 21
    stores and protects only paragraph 21, and another unaligned draft hits it
    in both the TM panel and batch reuse check."""
    from wuwaterm_client import consistency_lqa as clqa
    from wuwaterm_client import manuscript as ms
    from wuwaterm_client.document.ownership import Document
    from wuwaterm_client.document.state import encode

    s40 = [
        f"秧秧：第{i:02d}段说明文字，用于构造超过一千八百字的跨分段长稿，请确认这一段的译名与上下文保持一致。补充内容甲乙丙丁戊己庚辛壬癸。"
        for i in range(1, 41)
    ]
    t40 = ["Yangyang: para 01 detail text."] + [f"Yanyang: para {i:02d} detail text." for i in range(2, 41)]
    source, target = "\n\n".join(s40), "\n\n".join(t40)
    units, a, x = [], 0, 0
    for sp, tp in zip(s40, t40):
        units.append({"start": a, "end": a + len(sp), "left": x, "right": x + len(tp), "drafted": True})
        a += len(sp) + 2
        x += len(tp) + 2
    path = tmp_path / "long.v8.json"
    path.write_text(ms.serialize_workfile({
        **empty_workfile(), "source": source, "target": target, "direction": "en",
        "translation_state": encode(Document.seed(source, target, units), draft=False),
    }), encoding="utf-8")

    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        view.provenance.record_live_review_dictionary({"revision": REVISION})
        assert view.open_path(path)
        assert len(view._controller.edits.current_pairs()) >= 2
        view._caret_side = "target"
        view.target_edit.set_raw_cursor_offset(view._controller.edits.memory_units()[20]["target"][0] + 1)
        view._follow_caret()
        view.tm_panel.confirm_button.click()

        assert [e.source_text for e in memory.entries()] == [s40[20]]
        assert {r["target_index"] for r in view._controller.edits.ownership.protection()} == {20}
        req = clqa.ConsistencyPropagationRequest(
            kind="source_rendering_inconsistency", source="秧秧", chosen_target="Yangyang",
        )
        view._open_consistency_preview(req, "秧秧", "Yangyang")
        preview = view.consistency_card.active_preview
        assert preview is not None
        assert len(preview.patches) == 38
        assert (20, "protected") in {(s.segment_index, s.reason) for s in preview.skipped_segments}
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()

    # Another unaligned draft hits the per-paragraph entry in both panel lookup and reuse check.
    view2 = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        view2.provenance.record_live_review_dictionary({"revision": REVISION})
        install(view2, source, "", list_segments=False)
        view2._caret_side = "source"
        view2.source_edit.set_raw_cursor_offset(view2._controller.edits.memory_units()[20]["source"][0] + 1)
        view2._follow_caret()
        assert [m.entry.target_text for m in view2.tm_panel.matches] == [t40[20]]
        view2._check_memory_reuse()
        assert view2.tm_panel.summary is not None
        assert view2.tm_panel.summary.fresh == 1 and view2.tm_panel.summary.fillable == 1
    finally:
        view2.cancel_background_work(clear_recovery_draft=True)
        view2.close()


def test_a_segment_with_only_a_translation_is_not_read_as_a_broken_memory(qapp, memory) -> None:
    source = "First line."
    target = "甲句。Extra target text."
    alignments = alignments_for(source, target, [("First line.", "甲句。")])
    memory.add("First line.", "首句。", "en", origin="human_confirmed", terms_db_revision=REVISION)
    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        view.provenance.record_live_review_dictionary({"revision": REVISION})
        install(view, source, target, alignments=alignments)
        view.segments_page.segment_list.setCurrentRow(1)
        view._refresh_tm_panel()
        assert view._active_segment_context().source == ""
        # A blank source is not a lookup: the notice says so instead of
        # reporting the memory file as invalid.
        assert view.tm_panel.notice_label.text() == strings.TM_PANEL_NO_SOURCE
        assert view.tm_panel.matches == []
        assert view.tm_panel.confirm_button.isEnabled() is False
        view._check_memory_reuse()
        # It is skipped and counted, not reported as a broken memory file;
        # the single source segment has no context, so it counts as reference-only.
        assert view.tm_panel.summary.skipped == 1
        assert view.tm_panel.summary.fresh == 0
        assert view.tm_panel.summary.stale == 1
        assert strings.TM_PANEL_CHECK_SKIPPED.format(n=1, max=tm.SOURCE_SCALARS[1]) in view.status_label.text()
        assert strings.TM_PANEL_UNUSABLE.split("{")[0] not in view.status_label.text()
        assert view.tm_panel.check_button.isEnabled() is True
    finally:
        view.close()


# -- the fill: order, spans and one undo step -------------------------------------


def test_consecutive_untranslated_segments_are_filled_in_document_order(qapp, memory) -> None:
    """Two empty targets at one offset: the later translation can sort first."""
    async def scenario() -> None:
        source = "First line. Second line. Third line."
        target = "甲句。"
        alignments = alignments_for(source, target, [("First line.", "甲句。"), ("Second line.", ""),
                                                     ("Third line.", "")])
        memory.add("First line.", "甲句。", "en", next_source="Second line.", origin="human_confirmed",
                   terms_db_revision=REVISION)
        memory.add("Second line.", "zulu.", "en", prev_source="First line.", next_source="Third line.",
                   origin="human_confirmed", terms_db_revision=REVISION)
        memory.add("Third line.", "alpha.", "en", prev_source="Second line.", origin="human_confirmed",
                   terms_db_revision=REVISION)
        view = ManuscriptView(ApiClient(None), translation_memory=memory)
        try:
            view.provenance.record_live_review_dictionary({"revision": REVISION})
            install(view, source, target, alignments=alignments)
            view._check_memory_reuse()
            assert view.tm_panel.summary.fillable == 2
            view._fill_from_memory()
            # Both segments are empty at target offset 3; the text must follow the
            # source order, not the translations' alphabetical order.
            assert view._payload["target"] == "甲句。 zulu. alpha."
            view._refresh_derived()
            filled = alignment_rows(view._controller.edits.ownership)
            assert [entry["target"]["text"] for entry in filled] == ["甲句。", "zulu.", "alpha."]
            assert all(entry["target"] is not None for entry in filled)
            assert "needs_manual_split" not in [pair.status for pair in view._controller.edits.current_pairs()]
            # One edit step: undo puts the single translated paragraph back.
            view.target_edit.setFocus()
            QTest.keyClick(view.target_edit, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
            assert view._payload["target"] == target
        finally:
            view.close()
            await asyncio.sleep(0)

    asyncio.run(scenario())


def test_filling_keeps_every_reviewed_segment_span_on_its_own_text(qapp, memory) -> None:
    """Four segments, translated and untranslated alternating: the semantic
    session's spans must land on the same text after two insertions."""
    async def scenario() -> None:
        source = "Alpha line. Beta line. Gamma line. Delta line. Epsilon line."
        target = "甲句。丙句。戊句。"
        alignments = alignments_for(source, target, [("Alpha line.", "甲句。"), ("Beta line.", ""),
                                                     ("Gamma line.", "丙句。"), ("Delta line.", ""),
                                                     ("Epsilon line.", "戊句。")])
        memory.add("Beta line.", "zulu.", "en", prev_source="Alpha line.", next_source="Gamma line.",
                   origin="human_confirmed", terms_db_revision=REVISION)
        memory.add("Delta line.", "alpha.", "en", prev_source="Gamma line.", next_source="Epsilon line.",
                   origin="human_confirmed", terms_db_revision=REVISION)
        view = ManuscriptView(ApiClient(None), translation_memory=memory)
        try:
            view.provenance.record_live_review_dictionary({"revision": REVISION})
            install(view, source, target, alignments=alignments)
            pairs = view._controller.edits.current_pairs()
            assert [pair.status for pair in pairs] == [
                "ready", "untranslated", "ready", "untranslated", "ready"]
            results = []
            for index in (0, 2, 4):
                pair = pairs[index]
                result = SegmentResult(
                    sent_source=source[pair.source.core_start:pair.source.core_end],
                    sent_target=target[pair.target.core_start:pair.target.core_end],
                    source_core=(pair.source.core_start, pair.source.core_end),
                    target_core=(pair.target.core_start, pair.target.core_end),
                    report=None)
                view._controller.session.add(result)
                results.append(result)
            view._check_memory_reuse()
            assert view.tm_panel.summary.fillable == 2
            view._fill_from_memory()
            assert view._payload["target"] == "甲句。 zulu. 丙句。 alpha. 戊句。"
            # Every reviewed span lies on its own translation in the new text.
            for result, text in zip(results, ("甲句。", "丙句。", "戊句。")):
                start, end = result.target_core
                assert view._payload["target"][start:end] == text
                assert result.invalid is False
            assert alignment_rows(view._controller.edits.ownership)[1]["target"]["text"] == "zulu."
            assert alignment_rows(view._controller.edits.ownership)[3]["target"]["text"] == "alpha."
        finally:
            view.close()
            await asyncio.sleep(0)

    asyncio.run(scenario())


# -- adopting a candidate into an untranslated segment ----------------------------


def test_adopting_a_candidate_fills_an_untranslated_segment_into_its_alignment(qapp, memory) -> None:
    source, target, alignments = two_segments()
    memory.add("Second line.", "乙句。", "en", prev_source="First line.", origin="human_confirmed")
    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        install(view, source, target, alignments=alignments)
        view.segments_page.segment_list.setCurrentRow(1)
        view._refresh_tm_panel()
        assert view._active_segment_context().target == ""
        apply_first_hit(view.tm_panel)
        # The pair is a fill, so its own alignment entry receives the text and
        # the segment does not fall back to needing a manual split.
        assert alignment_rows(view._controller.edits.ownership)[1]["target"] is not None
        assert alignment_rows(view._controller.edits.ownership)[1]["target"]["text"] == "乙句。"
        filled = view._payload["target"]
        assert filled.endswith("乙句。") and filled.startswith("甲句。")
        view._refresh_derived()
        assert "needs_manual_split" not in [pair.status for pair in view._controller.edits.current_pairs()]
        assert "乙句。" in view._payload["target"]
    finally:
        view.close()


# -- the panel follows the caret on every track -----------------------------------


def test_only_visible_candidates_follow_the_exact_occurrence(qapp, memory, monkeypatch) -> None:
    from wuwaterm_client.document.ownership import Document

    source = "\n\n".join(["甲"] * 4)
    target = "\n\n".join(["A"] * 4)
    doc = Document.seed(source, target, [
        {"start": i, "end": i + 1, "left": i, "right": i + 1} for i in (0, 3, 6, 9)
    ])
    memory.add("甲", "New", "en", origin="human_confirmed")
    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        view.resize(1300, 800)
        view.show()
        panel = view.tm_panel
        view._open_inspector(view.memory_scroll)
        panel.set_expanded(False)
        reads = []
        lookup = memory.lookup_segment

        def read(*args, **kwargs):
            reads.append(args)
            return lookup(*args, **kwargs)

        monkeypatch.setattr(memory, "lookup_segment", read)
        view._replace_document(dict(empty_workfile(), source=source, target=target, direction="en"), read=doc)
        view.target_edit.set_raw_cursor_offset(3)
        view._follow_caret()
        assert not reads
        assert view.status_summary()["segments"] == 4
        assert view.status_summary()["current_segment"] == 2
        panel.toggle_button.click()
        assert len(reads) == 1 and panel.matches

        # Both middle rows also have the same neighbours. Click before
        # caret-follow has settled. A candidate for row two cannot edit three.
        view.target_edit.set_raw_cursor_offset(6)
        assert view._caret_timer.isActive()
        apply_first_hit(panel)
        assert view._payload["target"] == target
        assert view.status_summary()["current_segment"] == 3
        assert view.status_label.text() == strings.TM_PANEL_APPLY_MOVED
        apply_first_hit(panel)
        assert view._payload["target"] == "A\n\nA\n\nNew\n\nA"
        view.set_inspector_visible(False)
        reads.clear()
        view.source_edit.set_raw_cursor_offset(0)
        view._follow_caret()
        assert not reads
        view.set_inspector_visible(True)
        assert len(reads) == 1 and panel.matches
    finally:
        view.close()


def test_memory_follows_the_caret_without_building_the_segment_list(qapp, memory) -> None:
    source, target, alignments = two_segments()
    memory.add("First line.", "首句。", "en", next_source="Second line.", origin="human_confirmed")
    memory.add("Second line.", "乙句。", "en", prev_source="First line.", origin="human_confirmed")
    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        install(view, source, target, alignments=alignments, list_segments=False)
        assert view.track_group.checkedId() == 0
        assert view.segments_page.segment_list.count() == 0
        view.target_edit.setFocus()
        view.target_edit.set_raw_cursor_offset(0)
        view._caret_side = "target"
        view._follow_caret()
        assert view.tm_panel.matches[0].entry.target_text == "首句。"
        view._caret_side = "source"
        view.source_edit.set_raw_cursor_offset(source.index("Second"))
        view._follow_caret()
        assert view.tm_panel.matches[0].entry.target_text == "乙句。"
    finally:
        view.close()


# -- a source the store cannot hold ------------------------------------------------


def test_a_segment_longer_than_the_memory_holds_is_not_a_broken_file(qapp, memory) -> None:
    limit = tm.SOURCE_SCALARS[1]
    long_source = "字" * (limit + 1)
    memory.add("First line.", "首句。", "en", origin="human_confirmed")
    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        install(view, long_source, "甲句。",
                alignments=[{"source": {"start": 0, "end": len(long_source), "text": long_source},
                             "target": {"start": 0, "end": 3, "text": "甲句。"}}])
        assert len(view._active_segment_context().source) == limit + 1
        view._refresh_tm_panel()
        assert view.tm_panel.notice_label.text() == strings.TM_PANEL_SOURCE_TOO_LONG.format(
            length=limit + 1, max=limit)
        assert strings.TM_PANEL_UNUSABLE.split("{")[0] not in view.tm_panel.notice_label.text()
        assert view.tm_panel.confirm_button.isEnabled() is True
        # The check still runs: it skips this segment and says so.
        assert view.tm_panel.check_button.isEnabled() is True
        view._check_memory_reuse()
        assert view.tm_panel.summary.skipped == 1
        assert strings.TM_PANEL_UNUSABLE.split("{")[0] not in view.status_label.text()
        # Confirming still protects a recognized long paragraph, without writing to TM.

        view._confirm_segment_to_memory()
        assert view.status_label.text() == strings.TM_PANEL_CONFIRMED_PROTECTED_ONLY.format(max=limit)
        assert len(memory) == 1
        prot = view._controller.edits.ownership.protection()
        assert [(p["target_index"], p["origin"]) for p in prot] == [(0, "confirmed")]
    finally:
        view.close()


def test_the_reuse_check_classifies_the_segments_it_can_read(qapp, memory) -> None:
    limit = tm.SOURCE_SCALARS[1]
    memory.add("Alpha line.", "甲句。", "en", origin="human_confirmed", terms_db_revision=REVISION)
    memory.add("Gamma line.", "丙句。", "en", origin="human_confirmed", terms_db_revision=REVISION)
    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        view.provenance.record_live_review_dictionary({"revision": REVISION})
        install(view, "\n\n".join(["Alpha line.", "字" * (limit + 1), "Gamma line."]), "")
        classes, _ = view._controller.translator.memory_offers(REVISION, None)
        # The unreadable middle segment is skipped; the others are still read,
        # with no context on the side the skip took away.
        assert classes[1] is None
        assert [item.status for item in (classes[0], classes[2])] == ["exact_fresh", "exact_fresh"]
        assert classes[2].match.entry.target_text == "丙句。"
        assert classes[2].index == 2
    finally:
        view.close()


def test_a_long_next_segment_is_no_context_not_a_broken_file(qapp, memory) -> None:
    """A short segment followed by a >2000-character tail: the neighbour the
    store cannot hash must not turn the panel's read or its confirm into an
    error about the file."""
    limit = tm.SOURCE_SCALARS[1]
    short = "First line."
    long_tail = "字" * (limit + 1)
    source = f"{short}\n\n{long_tail}"
    target = "甲句。"
    alignments = alignments_for(source, target, [(short, "甲句。"), (long_tail, "")])
    memory.add(short, "首句。", "en", origin="human_confirmed")
    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        install(view, source, target, alignments=alignments)
        assert len(view._active_segment_context().source) == len(short)
        assert view._active_segment_context().next_source is None
        view.segments_page.segment_list.setCurrentRow(0)
        view._refresh_tm_panel()
        # The stored pair is found, and neither action is disabled.
        assert view.tm_panel.matches and view.tm_panel.matches[0].entry.target_text == "首句。"
        assert strings.TM_PANEL_UNUSABLE.split("{")[0] not in view.tm_panel.notice_label.text()
        assert view.tm_panel.confirm_button.isEnabled() is True
        assert view.tm_panel.check_button.isEnabled() is True
        # Confirming writes what the segment says now, beside the older pair.
        view.tm_panel.confirm_button.click()
        assert len(memory) == 2
        assert sorted(entry.target_text for entry in memory.entries()) == ["甲句。", "首句。"]
        for entry in memory.entries():
            assert entry.next_source_hash is None
    finally:
        view.close()


# -- opening the memory, and what a failure means ---------------------------------


def test_a_memory_that_cannot_be_opened_leaves_the_workbench_running(qapp, monkeypatch) -> None:
    from wuwaterm_client.ui import main_window as main_window_module

    for failure in (tm.TmError("tm_schema_mismatch", "format"), OSError("no such device")):
        def refuse(*_args, error=failure, **_kwargs):
            raise error
        monkeypatch.setattr(main_window_module, "TranslationMemory", refuse)
        assert main_window_module.open_translation_memory() is None
        window = MainWindow(config=ClientConfig())
        try:
            window.show()
            window.manuscript_view.show_tm_dialog()
            assert window.manuscript_view.tm_panel.isVisible()
            assert window.manuscript_view.tm_panel.memory is None
            assert window.manuscript_view.tm_panel.notice_label.text() == strings.TM_PANEL_NO_MEMORY
        finally:
            window.close()


# -- which dictionary revision the panel compares against -------------------------


def test_the_revision_comes_from_live_review_only_never_from_historical_report_or_basis(qapp, memory) -> None:
    source, target, alignments = two_segments()
    memory.add("First line.", "首句。", "en", next_source="Second line.", origin="human_confirmed",
               terms_db_revision=REVISION)
    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        install(view, source, target, alignments=alignments)
        view.segments_page.segment_list.setCurrentRow(0)
        view._refresh_tm_panel()
        # Nothing has named a live revision yet, so nothing can be out of date.
        assert view.provenance.terms_db_revision() is None
        assert strings.TM_STALE_TERMS not in first_hit_text(view.tm_panel)
        report = {
            "request_id": "example", "source_revision": "a" * 64, "target_revision": "b" * 64,
            "rule_version": "review-v2", "matcher_revision": "c" * 64,
            "dictionary": {"schema_version": "1", "source_commit": "d" * 40, "term_count": 1,
                           "revision": OTHER_REVISION},
            "coverage": {"evaluated": 0, "not_evaluated": 0, "rules": ["review.term_pair", "review.sentence_meaning"]},
            "findings": [], "truncated": False,
        }
        # Historical/loaded _report or _term_basis alone must NEVER grant a live revision.
        view._show_term_report(report, state="saved")
        view._term_basis = {"rule_version": "review-v2", "matcher_revision": "c" * 64,
                            "dictionary": {"schema_version": "1", "source_commit": "d" * 40,
                                           "term_count": 1, "revision": OTHER_REVISION}}
        assert view.provenance.terms_db_revision() is None
        assert view.tm_panel.matches[0].freshness == tm.TM_FRESHNESS_UNKNOWN

        # A live /v1/reviews dictionary updates provenance and refreshes the panel at once.
        view.provenance.record_live_review_dictionary(report["dictionary"])
        assert view.provenance.terms_db_revision() == OTHER_REVISION
        assert strings.TM_STALE_TERMS in first_hit_text(view.tm_panel)
    finally:
        view.close()


# -- the manager, from the menu --------------------------------------------------


def test_the_edit_menu_opens_the_translation_memory_dialog(qapp, monkeypatch) -> None:
    opened: list[int] = []
    monkeypatch.setattr(TranslationMemoryDialog, "exec", lambda self: opened.append(1))
    window = MainWindow(config=ClientConfig())
    try:
        assert isinstance(window.manuscript_view.tm_panel.memory, tm.TranslationMemory)
        edit_menu = next(a.menu() for a in window.menuBar().actions() if a.menu() and a.text() == strings.MENU_EDIT)
        action = next(a for a in edit_menu.actions() if a.text() == strings.TM_MENU)
        assert action.shortcut().toString() == "Ctrl+M"
        action.trigger()
        assert opened == [1]
        assert window.manuscript_view.inspector.currentWidget() is window.manuscript_view.memory_scroll
    finally:
        window.close()


def test_manager_queries_sqlite_and_keeps_the_edited_row_selected(qapp, memory, monkeypatch):
    match = memory.add("Straße", "街道", "zh")
    memory.add("甲", "First", "en")
    payload = json.loads(memory.export_tm_json().data)
    seed = next(e for e in payload["entries"] if e["direction"] == "en")
    payload["entries"] = [dict(seed, source_text=f"今汐{i}") for i in range(120)]
    memory.import_tm_json_bytes(json.dumps(payload).encode())
    sql = []
    connect = sqlite3.connect

    def traced(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_trace_callback(sql.append)
        return db

    monkeypatch.setattr(sqlite3, "connect", traced)
    dialog = TranslationMemoryDialog(memory)
    try:
        model = dialog.table.model()
        assert model.rowCount() == 122 and model.index(0, 0).data() == "今汐119"
        assert model.index(121, 1).data() == "街道"
        dialog.search_edit.setText("今汐")
        assert model.rowCount() == 120 and model.index(119, 0).data() == "今汐0"
        dialog.search_edit.setText(" STRASSE ")
        assert any("tm_fts MATCH" in statement for statement in sql)
        assert model.rowCount() == 1 and model.index(0, 1).data() == "街道"
        assert dialog.count_label.text() == strings.TM_FILTERED_COUNT.format(n=1, total=122)
        dialog.direction_filter.setCurrentIndex(dialog.direction_filter.findData("en"))
        assert model.rowCount() == 0
        dialog.direction_filter.setCurrentIndex(0)
        dialog.search_edit.clear()
        assert dialog.count_label.text() == strings.TM_ENTRY_COUNT.format(n=122)
        dialog.table.selectRow(121)
        dialog.edit_button.click()
        assert dialog.target_edit.text() == "街道"
        dialog.target_edit.setText("街")
        dialog.submit_button.click()
        assert dialog.table.selectionModel().selectedRows(1)[0].data() == "街"
        assert memory.entry(match.id).target_text == "街"
        def confirm():
            next(b for b in QApplication.activeModalWidget().buttons() if b.text() == strings.TM_REMOVE).click()

        QTimer.singleShot(0, confirm)
        dialog.remove_button.click()
        assert memory.entry(match.id) is None and model.rowCount() == 121
        assert not dialog.edit_button.isEnabled()
    finally:
        dialog.close()


def test_manager_reads_a_page_only_once_after_external_deletions(qapp, memory):
    for i in range(5):
        memory.add(f"今汐{i}", f"Jinhsi {i}", "en")
    dialog = TranslationMemoryDialog(memory)
    try:
        with sqlite3.connect(memory.path) as writer:
            writer.execute("DELETE FROM tm_entries")
        model = dialog.table.model()
        assert model.rowCount() == 5
        with patch.object(memory, "manager_page", wraps=memory.manager_page) as fetch:
            for row in range(5):
                for column in range(model.columnCount()):
                    assert model.index(row, column).data() is None
            fetch.assert_called_once()
        dialog.search_edit.setText("今汐")
        assert model.rowCount() == 0
    finally:
        dialog.close()


def test_manager_reports_skipped_database_ids_and_file_positions(qapp, memory, tmp_path, monkeypatch):
    memory.remove(memory.add("removed", "removed", "en").id)
    good = memory.add("good", "kept", "en")
    first = memory.add("<b>source</b>", "first", "en")
    second = memory.add("other", "second", "en")
    path = tmp_path / "memory.json"
    legacy = json.loads(memory.export_tm_json().data)
    legacy["entries"][1]["source_text"] += "\x01"
    legacy["entries"][2]["target_text"] += "\x02"
    with sqlite3.connect(memory.path) as db:
        db.execute("UPDATE tm_entries SET source_text = source_text || char(1) WHERE id = ?", (first.id,))
        db.execute("UPDATE tm_entries SET target_text = target_text || char(2) WHERE id = ?", (second.id,))

    dialog = TranslationMemoryDialog(memory)
    details = []
    monkeypatch.setattr(QDialog, "exec", lambda box: details.append(box.findChild(QPlainTextEdit).toPlainText()))

    def shown_rows():
        button = next(b for b in dialog.banner.findChildren(QPushButton)
                      if b.text() == strings.TM_SHOW_SKIPPED and b.parent())
        button.click()
        return details[-1].splitlines()

    try:
        assert dialog.export_path(path)
        assert len(tm.parse_tm_json_bytes(path.read_bytes())) == 1
        assert "已导出 1 条" in dialog.banner.message_text and "跳过 2 条" in dialog.banner.message_text
        assert shown_rows() == ["ID 3　<b>source</b>␁", "ID 4　other"]
        memory.remove(good.id)
        before = path.read_bytes()
        assert not dialog.export_path(path)
        assert path.read_bytes() == before and len(memory) == 2
        assert strings.TM_NO_EXPORTABLE in dialog.banner.message_text
        assert len(shown_rows()) == 2

        path.write_text(json.dumps(legacy), encoding="utf-8")
        assert dialog.import_path(path)
        assert len(memory) == 3
        assert "已合并 1 条" in dialog.banner.message_text and "跳过 2 条" in dialog.banner.message_text
        assert shown_rows() == ["第 2 条　<b>source</b>␁", "第 3 条　other"]
        legacy["entries"].pop(0)
        path.write_text(json.dumps(legacy), encoding="utf-8")
        assert not dialog.import_path(path)
        assert strings.TM_NO_IMPORTABLE in dialog.banner.message_text and len(memory) == 3
    finally:
        dialog.close()


def test_the_manager_dialog_writes_the_file_the_panel_reads(qapp, memory) -> None:
    dialog = TranslationMemoryDialog(memory)
    try:
        dialog.source_edit.setText("First line.")
        dialog.target_edit.setText("首句。")
        dialog.submit_button.click()
        assert len(memory) == 1 and memory.entries()[0].target_text == "首句。"
    finally:
        dialog.close()


# -- the reuse check -------------------------------------------------------------


def test_the_reuse_check_counts_fresh_stale_and_unmatched_segments(qapp, memory) -> None:
    async def scenario() -> None:
        source = "First line. Second line. Third line, +2."
        target = "甲句。"
        alignments = alignments_for(source, target, [("First line.", "甲句。"), ("Second line.", ""),
                                                     ("Third line, +2.", "")])
        memory.add("First line.", "甲句。", "en", next_source="Second line.", origin="human_confirmed",
                   terms_db_revision=REVISION)
        memory.add("Second line.", "乙句。", "en", prev_source="First line.", next_source="Third line, +2.",
                   origin="human_confirmed", terms_db_revision=REVISION)
        memory.add("Third line, +5.", "丙句，+5。", "en", prev_source="Second line.", origin="human_confirmed",
                   terms_db_revision=REVISION)
        view = ManuscriptView(ApiClient(None), translation_memory=memory)
        try:
            view.provenance.record_live_review_dictionary({"revision": REVISION})
            install(view, source, target, alignments=alignments)
            view._check_memory_reuse()
            summary = view.tm_panel.summary
            assert summary is not None
            # The first two match with their neighbours and verified revision; the third only references.
            assert (summary.fresh, summary.stale, summary.unmatched) == (2, 1, 0)
            assert summary.fillable == 1
            assert view.status_label.text() == strings.TM_PANEL_CHECK_SUMMARY.format(fresh=2, stale=1, unmatched=0)
            assert view.tm_panel.fill_button.text() == strings.TM_PANEL_CHECK_FILL.format(n=1)
            view._follow_caret()
            assert view.tm_panel.summary is summary

            # Filling writes the one empty target, as one edit that undo takes back,
            # and schedules local Layer 1 check asynchronously even when unconfigured.
            view._fill_from_memory()
            assert view._payload["target"] == "甲句。乙句。"
            assert view.status_label.text() == strings.TM_PANEL_CHECK_FILLED_CHECKING.format(n=1)
            assert view._controller.reviews.structure.phase == "running"
            task = view._controller.reviews.structure_task
            assert task is not None
            await task
            assert view._controller.reviews.structure.phase == "done"
            assert view.status_label.text() == strings.MANUSCRIPT_L1_SUMMARY.format(
                checked=2, segments=1, count=1
            )
            view.target_edit.setFocus()
            QTest.keyClick(view.target_edit, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
            assert view._payload["target"] == target
        finally:
            view.close()

    asyncio.run(scenario())


def test_the_reuse_check_writes_nothing_while_it_counts(qapp, memory) -> None:
    source, target, alignments = two_segments()
    memory.add("First line.", "首句。", "en", next_source="Second line.", origin="human_confirmed",
               terms_db_revision=REVISION)
    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        view.provenance.record_live_review_dictionary({"revision": REVISION})
        install(view, source, target, alignments=alignments)
        before = (len(memory), view._payload["target"], view.document_dirty)
        view._check_memory_reuse()
        assert view.tm_panel.summary.fresh == 1
        # The matching segment already has a translation: nothing is filled.
        assert view.tm_panel.summary.fillable == 0
        assert view.tm_panel.fill_button.text() == ""
        assert (len(memory), view._payload["target"], view.document_dirty) == before
    finally:
        view.close()


def test_homograph_encore_with_different_context_is_reference_only_never_batch_filled(qapp, memory) -> None:
    # Confirmed in character story context.
    memory.add("Encore!", "安可！", "en", prev_source="剧情对话：", next_source="她露出了微笑。",
               origin="human_confirmed", terms_db_revision=REVISION, game_version="3.7.0")
    # Current manuscript is a performance review with different neighbours.
    source = "演出评论开场。Encore! 观众鼓掌。"
    target = "Show intro."
    alignments = alignments_for(source, target, [
        ("演出评论开场。", "Show intro."),
        ("Encore!", ""),
        ("观众鼓掌。", ""),
    ])
    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        view.provenance.record_live_review_dictionary({"revision": REVISION, "game_version": "3.7.0"})
        install(view, source, target, alignments=alignments)
        view._check_memory_reuse()
        summary = view.tm_panel.summary
        assert summary is not None
        assert (summary.fresh, summary.stale, summary.unmatched) == (0, 1, 2)
        assert summary.fillable == 0
        assert view.tm_panel.fill_button.isHidden()
        assert view.tm_panel.fill_button.isVisible() is False

        # Manual adoption in the panel remains available as reference.
        view.segments_page.segment_list.setCurrentRow(1)
        view._refresh_tm_panel()
        assert len(view.tm_panel.matches) == 1
        assert view.tm_panel.matches[0].match_kind == tm.TM_MATCH_EXACT
        card = first_hit_text(view.tm_panel)
        assert strings.TM_MATCH_EXACT in card
        assert strings.TM_BADGE_REFERENCE_ONLY in card
        assert "安可！" in card
        apply_first_hit(view.tm_panel)
        assert "安可！" in view._payload["target"]

        # Moving Encore! to the end of the manuscript (prev matches, next disappeared) also stays reference-only.
        end_source = "剧情对话：Encore!"
        end_target = "Story line:"
        end_alignments = alignments_for(end_source, end_target, [("剧情对话：", "Story line:"), ("Encore!", "")])
        install(view, end_source, end_target, alignments=end_alignments)
        view._check_memory_reuse()
        assert view.tm_panel.summary.fresh == 0
        assert view.tm_panel.summary.stale == 1
        assert view.tm_panel.fill_button.isHidden()
    finally:
        view.close()


def test_provenance_unknown_shows_badge_and_never_enters_trusted_fill(qapp, memory) -> None:
    source, target, alignments = two_segments()
    # Stored without terms_db_revision -> provenance_unknown even if context matches.
    memory.add("Second line.", "乙句。", "en", prev_source="First line.", origin="human_confirmed")
    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        view.provenance.record_live_review_dictionary({"revision": REVISION, "source_commit": "c" * 40})
        install(view, source, target, alignments=alignments)
        view.segments_page.segment_list.setCurrentRow(1)
        view._refresh_tm_panel()
        match = view.tm_panel.matches[0]
        assert match.freshness == tm.TM_FRESHNESS_UNKNOWN
        assert match.needs_recheck is True
        assert tm.TM_STALE_PROVENANCE_UNKNOWN in match.stale_reasons
        card = first_hit_text(view.tm_panel)
        assert strings.TM_STALE_PROVENANCE_UNKNOWN in card
        assert strings.TM_MATCH_RECHECK.format(reasons=strings.TM_STALE_PROVENANCE_UNKNOWN) in card

        view._check_memory_reuse()
        assert view.tm_panel.summary.fresh == 0
        assert view.tm_panel.summary.stale == 1
        assert view.tm_panel.summary.fillable == 0
        assert view.tm_panel.fill_button.isHidden()
    finally:
        view.close()


def test_reconfirming_with_a_new_live_revision_overrides_basis_and_clears_old_game_version(
    qapp, memory
) -> None:
    source, target, alignments = two_segments()
    memory.add(
        "First line.", "甲句。", "en", next_source="Second line.",
        origin="human_confirmed", terms_db_revision=REVISION, game_version="3.7.0",
    )
    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        # Live review dictionary has source_commit but no explicit game_version -> _game_version() must be None.
        view._term_basis = {"dictionary": {"revision": REVISION, "source_commit": "c" * 40}}
        view.provenance.record_live_review_dictionary({"revision": OTHER_REVISION, "source_commit": "d" * 40})
        install(view, source, target, alignments=alignments)
        assert view.provenance.game_version() is None
        # Live review dictionary takes precedence over stale _term_basis in both view and controller.
        assert view.provenance.terms_db_revision() == OTHER_REVISION
        assert view.provenance.tm_provenance() == (OTHER_REVISION, None)

        view.segments_page.segment_list.setCurrentRow(0)
        view._refresh_tm_panel()
        view.tm_panel.confirm_button.click()
        (entry,) = memory.entries()
        assert entry.terms_db_revision == OTHER_REVISION
        assert entry.game_version is None
        (match,) = memory.lookup_segment("First line.", "en", next_source="Second line.",
                                         current_terms_db_revision=OTHER_REVISION)
        assert match.freshness == tm.TM_FRESHNESS_VERIFIED
    finally:
        view.close()


def test_overlong_neighbour_never_grants_context_exact_in_panel_or_reuse_check(qapp, memory) -> None:
    limit = tm.SOURCE_SCALARS[1]
    short = "First line."
    long_tail = "字" * (limit + 1)
    source = f"{short}\n\n{long_tail}"
    target = ""
    alignments = alignments_for(source, target, [(short, ""), (long_tail, "")])
    memory.add(short, "首句。", "en", origin="human_confirmed", terms_db_revision=REVISION)
    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        view.provenance.record_live_review_dictionary({"revision": REVISION})
        install(view, source, target, alignments=alignments)
        view.segments_page.segment_list.setCurrentRow(0)
        view._refresh_tm_panel()
        assert view.tm_panel.matches[0].match_kind == tm.TM_MATCH_EXACT
        view._check_memory_reuse()
        assert view.tm_panel.summary.fresh == 0
        assert view.tm_panel.summary.stale == 1
        assert view.tm_panel.fill_button.isHidden()
    finally:
        view.close()


def test_fill_from_memory_triggers_layer_one_structure_check_and_restarts_inflight_check(qapp, memory) -> None:
    async def scenario() -> None:
        source_commit = "d" * 40
        source = "First line. Second line."
        target = "甲句。"
        alignments = alignments_for(source, target, [("First line.", "甲句。"), ("Second line.", "")])
        memory.add("Second line.", "乙句。", "en", prev_source="First line.", origin="human_confirmed",
                   terms_db_revision=REVISION)

        requests: list[tuple[str, dict | None]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append((request.url.path, None))
            raise AssertionError(request.url.path)

        client = ApiClient(
            "https://example.invalid",
            token_provider=lambda: "test-token",
            _test_transport=httpx.MockTransport(handler),
        )
        view = ManuscriptView(client, translation_memory=memory)
        try:
            view.provenance.record_live_review_dictionary({"revision": REVISION, "source_commit": source_commit})
            install(view, source, target, alignments=alignments)
            # Start an in-flight Layer 1 check before filling; _fill_from_memory must restart it.
            assert view._controller.reviews.start_structure_check() is True
            prior_generation = view._controller.reviews.structure_generation
            view._check_memory_reuse()
            assert view.tm_panel.summary.fillable == 1
            view._fill_from_memory()
            assert view._controller.reviews.structure_generation > prior_generation
            assert view._payload["target"] == "甲句。乙句。"
            assert view.status_label.text() == strings.TM_PANEL_CHECK_FILLED_CHECKING.format(n=1)
            for _ in range(100):
                task = view._controller.reviews.structure_task
                if task is None or task.done():
                    break
                await asyncio.sleep(0.01)
            assert requests == []
            # Latest structure check covered the newly filled target and updated the status bar.
            assert view._controller.reviews.structure.phase == "done"
            assert view._controller.reviews.structure_views()[0].result is not None
            assert view.status_label.text() == strings.MANUSCRIPT_L1_CLEAN.format(checked=1)
            # Undo remains intact and reverts the batch fill cleanly.
            assert view._controller.edits.can_undo() is True
            view._undo_replace()
            assert view._payload["target"] == target
        finally:
            await client.aclose()
            view.close()

    asyncio.run(scenario())


def test_confirming_segment_beside_overlong_neighbour_stores_no_context(qapp, memory) -> None:
    overlong = "Tail " + "x" * 2001
    source = f"First line. Middle segment. {overlong}"
    target = "中段。尾段。"
    alignments = alignments_for(
        source,
        target,
        [("First line.", ""), ("Middle segment.", "中段。"), (overlong, "尾段。")],
    )
    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        view.provenance.record_live_review_dictionary({"revision": REVISION})
        install(view, source, target, alignments=alignments)
        view.segments_page.segment_list.setCurrentRow(1)
        active = view._active_segment_context()
        assert active is not None
        assert active.prev_source == "First line."
        assert active.next_unhashable is True
        view.tm_panel.confirm_button.click()

        assert len(memory) == 1
        entry = memory.entries()[0]
        assert entry.prev_source_hash is None
        assert entry.next_source_hash is None

        # Moving the segment to a boundary must only yield context-free exact, never auto-fill.
        new_source = "Other head. Middle segment."
        new_target = "他句。"
        new_alignments = alignments_for(new_source, new_target, [("Other head.", "他句。"), ("Middle segment.", "")])
        install(view, new_source, new_target, alignments=new_alignments)
        view._check_memory_reuse()
        assert view.tm_panel.summary.fillable == 0
        assert view.tm_panel.summary.stale == 1
        view.segments_page.segment_list.setCurrentRow(1)
        assert [m.match_kind for m in view.tm_panel.matches] == [tm.TM_MATCH_EXACT]
        assert view.tm_panel.fill_button.isHidden()
    finally:
        view.close()


def test_undoing_fill_during_inflight_layer_one_does_not_report_zero_checked(
    qapp, memory, hold_native_check
) -> None:

    async def scenario() -> None:
        source = "First line. Second line."
        target = "甲句。"
        alignments = alignments_for(source, target, [("First line.", "甲句。"), ("Second line.", "")])
        memory.add("Second line.", "乙句。", "en", prev_source="First line.", origin="human_confirmed",
                   terms_db_revision=REVISION)

        l1_started, release_l1 = hold_native_check()
        client = ApiClient("https://example.invalid")
        view = ManuscriptView(client, translation_memory=memory)
        try:
            view.provenance.record_live_review_dictionary({"revision": REVISION})
            install(view, source, target, alignments=alignments)
            view._check_memory_reuse()
            view._fill_from_memory()
            await asyncio.wait_for(l1_started.wait(), timeout=2.0)

            # User hits Ctrl+Z while the Layer 1 request for the filled target is still in flight.
            view._undo_replace()
            assert view._payload["target"] == target
            assert view.status_label.text() == strings.MANUSCRIPT_UNDONE

            task = view._controller.reviews.structure_task
            release_l1.set()
            if task is not None:
                await asyncio.wait_for(task, timeout=2.0)

            assert view._controller.reviews.structure.phase == "idle"
            assert view.status_label.text() == strings.MANUSCRIPT_UNDONE
            assert strings.MANUSCRIPT_L1_CLEAN.format(checked=0) not in view.status_label.text()
        finally:
            await client.aclose()
            view.close()

    asyncio.run(scenario())


def test_editing_during_inflight_layer_one_clears_running_status_when_stale_response_returns(
    qapp, memory, hold_native_check
) -> None:

    async def scenario() -> None:
        source = "First line. Second line."
        target = "甲句。"
        alignments = alignments_for(source, target, [("First line.", "甲句。"), ("Second line.", "")])
        memory.add("Second line.", "乙句。", "en", prev_source="First line.", origin="human_confirmed",
                   terms_db_revision=REVISION)

        l1_started, release_l1 = hold_native_check()
        client = ApiClient("https://example.invalid")
        view = ManuscriptView(client, translation_memory=memory)
        try:
            view.provenance.record_live_review_dictionary({"revision": REVISION})
            install(view, source, target, alignments=alignments)
            view._check_memory_reuse()
            view._fill_from_memory()
            assert strings.TM_AUTO_CHECK_RUNNING in view.status_label.text()
            await asyncio.wait_for(l1_started.wait(), timeout=2.0)

            # Edit one character while Layer 1 is still in flight; the status bar still shows the progress text.
            view.target_edit.textCursor().insertText("！")
            view._refresh_derived()
            assert strings.TM_AUTO_CHECK_RUNNING in view.status_label.text()

            task = view._controller.reviews.structure_task
            release_l1.set()
            if task is not None:
                await asyncio.wait_for(task, timeout=2.0)

            assert view._controller.reviews.structure.phase == "idle"
            assert strings.TM_AUTO_CHECK_RUNNING not in view.status_label.text()
            assert view.status_label.text() == strings.MANUSCRIPT_L1_NOT_RUN
            assert strings.MANUSCRIPT_L1_NOT_RUN in view.layers_card.l1_status.text()
        finally:
            await client.aclose()
            view.close()

    asyncio.run(scenario())


def test_undoing_fill_during_inflight_layer_one_failure_keeps_undo_status(
    qapp, memory, hold_native_check
) -> None:

    async def scenario() -> None:
        source = "First line. Second line."
        target = "甲句。"
        alignments = alignments_for(source, target, [("First line.", "甲句。"), ("Second line.", "")])
        memory.add("Second line.", "乙句。", "en", prev_source="First line.", origin="human_confirmed",
                   terms_db_revision=REVISION)

        l1_started, release_l1 = hold_native_check(fail=True)
        client = ApiClient("https://example.invalid")
        view = ManuscriptView(client, translation_memory=memory)
        try:
            view.provenance.record_live_review_dictionary({"revision": REVISION})
            install(view, source, target, alignments=alignments)
            view._check_memory_reuse()
            view._fill_from_memory()
            await asyncio.wait_for(l1_started.wait(), timeout=2.0)

            view._undo_replace()
            assert view._payload["target"] == target
            assert view.status_label.text() == strings.MANUSCRIPT_UNDONE

            task = view._controller.reviews.structure_task
            release_l1.set()
            if task is not None:
                await asyncio.wait_for(task, timeout=2.0)

            assert view._controller.reviews.structure.phase == "idle"
            assert view._controller.reviews.structure.error is None
            assert view.status_label.text() == strings.MANUSCRIPT_UNDONE
        finally:
            await client.aclose()
            view.close()

    asyncio.run(scenario())


# -- live service provenance vs historical workfiles (MY-491 §5.1) --------------


def _meta_payload(
    *,
    schema_version: str = "1",
    source_commit: str = "a" * 40,
    term_count: int = 42,
    source_game_version: str | None = "3.7.0",
    request_id: str = "req-meta",
) -> dict:
    payload = {
        "service_version": "0.32.0",
        "api_version": "v1",
        "schema_version": schema_version,
        "source_profile": "official",
        "source_commit": source_commit,
        "term_count": term_count,
        "llm_configured": True,
        "request_id": request_id,
    }
    if source_game_version is not None:
        payload["source_game_version"] = source_game_version
    return payload


def _review_response(
    source: str,
    target: str,
    *,
    schema_version: str = "1",
    source_commit: str = "a" * 40,
    term_count: int = 42,
    revision: str = REVISION,
    request_id: str = "req-review",
) -> dict:
    return {
        "request_id": request_id,
        "source_revision": hashlib.sha256(source.encode("utf-8")).hexdigest(),
        "target_revision": hashlib.sha256(target.encode("utf-8")).hexdigest(),
        "rule_version": "review-v2",
        "matcher_revision": "a" * 64,
        "dictionary": {
            "schema_version": schema_version,
            "source_commit": source_commit,
            "term_count": term_count,
            "revision": revision,
        },
        "coverage": {"evaluated": 0, "not_evaluated": 0, "rules": ["review.term_pair", "review.sentence_meaning"]},
        "findings": [],
        "truncated": False,
    }


def _historical_workfile_payload(source: str, target: str, alignments: list[dict], *, old_revision: str) -> dict:
    doc = empty_workfile()
    doc.update(source=source, target=target, direction="en", alignments=alignments)
    old_report = _review_response(source, target, source_commit="0" * 40, term_count=10, revision=old_revision)
    doc["history"] = [
        {
            "source": source,
            "target": target,
            "direction": "en",
            "alignments": alignments,
            "report": old_report,
        }
    ]
    return doc


def test_historical_workfile_revision_never_counts_as_live_service_provenance(qapp, tmp_path, memory) -> None:
    """Scenario (b): opening a historical .wuwaterm with old report.dictionary.revision
    must NOT treat that old revision as the live server's dictionary revision."""
    from wuwaterm_client.manuscript import save_workfile

    source = "First line. Second line."
    target = "甲句。"
    alignments = alignments_for(source, target, [("First line.", "甲句。"), ("Second line.", "")])
    memory.add(
        "Second line.", "乙句。", "en", prev_source="First line.",
        origin="human_confirmed", terms_db_revision=OTHER_REVISION, game_version="3.6.0",
    )

    workfile_path = tmp_path / "historical.wuwaterm"
    save_workfile(workfile_path, _historical_workfile_payload(source, target, alignments, old_revision=OTHER_REVISION))

    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        assert view.open_path(workfile_path) is True
        # Even if a historical report is held/inspected on the view, live revision stays None.
        view._show_term_report(view._payload["history"][-1]["report"])
        assert view.provenance.terms_db_revision() is None
        assert view.provenance.tm_provenance() == (None, None)

        view._show_track(TRACK_SEGMENTS)
        view.segments_page.segment_list.setCurrentRow(1)
        view._open_inspector(view.memory_scroll)
        view._refresh_tm_panel()
        assert len(view.tm_panel.matches) == 1
        match = view.tm_panel.matches[0]
        assert match.freshness == tm.TM_FRESHNESS_UNKNOWN
        assert match.freshness != tm.TM_FRESHNESS_VERIFIED

        view._check_memory_reuse()
        assert view.tm_panel.summary.fresh == 0
        assert view.tm_panel.summary.fillable == 0
        assert view.tm_panel.fill_button.isHidden()

        # Confirming segment 0 does NOT stamp the historical file's OTHER_REVISION onto the new TM row.
        view.segments_page.segment_list.setCurrentRow(0)
        view._refresh_tm_panel()
        view.tm_panel.confirm_button.click()
        new_entry = next(e for e in memory.entries() if e.source_text == "First line.")
        assert new_entry.terms_db_revision is None
    finally:
        view.close()


def test_live_meta_game_version_change_marks_old_entries_known_stale_before_review(qapp, tmp_path, memory) -> None:
    """Scenario (c): live /v1/meta reporting source_game_version='3.7.0' makes old '3.6.0'
    entries known_stale (game_version_changed) immediately, even before any live /v1/reviews."""
    from wuwaterm_client.api import MetaResult
    from wuwaterm_client.manuscript import save_workfile

    source = "First line. Second line."
    target = "甲句。"
    alignments = alignments_for(source, target, [("First line.", "甲句。"), ("Second line.", "")])
    memory.add(
        "Second line.", "乙句。", "en", prev_source="First line.",
        origin="human_confirmed", terms_db_revision=OTHER_REVISION, game_version="3.6.0",
    )
    workfile_path = tmp_path / "historical_360.wuwaterm"
    save_workfile(workfile_path, _historical_workfile_payload(source, target, alignments, old_revision=OTHER_REVISION))

    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        assert view.open_path(workfile_path) is True
        view.set_service_meta(
            MetaResult.from_json(_meta_payload(source_commit="b" * 40, term_count=55, source_game_version="3.7.0"))
        )
        assert view.provenance.tm_provenance() == (None, "3.7.0")

        view._show_track(TRACK_SEGMENTS)
        view.segments_page.segment_list.setCurrentRow(1)
        view._open_inspector(view.memory_scroll)
        view._refresh_tm_panel()
        match = view.tm_panel.matches[0]
        assert match.freshness == tm.TM_FRESHNESS_STALE
        assert tm.TM_STALE_GAME_VERSION in match.stale_reasons
        assert strings.TM_STALE_GAME in first_hit_text(view.tm_panel)

        view._check_memory_reuse()
        assert view.tm_panel.summary.fresh == 0
        assert view.tm_panel.summary.stale == 1
        assert view.tm_panel.summary.fillable == 0
    finally:
        view.close()


@pytest.mark.parametrize(
    "changed_field",
    [
        {"schema_version": "2"},
        {"source_commit": "f" * 40},
        {"term_count": 999},
    ],
)
def test_live_meta_dictionary_fingerprint_change_invalidates_live_review_dictionary(
    qapp, memory, changed_field
) -> None:
    """Scenario (d): when /v1/meta reports a change in (schema_version, source_commit, term_count),
    any previously recorded _live_review_dictionary is invalidated and old entries stop being verified_fresh."""
    from wuwaterm_client.api import MetaResult

    source, target, alignments = two_segments()
    memory.add(
        "First line.", "甲句。", "en", next_source="Second line.",
        origin="human_confirmed", terms_db_revision=REVISION, game_version="3.7.0",
    )
    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        initial_meta = _meta_payload(schema_version="1", source_commit="a" * 40, term_count=42, source_game_version="3.7.0")
        view.set_service_meta(MetaResult.from_json(initial_meta))
        view.provenance.record_live_review_dictionary({
            "schema_version": "1",
            "source_commit": "a" * 40,
            "term_count": 42,
            "revision": REVISION,
        })
        install(view, source, target, alignments=alignments)
        view.segments_page.segment_list.setCurrentRow(0)
        view._refresh_tm_panel()
        assert view.tm_panel.matches[0].freshness == tm.TM_FRESHNESS_VERIFIED

        updated_meta = {**initial_meta, **changed_field}
        view.set_service_meta(MetaResult.from_json(updated_meta))
        assert view.provenance.live_review_dictionary is None
        assert view.provenance.terms_db_revision() is None
        assert view.tm_panel.matches[0].freshness == tm.TM_FRESHNESS_UNKNOWN
    finally:
        view.close()


def test_startup_silent_meta_and_live_review_end_to_end_tm_confirm_and_reuse(
    qapp, tmp_path, monkeypatch, memory
) -> None:
    """Scenario (e): MainWindow starting on ManuscriptView silently fetches /v1/meta; after a live
    /v1/reviews with matching fingerprint, confirming writes both terms_db_revision and game_version
    and enables verified_fresh batch fill and incremental translation skip."""
    from wuwaterm_client import config as config_module
    from wuwaterm_client.ui import main_window as main_window_module
    from wuwaterm_client.ui import status_view as status_view_module

    async def scenario() -> None:
        monkeypatch.setattr(config_module, "app_data_dir", lambda: tmp_path)
        monkeypatch.setattr(main_window_module, "has_token", lambda: True)
        monkeypatch.setattr(status_view_module, "read_token", lambda: "wtd1.test")
        monkeypatch.setattr(status_view_module, "active_backend_name", lambda: "MemoryKeyring")

        commit = "e" * 40
        asked: list[str] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            asked.append(request.url.path)
            body = json.loads(request.content) if request.content else None
            if request.url.path == "/v1/meta":
                return httpx.Response(200, json=_meta_payload(
                    schema_version="1", source_commit=commit, term_count=42, source_game_version="3.7.0",
                ))
            if request.url.path == "/v1/capabilities":
                return httpx.Response(200, json={"api_version": "v1", "capabilities": ["document-translation-v1"], "request_id": "caps"})
            if request.url.path == "/v1/reviews":
                return httpx.Response(200, json=_review_response(
                    body["source"], body["target"],
                    schema_version="1", source_commit=commit, term_count=42, revision=REVISION,
                ))
            if request.url.path == "/v1/documents/translations":
                return ds.answer(request, lambda text: f"[MT:{text}]")
            raise AssertionError(f"unexpected path: {request.url.path}")

        client = ApiClient(
            "https://api.example.invalid",
            token_provider=lambda: "wtd1.test",
            _test_transport=httpx.MockTransport(handler),
        )
        monkeypatch.setattr(main_window_module.ApiClient, "from_config", classmethod(lambda cls, _cfg: client))
        monkeypatch.setattr(main_window_module, "open_translation_memory", lambda: memory)

        window = MainWindow(ClientConfig(base_url="https://api.example.invalid"))
        try:
            # Startup stays on ManuscriptView and silently triggers GET /v1/meta.
            await asyncio.sleep(0)
            if window.status_view._task is not None:
                await asyncio.wait_for(window.status_view._task, timeout=2.0)

            assert "/v1/meta" in asked
            assert window._meta is not None
            assert window._meta.source_game_version == "3.7.0"
            assert window.manuscript_view.provenance.tm_provenance() == (None, "3.7.0")

            # Run live document /v1/reviews in this session.
            view = window.manuscript_view
            source, target, alignments = two_segments()
            install(view, source, target, alignments=alignments)
            view._start_review()
            assert view._controller.reviews.task is not None
            await asyncio.wait_for(view._controller.reviews.task, timeout=2.0)
            await asyncio.sleep(0)

            assert view.provenance.tm_provenance() == (REVISION, "3.7.0")
            view.segments_page.segment_list.setCurrentRow(0)
            view._open_inspector(view.memory_scroll)
            view._refresh_tm_panel()
            view.tm_panel.confirm_button.click()

            (entry,) = memory.entries()
            assert entry.terms_db_revision == REVISION
            assert entry.game_version == "3.7.0"

            # Same dictionary + same game version -> verified_fresh and reusable in incremental translation.
            source2 = "First line. Second line."
            target2 = ""
            align2 = alignments_for(source2, target2, [("First line.", ""), ("Second line.", "")])
            install(view, source2, target2, alignments=align2)
            view.segments_page.segment_list.setCurrentRow(0)
            view._refresh_tm_panel()
            assert view.tm_panel.matches[0].freshness == tm.TM_FRESHNESS_VERIFIED

            view._check_memory_reuse()
            assert view.tm_panel.summary.fresh == 1
            assert view.tm_panel.summary.fillable == 1

            # Incremental translation skips segment 0 via TM and only sends segment 1 to /v1/documents/translations.
            translate_calls_before = asked.count("/v1/documents/translations")
            view._controller.translator.start_translation()
            if view._controller.translator.translate_task is not None:
                await asyncio.wait_for(view._controller.translator.translate_task, timeout=2.0)
            assert asked.count("/v1/documents/translations") == translate_calls_before + 1
            assert "首句。" in view._payload["target"] or "甲句。" in view._payload["target"]
            assert "[MT:Second line.]" in view._payload["target"]

            # Also verify long-manuscript segment-mode check_term records _live_review_dictionary.
            long_seg0 = "Long segment zero. " + ("x" * 1000)
            long_seg1 = "Long segment one. " + ("y" * 1000)
            long_source = f"{long_seg0}\n\n{long_seg1}"
            long_target = "甲长段。\n\n乙长段。"
            long_align = alignments_for(long_source, long_target, [(long_seg0, "甲长段。"), (long_seg1, "乙长段。")])
            view.set_service_meta(None)
            assert view.provenance.terms_db_revision() is None
            view.set_service_meta(
                MetaResult.from_json(_meta_payload(
                    schema_version="1", source_commit=commit, term_count=42, source_game_version="3.7.0",
                ))
            )
            install(view, long_source, long_target, alignments=long_align)
            err = await view._controller.reviews.check_term(
                0, view._controller.reviews.semantic_generation, view._controller.edits.dispatch_keys())
            assert err is None
            assert view.provenance.tm_provenance() == (REVISION, "3.7.0")
        finally:
            await client.aclose()
            window.manuscript_view._controller.edits.mark_saved()
            window.close()

    asyncio.run(scenario())


def test_endpoint_change_clears_live_provenance_and_blocks_late_old_meta_reply(
    qapp, tmp_path, monkeypatch, memory
) -> None:
    """Scenario (f): switching endpoint clears _meta / _live_review_dictionary at once,
    drops a slow in-flight /v1/meta from the old endpoint via generation guard, and clearing
    the endpoint or credential leaves live provenance empty."""
    from wuwaterm_client import config as config_module
    from wuwaterm_client.ui import main_window as main_window_module
    from wuwaterm_client.ui import status_view as status_view_module

    async def scenario() -> None:
        monkeypatch.setattr(config_module, "app_data_dir", lambda: tmp_path)
        monkeypatch.setattr(main_window_module, "has_token", lambda: True)
        monkeypatch.setattr(status_view_module, "read_token", lambda: "wtd1.test")
        monkeypatch.setattr(status_view_module, "active_backend_name", lambda: "MemoryKeyring")
        monkeypatch.setattr(ClientConfig, "save", lambda self: None)

        old_meta_started = asyncio.Event()
        release_old_meta = asyncio.Event()
        calls: list[str] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            host = request.url.host
            calls.append(f"{host}{request.url.path}")
            if request.url.path == "/v1/meta":
                if host == "old.example.invalid":
                    if calls.count("old.example.invalid/v1/meta") >= 2:
                        old_meta_started.set()
                        await release_old_meta.wait()
                    return httpx.Response(200, json=_meta_payload(
                        source_commit="1" * 40, term_count=10, source_game_version="3.6.0", request_id="meta-old",
                    ))
                return httpx.Response(200, json=_meta_payload(
                    source_commit="2" * 40, term_count=20, source_game_version="3.8.0", request_id="meta-new",
                ))
            raise AssertionError(f"unexpected request: {request.url}")

        client = ApiClient(
            "https://old.example.invalid",
            token_provider=lambda: "wtd1.test",
            _test_transport=httpx.MockTransport(handler),
        )
        monkeypatch.setattr(main_window_module.ApiClient, "from_config", classmethod(lambda cls, _cfg: client))
        monkeypatch.setattr(main_window_module, "open_translation_memory", lambda: memory)

        window = MainWindow(ClientConfig(base_url="https://old.example.invalid"))
        try:
            # Wait for initial startup meta.
            await asyncio.sleep(0)
            if window.status_view._task is not None:
                await asyncio.wait_for(window.status_view._task, timeout=2.0)
            assert window.manuscript_view.provenance.game_version() == "3.6.0"

            # Record live review provenance on old endpoint.
            window.manuscript_view.provenance.record_live_review_dictionary({
                "schema_version": "1",
                "source_commit": "1" * 40,
                "term_count": 10,
                "revision": REVISION,
            })
            assert window.manuscript_view.provenance.terms_db_revision() == REVISION

            # Start a slow manual meta refresh on old endpoint, then switch to new endpoint mid-flight.
            window.status_view._on_refresh_clicked()
            old_task = window.status_view._task
            await asyncio.wait_for(old_meta_started.wait(), timeout=2.0)

            # Switch to a new endpoint mid-flight -> immediately clears all live provenance.
            new_meta_started = asyncio.Event()
            release_new_meta = asyncio.Event()

            async def handler_with_new_gate(request: httpx.Request) -> httpx.Response:
                host = request.url.host
                calls.append(f"{host}{request.url.path}")
                if request.url.path == "/v1/meta":
                    if host == "old.example.invalid":
                        old_meta_started.set()
                        await release_old_meta.wait()
                        return httpx.Response(200, json=_meta_payload(
                            source_commit="1" * 40, term_count=10, source_game_version="3.6.0", request_id="meta-old",
                        ))
                    new_meta_started.set()
                    await release_new_meta.wait()
                    return httpx.Response(200, json=_meta_payload(
                        source_commit="2" * 40, term_count=20, source_game_version="3.8.0", request_id="meta-new",
                    ))
                raise AssertionError(f"unexpected request: {request.url}")

            client._client._transport = httpx.MockTransport(handler_with_new_gate)

            window._apply_settings(ClientConfig(base_url="https://new.example.invalid"))
            assert window._meta is None
            assert window.manuscript_view.provenance.service_meta is None
            assert window.manuscript_view.provenance.live_review_dictionary is None
            assert window.manuscript_view.provenance.tm_provenance() == (None, None)

            # Release the slow old-endpoint response; generation guard must drop it before new endpoint answers.
            release_old_meta.set()
            if old_task is not None:
                await asyncio.gather(old_task, return_exceptions=True)
            assert window._meta is None
            assert window.manuscript_view.provenance.service_meta is None
            assert window.manuscript_view.provenance.tm_provenance() == (None, None)

            # Now allow the new endpoint's silent /v1/meta to complete.
            await asyncio.wait_for(new_meta_started.wait(), timeout=2.0)
            release_new_meta.set()
            if window.status_view._task is not None:
                await asyncio.wait_for(window.status_view._task, timeout=2.0)
            assert window._meta is not None
            assert window._meta.source_game_version == "3.8.0"
            assert window.manuscript_view.provenance.tm_provenance() == (None, "3.8.0")

            # Removing the credential via Settings also clears live provenance immediately.
            from PySide6.QtWidgets import QDialog

            token_present = True
            monkeypatch.setattr(main_window_module, "has_token", lambda: token_present)

            class _CredentialClearedDialog:
                def __init__(self, *args, **kwargs):
                    pass

                def exec(self):
                    nonlocal token_present
                    token_present = False
                    return QDialog.DialogCode.Rejected

            monkeypatch.setattr(main_window_module, "SettingsDialog", _CredentialClearedDialog)
            window._on_settings_clicked()
            assert window._meta is None
            assert window.manuscript_view.provenance.service_meta is None
            assert window.manuscript_view.provenance.tm_provenance() == (None, None)
        finally:
            await client.aclose()
            window.manuscript_view._controller.edits.mark_saved()
            window.close()

    asyncio.run(scenario())


def test_late_old_review_after_newer_meta_and_503_refetch_preserves_meta_and_blocks_reuse(
    qapp, tmp_path, monkeypatch, memory
) -> None:
    """Finding 1: 3.7.0 /v1/meta arrives before a late old-dictionary /v1/reviews,
    and the triggered silent refetch fails with 503. Must retain 3.7.0 _service_meta,
    refuse the stale review dictionary, keep TM known_stale, and never batch-fill."""
    from wuwaterm_client import config as config_module
    from wuwaterm_client.ui import main_window as main_window_module
    from wuwaterm_client.ui import status_view as status_view_module

    async def scenario() -> None:
        monkeypatch.setattr(config_module, "app_data_dir", lambda: tmp_path)
        monkeypatch.setattr(main_window_module, "has_token", lambda: True)
        monkeypatch.setattr(status_view_module, "read_token", lambda: "wtd1.test")
        monkeypatch.setattr(status_view_module, "active_backend_name", lambda: "MemoryKeyring")

        memory.add(
            "Second line.", "乙句。", "en", prev_source="First line.",
            origin="human_confirmed", terms_db_revision=OTHER_REVISION, game_version="3.6.0",
        )
        meta_calls = 0
        review_started = asyncio.Event()
        release_review = asyncio.Event()

        async def handler(request: httpx.Request) -> httpx.Response:
            nonlocal meta_calls
            body = json.loads(request.content) if request.content else None
            if request.url.path == "/v1/meta":
                meta_calls += 1
                if meta_calls == 1:
                    return httpx.Response(200, json=_meta_payload(
                        source_commit="b" * 40, term_count=55, source_game_version="3.7.0", request_id="meta-370",
                    ))
                return httpx.Response(503, json={"error": {"code": "service_unavailable", "message": "down"}})
            if request.url.path == "/v1/capabilities":
                return httpx.Response(200, json={"api_version": "v1", "capabilities": ["document-translation-v1"], "request_id": "caps"})
            if request.url.path == "/v1/reviews":
                review_started.set()
                await release_review.wait()
                return httpx.Response(200, json=_review_response(
                    body["source"], body["target"],
                    source_commit="0" * 40, term_count=10, revision=OTHER_REVISION, request_id="rev-old",
                ))
            raise AssertionError(f"unexpected path: {request.url.path}")

        client = ApiClient(
            "https://api.example.invalid",
            token_provider=lambda: "wtd1.test",
            _test_transport=httpx.MockTransport(handler),
        )
        monkeypatch.setattr(main_window_module.ApiClient, "from_config", classmethod(lambda cls, _cfg: client))
        monkeypatch.setattr(main_window_module, "open_translation_memory", lambda: memory)

        window = MainWindow(ClientConfig(base_url="https://api.example.invalid"))
        try:
            await asyncio.sleep(0)
            if window.status_view._task is not None:
                await asyncio.wait_for(window.status_view._task, timeout=2.0)
            assert window.manuscript_view.provenance.game_version() == "3.7.0"

            view = window.manuscript_view
            source, target, alignments = two_segments()
            install(view, source, target, alignments=alignments)
            view._start_review()
            await asyncio.wait_for(review_started.wait(), timeout=2.0)

            release_review.set()
            if view._controller.reviews.task is not None:
                await asyncio.wait_for(view._controller.reviews.task, timeout=2.0)
            await asyncio.sleep(0)
            if window.status_view._task is not None:
                await asyncio.wait_for(window.status_view._task, timeout=2.0)

            # Refetch failed with 503, yet 3.7.0 is preserved and old dictionary is rejected.
            assert meta_calls >= 2
            assert window._meta is not None and window._meta.source_game_version == "3.7.0"
            assert view.provenance.service_meta is not None and view.provenance.service_meta.source_game_version == "3.7.0"
            assert view.provenance.live_review_dictionary is None
            assert view.provenance.tm_provenance() == (None, "3.7.0")

            view.segments_page.segment_list.setCurrentRow(1)
            view._open_inspector(view.memory_scroll)
            view._refresh_tm_panel()
            assert view.tm_panel.matches[0].freshness == tm.TM_FRESHNESS_STALE
            view._check_memory_reuse()
            assert view.tm_panel.summary.fresh == 0
            assert view.tm_panel.summary.fillable == 0
            assert view.tm_panel.fill_button.isHidden()
        finally:
            await client.aclose()
            window.manuscript_view._controller.edits.mark_saved()
            window.close()

    asyncio.run(scenario())


def test_same_origin_token_replacement_advances_review_generations_and_blocks_inflight_writeback(
    qapp, tmp_path, monkeypatch, memory
) -> None:
    """Finding 2: replacing a stored token on the same endpoint clears live provenance,
    advances both review generations so in-flight document/segment reviews cannot write back,
    and refreshes /v1/meta under the new token."""
    from PySide6.QtWidgets import QDialog

    from wuwaterm_client import config as config_module
    from wuwaterm_client.ui import main_window as main_window_module
    from wuwaterm_client.ui import status_view as status_view_module

    async def scenario() -> None:
        current_token = "tok-A"
        monkeypatch.setattr(config_module, "app_data_dir", lambda: tmp_path)
        monkeypatch.setattr(main_window_module, "has_token", lambda: bool(current_token))
        monkeypatch.setattr(main_window_module, "read_token", lambda: current_token)
        monkeypatch.setattr(status_view_module, "read_token", lambda: current_token)
        monkeypatch.setattr(status_view_module, "active_backend_name", lambda: "MemoryKeyring")

        meta_tokens: list[str] = []
        review_started = asyncio.Event()
        release_review = asyncio.Event()

        async def handler(request: httpx.Request) -> httpx.Response:
            auth = request.headers.get("Authorization", "")
            body = json.loads(request.content) if request.content else None
            if request.url.path == "/v1/meta":
                meta_tokens.append(auth)
                gv = "3.6.0" if auth.endswith("tok-A") else "3.7.0"
                return httpx.Response(200, json=_meta_payload(
                    source_commit="a" * 40, term_count=42, source_game_version=gv,
                ))
            if request.url.path == "/v1/capabilities":
                return httpx.Response(200, json={"api_version": "v1", "capabilities": ["document-translation-v1"], "request_id": "caps"})
            if request.url.path == "/v1/reviews":
                review_started.set()
                await release_review.wait()
                return httpx.Response(200, json=_review_response(
                    body["source"], body["target"],
                    source_commit="a" * 40, term_count=42, revision=OTHER_REVISION,
                ))
            raise AssertionError(f"unexpected path: {request.url.path}")

        client = ApiClient(
            "https://api.example.invalid",
            token_provider=lambda: current_token,
            _test_transport=httpx.MockTransport(handler),
        )
        monkeypatch.setattr(main_window_module.ApiClient, "from_config", classmethod(lambda cls, _cfg: client))
        monkeypatch.setattr(main_window_module, "open_translation_memory", lambda: memory)

        window = MainWindow(ClientConfig(base_url="https://api.example.invalid"))
        try:
            await asyncio.sleep(0)
            if window.status_view._task is not None:
                await asyncio.wait_for(window.status_view._task, timeout=2.0)
            assert window.manuscript_view.provenance.game_version() == "3.6.0"

            view = window.manuscript_view
            source, target, alignments = two_segments()
            install(view, source, target, alignments=alignments)

            # Start both an in-flight document review AND a segment-mode check_term under tok-A.
            view._start_review()
            old_review_task = view._controller.reviews.task
            await asyncio.wait_for(review_started.wait(), timeout=2.0)

            long_seg0 = "Segment zero. " + ("x" * 1050)
            long_seg1 = "Segment one. " + ("z" * 1050)
            long_tgt0 = "甲长段。" + ("y" * 1050)
            long_tgt1 = "乙长段。" + ("w" * 1050)
            long_view_payload = empty_workfile()
            long_view_payload.update(
                source=f"{long_seg0}\n\n{long_seg1}",
                target=f"{long_tgt0}\n\n{long_tgt1}",
                direction="en",
            )
            view._controller.edits.open_document(long_view_payload)
            assert view._controller.edits.records(view._term_basis) is not None
            review_started.clear()
            seg_task = asyncio.ensure_future(
                view._controller.reviews.check_term(
                0, view._controller.reviews.semantic_generation, view._controller.edits.dispatch_keys())
            )
            await asyncio.wait_for(review_started.wait(), timeout=2.0)

            doc_gen_before = view._controller.reviews.generation
            seg_gen_before = view._controller.reviews.semantic_generation
            meta_gen_before = window.status_view._generation

            # Replace tok-A -> tok-B via SettingsDialog (same endpoint, has_token stays True).
            class _ReplaceTokenDialog:
                def __init__(self, *args, **kwargs):
                    self.credential_modified = False

                def exec(self):
                    nonlocal current_token
                    current_token = "tok-B"
                    self.credential_modified = True
                    return QDialog.DialogCode.Rejected

            monkeypatch.setattr(main_window_module, "SettingsDialog", _ReplaceTokenDialog)
            window._on_settings_clicked()

            assert window._meta is None
            assert view.provenance.service_meta is None
            assert view.provenance.live_review_dictionary is None
            assert view._controller.reviews.generation > doc_gen_before
            assert view._controller.reviews.semantic_generation > seg_gen_before
            assert window.status_view._generation > meta_gen_before

            # Complete both pre-change reviews and wait for the replacement silent meta.
            release_review.set()
            await asyncio.gather(
                *(t for t in (old_review_task, seg_task) if t is not None),
                return_exceptions=True,
            )
            if window.status_view._task is not None:
                await asyncio.wait_for(window.status_view._task, timeout=2.0)

            assert view.provenance.live_review_dictionary is None
            assert window._meta is not None and window._meta.source_game_version == "3.7.0"
            assert meta_tokens[-1] == "Bearer tok-B"
        finally:
            await client.aclose()
            window.manuscript_view._controller.edits.mark_saved()
            window.close()

    asyncio.run(scenario())


def test_status_view_manual_refresh_never_sticks_loading_when_silent_refresh_requested(qapp) -> None:
    """Finding 3: a manual refresh in flight must preserve visible completion/error
    feedback even if a silent refresh is requested concurrently."""
    from wuwaterm_client.ui.status_view import StatusView

    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        fail_next = False

        async def handler(request: httpx.Request) -> httpx.Response:
            started.set()
            await release.wait()
            if fail_next:
                return httpx.Response(503, json={
                    "error": {"code": "service_unavailable", "message": "down"},
                    "request_id": "req-503",
                })
            return httpx.Response(200, json=_meta_payload(source_game_version="3.7.0"))

        client = ApiClient(
            "https://api.example.invalid",
            token_provider=lambda: "wtd1.test",
            _test_transport=httpx.MockTransport(handler),
        )
        view = StatusView(client)
        try:
            # Case 1: manual refresh succeeds after concurrent silent request.
            view._on_refresh_clicked()
            await asyncio.wait_for(started.wait(), timeout=2.0)
            assert view.status_label.text() == strings.STATUS_LOADING
            view.refresh_meta(silent=True)
            release.set()
            if view._task is not None:
                await asyncio.wait_for(view._task, timeout=2.0)
            assert view.status_label.text() == strings.STATUS_BAR_DONE

            # Case 2: silent refresh keeps refresh_button enabled, promoted by click(), then fails with 503.
            started.clear()
            release.clear()
            fail_next = True
            view.refresh_meta(silent=True)
            await asyncio.wait_for(started.wait(), timeout=2.0)
            assert view.refresh_button.isEnabled() is True
            view.refresh_button.click()
            assert view.refresh_button.isEnabled() is False
            assert view.status_label.text() == strings.STATUS_LOADING
            release.set()
            if view._task is not None:
                await asyncio.wait_for(view._task, timeout=2.0)
            assert view.status_label.text() != strings.STATUS_LOADING
            assert view._banner.is_showing() is True
        finally:
            await client.aclose()
            view.close()

    asyncio.run(scenario())


def test_invalid_game_version_with_nul_or_surrogate_never_breaks_healthy_tm(qapp, memory) -> None:
    """Finding 4: NUL / lone surrogates / overlong game_version values normalize to None
    before reaching TranslationMemory, so a healthy TM is never reported as broken."""
    source, target, alignments = two_segments()
    memory.add("First line.", "首句。", "en", next_source="Second line.", origin="human_confirmed",
               terms_db_revision=REVISION)
    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        view.provenance.record_live_review_dictionary({"revision": REVISION})
        install(view, source, target, alignments=alignments)
        view.segments_page.segment_list.setCurrentRow(0)

        for bad_version in ("3.7.0\x00", "3.7.\ud800", "v" * 129):
            view.set_service_meta(MetaResult(
                service_version="0.4.0",
                api_version="v1",
                schema_version="1",
                source_profile="official",
                source_commit="a" * 40,
                term_count=42,
                llm_configured=True,
                request_id="req-bad-gv",
                source_game_version=bad_version,
            ))
            assert view.provenance.game_version() is None
            view._refresh_tm_panel()
            assert strings.TM_PANEL_UNUSABLE.split("{")[0] not in view.tm_panel.notice_label.text()
            view._check_memory_reuse()
            assert view.tm_panel.summary is not None
            view.tm_panel.confirm_button.click()
            assert strings.TM_PANEL_CONFIRM_FAILED.split("{")[0] not in view.status_label.text()
    finally:
        view.close()


def test_settings_dialog_credential_change_is_origin_scoped_and_immediate(
    qapp, tmp_path, monkeypatch, memory
) -> None:
    """Changing/deleting a token in SettingsDialog emits credentialChanged(origin):
    unrelated origins on Cancel must NOT interrupt active reviews/provenance, while
    changing the active origin invalidates provenance & cancels reviews immediately."""
    from PySide6.QtWidgets import QDialog, QMessageBox

    from wuwaterm_client import config as config_module
    from wuwaterm_client.ui import main_window as main_window_module
    from wuwaterm_client.ui import settings_dialog as settings_dialog_module
    from wuwaterm_client.ui import status_view as status_view_module

    async def scenario() -> None:
        monkeypatch.setattr(config_module, "app_data_dir", lambda: tmp_path)
        tokens: dict[str, str] = {"https://a.example": "tok-a"}
        next_token = "tok-b"

        def _fake_has_token(origin=None):
            return bool(origin and origin in tokens)

        def _fake_read_token(origin=None):
            return tokens.get(origin) if origin else None

        def _fake_store_token(token, origin=None):
            assert origin is not None
            tokens[origin] = token

        def _fake_delete_token(origin=None):
            assert origin is not None
            tokens.pop(origin, None)

        monkeypatch.setattr(main_window_module, "has_token", _fake_has_token)
        monkeypatch.setattr(main_window_module, "read_token", _fake_read_token)
        monkeypatch.setattr(status_view_module, "read_token", _fake_read_token)
        monkeypatch.setattr(status_view_module, "active_backend_name", lambda: "MemoryKeyring")
        monkeypatch.setattr(settings_dialog_module, "read_token", _fake_read_token)
        monkeypatch.setattr(settings_dialog_module, "store_token", _fake_store_token)
        monkeypatch.setattr(settings_dialog_module, "delete_token", _fake_delete_token)
        monkeypatch.setattr(settings_dialog_module, "active_backend_name", lambda: "MemoryKeyring")
        monkeypatch.setattr(main_window_module, "open_translation_memory", lambda: memory)

        class _StubTokenDialog:
            def __init__(self, parent=None):
                pass

            def exec(self):
                return QDialog.DialogCode.Accepted

            def token(self):
                return next_token

            def show_store_error(self, _msg):
                raise AssertionError("unexpected store error")

        monkeypatch.setattr(settings_dialog_module, "TokenDialog", _StubTokenDialog)
        monkeypatch.setattr(
            settings_dialog_module.QMessageBox,
            "exec",
            lambda _self: QMessageBox.StandardButton.Yes,
        )

        review_started = asyncio.Event()
        release_review = asyncio.Event()

        async def handler(request: httpx.Request) -> httpx.Response:
            auth = request.headers.get("authorization", "")
            body = json.loads(request.content.decode("utf-8")) if request.content else {}
            if request.url.path == "/v1/meta":
                gv = "3.7.0" if auth.endswith("tok-a") else "3.8.0"
                return httpx.Response(200, json=_meta_payload(source_game_version=gv))
            if request.url.path == "/v1/capabilities":
                return httpx.Response(200, json={"api_version": "v1", "capabilities": ["document-translation-v1"], "request_id": "caps"})
            if request.url.path == "/v1/reviews":
                review_started.set()
                await release_review.wait()
                return httpx.Response(200, json=_review_response(
                    body["source"], body["target"],
                    source_commit="a" * 40, term_count=42, revision=REVISION,
                ))
            raise AssertionError(f"unexpected path: {request.url.path}")

        client = ApiClient(
            "https://a.example",
            token_provider=lambda: tokens.get("https://a.example"),
            _test_transport=httpx.MockTransport(handler),
        )
        monkeypatch.setattr(main_window_module.ApiClient, "from_config", classmethod(lambda cls, _cfg: client))

        window = MainWindow(ClientConfig(base_url="https://a.example"))
        try:
            await asyncio.sleep(0)
            if window.status_view._task is not None:
                await asyncio.wait_for(window.status_view._task, timeout=2.0)
            assert window._meta is not None and window._meta.source_game_version == "3.7.0"

            view = window.manuscript_view
            source, target, alignments = two_segments()
            install(view, source, target, alignments=alignments)
            live_dict = {
                "revision": REVISION,
                "source_commit": window._meta.source_commit,
                "schema_version": window._meta.schema_version,
                "term_count": window._meta.term_count,
                "profile": window._meta.source_profile,
            }
            view.provenance.record_live_review_dictionary(live_dict)

            # Start an in-flight review on active origin https://a.example.
            view._start_review()
            task_a = view._controller.reviews.task
            await asyncio.wait_for(review_started.wait(), timeout=2.0)
            gen_before = view._controller.reviews.generation

            # 1. Edit & delete credential for another origin https://b.example, then Cancel.
            def _other_origin_exec(dlg: settings_dialog_module.SettingsDialog) -> int:
                nonlocal next_token
                dlg.base_url_edit.setText("https://b.example")
                next_token = "tok-b"
                dlg._on_enter_token_clicked()
                dlg._on_forget_token_clicked()
                return QDialog.DialogCode.Rejected

            monkeypatch.setattr(settings_dialog_module.SettingsDialog, "exec", _other_origin_exec)
            window._on_settings_clicked()

            assert window.api_client.current_origin == "https://a.example"
            assert window._meta is not None and window._meta.source_game_version == "3.7.0"
            assert view.provenance.service_meta is not None
            assert view.provenance.live_review_dictionary == live_dict
            assert view._controller.reviews.generation == gen_before

            release_review.set()
            if task_a is not None:
                await asyncio.wait_for(task_a, timeout=2.0)
            assert view._controller.reviews.generation == gen_before

            # 2. Change token for active origin https://a.example -> cancels BEFORE dialog closes!
            review_started.clear()
            release_review.clear()
            view._start_review()
            task_b = view._controller.reviews.task
            await asyncio.wait_for(review_started.wait(), timeout=2.0)
            gen_before_2 = view._controller.reviews.generation
            seen_inside_exec: dict[str, object] = {}

            def _same_origin_exec(dlg: settings_dialog_module.SettingsDialog) -> int:
                nonlocal next_token
                next_token = "tok-a2"
                dlg._on_enter_token_clicked()
                seen_inside_exec["meta_is_none"] = window._meta is None
                seen_inside_exec["service_meta_is_none"] = view.provenance.service_meta is None
                seen_inside_exec["live_dict_is_none"] = view.provenance.live_review_dictionary is None
                seen_inside_exec["gen_bumped"] = view._controller.reviews.generation > gen_before_2
                return QDialog.DialogCode.Rejected

            monkeypatch.setattr(settings_dialog_module.SettingsDialog, "exec", _same_origin_exec)
            window._on_settings_clicked()

            assert seen_inside_exec == {
                "meta_is_none": True,
                "service_meta_is_none": True,
                "live_dict_is_none": True,
                "gen_bumped": True,
            }
            assert tokens.get("https://a.example") == "tok-a2"

            release_review.set()
            if task_b is not None:
                await asyncio.gather(task_b, return_exceptions=True)
            if window.status_view._task is not None:
                await asyncio.wait_for(window.status_view._task, timeout=2.0)
            assert window._meta is not None and window._meta.source_game_version == "3.8.0"
        finally:
            await client.aclose()
            window.manuscript_view._controller.edits.mark_saved()
            window.close()

    asyncio.run(scenario())


# -- the served dictionary's identity (ADR 0023, `dictionary-identity-v1`) -----


async def _settle_translation(view) -> None:
    """Wait out a press of 翻译, probe and run, whichever is in flight."""
    for _ in range(200):
        task = view._controller.translator.translate_task
        if task is None:
            return
        await asyncio.wait_for(task, timeout=2.0)
        await asyncio.sleep(0)
    raise AssertionError("the translation never settled")


def _dictionary_payload(revision: str = REVISION, *, game_version: str | None = "3.7.0",
                        schema_version: str = "1", source_commit: str = "a" * 40,
                        term_count: int = 42) -> dict:
    return {
        "revision": revision,
        "schema_version": schema_version,
        "source_commit": source_commit,
        "source_game_version": game_version,
        "term_count": term_count,
        "request_id": "req-dictionary",
    }


def test_the_served_dictionary_identity_is_live_provenance_without_a_review(qapp, memory) -> None:
    """No term review in this session, and the revision is still known.

    This is the whole reason the endpoint exists: before it, `terms_db_revision`
    only appeared after a `POST /v1/reviews`, so a document reopened in a fresh
    session paid for every segment again. The 翻译 press asks for the identity
    once and reuses the confirmed segment with zero model calls.
    """
    asked: list[str] = []

    async def scenario() -> None:
        async def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            asked.append(path)
            if path == "/v1/capabilities":
                return httpx.Response(200, json={"api_version": "v1", "capabilities": ["dictionary-identity-v1", "document-translation-v1"],
                                                 "request_id": "caps"})
            if path == "/v1/dictionary":
                return httpx.Response(200, json=_dictionary_payload())
            if path == "/v1/documents/translations":
                return ds.answer(request, lambda text: f"[MT:{text}]")
            raise AssertionError(f"unexpected path: {path}")

        client = ApiClient("https://api.example.invalid", token_provider=lambda: "wtd1.test",
                           _test_transport=httpx.MockTransport(handler))
        memory.add("Second line.", "乙句。", "en", prev_source="First line.", origin="human_confirmed",
                   terms_db_revision=REVISION, game_version="3.7.0")
        view = ManuscriptView(client, translation_memory=memory)
        try:
            source, target, alignments = two_segments()
            install(view, source, target, alignments=alignments)
            assert view.provenance.terms_db_revision() is None, "nothing has verified a dictionary yet"

            view._controller.translator.start_translation()
            await _settle_translation(view)

            assert asked.count("/v1/dictionary") == 1, f"the identity was not fetched once: {asked}"
            assert "/v1/reviews" not in asked, "a review was spent to learn the revision"
            assert view.provenance.terms_db_revision() == REVISION
            assert view.provenance.game_version() == "3.7.0"
            assert asked.count("/v1/documents/translations") == 0, "the confirmed segment cost a model call"
            assert view._payload["target"] == "甲句。乙句。", view._payload["target"]
            assert view._controller.translator.last_tm_translation_summary["reused_segments"] == 1
        finally:
            await client.aclose()
            view.close()

    asyncio.run(scenario())


def test_a_confirmation_records_the_served_dictionary_identity(qapp, memory) -> None:
    """The identity reaches the memory, not only the status line: an entry the
    person confirms in a session that never ran a review is still recorded
    against the served revision, so a later session can classify it."""
    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        source, target, alignments = two_segments()
        install(view, source, target, alignments=alignments)
        view.provenance.apply_identity(DictionaryIdentityResult(
            revision=REVISION, schema_version="1", source_commit="a" * 40,
            source_game_version="3.7.0", term_count=42, request_id="req-dictionary",
        ))
        view.segments_page.segment_list.setCurrentRow(0)
        view._refresh_tm_panel()
        view.tm_panel.confirm_button.click()

        (entry,) = memory.entries()
        assert entry.source_text == "First line."
        assert entry.terms_db_revision == REVISION
        assert entry.game_version == "3.7.0"
    finally:
        view.close()


def test_a_dictionary_edit_with_the_same_meta_tuple_still_makes_entries_stale(qapp, memory) -> None:
    """The tuple cannot see this change; the revision can.

    `schema_version`, `source_commit` and `term_count` are identical on both
    sides - exactly the case ADR 0023 says the tuple cannot distinguish - so the
    entry must not be reused, and the panel has to say why.
    """
    asked: list[str] = []

    async def scenario() -> None:
        async def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            asked.append(path)
            if path == "/v1/meta":
                return httpx.Response(200, json=_meta_payload(schema_version="1", source_commit="a" * 40,
                                                              term_count=42, source_game_version="3.7.0"))
            if path == "/v1/capabilities":
                return httpx.Response(200, json={"api_version": "v1", "capabilities": ["dictionary-identity-v1", "document-translation-v1"],
                                                 "request_id": "caps"})
            if path == "/v1/dictionary":
                # Same tuple, different content: an entry changed and nothing else did.
                return httpx.Response(200, json=_dictionary_payload(OTHER_REVISION))
            if path == "/v1/documents/translations":
                return ds.answer(request, lambda text: f"[MT:{text}]")
            raise AssertionError(f"unexpected path: {path}")

        client = ApiClient("https://api.example.invalid", token_provider=lambda: "wtd1.test",
                           _test_transport=httpx.MockTransport(handler))
        memory.add("Second line.", "乙句。", "en", prev_source="First line.", origin="human_confirmed",
                   terms_db_revision=REVISION, game_version="3.7.0")
        view = ManuscriptView(client, translation_memory=memory)
        try:
            source, target, alignments = two_segments()
            install(view, source, target, alignments=alignments)
            view.set_service_meta(MetaResult.from_json(_meta_payload(
                schema_version="1", source_commit="a" * 40, term_count=42, source_game_version="3.7.0",
            )))
            view.provenance.apply_identity(DictionaryIdentityResult(
                revision=OTHER_REVISION, schema_version="1", source_commit="a" * 40,
                source_game_version="3.7.0", term_count=42, request_id="req-dictionary",
            ))
            view.segments_page.segment_list.setCurrentRow(1)
            view._refresh_tm_panel()

            assert view.provenance.terms_db_revision() == OTHER_REVISION
            assert [match.freshness for match in view.tm_panel.matches] == [tm.TM_FRESHNESS_STALE], (
                "an entry confirmed under another dictionary was treated as fresh"
            )

            view._controller.translator.start_translation()
            await _settle_translation(view)

            assert asked.count("/v1/documents/translations") == 1, "a stale entry was skipped"
            assert "乙句。" not in view._payload["target"]
            assert view._controller.translator.last_tm_translation_summary is None
        finally:
            await client.aclose()
            view.close()

    asyncio.run(scenario())


def test_a_server_without_the_capability_keeps_the_meta_and_review_path(qapp, memory) -> None:
    """An older Core: the endpoint is never requested, and the revision still
    arrives through the review this session runs - the path MY-491 #64 built."""
    asked: list[str] = []

    async def scenario() -> None:
        async def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            asked.append(path)
            if path == "/v1/capabilities":
                return httpx.Response(200, json={"api_version": "v1", "capabilities": ["document-translation-v1"], "request_id": "caps"})
            if path == "/v1/dictionary":
                raise AssertionError("a server without the capability was asked for a dictionary")
            if path == "/v1/reviews":
                body = json.loads(request.content)
                return httpx.Response(200, json=_review_response(body["source"], body["target"]))
            raise AssertionError(f"unexpected path: {path}")

        client = ApiClient("https://api.example.invalid", token_provider=lambda: "wtd1.test",
                           _test_transport=httpx.MockTransport(handler))
        view = ManuscriptView(client, translation_memory=memory)
        try:
            source, target, alignments = two_segments()
            install(view, source, target, alignments=alignments)
            view._start_review()
            assert view._controller.reviews.task is not None
            await asyncio.wait_for(view._controller.reviews.task, timeout=2.0)

            assert view.provenance.terms_db_revision() == REVISION
            assert asked.count("/v1/dictionary") == 0
        finally:
            await client.aclose()
            view.close()

    asyncio.run(scenario())


def test_the_live_identity_is_cleared_by_every_reset(qapp, memory) -> None:
    """A revision names the dictionary one service was serving. After a failure,
    another address or a new credential it is not knowledge any more - and an
    unknown revision reuses nothing, which is the safe direction."""
    identity = DictionaryIdentityResult(
        revision=REVISION, schema_version="1", source_commit="a" * 40,
        source_game_version="3.7.0", term_count=42, request_id="req-dictionary",
    )
    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        for reset in (
            lambda: view.provenance.apply_identity(None),
            lambda: view.set_service_meta(None),
            view.reset_for_credential_change,
            view.reset_for_endpoint_change,
        ):
            view.provenance.apply_identity(identity)
            assert view.provenance.terms_db_revision() == REVISION
            reset()
            assert view.provenance.service_dictionary is None, reset
            assert view.provenance.terms_db_revision() is None, reset
    finally:
        view.close()


def test_a_review_dictionary_against_another_dictionary_is_dropped(qapp, memory) -> None:
    """Both endpoints state a revision; when they disagree the served identity
    is the authority and the review's basis is stale, so it is not adopted and
    a refresh is requested."""
    identity = DictionaryIdentityResult(
        revision=REVISION, schema_version="1", source_commit="a" * 40,
        source_game_version="3.7.0", term_count=42, request_id="req-dictionary",
    )
    review_dictionary = {"schema_version": "1", "source_commit": "a" * 40, "term_count": 42,
                         "revision": OTHER_REVISION}
    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    requested: list[int] = []
    view.serviceMetaRefreshRequested.connect(lambda: requested.append(1))
    try:
        view.provenance.apply_identity(identity)
        view.provenance.record_live_review_dictionary(review_dictionary)

        # A review is served LATER than the identity, so its disagreement means
        # the cached revision may be the superseded one: neither statement is
        # kept, and reuse stays off until a refresh settles it.
        assert view.provenance.live_review_dictionary is None, "a stale review basis was adopted"
        assert view.provenance.service_dictionary is None, "a possibly superseded identity stayed authoritative"
        assert requested, "nothing asked for a refresh"
        assert view.provenance.terms_db_revision() is None
        assert view.provenance.tm_provenance() == (None, None), "a superseded revision was still reported"

        # The other order: a review was recorded first and the identity arrives after.
        view.provenance.apply_identity(None)
        view.provenance.record_live_review_dictionary({"schema_version": "1", "source_commit": "a" * 40,
                                             "term_count": 42, "revision": OTHER_REVISION})
        assert view.provenance.live_review_dictionary is not None
        view.provenance.apply_identity(identity)
        assert view.provenance.live_review_dictionary is None
        assert view.provenance.terms_db_revision() == REVISION
    finally:
        view.close()


def test_the_window_fetches_the_identity_with_the_meta_and_clears_it_on_failure(
    qapp, tmp_path, monkeypatch, memory
) -> None:
    """The window's meta refresh is where this session learns the service is
    reachable, so it is where the dictionary is identified too. When that
    request fails the identity is dropped rather than kept from the last good
    answer."""
    from wuwaterm_client import config as config_module
    from wuwaterm_client.ui import main_window as main_window_module

    async def scenario() -> None:
        monkeypatch.setattr(config_module, "app_data_dir", lambda: tmp_path)
        monkeypatch.setattr(main_window_module, "has_token", lambda: True)
        monkeypatch.setattr(main_window_module, "open_translation_memory", lambda: memory)

        state = {"dictionary_fails": False}
        asked: list[str] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            asked.append(path)
            if path == "/v1/meta":
                return httpx.Response(200, json=_meta_payload())
            if path == "/v1/capabilities":
                return httpx.Response(200, json={"api_version": "v1", "capabilities": ["dictionary-identity-v1", "document-translation-v1"],
                                                 "request_id": "caps"})
            if path == "/v1/dictionary":
                if state["dictionary_fails"]:
                    return httpx.Response(503, json={"error": {"code": "llm_unavailable"}, "request_id": "req-d"})
                return httpx.Response(200, json=_dictionary_payload())
            raise AssertionError(f"unexpected path: {path}")

        client = ApiClient("https://api.example.invalid", token_provider=lambda: "wtd1.test",
                           _test_transport=httpx.MockTransport(handler))
        monkeypatch.setattr(main_window_module.ApiClient, "from_config", classmethod(lambda cls, _cfg: client))

        window = MainWindow(ClientConfig(base_url="https://api.example.invalid"))
        try:
            await asyncio.sleep(0)
            if window.status_view._task is not None:
                await asyncio.wait_for(window.status_view._task, timeout=2.0)
            if window._dictionary_task is not None:
                await asyncio.wait_for(window._dictionary_task, timeout=2.0)

            view = window.manuscript_view
            assert asked.count("/v1/dictionary") == 1
            assert view.provenance.service_dictionary is not None
            assert view.provenance.terms_db_revision() == REVISION
            assert view.provenance.game_version() == "3.7.0"

            state["dictionary_fails"] = True
            window.status_view._on_refresh_clicked()
            if window.status_view._task is not None:
                await asyncio.wait_for(window.status_view._task, timeout=2.0)
            if window._dictionary_task is not None:
                await asyncio.wait_for(window._dictionary_task, timeout=2.0)

            assert asked.count("/v1/dictionary") == 2
            assert view.provenance.service_dictionary is None, "a failed refresh kept the previous identity"
            assert view.provenance.terms_db_revision() is None
        finally:
            await client.aclose()
            window.manuscript_view._controller.edits.mark_saved()
            window.close()

    asyncio.run(scenario())


def test_the_identity_wait_shows_cancel_and_cancelling_leaves_the_text_alone(qapp, memory) -> None:
    """The press that waits for the dictionary is cancellable on screen.

    The probe is a new network round trip on the path to 翻译, so it has to look
    like one: busy controls, a Cancel button, and a status line that says what
    is being waited for. Cancelling it must not write a reused segment or a
    translated one - no model call has been made yet.
    """
    asked: list[str] = []
    gate: list[asyncio.Event] = []

    async def scenario() -> None:
        release = asyncio.Event()
        gate.append(release)

        async def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            asked.append(path)
            if path == "/v1/capabilities":
                return httpx.Response(200, json={"api_version": "v1", "capabilities": ["dictionary-identity-v1", "document-translation-v1"],
                                                 "request_id": "caps"})
            if path == "/v1/dictionary":
                await release.wait()
                return httpx.Response(200, json=_dictionary_payload())
            if path == "/v1/documents/translations":
                return ds.answer(request, lambda text: f"[MT:{text}]")
            raise AssertionError(f"unexpected path: {path}")

        client = ApiClient("https://api.example.invalid", token_provider=lambda: "wtd1.test",
                           _test_transport=httpx.MockTransport(handler))
        memory.add("Second line.", "乙句。", "en", prev_source="First line.", origin="human_confirmed",
                   terms_db_revision=REVISION, game_version="3.7.0")
        view = ManuscriptView(client, translation_memory=memory)
        try:
            source, target, alignments = two_segments()
            install(view, source, target, alignments=alignments)

            view._translate()
            for _ in range(200):
                if "/v1/dictionary" in asked:
                    break
                await asyncio.sleep(0)
            assert "/v1/dictionary" in asked, asked

            assert view.cancel_button.isHidden() is False, "a waiting press offered no Cancel"
            assert view.cancel_button.isEnabled() is True
            assert view._translating() is True
            assert view.translate_button.isEnabled() is False, "a second press was left available"
            assert view.status_label.text() == strings.MANUSCRIPT_TRANSLATE_PROVENANCE

            view.cancel_button.click()
            for _ in range(200):
                if view._controller.translator.translate_task is None:
                    break
                await asyncio.sleep(0)

            assert view.status_label.text() == strings.MANUSCRIPT_TRANSLATE_PROVENANCE_CANCELLED
            assert view.cancel_button.isHidden() is True
            assert view.translate_button.isEnabled() is True
            assert view._payload["target"] == target, "a cancelled press wrote text"
            assert "/v1/documents/translations" not in asked

            release.set()
            for _ in range(50):
                await asyncio.sleep(0)
            assert view._payload["target"] == target
            assert view._controller.translator.translate_task is None
            assert "/v1/documents/translations" not in asked, "the cancelled press started a run"
        finally:
            gate[0].set()
            await client.aclose()
            view.close()

    asyncio.run(scenario())


def test_a_meta_refresh_that_names_another_dictionary_drops_the_identity(qapp, memory) -> None:
    """The dictionary can change between two refreshes.

    A `/v1/meta` naming another term count or source commit describes a state
    the cached identity no longer belongs to, and the replacement identity
    arrives in its own request afterwards. Keeping the old one in between would
    let a 翻译 pressed in that window reuse entries confirmed under the previous
    dictionary - so the identity goes, and only the identity's own request may
    put one back.
    """
    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        source, target, alignments = two_segments()
        install(view, source, target, alignments=alignments)
        identity = DictionaryIdentityResult(
            revision=REVISION, schema_version="1", source_commit="a" * 40,
            source_game_version="3.7.0", term_count=42, request_id="req-dictionary",
        )
        view.set_service_meta(MetaResult.from_json(_meta_payload(
            schema_version="1", source_commit="a" * 40, term_count=42, source_game_version="3.7.0",
        )))
        view.provenance.apply_identity(identity)
        assert view.provenance.terms_db_revision() == REVISION

        # Same dictionary state: the identity still describes it.
        view.set_service_meta(MetaResult.from_json(_meta_payload(
            schema_version="1", source_commit="a" * 40, term_count=42, source_game_version="3.7.0",
        )))
        assert view.provenance.terms_db_revision() == REVISION

        # Another dictionary: the cached revision is not knowledge any more.
        view.set_service_meta(MetaResult.from_json(_meta_payload(
            schema_version="1", source_commit="b" * 40, term_count=43, source_game_version="3.8.0",
        )))
        assert view.provenance.service_dictionary is None
        assert view.provenance.terms_db_revision() is None
    finally:
        view.close()


def test_a_newer_meta_drops_the_identity_answer_that_was_already_in_flight(
    qapp, tmp_path, monkeypatch, memory
) -> None:
    """Two refreshes, one answer: the older one loses.

    The identity request can still be in flight when a later `/v1/meta` reports
    another dictionary. Answering that request would install the revision the
    newer meta just invalidated, so the pending request is replaced by one asked
    about the new state, and the old answer is dropped even if it arrives.
    """
    from wuwaterm_client import config as config_module
    from wuwaterm_client.ui import main_window as main_window_module

    async def scenario() -> None:
        monkeypatch.setattr(config_module, "app_data_dir", lambda: tmp_path)
        monkeypatch.setattr(main_window_module, "has_token", lambda: True)
        monkeypatch.setattr(main_window_module, "open_translation_memory", lambda: memory)

        state = {"meta": "old", "dictionary": "old"}
        held = asyncio.Event()
        old_dictionary_started = asyncio.Event()

        async def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/v1/meta":
                if state["meta"] == "old":
                    return httpx.Response(200, json=_meta_payload(
                        schema_version="1", source_commit="a" * 40, term_count=42, source_game_version="3.7.0"))
                return httpx.Response(200, json=_meta_payload(
                    schema_version="1", source_commit="b" * 40, term_count=43, source_game_version="3.8.0"))
            if path == "/v1/capabilities":
                return httpx.Response(200, json={"api_version": "v1", "capabilities": ["dictionary-identity-v1", "document-translation-v1"],
                                                 "request_id": "caps"})
            if path == "/v1/dictionary":
                if state["dictionary"] == "old":
                    old_dictionary_started.set()
                    await held.wait()
                    return httpx.Response(200, json=_dictionary_payload())
                return httpx.Response(200, json=_dictionary_payload(
                    OTHER_REVISION, game_version="3.8.0", source_commit="b" * 40, term_count=43))
            raise AssertionError(f"unexpected path: {path}")

        client = ApiClient("https://api.example.invalid", token_provider=lambda: "wtd1.test",
                           _test_transport=httpx.MockTransport(handler))
        monkeypatch.setattr(main_window_module.ApiClient, "from_config", classmethod(lambda cls, _cfg: client))

        window = MainWindow(ClientConfig(base_url="https://api.example.invalid"))
        try:
            await asyncio.sleep(0)
            if window.status_view._task is not None:
                await asyncio.wait_for(window.status_view._task, timeout=2.0)
            await asyncio.wait_for(old_dictionary_started.wait(), timeout=2.0)
            first_request = window._dictionary_task
            assert first_request is not None

            # A newer meta: another dictionary. The pending answer belongs to the
            # state this refresh replaces.
            state["meta"], state["dictionary"] = "new", "new"
            window.status_view._on_refresh_clicked()
            if window.status_view._task is not None:
                await asyncio.wait_for(window.status_view._task, timeout=2.0)
            if window._dictionary_task is not None:
                await asyncio.wait_for(window._dictionary_task, timeout=2.0)

            view = window.manuscript_view
            assert view.provenance.service_dictionary is not None
            assert view.provenance.service_dictionary.revision == OTHER_REVISION

            # The old answer arrives late; it must not replace the newer one.
            held.set()
            await asyncio.gather(first_request, return_exceptions=True)
            await asyncio.sleep(0)
            assert view.provenance.service_dictionary is not None
            assert view.provenance.service_dictionary.revision == OTHER_REVISION, "the superseded revision came back"
        finally:
            held.set()
            await client.aclose()
            window.manuscript_view._controller.edits.mark_saved()
            window.close()

    asyncio.run(scenario())


def test_the_same_workbench_notices_a_dictionary_swap_between_two_presses(qapp, memory) -> None:
    """Two presses, two dictionaries, one workbench.

    The revision, the game version and `(schema_version, source_commit,
    term_count)` are all unchanged; only the dictionary content moved, which is
    exactly what `GET /v1/dictionary` is for. The second press has to ask again
    and refuse to reuse what the first one legitimately reused.
    """
    before = REVISION
    after = hashlib.sha256(b"the dictionary after the edit").hexdigest()
    asked: list[str] = []
    served = {"revision": before}

    async def scenario() -> None:
        async def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            asked.append(path)
            if path == "/v1/capabilities":
                return httpx.Response(200, json={"api_version": "v1", "capabilities": ["dictionary-identity-v1", "document-translation-v1"],
                                                 "request_id": "caps"})
            if path == "/v1/dictionary":
                return httpx.Response(200, json=_dictionary_payload(served["revision"]))
            if path == "/v1/documents/translations":
                return ds.answer(request, lambda text: f"[MT:{text}]")
            raise AssertionError(f"unexpected path: {path}")

        client = ApiClient("https://api.example.invalid", token_provider=lambda: "wtd1.test",
                           _test_transport=httpx.MockTransport(handler))
        memory.add("Second line.", "乙句。", "en", prev_source="First line.", origin="human_confirmed",
                   terms_db_revision=before, game_version="3.7.0")
        view = ManuscriptView(client, translation_memory=memory)
        try:
            source, target, alignments = two_segments()
            install(view, source, target, alignments=alignments)
            view._controller.translator.start_translation()
            await _settle_translation(view)
            assert view._payload["target"] == "甲句。乙句。", "the first press did not reuse"
            assert asked.count("/v1/documents/translations") == 0

            served["revision"] = after
            install(view, source, target, alignments=alignments)
            view._controller.translator.start_translation()
            await _settle_translation(view)

            assert asked.count("/v1/dictionary") == 2, "the second press reused the cached revision"
            assert asked.count("/v1/documents/translations") == 1, "an entry from the replaced dictionary was reused"
            assert "乙句。" not in view._payload["target"]
        finally:
            await client.aclose()
            view.close()

    asyncio.run(scenario())


def test_a_failed_dictionary_answer_does_not_reuse_the_cached_review_basis(qapp, memory) -> None:
    """503, not 404: the endpoint exists and could not answer.

    This session still holds the dictionary a review reported. That value is the
    fallback for a server *without* the endpoint; here it is the statement that
    may describe a dictionary the service replaced, so it is cleared with the
    identity and the press reuses nothing.
    """
    rev = REVISION
    asked: list[str] = []

    async def scenario() -> None:
        async def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            asked.append(path)
            if path == "/v1/capabilities":
                return httpx.Response(200, json={"api_version": "v1", "capabilities": ["dictionary-identity-v1", "document-translation-v1"],
                                                 "request_id": "caps"})
            if path == "/v1/dictionary":
                return httpx.Response(503, json={"error": {"code": "llm_unavailable"}, "request_id": "req-d"})
            if path == "/v1/documents/translations":
                return ds.answer(request, lambda text: f"[MT:{text}]")
            raise AssertionError(f"unexpected path: {path}")

        client = ApiClient("https://api.example.invalid", token_provider=lambda: "wtd1.test",
                           _test_transport=httpx.MockTransport(handler))
        memory.add("Second line.", "乙句。", "en", prev_source="First line.", origin="human_confirmed",
                   terms_db_revision=rev, game_version="3.7.0")
        view = ManuscriptView(client, translation_memory=memory)
        try:
            source, target, alignments = two_segments()
            install(view, source, target, alignments=alignments)
            view.provenance.record_live_review_dictionary({
                "schema_version": "1", "source_commit": "a" * 40, "term_count": 42, "revision": rev,
            })
            assert view.provenance.terms_db_revision() == rev

            view._controller.translator.start_translation()
            await _settle_translation(view)

            assert asked.count("/v1/documents/translations") == 1, "the review basis was reused after a failed probe"
            assert "乙句。" not in view._payload["target"]
            assert view.provenance.live_review_dictionary is None
            assert view.provenance.terms_db_revision() is None
        finally:
            await client.aclose()
            view.close()

    asyncio.run(scenario())


def test_a_game_version_only_meta_change_drops_the_identity(qapp, memory) -> None:
    """The dictionary state includes the game version.

    A `/v1/meta` that moved only `source_game_version` still describes another
    dictionary state, and the identity's own value - not the meta's - is what an
    entry is compared with. Keeping the identity here would reuse an entry
    confirmed under 3.7.0 while the service serves 3.8.0.
    """
    identity = DictionaryIdentityResult(
        revision=REVISION, schema_version="1", source_commit="a" * 40,
        source_game_version="3.7.0", term_count=42, request_id="req-dictionary",
    )
    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        source, target, alignments = two_segments()
        install(view, source, target, alignments=alignments)
        view.set_service_meta(MetaResult.from_json(_meta_payload(
            schema_version="1", source_commit="a" * 40, term_count=42, source_game_version="3.7.0",
        )))
        view.provenance.apply_identity(identity)
        assert view.provenance.game_version() == "3.7.0"

        view.set_service_meta(MetaResult.from_json(_meta_payload(
            schema_version="1", source_commit="a" * 40, term_count=42, source_game_version="3.8.0",
        )))

        assert view.provenance.service_dictionary is None, "the identity outlived a game version change"
        assert view.provenance.terms_db_revision() is None
        assert view.provenance.game_version() == "3.8.0"
    finally:
        view.close()


def test_switching_to_an_endpoint_without_a_credential_asks_it_nothing(
    qapp, tmp_path, monkeypatch, memory
) -> None:
    """A new address with no credential is not a service to question.

    The old endpoint's identity is dropped by the switch, and nothing may be sent
    to the new one until the owner gives it a credential - not even the
    capability probe that precedes a dictionary request.
    """
    from wuwaterm_client import config as config_module
    from wuwaterm_client.ui import main_window as main_window_module

    async def scenario() -> None:
        monkeypatch.setattr(config_module, "app_data_dir", lambda: tmp_path)
        monkeypatch.setattr(main_window_module, "open_translation_memory", lambda: memory)
        monkeypatch.setattr(main_window_module, "has_token", lambda: True)

        asked: list[str] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            asked.append(f"{request.url.host}{request.url.path}")
            if request.url.path == "/v1/meta":
                return httpx.Response(200, json=_meta_payload())
            if request.url.path == "/v1/capabilities":
                return httpx.Response(200, json={"api_version": "v1", "capabilities": ["dictionary-identity-v1", "document-translation-v1"],
                                                 "request_id": "caps"})
            if request.url.path == "/v1/dictionary":
                return httpx.Response(200, json=_dictionary_payload())
            raise AssertionError(f"unexpected path: {request.url.path}")

        client = ApiClient("https://a.example", token_provider=lambda: "wtd1.test",
                           _test_transport=httpx.MockTransport(handler))
        monkeypatch.setattr(main_window_module.ApiClient, "from_config", classmethod(lambda cls, _cfg: client))

        window = MainWindow(ClientConfig(base_url="https://a.example"))
        try:
            await asyncio.sleep(0)
            if window.status_view._task is not None:
                await asyncio.wait_for(window.status_view._task, timeout=2.0)
            if window._dictionary_task is not None:
                await asyncio.wait_for(window._dictionary_task, timeout=2.0)
            assert window.manuscript_view.provenance.service_dictionary is not None
            asked.clear()

            # The new address has no token of its own.
            monkeypatch.setattr(main_window_module, "has_token", lambda: False)
            window._apply_settings(ClientConfig(base_url="https://b.example"))
            await asyncio.sleep(0)

            assert window._dictionary_task is None, "a probe was started for the new address"
            assert [entry for entry in asked if entry.startswith("b.example")] == [], asked
            assert window.manuscript_view.provenance.service_dictionary is None
        finally:
            await client.aclose()
            window.manuscript_view._controller.edits.mark_saved()
            window.close()

    asyncio.run(scenario())


def test_a_press_probe_outranks_a_background_identity_answer_already_in_flight(
    qapp, tmp_path, monkeypatch, memory
) -> None:
    """One statement, two writers, newest wins.

    The window refreshes the identity in the background and a 翻译 press probes
    it again. When the press has already installed a newer revision, the older
    background answer must not land on top of it - otherwise the panel and the
    next confirmation record the dictionary the service replaced.
    """
    from wuwaterm_client import config as config_module
    from wuwaterm_client.ui import main_window as main_window_module

    newer = OTHER_REVISION

    async def scenario() -> None:
        monkeypatch.setattr(config_module, "app_data_dir", lambda: tmp_path)
        monkeypatch.setattr(main_window_module, "has_token", lambda: True)
        monkeypatch.setattr(main_window_module, "open_translation_memory", lambda: memory)

        held = asyncio.Event()
        started = asyncio.Event()

        async def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/v1/meta":
                return httpx.Response(200, json=_meta_payload())
            if path == "/v1/capabilities":
                return httpx.Response(200, json={"api_version": "v1", "capabilities": ["dictionary-identity-v1", "document-translation-v1"],
                                                 "request_id": "caps"})
            if path == "/v1/dictionary":
                started.set()
                await held.wait()
                return httpx.Response(200, json=_dictionary_payload())
            raise AssertionError(f"unexpected path: {path}")

        client = ApiClient("https://api.example.invalid", token_provider=lambda: "wtd1.test",
                           _test_transport=httpx.MockTransport(handler))
        monkeypatch.setattr(main_window_module.ApiClient, "from_config", classmethod(lambda cls, _cfg: client))

        window = MainWindow(ClientConfig(base_url="https://api.example.invalid"))
        try:
            await asyncio.sleep(0)
            if window.status_view._task is not None:
                await asyncio.wait_for(window.status_view._task, timeout=2.0)
            await asyncio.wait_for(started.wait(), timeout=2.0)
            background = window._dictionary_task
            assert background is not None

            # What a 翻译 press does when its own probe answers first.
            view = window.manuscript_view
            view.provenance.apply_identity(DictionaryIdentityResult(
                revision=newer, schema_version="1", source_commit="a" * 40,
                source_game_version="3.7.0", term_count=42, request_id="req-press",
            ))
            assert view.provenance.terms_db_revision() == newer

            held.set()
            await asyncio.gather(background, return_exceptions=True)
            await asyncio.sleep(0)

            assert view.provenance.terms_db_revision() == newer, "the older background answer won"
            assert view.provenance.service_dictionary.revision == newer
        finally:
            held.set()
            await client.aclose()
            window.manuscript_view._controller.edits.mark_saved()
            window.close()

    asyncio.run(scenario())


def test_a_review_contradicting_both_revision_and_metadata_clears_the_identity(qapp, memory) -> None:
    """The revision conflict is checked before the metadata one.

    A review that reports a new revision *and* a new metadata tuple used to leave
    through the metadata branch with the contradicted identity still installed -
    and the identity outlived the refresh if that refresh failed.
    """
    identity = DictionaryIdentityResult(
        revision=REVISION, schema_version="1", source_commit="a" * 40,
        source_game_version="3.7.0", term_count=42, request_id="req-dictionary",
    )
    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    requested: list[int] = []
    view.serviceMetaRefreshRequested.connect(lambda: requested.append(1))
    try:
        source, target, alignments = two_segments()
        install(view, source, target, alignments=alignments)
        view.set_service_meta(MetaResult.from_json(_meta_payload(
            schema_version="1", source_commit="a" * 40, term_count=42, source_game_version="3.7.0",
        )))
        view.provenance.apply_identity(identity)

        # Another revision AND another tuple in the same review answer.
        view.provenance.record_live_review_dictionary({"schema_version": "2", "source_commit": "b" * 40,
                                             "term_count": 43, "revision": OTHER_REVISION})

        assert view.provenance.service_dictionary is None, "an identity the review contradicted stayed installed"
        assert view.provenance.live_review_dictionary is None
        assert requested, "nothing asked for a refresh"
        assert view.provenance.terms_db_revision() is None
    finally:
        view.close()


def test_every_identity_reset_moves_the_statement_epoch(qapp, memory) -> None:
    """Every invalidation path retires pending requests unconditionally.

    The two producers (the window's background refresh and a press's probe)
    reserve monotonic request ordinals. Every path that clears or contradicts
    the identity must advance both ``_dictionary_request_seq`` and
    ``_applied_dictionary_seq`` so any older in-flight request is rejected,
    even on a cold start when both caches are still None.
    """
    identity = DictionaryIdentityResult(
        revision=REVISION, schema_version="1", source_commit="a" * 40,
        source_game_version="3.7.0", term_count=42, request_id="req-dictionary",
    )
    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        # Cold start: clear_live_provenance advances both sequences even when empty.
        cold_seq = view.provenance.begin_identity_request()
        assert view.provenance.service_dictionary is None and view.provenance.live_review_dictionary is None
        assert view.provenance.clear_live_provenance() is True
        assert view.provenance.dictionary_request_seq > cold_seq
        assert view.provenance.applied_dictionary_seq == view.provenance.dictionary_request_seq
        assert view.provenance.apply_identity(identity, seq=cold_seq) is False
        assert view.provenance.service_dictionary is None

        for reset in (
            lambda: view.provenance.apply_identity(None),
            lambda: view.provenance.clear_live_provenance(),
            lambda: view.set_service_meta(None),
            lambda: view.set_service_meta(MetaResult.from_json(_meta_payload(
                schema_version="2", source_commit="b" * 40, term_count=43, source_game_version="3.8.0"))),
            lambda: view.provenance.record_live_review_dictionary(
                {"schema_version": "2", "source_commit": "b" * 40, "term_count": 43,
                 "revision": OTHER_REVISION}),
            view.reset_for_credential_change,
            view.reset_for_endpoint_change,
        ):
            view.provenance.apply_identity(identity)
            stale_seq = view.provenance.begin_identity_request()
            before_applied = view.provenance.applied_dictionary_seq
            reset()
            assert view.provenance.service_dictionary is None, reset
            assert view.provenance.applied_dictionary_seq > before_applied, ("a reset left _applied_dictionary_seq behind", reset)
            assert view.provenance.applied_dictionary_seq == view.provenance.dictionary_request_seq, reset
            assert view.provenance.apply_identity(identity, seq=stale_seq) is False, reset
            assert view.provenance.service_dictionary is None, reset
    finally:
        view.close()


def test_a_background_answer_cannot_resurrect_what_a_failed_press_cleared(
    qapp, tmp_path, monkeypatch, memory
) -> None:
    """A press that could not verify the dictionary clears it.

    The window still has an older answer in flight; it was asked about the state
    before that clear, so it must not be delivered - otherwise the identity the
    failed press just refused comes straight back.
    """
    from wuwaterm_client import config as config_module
    from wuwaterm_client.ui import main_window as main_window_module

    async def scenario() -> None:
        monkeypatch.setattr(config_module, "app_data_dir", lambda: tmp_path)
        monkeypatch.setattr(main_window_module, "has_token", lambda: True)
        monkeypatch.setattr(main_window_module, "open_translation_memory", lambda: memory)

        state = {"holding": False, "fail_press": False}
        started = asyncio.Event()
        release = asyncio.Event()

        async def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/v1/meta":
                return httpx.Response(200, json=_meta_payload())
            if path == "/v1/capabilities":
                return httpx.Response(200, json={"api_version": "v1", "capabilities": ["dictionary-identity-v1", "document-translation-v1"],
                                                 "request_id": "caps"})
            if path == "/v1/dictionary":
                if state["holding"]:
                    started.set()
                    await release.wait()
                    return httpx.Response(200, json=_dictionary_payload())
                if state["fail_press"]:
                    return httpx.Response(503, json={"error": {"code": "llm_unavailable"}, "request_id": "req-d"})
                return httpx.Response(200, json=_dictionary_payload())
            raise AssertionError(f"unexpected path: {path}")

        client = ApiClient("https://api.example.invalid", token_provider=lambda: "wtd1.test",
                           _test_transport=httpx.MockTransport(handler))
        monkeypatch.setattr(main_window_module.ApiClient, "from_config", classmethod(lambda cls, _cfg: client))

        window = MainWindow(ClientConfig(base_url="https://api.example.invalid"))
        try:
            await asyncio.sleep(0)
            if window.status_view._task is not None:
                await asyncio.wait_for(window.status_view._task, timeout=2.0)
            if window._dictionary_task is not None:
                await asyncio.wait_for(window._dictionary_task, timeout=2.0)
            view = window.manuscript_view
            assert view.provenance.service_dictionary is not None, "fixture failed: no identity installed"

            # A second background refresh, whose answer will be held.
            state["holding"] = True
            window.status_view._on_refresh_clicked()
            if window.status_view._task is not None:
                await asyncio.wait_for(window.status_view._task, timeout=2.0)
            await asyncio.wait_for(started.wait(), timeout=2.0)
            background = window._dictionary_task
            state["holding"] = False

            # The press's own probe cannot read the dictionary.
            state["fail_press"] = True
            assert await view._controller.refresh_live_dictionary_identity() is None
            assert view.provenance.service_dictionary is None, "fixture failed: the failed probe kept the identity"

            # The older background answer arrives now.
            release.set()
            if background is not None:
                await asyncio.gather(background, return_exceptions=True)
            await asyncio.sleep(0)

            assert view.provenance.service_dictionary is None, "a superseded background answer restored the identity"
            assert view.provenance.terms_db_revision() is None
        finally:
            release.set()
            await client.aclose()
            window.manuscript_view._controller.edits.mark_saved()
            window.close()

    asyncio.run(scenario())


def test_foreground_started_first_is_rejected_when_newer_background_finishes_first(
    qapp, tmp_path, monkeypatch, memory
) -> None:
    """Foreground starts first (A) -> Background starts second (B) -> B finishes first -> A finishes:
    B stays installed, A is rejected and not reused."""
    from wuwaterm_client import config as config_module
    from wuwaterm_client.ui import main_window as main_window_module

    async def scenario() -> None:
        monkeypatch.setattr(config_module, "app_data_dir", lambda: tmp_path)
        monkeypatch.setattr(main_window_module, "has_token", lambda: True)
        monkeypatch.setattr(main_window_module, "open_translation_memory", lambda: memory)

        fg_started = asyncio.Event()
        fg_release = asyncio.Event()
        state = {"mode": "startup"}
        translate_calls: list[str] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/v1/meta":
                return httpx.Response(200, json=_meta_payload())
            if path == "/v1/capabilities":
                return httpx.Response(200, json={"api_version": "v1", "capabilities": ["dictionary-identity-v1", "document-translation-v1"],
                                                 "request_id": "caps"})
            if path == "/v1/dictionary":
                if state["mode"] == "fg":
                    fg_started.set()
                    await fg_release.wait()
                    return httpx.Response(200, json=_dictionary_payload(REVISION))
                if state["mode"] == "bg":
                    return httpx.Response(200, json=_dictionary_payload(OTHER_REVISION))
                return httpx.Response(200, json=_dictionary_payload(REVISION))
            if path == "/v1/documents/translations":
                body = json.loads(request.content)
                translate_calls.extend(body["source"][r["start"]:r["end"]] for r in body["scope"])
                return ds.answer(request, lambda text: f"[MT:{text}]")
            raise AssertionError(f"unexpected path: {path}")

        memory.add("Second line.", "乙句。", "en", prev_source="First line.", origin="human_confirmed",
                   terms_db_revision=REVISION, game_version="3.7.0")
        client = ApiClient("https://api.example.invalid", token_provider=lambda: "wtd1.test",
                           _test_transport=httpx.MockTransport(handler))
        monkeypatch.setattr(main_window_module.ApiClient, "from_config", classmethod(lambda cls, _cfg: client))

        window = MainWindow(ClientConfig(base_url="https://api.example.invalid"))
        try:
            await asyncio.sleep(0)
            if window.status_view._task is not None:
                await asyncio.wait_for(window.status_view._task, timeout=2.0)
            if window._dictionary_task is not None:
                await asyncio.wait_for(window._dictionary_task, timeout=2.0)

            view = window.manuscript_view
            source, target, alignments = two_segments()
            install(view, source, target, alignments=alignments)

            # 1. Foreground starts first (seq=N, A) and waits on the network.
            state["mode"] = "fg"
            view._controller.translator.start_translation()
            await asyncio.wait_for(fg_started.wait(), timeout=2.0)

            # 2. Background starts second (seq=N+1, B) and finishes first.
            state["mode"] = "bg"
            window.status_view._on_refresh_clicked()
            if window.status_view._task is not None:
                await asyncio.wait_for(window.status_view._task, timeout=2.0)
            if window._dictionary_task is not None:
                await asyncio.wait_for(window._dictionary_task, timeout=2.0)
            assert view.provenance.service_dictionary is not None
            assert view.provenance.service_dictionary.revision == OTHER_REVISION

            # 3. Foreground finishes late with A: must be rejected and not reused.
            fg_release.set()
            await _settle_translation(view)

            assert view.provenance.service_dictionary is not None
            assert view.provenance.service_dictionary.revision == OTHER_REVISION
            assert view.provenance.terms_db_revision() == OTHER_REVISION
            assert translate_calls, "superseded revision A was reused"
        finally:
            fg_release.set()
            await client.aclose()
            window.manuscript_view._controller.edits.mark_saved()
            window.close()

    asyncio.run(scenario())


def test_background_started_first_does_not_drop_newer_foreground(
    qapp, tmp_path, monkeypatch, memory
) -> None:
    """Background starts first (A) -> Foreground starts second (B) -> A finishes first -> B finishes:
    B installs and wins (not dropped because older A finished first)."""
    from wuwaterm_client import config as config_module
    from wuwaterm_client.ui import main_window as main_window_module

    async def scenario() -> None:
        monkeypatch.setattr(config_module, "app_data_dir", lambda: tmp_path)
        monkeypatch.setattr(main_window_module, "has_token", lambda: True)
        monkeypatch.setattr(main_window_module, "open_translation_memory", lambda: memory)

        bg_started = asyncio.Event()
        bg_release = asyncio.Event()
        fg_started = asyncio.Event()
        fg_release = asyncio.Event()
        state = {"mode": "startup"}
        translate_calls: list[str] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/v1/meta":
                return httpx.Response(200, json=_meta_payload())
            if path == "/v1/capabilities":
                return httpx.Response(200, json={"api_version": "v1", "capabilities": ["dictionary-identity-v1", "document-translation-v1"],
                                                 "request_id": "caps"})
            if path == "/v1/dictionary":
                if state["mode"] == "bg":
                    bg_started.set()
                    await bg_release.wait()
                    return httpx.Response(200, json=_dictionary_payload(REVISION))
                if state["mode"] == "fg":
                    fg_started.set()
                    await fg_release.wait()
                    return httpx.Response(200, json=_dictionary_payload(OTHER_REVISION))
                return httpx.Response(200, json=_dictionary_payload(REVISION))
            if path == "/v1/documents/translations":
                body = json.loads(request.content)
                translate_calls.extend(body["source"][r["start"]:r["end"]] for r in body["scope"])
                return ds.answer(request, lambda text: f"[MT:{text}]")
            raise AssertionError(f"unexpected path: {path}")

        memory.add("Second line.", "乙句。", "en", prev_source="First line.", origin="human_confirmed",
                   terms_db_revision=OTHER_REVISION, game_version="3.7.0")
        client = ApiClient("https://api.example.invalid", token_provider=lambda: "wtd1.test",
                           _test_transport=httpx.MockTransport(handler))
        monkeypatch.setattr(main_window_module.ApiClient, "from_config", classmethod(lambda cls, _cfg: client))

        window = MainWindow(ClientConfig(base_url="https://api.example.invalid"))
        try:
            await asyncio.sleep(0)
            if window.status_view._task is not None:
                await asyncio.wait_for(window.status_view._task, timeout=2.0)
            if window._dictionary_task is not None:
                await asyncio.wait_for(window._dictionary_task, timeout=2.0)

            view = window.manuscript_view
            source, target, alignments = two_segments()
            install(view, source, target, alignments=alignments)

            # 1. Background starts first (seq=N, A) and holds.
            state["mode"] = "bg"
            window.status_view._on_refresh_clicked()
            if window.status_view._task is not None:
                await asyncio.wait_for(window.status_view._task, timeout=2.0)
            await asyncio.wait_for(bg_started.wait(), timeout=2.0)
            background = window._dictionary_task

            # 2. Foreground starts second (seq=N+1, B) and holds.
            state["mode"] = "fg"
            view._controller.translator.start_translation()
            await asyncio.wait_for(fg_started.wait(), timeout=2.0)

            # 3. Background finishes first with A.
            bg_release.set()
            if background is not None:
                await asyncio.wait_for(background, timeout=2.0)
            assert view.provenance.service_dictionary is not None
            assert view.provenance.service_dictionary.revision == REVISION

            # 4. Foreground finishes second with B: must install and win.
            fg_release.set()
            await _settle_translation(view)

            assert view.provenance.service_dictionary is not None
            assert view.provenance.service_dictionary.revision == OTHER_REVISION
            assert view.provenance.terms_db_revision() == OTHER_REVISION
            assert translate_calls == [], "newer revision B was dropped instead of reusing confirmed segment"
        finally:
            bg_release.set()
            fg_release.set()
            await client.aclose()
            window.manuscript_view._controller.edits.mark_saved()
            window.close()

    asyncio.run(scenario())


def test_cold_start_foreground_503_rejects_late_background_identity(
    qapp, tmp_path, monkeypatch, memory
) -> None:
    """Cold start (_service_dictionary=None, _live_review_dictionary=None):
    Background starts first (A) -> Foreground starts second and hits 503 ->
    late Background A is rejected and _terms_db_revision() stays None."""
    from wuwaterm_client import config as config_module
    from wuwaterm_client.ui import main_window as main_window_module

    async def scenario() -> None:
        monkeypatch.setattr(config_module, "app_data_dir", lambda: tmp_path)
        monkeypatch.setattr(main_window_module, "has_token", lambda: True)
        monkeypatch.setattr(main_window_module, "open_translation_memory", lambda: memory)

        bg_started = asyncio.Event()
        bg_release = asyncio.Event()
        state = {"fail_fg": False}

        async def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/v1/meta":
                return httpx.Response(200, json=_meta_payload())
            if path == "/v1/capabilities":
                return httpx.Response(200, json={"api_version": "v1", "capabilities": ["dictionary-identity-v1", "document-translation-v1"],
                                                 "request_id": "caps"})
            if path == "/v1/dictionary":
                if state["fail_fg"]:
                    return httpx.Response(503, json={"error": {"code": "llm_unavailable"}, "request_id": "req-fg"})
                bg_started.set()
                await bg_release.wait()
                return httpx.Response(200, json=_dictionary_payload(REVISION))
            raise AssertionError(f"unexpected path: {path}")

        client = ApiClient("https://api.example.invalid", token_provider=lambda: "wtd1.test",
                           _test_transport=httpx.MockTransport(handler))
        monkeypatch.setattr(main_window_module.ApiClient, "from_config", classmethod(lambda cls, _cfg: client))

        window = MainWindow(ClientConfig(base_url="https://api.example.invalid"))
        try:
            await asyncio.sleep(0)
            if window.status_view._task is not None:
                await asyncio.wait_for(window.status_view._task, timeout=2.0)
            await asyncio.wait_for(bg_started.wait(), timeout=2.0)
            background = window._dictionary_task
            view = window.manuscript_view
            assert view.provenance.service_dictionary is None
            assert view.provenance.live_review_dictionary is None

            # Foreground starts second (seq=2) and hits 503 on cold start.
            state["fail_fg"] = True
            assert await view._controller.refresh_live_dictionary_identity() is None
            assert view.provenance.service_dictionary is None
            assert view.provenance.live_review_dictionary is None
            assert view.provenance.terms_db_revision() is None

            # Late Background A (seq=1) arrives now and must be rejected.
            bg_release.set()
            if background is not None:
                await asyncio.gather(background, return_exceptions=True)
            await asyncio.sleep(0)

            assert view.provenance.service_dictionary is None
            assert view.provenance.live_review_dictionary is None
            assert view.provenance.terms_db_revision() is None
        finally:
            bg_release.set()
            await client.aclose()
            window.manuscript_view._controller.edits.mark_saved()
            window.close()

    asyncio.run(scenario())


def test_earlier_background_503_does_not_retire_in_flight_newer_foreground(
    qapp, tmp_path, monkeypatch, memory
) -> None:
    """Earlier background (seq=1) hits 503 while newer foreground (seq=2) is in flight:
    the 503 advances applied_seq to 1 only (must not retire seq=2), so foreground B
    still installs and reuses TM with 0 LLM calls."""
    from wuwaterm_client import config as config_module
    from wuwaterm_client.ui import main_window as main_window_module

    async def scenario() -> None:
        monkeypatch.setattr(config_module, "app_data_dir", lambda: tmp_path)
        monkeypatch.setattr(main_window_module, "has_token", lambda: True)
        monkeypatch.setattr(main_window_module, "open_translation_memory", lambda: memory)

        bg_started = asyncio.Event()
        bg_release = asyncio.Event()
        fg_started = asyncio.Event()
        fg_release = asyncio.Event()
        state = {"mode": "startup"}
        translate_calls: list[str] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/v1/meta":
                return httpx.Response(200, json=_meta_payload())
            if path == "/v1/capabilities":
                return httpx.Response(200, json={"api_version": "v1", "capabilities": ["dictionary-identity-v1", "document-translation-v1"],
                                                 "request_id": "caps"})
            if path == "/v1/dictionary":
                if state["mode"] == "bg":
                    bg_started.set()
                    await bg_release.wait()
                    return httpx.Response(503, json={"error": {"code": "llm_unavailable"}, "request_id": "req-bg"})
                if state["mode"] == "fg":
                    fg_started.set()
                    await fg_release.wait()
                    return httpx.Response(200, json=_dictionary_payload(OTHER_REVISION))
                return httpx.Response(200, json=_dictionary_payload(REVISION))
            if path == "/v1/documents/translations":
                body = json.loads(request.content)
                translate_calls.extend(body["source"][r["start"]:r["end"]] for r in body["scope"])
                return ds.answer(request, lambda text: f"[MT:{text}]")
            raise AssertionError(f"unexpected path: {path}")

        memory.add("Second line.", "乙句。", "en", prev_source="First line.", origin="human_confirmed",
                   terms_db_revision=OTHER_REVISION, game_version="3.7.0")
        client = ApiClient("https://api.example.invalid", token_provider=lambda: "wtd1.test",
                           _test_transport=httpx.MockTransport(handler))
        monkeypatch.setattr(main_window_module.ApiClient, "from_config", classmethod(lambda cls, _cfg: client))

        window = MainWindow(ClientConfig(base_url="https://api.example.invalid"))
        try:
            await asyncio.sleep(0)
            if window.status_view._task is not None:
                await asyncio.wait_for(window.status_view._task, timeout=2.0)
            if window._dictionary_task is not None:
                await asyncio.wait_for(window._dictionary_task, timeout=2.0)

            view = window.manuscript_view
            source, target, alignments = two_segments()
            install(view, source, target, alignments=alignments)

            # 1. Earlier background starts and holds before hitting 503.
            state["mode"] = "bg"
            window.status_view._on_refresh_clicked()
            if window.status_view._task is not None:
                await asyncio.wait_for(window.status_view._task, timeout=2.0)
            await asyncio.wait_for(bg_started.wait(), timeout=2.0)
            background = window._dictionary_task

            # 2. Newer foreground starts while background is still in flight.
            state["mode"] = "fg"
            view._controller.translator.start_translation()
            await asyncio.wait_for(fg_started.wait(), timeout=2.0)

            # 3. Earlier background fails with 503 first; must not retire newer foreground.
            bg_release.set()
            if background is not None:
                await asyncio.wait_for(background, timeout=2.0)
            assert view.provenance.service_dictionary is None

            # 4. Newer foreground returns B and reuses B's TM with 0 model calls.
            fg_release.set()
            await _settle_translation(view)

            assert view.provenance.service_dictionary is not None
            assert view.provenance.service_dictionary.revision == OTHER_REVISION
            assert view.provenance.terms_db_revision() == OTHER_REVISION
            assert view._payload["target"] == "甲句。乙句。"
            assert translate_calls == [], "in-flight newer foreground was retired by earlier background 503"
        finally:
            bg_release.set()
            fg_release.set()
            await client.aclose()
            window.manuscript_view._controller.edits.mark_saved()
            window.close()

    asyncio.run(scenario())


def test_foreground_waiting_on_capabilities_gets_fresh_seq_for_dictionary_and_wins_over_background(
    qapp, tmp_path, monkeypatch, memory
) -> None:
    """Foreground waits on /v1/capabilities while background completes /v1/dictionary with A.
    Foreground then reserves a fresh seq right before /v1/dictionary, receives B, overwrites A,
    and does not reuse A's cached translation."""
    from wuwaterm_client import config as config_module
    from wuwaterm_client.ui import main_window as main_window_module

    async def scenario() -> None:
        monkeypatch.setattr(config_module, "app_data_dir", lambda: tmp_path)
        monkeypatch.setattr(main_window_module, "has_token", lambda: True)
        monkeypatch.setattr(main_window_module, "open_translation_memory", lambda: memory)

        fg_caps_started = asyncio.Event()
        fg_caps_release = asyncio.Event()
        state = {"mode": "startup"}
        translate_calls: list[str] = []

        async def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            if path == "/v1/meta":
                return httpx.Response(200, json=_meta_payload())
            if path == "/v1/capabilities":
                if state["mode"] == "fg":
                    fg_caps_started.set()
                    await fg_caps_release.wait()
                return httpx.Response(200, json={"api_version": "v1", "capabilities": ["dictionary-identity-v1", "document-translation-v1"],
                                                 "request_id": "caps"})
            if path == "/v1/dictionary":
                if state["mode"] == "bg":
                    return httpx.Response(200, json=_dictionary_payload(REVISION))
                if state["mode"] == "fg":
                    return httpx.Response(200, json=_dictionary_payload(OTHER_REVISION))
                return httpx.Response(200, json=_dictionary_payload(REVISION))
            if path == "/v1/documents/translations":
                body = json.loads(request.content)
                translate_calls.extend(body["source"][r["start"]:r["end"]] for r in body["scope"])
                return ds.answer(request, lambda text: f"[MT:{text}]")
            raise AssertionError(f"unexpected path: {path}")

        memory.add("Second line.", "旧乙句。", "en", prev_source="First line.", origin="human_confirmed",
                   terms_db_revision=REVISION, game_version="3.7.0")
        client = ApiClient("https://api.example.invalid", token_provider=lambda: "wtd1.test",
                           _test_transport=httpx.MockTransport(handler))
        monkeypatch.setattr(main_window_module.ApiClient, "from_config", classmethod(lambda cls, _cfg: client))

        window = MainWindow(ClientConfig(base_url="https://api.example.invalid"))
        try:
            await asyncio.sleep(0)
            if window.status_view._task is not None:
                await asyncio.wait_for(window.status_view._task, timeout=2.0)
            if window._dictionary_task is not None:
                await asyncio.wait_for(window._dictionary_task, timeout=2.0)

            view = window.manuscript_view
            source, target, alignments = two_segments()
            install(view, source, target, alignments=alignments)

            # 1. Foreground starts and pauses inside /v1/capabilities.
            state["mode"] = "fg"
            view._controller.translator.start_translation()
            await asyncio.wait_for(fg_caps_started.wait(), timeout=2.0)

            # 2. While foreground waits on /v1/capabilities, background finishes /v1/dictionary with A.
            state["mode"] = "bg"
            window.status_view._on_refresh_clicked()
            if window.status_view._task is not None:
                await asyncio.wait_for(window.status_view._task, timeout=2.0)
            if window._dictionary_task is not None:
                await asyncio.wait_for(window._dictionary_task, timeout=2.0)
            assert view.provenance.service_dictionary is not None
            assert view.provenance.service_dictionary.revision == REVISION

            # 3. Foreground resumes, fetches /v1/dictionary with a fresh seq, installs B over A.
            state["mode"] = "fg"
            fg_caps_release.set()
            await _settle_translation(view)

            assert view.provenance.service_dictionary is not None
            assert view.provenance.service_dictionary.revision == OTHER_REVISION
            assert view.provenance.terms_db_revision() == OTHER_REVISION
            # Both sentences sit on one source line, so their translations do too.
            assert view._payload["target"] == "甲句。 [MT:Second line.]"
            assert [sent.strip() for sent in translate_calls] == ["Second line."]
        finally:
            fg_caps_release.set()
            await client.aclose()
            window.manuscript_view._controller.edits.mark_saved()
            window.close()

    asyncio.run(scenario())


def test_confirm_uses_ownership_pairing_across_splits_mismatches_and_single_newline_docs(qapp, memory) -> None:
    """Confirming follows ownership rather than review-chunk indexes or blank-line-only cuts."""
    from wuwaterm_client import manuscript
    from wuwaterm_client.document import ownership as ow

    def translated_doc(src: str, tgt: str) -> ow.Document:
        doc = ow.mark(ow.Document.reopen(src, "", None), 1)
        for (sa, sb), (ta, tb) in zip(_test_paragraphs(src), _test_paragraphs(tgt)):
            doc = ow.land_over(doc, 1, src, sa, sb, tgt[ta:tb]).document
        return doc

    def load_with_doc(view: ManuscriptView, doc: ow.Document) -> None:
        wf = manuscript.empty_workfile()
        wf.update(source=doc.source, target=doc.target, direction="en")
        view._replace_document(wf, None)
        view._controller.edits.ownership = doc

    def prot_indices(view: ManuscriptView) -> list[int]:
        return [p["target_index"] for p in view._controller.edits.ownership.protection()]

    # 1. Long first paragraph (>1800 chars) + short second paragraph with Segments tab open:
    #    caret at end of para 1 must confirm & protect para 1, never drift to para 2.
    long_p1 = "鸣潮" * 951  # 1,902 chars
    short_p2 = "短句二。"
    src_long = f"{long_p1}\n\n{short_p2}"
    tgt_long = f"{'Wuwa ' * 380}end\n\nShort two."
    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        load_with_doc(view, translated_doc(src_long, tgt_long))
        view._show_track(TRACK_SEGMENTS)
        view.target_edit.setFocus()
        view.target_edit.set_raw_cursor_offset(len(tgt_long.split("\n\n")[0]))
        view._caret_side = "target"
        view._follow_caret()
        view._confirm_segment_to_memory()
        assert prot_indices(view) == [0]
        assert any(e.source_text == long_p1 for e in memory.entries())
        assert not any(e.source_text == short_p2 for e in memory.entries())

        # 2. Delete para 2 + split para 4 so source/target counts coincide (4 vs 4):
        #    confirming para 4 must store its own ownership pair and lock both halves, not para 3.
        src4 = "甲一\n\n甲二\n\n甲三\n\n甲四"
        tgt4 = "T1\n\nT2\n\nT3\n\nT4a, T4b"
        doc4 = translated_doc(src4, tgt4)
        # Delete target para 2 ("T2\n\n") and split target para 4 ("T4a, T4b" -> "T4a,\n\nT4b").
        doc4 = ow.edit(doc4, "target", 4, 8, "")
        split_at = doc4.target.index(" T4b")
        doc4 = ow.edit(doc4, "target", split_at, split_at + 1, "\n\n")
        load_with_doc(view, doc4)
        view.target_edit.set_raw_cursor_offset(len(doc4.target) - 1)
        view._caret_side = "target"
        view._follow_caret()
        view._confirm_segment_to_memory()
        assert prot_indices(view) == [2, 3]
        assert any(e.source_text == "甲四" and e.target_text == "T4a,\n\nT4b" for e in memory.entries())

        # 3. Single-newline document (>2000 chars total, short lines): Confirm works per line.
        src_lines = "\n".join(f"第{i}行文本内容" for i in range(300))
        tgt_lines = "\n".join(f"Line {i} content" for i in range(300))
        load_with_doc(view, translated_doc(src_lines, tgt_lines))
        line50_off = sum(len(f"Line {i} content\n") for i in range(50)) + 2
        view.target_edit.set_raw_cursor_offset(line50_off)
        view._caret_side = "target"
        view._follow_caret()
        assert view.tm_panel.confirm_button.isEnabled() is True
        view._confirm_segment_to_memory()
        doc = view._controller.edits.ownership
        assert [doc.target[slice(*row["target"])] for row in doc.query("memory") if row["confirmed"]] == ["Line 50 content"]
    finally:
        view.close()


def test_large_document_adopt_lands_in_place_and_context_matches_before_and_after_check(qapp, memory) -> None:
    """Large unaligned manuscripts share one pairing rule across caret lookup and full-document check."""
    from wuwaterm_client import manuscript
    from wuwaterm_client.document import ownership as ow

    # 1. 120 paragraphs (>50k chars), paras 56-60 untranslated: adopting TM for 60 lands right after para 55.
    paras = [f"第{i:03d}段：" + ("声骸共鸣测试文本" * 58) for i in range(120)]
    src = "\n\n".join(paras)
    sp = _test_paragraphs(src)
    doc = ow.mark(ow.Document.reopen(src, "", None), 1)
    for i, (sa, sb) in enumerate(sp):
        if not 56 <= i <= 60:
            doc = ow.land_over(doc, 1, src, sa, sb, f"Para {i:03d}: translation text.").document
    memory.add(paras[60], "Adopted para 60.", "en", origin="human_confirmed")
    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        wf = manuscript.empty_workfile()
        wf.update(source=doc.source, target=doc.target, direction="en")
        view._open_inspector(view.memory_scroll)
        view._replace_document(wf, None)
        view._controller.edits.ownership = doc
        view.source_edit.set_raw_cursor_offset(src.index(paras[60]) + 5)
        view._caret_side = "source"
        view._follow_caret()
        view._apply_tm_match(view.tm_panel.matches[0])
        target_paras = view._payload["target"].split("\n\n")
        assert target_paras[0] == "Para 000: translation text."
        assert target_paras[55] == "Para 055: translation text."
        assert target_paras[56] == "Adopted para 60."

        # 2. Same caret yields identical neighbours before and after Check Memory,
        #    and an earlier 2-in-1 merged paragraph keeps term-promotion baselines aligned.
        paras2 = [f"第{i:04d}段声骸测试" + ("内容" * 10) for i in range(1400)]
        src2 = "\n\n".join(paras2)
        sp2 = _test_paragraphs(src2)
        units2 = [(sp2[0][0], sp2[1][1], "Merged zero and one")] + [
            (sp2[i][0], sp2[i][1], f"Echo {i:04d} draft") for i in range(2, 1400)
        ]
        tgt2 = "\n\n".join(u[2] for u in units2)
        pos, seed_units = 0, []
        for a, b, t in units2:
            seed_units.append({"start": a, "end": b, "left": pos, "right": pos + len(t), "human": False})
            pos += len(t) + 2
        doc2 = ow.Document.seed(src2, tgt2, seed_units)
        wf2 = manuscript.empty_workfile()
        wf2.update(source=doc2.source, target=doc2.target, direction="en")
        view._replace_document(wf2, None)
        view._controller.edits.ownership = doc2
        off501 = src2.index(paras2[501]) + 2
        before = view._controller.edits.active_memory_context("source", off501)
        view._check_memory_reuse()
        after = view._controller.edits.active_memory_context("source", off501)
        assert before == after
        assert before[1] == paras2[500] and before[2] == paras2[502]
        assert before[0].index == after[0].index
    finally:
        view.close()


@pytest.mark.parametrize("case", ["1a", "1b", "2a", "2b", "3a", "3b", "4", "5", "5b", "5c", "5d", "5e", "6"])
def test_memory_pairing_groups_ready_locate_and_window_invariants(case: str, qapp, memory) -> None:
    """Live-ownership grouping, READY criteria, positional locate, and window parity."""
    from wuwaterm_client import manuscript
    from wuwaterm_client.document import edit_store as es
    from wuwaterm_client.document import ownership as ow

    def store_for(doc: ow.Document) -> es.DocumentEditStore:
        wf = manuscript.empty_workfile()
        wf.update(source=doc.source, target=doc.target, direction="en")
        st = es.DocumentEditStore(
            None, editor_state_provider=lambda: None, on_direction_changed=lambda _d: None
        )
        st.ownership = doc
        return st

    def focused_units(store):
        return [store.active_memory_context(None, i)[0] for i in range(len(store.memory_units()))]

    def confirmed(source, target):
        doc = ow.Document.reopen(source, target)
        return ow.realign(doc, ow.plan(doc).proposed, action="confirm")

    if case == "1a":
        src, tgt = "A1\n\nA2\n\nB1\n\nB2\n\nC1", "TA\n\nTB\n\nTC"
        doc = ow.Document.seed(src, tgt, [
            {"start": 0, "end": 6, "left": 0, "right": 2},
            {"start": 8, "end": 14, "left": 4, "right": 6},
            {"start": 16, "end": 18, "left": 8, "right": 10},
        ])
        got = [(p.index, p.status, src[p.source.start:p.source.end], tgt[p.target.start:p.target.end])
               for p in focused_units(store_for(doc))]
        assert got == [(0, "ready", "A1\n\nA2", "TA"), (1, "ready", "B1\n\nB2", "TB"), (2, "ready", "C1", "TC")]
    elif case == "1b":
        src = "\n\n".join(f"P{i}" for i in range(9))
        sp = _test_paragraphs(src)
        tgt = "T0\n\nT1\n\nT2a\nT2b\n\nT34\n\nT7\n\nT8"
        tspan = lambda s: (tgt.index(s), tgt.index(s) + len(s))
        doc = ow.Document.seed(src, tgt, [
            {"start": sp[0][0], "end": sp[0][1], "left": tspan("T0")[0], "right": tspan("T0")[1]},
            {"start": sp[1][0], "end": sp[1][1], "left": tspan("T1")[0], "right": tspan("T1")[1]},
            {"start": sp[2][0], "end": sp[2][1], "left": tspan("T2a\nT2b")[0], "right": tspan("T2a\nT2b")[1]},
            {"start": sp[3][0], "end": sp[4][1], "left": tspan("T34")[0], "right": tspan("T34")[1]},
            {"start": sp[7][0], "end": sp[7][1], "left": tspan("T7")[0], "right": tspan("T7")[1]},
            {"start": sp[8][0], "end": sp[8][1], "left": tspan("T8")[0], "right": tspan("T8")[1]},
        ])
        a2, b2 = tspan("T2a\nT2b")
        doc = ow.edit(doc, [{"side": "target", "start": a2, "end": b2, "text": "X1\nX2\nX3", "rewrite": "run"}])
        st = store_for(doc)
        cold = st.active_memory_context("source", sp[6][0])
        pairs = focused_units(st)
        hot = st.active_memory_context("source", sp[6][0])
        assert cold == hot
        assert (cold[0].index, cold[0].status, cold[0].target.start, cold[0].target.end) == (5, "untranslated", 21, 21)
        assert any(p.index == 3 and p.status == "ready" for p in pairs)
        assert any(p.index == 2 and p.status == "needs_manual_split" for p in pairs)
    elif case == "2a":
        doc = ow.edit(confirmed("P0\n\nP1\n\nP2", "T0\n\nT1\n\nT2\n"), "source", 0, 4, "")
        st = store_for(doc)
        unp = st.active_memory_context("target", 1)
        mid = st.active_memory_context("target", 7)
        eof = st.active_memory_context("target", 11)
        assert unp[0].status == "unpaired_target" and unp[1] is None and unp[2] is None
        assert mid is None and eof is None  # no neighbouring evidence in whitespace
    elif case == "2b":
        doc = confirmed("P0\n\nP1", "T0\n\nT1")
        doc = ow.edit(doc, "target", 0, 4, "")
        doc = ow.edit(doc, "target", len(doc.target), len(doc.target), "\n\nT0\n")
        st = store_for(doc)
        eof = st.active_memory_context("target", len(doc.target))
        assert eof is None  # anonymous paste without a transfer token
    elif case in ("3a", "3b"):
        if case == "3a":
            doc = ow.edit(confirmed("Hello.\n\nBye.", "你好。\n\n再见。"), "source", 6, 6, "\nWorld.")
        else:
            doc = ow.edit(confirmed("Hello.\nWorld.\n\nBye.", "你好。\n世界。\n\n再见。"), "target", 3, 7, "")
        if case == "3a":
            assert [p.status for p in focused_units(store_for(doc))] == ["ready", "untranslated", "ready"]
            offset, message = 8, strings.TM_PANEL_CONFIRM_EMPTY
        else:
            assert [p.status for p in focused_units(store_for(doc))] == ["needs_manual_split", "ready"]
            assert store_for(doc).active_memory_context("target", 1)[0].status == "unpaired_target"
            offset, message = 1, strings.TM_PANEL_CONFIRM_NOT_READY
        view = ManuscriptView(ApiClient(None), translation_memory=memory)
        try:
            wf = manuscript.empty_workfile()
            wf.update(source=doc.source, target=doc.target, direction="en")
            view._open_inspector(view.memory_scroll)
            view._replace_document(wf, None)
            view._controller.edits.ownership = doc
            view.source_edit.set_raw_cursor_offset(offset)
            view._caret_side = "source"
            view._follow_caret()
            assert view.tm_panel.confirm_button.isEnabled() is False
            view._confirm_segment_to_memory()
            assert len(memory) == 0
            assert view.status_label.text() == message
        finally:
            view.close()
    elif case == "4":
        src = "\n\n".join(f"S{i}" for i in range(140))
        sp = _test_paragraphs(src)
        t_head = " " + "\n\n".join(f"甲{i}" for i in range(128))
        tgt = t_head + "\n\n".join(f"甲{i}" for i in range(133, 140))
        units, pos = [], 1
        for i in range(128):
            t = f"甲{i}"
            units.append({"start": sp[i][0], "end": sp[i][1], "left": pos, "right": pos + len(t)})
            pos += len(t) + (2 if i < 127 else 0)
        for i in range(133, 140):
            t = f"甲{i}"
            units.append({"start": sp[i][0], "end": sp[i][1], "left": pos, "right": pos + len(t)})
            pos += len(t) + 2
        doc = ow.Document.seed(src, tgt, units)
        st = store_for(doc)
        run0_end = len(t_head)
        cold = st.active_memory_context("target", run0_end)
        st.memory_units()
        hot = st.active_memory_context("target", run0_end)
        assert cold == hot and cold[0].index == 133
    elif case in ("5", "5b", "5c", "5d"):
        # Non-contiguous target or source spans around another paragraph: adopting must refuse.
        if case == "5":
            src, tgt = "P0\n\nP1\n\nP2", "T0a\nT0b\n\nT1\n\nT2"
            doc = ow.Document.seed(src, tgt, [
                {"start": 0, "end": 2, "left": 0, "right": 7},
                {"start": 4, "end": 6, "left": 9, "right": 11},
                {"start": 8, "end": 10, "left": 13, "right": 15},
            ])
            doc = ow.edit(doc, "target", 4, 8, "")
            doc = ow.edit(doc, "target", doc.target.index("T2"), doc.target.index("T2"), "T0b\n")
            memory.add("P0", "MEM0", "en", origin="human_confirmed")
        elif case == "5b":
            # S0 / S1 / S2 with T02a / T1 / T02b / T02c: S0 and S2 share translation while S1 -> T1 sits between.
            doc = ow.Document.seed("S0\n\nS2", "T02a\n\nT02b\n\nT02c", [{"start": 0, "end": 6, "left": 0, "right": 16}])
            doc = ow.edit(doc, "source", 3, 3, "\nS1\n")
            with pytest.raises(ValueError):
                ow.mark(doc, 1, [(4, 6)], over=(5, 5))
            memory.add(doc.source, "MEM0", "en", origin="human_confirmed")
        elif case == "5c":
            # S0 / S_MID / S2 with T02 / T_MID: S0 and S2 share T02 while S_MID -> T_MID sits between in source.
            doc = ow.Document.seed("S0\n\nS2", "T02", [{"start": 0, "end": 6, "left": 0, "right": 3}])
            doc = ow.edit(doc, "source", 3, 3, "\nS_MID\n")
            with pytest.raises(ValueError):
                ow.mark(doc, 1, [(4, 9)], over=(len(doc.target), len(doc.target)))
            memory.add(doc.source, "MEM0", "en", origin="human_confirmed")
        else:
            # S0 / NEW / S2 with T02: untranslated NEW sits between S0 and S2.
            doc = ow.Document.seed("S0\n\nS2", "T02", [{"start": 0, "end": 6, "left": 0, "right": 3}])
            doc = ow.edit(doc, "source", 3, 3, "\nNEW\n")
            memory.add(doc.source, "MEM0", "en", origin="human_confirmed")
        view = ManuscriptView(ApiClient(None), translation_memory=memory)
        try:
            wf = manuscript.empty_workfile()
            wf.update(source=doc.source, target=doc.target, direction="en")
            view._open_inspector(view.memory_scroll)
            view._replace_document(wf, None)
            view._controller.edits.ownership = doc
            view.source_edit.set_raw_cursor_offset(1)
            view._caret_side = "source"
            view._follow_caret()
            view._refresh_tm_panel()
            pair = view.tm_panel.active.occurrence
            assert view._controller.edits.replaceable_target(pair) is None
            view._apply_tm_match(view.tm_panel.matches[0])
            assert view._payload["target"] == doc.target
            assert view._controller.edits.ownership == doc
            assert view.status_label.text() == strings.TM_PANEL_APPLY_NOT_PAIRED
            if case != "5":
                assert ow.plan(doc).unresolved
                assert not ow.plan(doc).pending
        finally:
            view.close()
    elif case == "5e":
        # Two links may not claim the same target. A failed transaction
        # cannot invalidate a previously confirmed group.
        doc = ow.Document.seed("P0\n\nGAP\n\nP1", "T01", [{"start": 0, "end": 11, "left": 0, "right": 3}])
        with pytest.raises(ValueError):
            ow.realign(doc, [
                {"source": {"start": a, "end": a + 2}, "target": {"start": 0, "end": 3}}
                for a in (0, 9)
            ])
        assert ow.translation_of(doc, 0, 11) == (0, 3)
    elif case == "6":
        # P2 and what was typed for it are not paired yet: P0 and P1 stay confirmable, P2 is not filled over it.
        doc = ow.edit(confirmed("P0\n\nP1", "T0\n\nT1"), "source", 6, 6, "\n\nP2")
        doc = ow.edit(doc, "target", 6, 6, "\n\nT2")
        assert ow.plan(doc).unresolved
        st = store_for(doc)
        cold = st.active_memory_context("source", 1)
        assert [p.status for p in focused_units(st)] == ["ready", "ready", "needs_manual_split"]
        assert st.active_memory_context("target", 9)[0].status == "unpaired_target"
        assert cold == st.active_memory_context("source", 1)


def test_realign_over_interleaved_translation_preserves_unrelated_links(qapp, tmp_path) -> None:
    """Realigning a paragraph whose target contains another paragraph's line makes it
    confirmable without touching other locks. Replacing part of a group leaves
    a question at the displaced sibling."""
    from PySide6.QtGui import QTextCursor

    from wuwaterm_client.document import ownership as ow

    source = "甲一。\n甲二。\n甲三。\n\n乙。\n\n丙。\n\n丁。"
    target = "A1.\nA2.\nA3.\n\nB.\n\nC.\n\nD. Dee."

    def machine_doc() -> ow.Document:
        doc = ow.mark(ow.Document.reopen(source, ""), "r1")
        pos = 0
        for sp, tp in zip(source.split("\n\n"), target.split("\n\n")):
            a = source.index(sp, pos)
            b = a + len(sp)
            pos = b
            doc = ow.land_over(doc, "r1", source, a, b, tp).document
        assert doc is not None and doc.target == target
        return doc

    memory = tm.TranslationMemory(tmp_path / "tm.sqlite")
    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        wf = empty_workfile()
        wf.update(source=source, target=target, direction="en")
        view._open_inspector(view.memory_scroll)
        view._replace_document(wf, read=machine_doc())

        # Confirm paragraph 1 (乙 -> B.) first so its lock must stay untouched.
        sc = view.source_edit.textCursor()
        sc.setPosition(source.index("乙。"))
        view.source_edit.setTextCursor(sc)
        view._caret_side = "source"
        view._refresh_segments()
        view._refresh_tm_panel()
        view.tm_panel.confirm_button.click()
        assert len(memory.entries()) == 1

        # Move D. Dee. into the middle of paragraph 0's translation.
        t_raw = view.target_edit.raw_text()
        i_d = t_raw.index("\n\nD. Dee.")
        tc = view.target_edit.textCursor()
        tc.setPosition(i_d)
        tc.setPosition(i_d + len("\n\nD. Dee."), QTextCursor.MoveMode.KeepAnchor)
        tc.removeSelectedText()
        i_a2 = view.target_edit.raw_text().index("A2.") + len("A2.")
        tc = view.target_edit.textCursor()
        tc.setPosition(i_a2)
        tc.insertText("\nD. Dee.")
        assert view._payload["target"] == "A1.\nA2.\nD. Dee.\nA3.\n\nB.\n\nC."

        # Paragraph 0 is refused for both confirm and apply.
        sc = view.source_edit.textCursor()
        sc.setPosition(0)
        view.source_edit.setTextCursor(sc)
        view._caret_side = "source"
        view._refresh_segments()
        view._refresh_tm_panel()
        assert not view.tm_panel.confirm_button.isEnabled()
        view._confirm_segment_to_memory()
        assert view.status_label.text() == strings.TM_PANEL_CONFIRM_NOT_READY
        assert len(memory.entries()) == 1

        # Realign paragraph 0 over the interleaved line: now confirmable, lockable, and isolated.
        s0_end = source.index("\n\n")
        t0_end = view._payload["target"].index("\n\n")
        view._controller.edits.ownership = ow.realign(
            view._controller.edits.ownership,
            [{"source": {"start": 0, "end": s0_end}, "target": {"start": 0, "end": t0_end}}],
        )
        view._refresh_segments()
        view._refresh_tm_panel()
        assert view.tm_panel.confirm_button.isEnabled()
        view.tm_panel.confirm_button.click()
        assert len(memory.entries()) == 2
        confirmed = {view._payload["target"][slice(*row["target"])]
                     for row in view._controller.edits.ownership.query("memory") if row["confirmed"]}
        assert confirmed == {"A1.\nA2.\nD. Dee.\nA3.", "B."}
        assert ow.translation_of(view._controller.edits.ownership, source.index("丙。"), source.index("丙。") + 2) == (
            view._payload["target"].index("C."), view._payload["target"].index("C.") + 2,
        )
        assert ow.translation_of(view._controller.edits.ownership, source.index("丁。"), source.index("丁。") + 2) == ()

        # A local decision must leave a shifted pair and unrelated edits intact.
        aligns = [
            {"source": {"start": source.index(s), "end": source.index(s) + len(s), "text": s},
             "target": {"start": target.index(t), "end": target.index(t) + len(t), "text": t}}
            for s, t in zip(source.split("\n\n"), target.split("\n\n"))
        ]
        wf2 = empty_workfile()
        wf2.update(source=source, target=target, direction="en", alignments=aligns)
        view._replace_document(wf2, read=machine_doc())
        tc = view.target_edit.textCursor()
        tc.setPosition(0)
        tc.setPosition(len("A1.\nA2.\nA3.\n\n"), QTextCursor.MoveMode.KeepAnchor)
        tc.removeSelectedText()
        tc = view.target_edit.textCursor()
        tc.movePosition(QTextCursor.MoveOperation.End)
        tc.insertText("\n\nA1.\nA2.\nA3.")
        sc = view.source_edit.textCursor()
        i_yi = view.source_edit.raw_text().index("乙。")
        sc.setPosition(i_yi)
        sc.setPosition(i_yi + 2, QTextCursor.MoveMode.KeepAnchor)
        sc.insertText("新乙。")
        before_plan = ow.plan(view._controller.edits.ownership)
        assert before_plan.pending or before_plan.unresolved
        edits = view._controller.edits
        old = edits.ownership
        stop = (i_yi, i_yi + 3)
        edits.record_alignment(edits.ownership, action="omit", source=stop)
        assert view._payload["alignments"] is None
        assert list(stop) in ow.plan(edits.ownership).omitted
        view._undo_replace()
        assert edits.ownership is old
        t_now = view._payload["target"]
        assert ow.translation_of(old, 0, s0_end) == ()  # deletion + plain typing is not a cut receipt
        chosen = (t_now.index("A1."), len(t_now))
        edits.record_alignment(edits.ownership, "align", (0, s0_end), chosen)
        assert ow.translation_of(edits.ownership, 0, s0_end) == chosen

        # An explicit pair over one half of a larger group leaves its sibling for review.
        s_three, t_three = "甲。\n\n乙。\n\n丙。", "A.\n\nB.\n\nC."
        wf3 = empty_workfile()
        wf3.update(source=s_three, target=t_three, direction="en", alignments=[
            {"source": {"start": 0, "end": 6, "text": "甲。\n\n乙。"}, "target": {"start": 0, "end": 2, "text": "A."}},
            {"source": {"start": 8, "end": 10, "text": "丙。"}, "target": {"start": 4, "end": 10, "text": "B.\n\nC."}},
        ])
        view._replace_document(wf3, None)
        view._update_controls()
        assert ow.translation_of(view._controller.edits.ownership, 0, 2) is None
        assert ow.translation_of(view._controller.edits.ownership, 8, 10) == (4, 10)
        edits.record_alignment(edits.ownership, "align", (0, 2), (0, 2))
        assert view._payload["alignments"] is None
        assert ow.translation_of(edits.ownership, 0, 2) == (0, 2)
        assert ow.translation_of(edits.ownership, 4, 6) is None
        assert ow.translation_of(edits.ownership, 8, 10) == (4, 10)
        edits.record_alignment(edits.ownership, "align", (4, 6), (4, 6))
        assert ow.translation_of(edits.ownership, 8, 10) is None
        edits.record_alignment(edits.ownership, "align", (8, 10), (8, 10))
        assert [ow.translation_of(edits.ownership, n, n + 2) for n in (0, 4, 8)] == [(0, 2), (4, 6), (8, 10)]
    finally:
        view.close()


def _test_paragraphs(text):
    from wuwaterm_client.document.ownership import Document
    return [tuple(r["source"]) for r in Document.open(text, "").query("memory")]


def test_target_only_edit_triggers_zero_tm_queries_and_fast_jumps_coalesce(qapp, memory, monkeypatch) -> None:
    """Editing the target must not re-query SQLite TM, rapid Alt+Down jumps must
    coalesce into one lookup, and one panel refresh must open only one SQLite connection."""
    src_parts = [f"第{i}句源文。" for i in range(6)]
    tgt_parts = [f"Line {i} target." for i in range(6)]
    src = "\n\n".join(src_parts)
    tgt = "\n\n".join(tgt_parts)
    alignments = []
    s_pos = t_pos = 0
    for sp, tp in zip(src_parts, tgt_parts, strict=True):
        alignments.append({
            "source": {"start": s_pos, "end": s_pos + len(sp), "text": sp},
            "target": {"start": t_pos, "end": t_pos + len(tp), "text": tp},
        })
        s_pos += len(sp) + 2
        t_pos += len(tp) + 2
    for sp, i in zip(src_parts, range(6), strict=True):
        memory.add(sp, f"Line {i} memory.", "en", origin="human_confirmed")

    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    try:
        view.resize(1300, 800)
        view.show()
        view._open_inspector(view.memory_scroll)
        view._replace_document(dict(empty_workfile(), source=src, target=tgt, direction="en", alignments=alignments))
        qapp.processEvents()

        connects: list[int] = []
        orig_connect = memory._connect

        def spy_connect():
            connects.append(1)
            return orig_connect()

        lookups: list[str] = []
        orig_lookup = memory.lookup_segment

        def spy_lookup(source, *args, **kwargs):
            lookups.append(source)
            return orig_lookup(source, *args, **kwargs)

        monkeypatch.setattr(memory, "_connect", spy_connect)
        monkeypatch.setattr(memory, "lookup_segment", spy_lookup)

        # Single panel refresh uses exactly one SQLite connection (count + lookup).
        view.tm_panel.refresh()
        assert len(lookups) == 1
        assert len(connects) == 1

        # Target-only edits trigger 0 SQLite lookups while keeping Confirm button accurate.
        lookups.clear()
        connects.clear()
        view.target_edit.setFocus()
        view.target_edit.set_raw_cursor_offset(0)
        view.target_edit.textCursor().insertText("Edited ")
        view._refresh_derived()
        assert lookups == [] and connects == []
        assert view.tm_panel.confirm_button.isEnabled() is True

        # Rapid _jump_segment calls coalesce through the debounce timer into 1 lookup.
        lookups.clear()
        view.source_edit.setFocus()
        view.source_edit.set_raw_cursor_offset(0)
        view._caret_timer.stop()
        for _ in range(5):
            view._jump_segment(1)
        assert lookups == [] and view._caret_timer.isActive()
        view._follow_caret()
        assert lookups == ["第5句源文。"]
        assert view.tm_panel.matches and view.tm_panel.matches[0].entry.target_text == "Line 5 memory."
    finally:
        view.close()
