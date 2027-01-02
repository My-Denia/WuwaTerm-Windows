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
from contextlib import asynccontextmanager, closing, contextmanager
from threading import Event, current_thread, get_ident
from time import monotonic, sleep

import document_stream as ds
import httpx
import pytest
from manuscript_ui import save_manuscript_as, wait_for_review
from PySide6.QtCore import Qt, QTimer
from PySide6.QtTest import QSignalSpy, QTest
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

from wuwaterm_client import config as config_module
from wuwaterm_client import strings
from wuwaterm_client import translation_memory as tm
from wuwaterm_client.api import ApiClient, DictionaryIdentityResult, MetaResult
from wuwaterm_client.config import ClientConfig
from wuwaterm_client.manuscript import empty_workfile, load_workfile, save_workfile
from wuwaterm_client.semantic_session import SegmentResult
from wuwaterm_client.ui import main_window as main_window_module
from wuwaterm_client.ui import status_view as status_view_module
from wuwaterm_client.ui.main_window import MainWindow
from wuwaterm_client.ui.manuscript_view import ManuscriptView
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
    view._update_controls()
    if list_segments:
        view._refresh_segments()
    show_memory(view)


def show_memory(view):
    view.inspector.setCurrentWidget(view.memory_scroll)
    view.set_inspector_visible(True)
    view._refresh_tm_panel()


@contextmanager
def local_workbench(memory):
    """Expose controller contracts alongside the widget for ownership and review checks."""
    with closing(ManuscriptView(ApiClient(None), translation_memory=memory)) as view:
        yield view, view._controller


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


def install_two(view):
    source, target, alignments = two_segments()
    install(view, source, target, alignments=alignments)


# -- the panel: what the memory holds for the active segment ----------------------


def test_the_panel_lists_the_confirmed_pair_for_the_segment_at_the_caret(qapp, memory) -> None:
    memory.add("First line.", "首句。", "en", next_source="Second line.", origin="human_confirmed",
               terms_db_revision=REVISION)
    with closing(ManuscriptView(ApiClient(None), translation_memory=memory)) as view:
        view.provenance.record_live_review_dictionary({"revision": REVISION})
        install_two(view)
        view.segments_page.segment_list.setCurrentRow(0)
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


def test_a_changed_number_is_shown_as_a_reference_to_check(qapp, memory) -> None:
    source = "First line, +7 ATK. Second line."
    target = "首句，攻击 +7。"
    alignments = alignments_for(source, target, [("First line, +7 ATK.", "首句，攻击 +7。"), ("Second line.", "")])
    memory.add("First line, +5 ATK.", "首句，攻击 +5。", "en", next_source="Second line.", origin="human_confirmed")
    with closing(ManuscriptView(ApiClient(None), translation_memory=memory)) as view:
        install(view, source, target, alignments=alignments)
        view.segments_page.segment_list.setCurrentRow(0)
        match = view.tm_panel.matches[0]
        assert match.match_kind == tm.TM_MATCH_NUMERIC_VARIANT
        card = first_hit_text(view.tm_panel)
        assert strings.TM_MATCH_NUMERIC in card
        assert strings.TM_STALE_NUMERIC in card
        assert strings.TM_MATCH_RECHECK.format(reasons=strings.TM_STALE_NUMERIC) in card
        assert match.needs_recheck is True


def test_an_entry_confirmed_under_another_dictionary_says_the_revision_moved(qapp, memory) -> None:
    memory.add("First line.", "首句。", "en", origin="human_confirmed", terms_db_revision=OTHER_REVISION)
    with closing(ManuscriptView(ApiClient(None), translation_memory=memory)) as view:
        install_two(view)
        view.segments_page.segment_list.setCurrentRow(0)
        # Nothing known yet: no revision to compare against.
        assert strings.TM_STALE_TERMS not in first_hit_text(view.tm_panel)
        # The live review dictionary names REVISION; the entry says another.
        view.provenance.record_live_review_dictionary({"revision": REVISION})
        assert strings.TM_STALE_TERMS in first_hit_text(view.tm_panel)


def test_adopting_a_candidate_is_one_edit_that_ctrl_z_takes_back(qapp, memory) -> None:
    source, target, alignments = two_segments()
    memory.add("First line.", "首句。", "en", next_source="Second line.", origin="human_confirmed",
               terms_db_revision=REVISION)
    with local_workbench(memory) as (view, controller):
        view.provenance.record_live_review_dictionary({"revision": REVISION})
        install(view, source, target, alignments=alignments)
        view.segments_page.segment_list.setCurrentRow(0)
        # Listed, and nothing has changed: a match never replaces text by itself.
        assert view.target_edit.raw_text() == target
        apply_first_hit(view.tm_panel)
        assert view.target_edit.raw_text() == "首句。"
        assert view.document_dirty and view.undo_button.isEnabled()
        assert controller.edits.payload["target"] == "首句。"
        assert view.status_label.text() == strings.TM_PANEL_APPLIED
        view.target_edit.setFocus()
        QTest.keyClick(view.target_edit, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
        assert view.target_edit.raw_text() == target
        assert not view.document_dirty and not view.undo_button.isEnabled()
        assert controller.edits.payload["target"] == target


# -- the one way into the memory -------------------------------------------------


def test_review_rescans_after_confirmation_in_memory_without_text_changes(qapp, memory):
    view = ManuscriptView(ApiClient(None), translation_memory=memory)
    install_two(view)
    view.inspector.setCurrentWidget(view.inspector_scroll)
    before = view._consistency_scan.snapshot
    assert before is not None and not view._consistency_scan.issues
    show_memory(view)
    view.segments_page.segment_list.setCurrentRow(0)
    view.tm_panel.confirm_button.click()
    current = view._controller.consistency_snapshot()
    assert len(memory) == 1 and current.revision[0] is not before.revision[0]
    assert current.revision[1] == before.revision[1]
    view.inspector.setCurrentWidget(view.inspector_scroll)
    assert view._consistency_scan.snapshot == current
    assert view.layers_card.l1_run_button.isEnabled()
    view.close()


def test_nothing_is_stored_until_the_person_confirms_the_segment(qapp, memory) -> None:
    with closing(ManuscriptView(ApiClient(None), translation_memory=memory)) as view:
        install_two(view)
        view.segments_page.segment_list.setCurrentRow(0)
        # Typing a translation is not a confirmation.
        view.target_edit.textCursor().insertText("。")
        view.segments_track_button.click()
        show_memory(view)
        assert len(memory) == 0
        assert strings.TM_PANEL_NO_MATCH in view.tm_panel.notice_label.text()

        # Only the explicit button writes, and it writes what is on screen now.
        view.segments_page.segment_list.setCurrentRow(0)
        shown = view.target_edit.raw_text()
        view.tm_panel.confirm_button.click()
        assert len(memory) == 1
        entry = memory.entries()[0]
        assert entry.origin == "human_confirmed"
        assert entry.source_text == "First line."
        assert entry.target_text == shown
        assert view.status_label.text() == strings.TM_PANEL_CONFIRMED.format(count=entry.use_count)
        # The panel now lists it for the segment.
        assert view.tm_panel.matches and view.tm_panel.matches[0].entry.id == entry.id


def test_a_segment_without_a_translation_is_never_confirmed(qapp, memory) -> None:
    with closing(ManuscriptView(ApiClient(None), translation_memory=memory)) as view:
        install_two(view)
        view.segments_page.segment_list.setCurrentRow(1)
        assert view.tm_panel.active.target == ""
        # Nothing to confirm: the button is off, and the refusal behind it says why.
        assert view.tm_panel.confirm_button.isEnabled() is False
        view.tm_panel.confirm_requested.emit()
        assert len(memory) == 0
        assert view.status_label.text() == strings.TM_PANEL_CONFIRM_EMPTY


def test_without_a_memory_the_panel_says_so_and_writes_nothing(qapp, tmp_path) -> None:
    view = ManuscriptView(ApiClient(None))
    try:
        assert view.tm_panel.memory is None
        install(view, *two_segments()[:2], alignments=two_segments()[2])
        view.segments_page.segment_list.setCurrentRow(0)
        assert view.tm_panel.notice_label.text() == strings.TM_PANEL_NO_MEMORY
        assert view.tm_panel.confirm_button.isEnabled() is False
        view.tm_panel.confirm_requested.emit()
        assert view.status_label.text() == strings.TM_PANEL_NO_MEMORY
        assert list(tmp_path.iterdir()) == []
    finally:
        view.close()


def test_a_confirmed_pair_stays_out_of_the_saved_manuscript(qapp, memory, tmp_path, monkeypatch) -> None:
    with closing(ManuscriptView(ApiClient(None), translation_memory=memory)) as view:
        install_two(view)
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
        view.undo_button.click()
        assert {r["target_index"] for r in view._controller.edits.ownership.protection()} == set() and view.document_dirty is False
        view.redo_button.click()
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
        view2.tm_panel.check_button.click()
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
    with closing(ManuscriptView(ApiClient(None), translation_memory=memory)) as view:
        view.provenance.record_live_review_dictionary({"revision": REVISION})
        install(view, source, target, alignments=alignments)
        view.segments_page.segment_list.setCurrentRow(1)
        assert view.tm_panel.active.source == ""
        # A blank source is not a lookup: the notice says so instead of
        # reporting the memory file as invalid.
        assert view.tm_panel.notice_label.text() == strings.TM_PANEL_NO_SOURCE
        assert view.tm_panel.matches == []
        assert view.tm_panel.confirm_button.isEnabled() is False
        view.tm_panel.check_button.click()
        # It is skipped and counted, not reported as a broken memory file;
        # the single source segment has no context, so it counts as reference-only.
        assert view.tm_panel.summary.skipped == 1
        assert view.tm_panel.summary.fresh == 0
        assert view.tm_panel.summary.stale == 1
        assert strings.TM_PANEL_CHECK_SKIPPED.format(n=1, max=tm.SOURCE_SCALARS[1]) in view.status_label.text()
        assert strings.TM_PANEL_UNUSABLE.split("{")[0] not in view.status_label.text()
        assert view.tm_panel.check_button.isEnabled() is True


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
        with local_workbench(memory) as (view, controller):
            view.provenance.record_live_review_dictionary({"revision": REVISION})
            install(view, source, target, alignments=alignments)
            view.tm_panel.check_button.click()
            assert view.tm_panel.summary.fillable == 2
            view.tm_panel.fill_button.click()
            # Both segments are empty at target offset 3; the text must follow the
            # source order, not the translations' alphabetical order.
            assert controller.edits.payload["target"] == "甲句。 zulu. alpha."
            view.segments_track_button.click()
            filled = alignment_rows(controller.edits.ownership)
            assert [entry["target"]["text"] for entry in filled] == ["甲句。", "zulu.", "alpha."]
            assert all(entry["target"] is not None for entry in filled)
            assert "needs_manual_split" not in [pair.status for pair in controller.edits.current_pairs()]
            # One edit step: undo puts the single translated paragraph back.
            view.target_edit.setFocus()
            QTest.keyClick(view.target_edit, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
            assert controller.edits.payload["target"] == target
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
        with local_workbench(memory) as (view, controller):
            view.provenance.record_live_review_dictionary({"revision": REVISION})
            install(view, source, target, alignments=alignments)
            pairs = controller.edits.current_pairs()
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
                controller.session.add(result)
                results.append(result)
            view.tm_panel.check_button.click()
            assert view.tm_panel.summary.fillable == 2
            view.tm_panel.fill_button.click()
            assert controller.edits.payload["target"] == "甲句。 zulu. 丙句。 alpha. 戊句。"
            # Every reviewed span lies on its own translation in the new text.
            for result, text in zip(results, ("甲句。", "丙句。", "戊句。")):
                start, end = result.target_core
                assert controller.edits.payload["target"][start:end] == text
                assert result.invalid is False
            assert alignment_rows(controller.edits.ownership)[1]["target"]["text"] == "zulu."
            assert alignment_rows(controller.edits.ownership)[3]["target"]["text"] == "alpha."
        await asyncio.sleep(0)

    asyncio.run(scenario())


# -- adopting a candidate into an untranslated segment ----------------------------


def test_adopting_a_candidate_fills_an_untranslated_segment_into_its_alignment(qapp, memory) -> None:
    memory.add("Second line.", "乙句。", "en", prev_source="First line.", origin="human_confirmed")
    with local_workbench(memory) as (view, controller):
        install_two(view)
        view.segments_page.segment_list.setCurrentRow(1)
        assert view.tm_panel.active.target == ""
        apply_first_hit(view.tm_panel)
        # The pair is a fill, so its own alignment entry receives the text and
        # the segment does not fall back to needing a manual split.
        assert alignment_rows(controller.edits.ownership)[1]["target"] is not None
        assert alignment_rows(controller.edits.ownership)[1]["target"]["text"] == "乙句。"
        filled = controller.edits.payload["target"]
        assert filled.endswith("乙句。") and filled.startswith("甲句。")
        view.segments_track_button.click()
        assert "needs_manual_split" not in [pair.status for pair in controller.edits.current_pairs()]
        assert "乙句。" in controller.edits.payload["target"]


# -- the panel follows the caret on every track -----------------------------------


def test_only_visible_candidates_follow_the_exact_occurrence(qapp, memory, monkeypatch) -> None:
    from wuwaterm_client.document.ownership import Document

    source = "\n\n".join(["甲"] * 4)
    target = "\n\n".join(["A"] * 4)
    doc = Document.seed(source, target, [
        {"start": i, "end": i + 1, "left": i, "right": i + 1} for i in (0, 3, 6, 9)
    ])
    memory.add("甲", "New", "en", origin="human_confirmed")
    with closing(ManuscriptView(ApiClient(None), translation_memory=memory)) as view:
        view.resize(1300, 800)
        view.show()
        panel = view.tm_panel
        show_memory(view)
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


def test_memory_follows_the_caret_without_building_the_segment_list(qapp, memory) -> None:
    source, target, alignments = two_segments()
    memory.add("First line.", "首句。", "en", next_source="Second line.", origin="human_confirmed")
    memory.add("Second line.", "乙句。", "en", prev_source="First line.", origin="human_confirmed")
    with closing(ManuscriptView(ApiClient(None), translation_memory=memory)) as view:
        view.resize(1300, 800)
        view.show()
        install(view, source, target, alignments=alignments, list_segments=False)
        assert view.track_group.checkedId() == 0
        assert view.segments_page.segment_list.count() == 0
        view.target_edit.setFocus()
        view.target_edit.set_raw_cursor_offset(0)
        assert view.tm_panel.matches[0].entry.target_text == "首句。"
        view.source_edit.setFocus()
        changed = QSignalSpy(view.workbenchStatusChanged)
        view.source_edit.set_raw_cursor_offset(source.index("Second"))
        assert changed.wait(2000)
        assert view.tm_panel.active.source == "Second line."
        assert view.segments_page.segment_list.count() == 0
        assert view.tm_panel.matches[0].entry.target_text == "乙句。"


# -- a source the store cannot hold ------------------------------------------------


def test_a_segment_longer_than_the_memory_holds_is_not_a_broken_file(qapp, memory) -> None:
    limit = tm.SOURCE_SCALARS[1]
    long_source = "字" * (limit + 1)
    memory.add("First line.", "首句。", "en", origin="human_confirmed")
    with local_workbench(memory) as (view, controller):
        install(view, long_source, "甲句。",
                alignments=[{"source": {"start": 0, "end": len(long_source), "text": long_source},
                             "target": {"start": 0, "end": 3, "text": "甲句。"}}])
        assert len(view.tm_panel.active.source) == limit + 1
        assert view.tm_panel.notice_label.text() == strings.TM_PANEL_SOURCE_TOO_LONG.format(
            length=limit + 1, max=limit)
        assert strings.TM_PANEL_UNUSABLE.split("{")[0] not in view.tm_panel.notice_label.text()
        assert view.tm_panel.confirm_button.isEnabled() is True
        # The check still runs: it skips this segment and says so.
        assert view.tm_panel.check_button.isEnabled() is True
        view.tm_panel.check_button.click()
        assert view.tm_panel.summary.skipped == 1
        assert strings.TM_PANEL_UNUSABLE.split("{")[0] not in view.status_label.text()
        # Confirming still protects a recognized long paragraph, without writing to TM.

        view.tm_panel.confirm_button.click()
        assert view.status_label.text() == strings.TM_PANEL_CONFIRMED_PROTECTED_ONLY.format(max=limit)
        assert len(memory) == 1
        prot = controller.edits.ownership.protection()
        assert [(p["target_index"], p["origin"]) for p in prot] == [(0, "confirmed")]


def test_the_reuse_check_classifies_the_segments_it_can_read(qapp, memory) -> None:
    limit = tm.SOURCE_SCALARS[1]
    memory.add("Alpha line.", "甲句。", "en", origin="human_confirmed", terms_db_revision=REVISION)
    memory.add("Gamma line.", "丙句。", "en", origin="human_confirmed", terms_db_revision=REVISION)
    with local_workbench(memory) as (view, controller):
        view.provenance.record_live_review_dictionary({"revision": REVISION})
        install(view, "\n\n".join(["Alpha line.", "字" * (limit + 1), "Gamma line."]), "")
        classes, _ = controller.translator.memory_offers(REVISION, None)
        # The unreadable middle segment is skipped; the others are still read,
        # with no context on the side the skip took away.
        assert classes[1] is None
        assert [item.status for item in (classes[0], classes[2])] == ["exact_fresh", "exact_fresh"]
        assert classes[2].match.entry.target_text == "丙句。"
        assert classes[2].index == 2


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
    with closing(ManuscriptView(ApiClient(None), translation_memory=memory)) as view:
        install(view, source, target, alignments=alignments)
        assert len(view.tm_panel.active.source) == len(short)
        assert view.tm_panel.active.next_source is None
        view.segments_page.segment_list.setCurrentRow(0)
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


# -- opening the memory, and what a failure means ---------------------------------


def test_a_memory_that_cannot_be_opened_leaves_the_workbench_running(qapp, monkeypatch) -> None:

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
    memory.add("First line.", "首句。", "en", next_source="Second line.", origin="human_confirmed",
               terms_db_revision=REVISION)
    with closing(ManuscriptView(ApiClient(None), translation_memory=memory)) as view:
        install_two(view)
        view.segments_page.segment_list.setCurrentRow(0)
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


def _until(condition):
    deadline = monotonic() + 3
    while not condition():
        assert monotonic() < deadline
        QApplication.processEvents()
        sleep(0.001)


def _loaded(dialog):
    _until(lambda: dialog.count_label.text() != strings.STATUS_LOADING)


def test_manager_queries_sqlite_and_keeps_the_edited_row_selected(qapp, memory, monkeypatch):
    match = memory.add("Straße", "街道", "zh")
    memory.add("甲", "First", "en")
    payload = json.loads(memory.export_tm_json().data)
    seed = next(e for e in payload["entries"] if e["direction"] == "en")
    payload["entries"] = [dict(seed, source_text=f"今汐{i}") for i in range(120)]
    memory.import_tm_json_bytes(json.dumps(payload).encode())
    sql = []
    threads = set()
    connect = sqlite3.connect

    def traced(*args, **kwargs):
        db = connect(*args, **kwargs)
        threads.add(get_ident())
        db.set_trace_callback(sql.append)
        return db

    monkeypatch.setattr(sqlite3, "connect", traced)
    dialog = TranslationMemoryDialog(memory)
    try:
        model = dialog.table.model()
        _loaded(dialog)
        assert model.rowCount() == 122 and model.index(0, 0).data() == "今汐119"
        _until(lambda: model.index(121, 1).data() == "街道")
        dialog.search_edit.setText("今汐")
        _loaded(dialog)
        _until(lambda: model.index(119, 0).data() == "今汐0")
        assert model.rowCount() == 120 and model.index(119, 0).data() == "今汐0"
        dialog.search_edit.setText(" STRASSE ")
        _loaded(dialog)
        assert any("tm_fts MATCH" in statement for statement in sql)
        assert model.rowCount() == 1 and model.index(0, 1).data() == "街道"
        assert dialog.count_label.text() == strings.TM_FILTERED_COUNT.format(n=1, total=122)
        dialog.direction_filter.setCurrentIndex(dialog.direction_filter.findData("en"))
        _loaded(dialog)
        assert model.rowCount() == 0
        dialog.direction_filter.setCurrentIndex(0)
        dialog.search_edit.clear()
        _loaded(dialog)
        assert dialog.count_label.text() == strings.TM_ENTRY_COUNT.format(n=122)
        dialog.table.selectRow(121)
        _until(dialog.edit_button.isEnabled)
        assert threads and get_ident() not in threads
        dialog.edit_button.click()
        assert dialog.target_edit.text() == "街道"
        dialog.target_edit.setText("街")
        dialog.submit_button.click()
        _loaded(dialog)
        _until(dialog.remove_button.isEnabled)
        _until(lambda: dialog.table.selectionModel().selectedRows(1)[0].data() == "街")
        assert memory.entry(match.id).target_text == "街"
        def confirm():
            next(b for b in QApplication.activeModalWidget().buttons() if b.text() == strings.TM_REMOVE).click()

        QTimer.singleShot(0, confirm)
        dialog.remove_button.click()
        _loaded(dialog)
        assert memory.entry(match.id) is None and model.rowCount() == 121
        assert not dialog.edit_button.isEnabled()
    finally:
        dialog.close()


def test_manager_reads_a_page_only_once_after_external_deletions(qapp, memory, monkeypatch):
    memory.add("今汐", "Jinhsi", "en")
    payload = json.loads(memory.export_tm_json().data)
    payload["entries"] = [dict(payload["entries"][0], source_text=f"今汐{i}") for i in range(100)]
    memory.import_tm_json_bytes(json.dumps(payload).encode())
    reads = []
    page = tm.ManagerRows.page

    def traced(rows, start):
        reads.append(start)
        return page(rows, start)

    monkeypatch.setattr(tm.ManagerRows, "page", traced)
    dialog = TranslationMemoryDialog(memory)
    try:
        _loaded(dialog)
        with sqlite3.connect(memory.path) as writer:
            writer.execute("DELETE FROM tm_entries")
        model = dialog.table.model()
        assert model.rowCount() == 101
        for _ in range(2):
            for row in range(96, 101):
                for column in range(model.columnCount()):
                    assert model.index(row, column).data() is None
            _until(lambda: not model.pending)
            assert reads.count(96) == 1
        dialog.table.selectRow(96)
        dialog.search_edit.setText("今汐")
        _loaded(dialog)
        assert model.rowCount() == 0 and not dialog.edit_button.isEnabled()
    finally:
        dialog.close()


def test_manager_refreshes_changed_preview_when_count_grows(qapp, memory, monkeypatch):
    memory.add("甲", "First", "en")
    latest = memory.add("乙", "Second", "en")
    monkeypatch.setattr(tm.ManagerRows, "PAGE", 1)
    page = tm.ManagerRows.page

    def delete_before_first_fetch(rows, start):
        if start == 0:
            with closing(sqlite3.connect(memory.path)) as db, db:
                db.execute("DELETE FROM tm_entries WHERE id = ?", (latest.id,))
        return page(rows, start)

    monkeypatch.setattr(tm.ManagerRows, "page", delete_before_first_fetch)
    dialog = TranslationMemoryDialog(memory)
    try:
        model = dialog.table.model()
        _loaded(dialog)
        # A changed database version refreshes Page 0 while preserving the loaded row count.
        assert model.rowCount() == 2 and model.index(0, 0).data() == "甲"
        assert model.index(1, 0).data() is None
        # When an existing cached page is later refreshed as count grows, dataChanged fires.
        changed = QSignalSpy(model.dataChanged)
        replacement = [{"id": 99, "source_text": "新", "target_text": "New",
                        "direction": "en", "use_count": 1, "note": ""}]
        model.receive(0, replacement, 3)
        assert model.rowCount() == 3 and model.index(0, 0).data() == "新"
        assert changed.count() and [index.row() for index in changed.at(0)[:2]] == [0, 0]
    finally:
        dialog.close()


@pytest.mark.parametrize("shown", [False, True])
def test_manager_close_releases_reader_before_deletion(qapp, memory, shown, monkeypatch):
    memory.add("甲", "First", "en")
    seen_sql: list[str] = []
    orig_connect = sqlite3.connect

    def traced_connect(*args, **kwargs):
        db = orig_connect(*args, **kwargs)
        db.set_trace_callback(seen_sql.append)
        return db

    monkeypatch.setattr(sqlite3, "connect", traced_connect)
    dialog = TranslationMemoryDialog(memory)
    if shown:
        dialog.show()
    _loaded(dialog)
    reader = dialog._reader
    rows = reader.rows
    worker = reader._thread
    assert rows.db is not None and reader._db is not None
    assert not reader._db.in_transaction
    dialog.close()
    assert reader.cancel.is_set() and reader.rows is None
    dialog.search_edit.setText("late input")
    dialog.direction_filter.setCurrentIndex(1)
    assert reader.rows is None
    _until(lambda: not worker.is_alive())
    assert rows.db is None and reader._db is None
    assert any("mmap_size = 0" in s.lower() for s in seen_sql), seen_sql
    # After close, the SQLite file has no lingering read handles and can be deleted cleanly.
    memory.path.unlink()
    assert not memory.path.exists()
    dialog.deleteLater()
    QTest.qWait(5)


def test_manager_close_during_nested_dialog_prevents_clear_and_import(qapp, memory, monkeypatch, tmp_path):
    entry = memory.add("甲", "First", "en")
    dialog = TranslationMemoryDialog(memory)
    _loaded(dialog)
    asked = []

    def close_on_ask(*args):
        asked.append(args)
        dialog.close()
        return True

    monkeypatch.setattr(dialog, "_ask", close_on_ask)
    dialog._clear()
    assert asked and memory.entry(entry.id) == entry

    path = tmp_path / "memory.json"
    path.write_bytes(memory.export_tm_json().data)
    memory.remove(entry.id)
    dialog = TranslationMemoryDialog(memory)

    def choose(*args):
        dialog.close()
        return str(path), ""

    monkeypatch.setattr(QFileDialog, "getOpenFileName", choose)
    assert not dialog.import_file()
    assert len(memory) == 0


def test_manager_supersedes_pending_reads_and_closes_without_joining(qapp, memory, monkeypatch):
    memory.add("甲", "First", "en")
    memory.add("乙", "Second", "en")
    dialog = TranslationMemoryDialog(memory)
    dialog.show()
    entered, release, exited = Event(), Event(), Event()
    original = tm.ManagerRows.load

    def blocked(rows, query, *args):
        entered.set()
        try:
            assert release.wait(3)
            return original(rows, query, *args)
        finally:
            exited.set()

    try:
        _loaded(dialog)
        dialog.table.selectRow(0)
        _until(dialog.edit_button.isEnabled)
        dialog.edit_button.click()
        dialog.target_edit.setText("Wrong")
        monkeypatch.setattr(tm.ManagerRows, "load", blocked)
        dialog.search_edit.setText("First")
        assert entered.wait(1)
        assert not dialog.edit_button.isEnabled() and not dialog.remove_button.isEnabled()
        dialog._submit()
        assert memory.entries()[0].target_text == "Second"
        dialog.search_edit.setText("Second")
        release.set()
        _loaded(dialog)
        assert dialog.table.model().index(0, 0).data() == "乙"
        entered.clear()
        release.clear()
        exited.clear()
        dialog.search_edit.clear()
        assert entered.wait(1)
        dialog.close()
        assert dialog._reader.cancel.is_set() and not exited.is_set()
        dialog.deleteLater()
        QTest.qWait(5)
    finally:
        release.set()
        assert exited.wait(1)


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
        _loaded(dialog)
        dialog.source_edit.setText("First line.")
        dialog.target_edit.setText("首句。")
        dialog.submit_button.click()
        _loaded(dialog)
        assert len(memory) == 1 and memory.entries()[0].target_text == "首句。"
    finally:
        dialog.close()


def test_manager_debounce_coalesces_rapid_typing_and_return_bypasses_delay(qapp, memory, monkeypatch):
    memory.add("alpha", "甲", "en")
    memory.add("alpine", "乙", "en")
    memory.add("beta", "丙", "en")
    seen_queries: list[str] = []
    orig_load = tm.ManagerRows.load

    def spy_load(rows, query, *args):
        seen_queries.append(query)
        return orig_load(rows, query, *args)

    monkeypatch.setattr(tm.ManagerRows, "load", spy_load)
    dialog = TranslationMemoryDialog(memory)
    try:
        _loaded(dialog)
        seen_queries.clear()
        # Rapid typing within the 150ms/80ms debounce window executes only the final term.
        for text in ("a", "al", "alp", "alpi", "alpin"):
            dialog.search_edit.setText(text)
            assert dialog.count_label.text() == strings.STATUS_LOADING
        _loaded(dialog)
        assert seen_queries == ["alpin"]
        assert dialog.table.model().rowCount() == 1
        assert dialog.table.model().index(0, 0).data() == "alpine"

        # returnPressed runs with 0ms delay immediately.
        seen_queries.clear()
        dialog.search_edit.setText("b")
        dialog.search_edit.returnPressed.emit()
        _loaded(dialog)
        assert seen_queries == ["b"]
        assert dialog.table.model().rowCount() == 1
        assert dialog.table.model().index(0, 0).data() == "beta"
    finally:
        dialog.close()


def test_manager_lifo_page_coalescing_fixed_header_lru_and_zero_gui_sqlite_writes(qapp, memory, monkeypatch):
    from PySide6.QtWidgets import QHeaderView

    memory.add("seed", "种子", "en")
    payload = json.loads(memory.export_tm_json().data)
    seed = payload["entries"][0]
    payload["entries"] = [dict(seed, source_text=f"词条{i:04d}", target_text=f"item {i:04d}") for i in range(600)]
    memory.import_tm_json_bytes(json.dumps(payload).encode())

    threads: set[int] = set()
    orig_connect = sqlite3.connect

    def traced_connect(*args, **kwargs):
        threads.add(get_ident())
        return orig_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", traced_connect)
    dialog = TranslationMemoryDialog(memory)
    try:
        _loaded(dialog)
        # Vertical header uses Fixed resize mode for O(1) QTableView layout.
        assert dialog.table.verticalHeader().sectionResizeMode(0) == QHeaderView.ResizeMode.Fixed
        model = dialog.table.model()
        assert model.MAX_CACHED_PAGES == 64

        # Queue more than MAX_PENDING_PAGES (4) while pausing the worker on the first page.
        entered, release = Event(), Event()
        orig_page = tm.ManagerRows.page
        fetched_starts: list[int] = []

        def gated_page(rows, start):
            fetched_starts.append(start)
            if not entered.is_set() and start > 0:
                entered.set()
                assert release.wait(3)
            return orig_page(rows, start)

        monkeypatch.setattr(tm.ManagerRows, "page", gated_page)
        # Trigger page 96 (blocks worker), then enqueue 5 more pages so oldest is dropped.
        assert model.index(96, 0).data() is None
        assert entered.wait(1)
        for row_idx in (192, 288, 384, 480, 576):
            assert model.index(row_idx, 0).data() is None
        # Page 192 was evicted from the 4-slot LIFO queue and cleaned from model.pending.
        assert 192 not in model.pending
        assert {288, 384, 480, 576} <= model.pending
        release.set()
        _until(lambda: not model.pending)
        # Re-requesting the previously dropped page 192 works cleanly because pending was cleared.
        model.index(192, 0).data()
        _until(lambda: model.index(192, 0).data() is not None)
        assert model.index(192, 0).data().startswith("词条")

        # Full CRUD (add, update, remove, clear) must never open SQLite on the GUI thread.
        monkeypatch.setattr(tm.ManagerRows, "page", orig_page)
        dialog.source_edit.setText("gui-free add")
        dialog.target_edit.setText("无阻塞添加")
        dialog.submit_button.click()
        _loaded(dialog)
        _until(dialog.edit_button.isEnabled)
        dialog.edit_button.click()
        dialog.target_edit.setText("无阻塞更新")
        dialog.submit_button.click()
        _loaded(dialog)
        _until(dialog.remove_button.isEnabled)

        monkeypatch.setattr(dialog, "_ask", lambda *args: True)
        dialog.remove_button.click()
        _loaded(dialog)
        dialog._clear()
        _loaded(dialog)
        assert model.rowCount() == 0
        assert threads and get_ident() not in threads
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
        with local_workbench(memory) as (view, controller):
            view.provenance.record_live_review_dictionary({"revision": REVISION})
            install(view, source, target, alignments=alignments)
            view.tm_panel.check_button.click()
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
            view.tm_panel.fill_button.click()
            assert controller.edits.payload["target"] == "甲句。乙句。"
            assert view.status_label.text() == strings.TM_PANEL_CHECK_FILLED_CHECKING.format(n=1)
            assert controller.reviews.structure.phase == "running"
            task = controller.reviews.structure_task
            assert task is not None
            await task
            assert controller.reviews.structure.phase == "done"
            assert view.status_label.text() == strings.MANUSCRIPT_L1_SUMMARY.format(
                checked=2, segments=1, count=1
            )
            view.target_edit.setFocus()
            QTest.keyClick(view.target_edit, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
            assert controller.edits.payload["target"] == target

    asyncio.run(scenario())


def test_the_reuse_check_writes_nothing_while_it_counts(qapp, memory) -> None:
    memory.add("First line.", "首句。", "en", next_source="Second line.", origin="human_confirmed",
               terms_db_revision=REVISION)
    with local_workbench(memory) as (view, controller):
        view.provenance.record_live_review_dictionary({"revision": REVISION})
        install_two(view)
        before = (len(memory), view.target_edit.raw_text(), controller.edits.payload["target"], view.document_dirty)
        view.tm_panel.check_button.click()
        assert view.tm_panel.summary.fresh == 1
        # The matching segment already has a translation: nothing is filled.
        assert view.tm_panel.summary.fillable == 0
        assert view.tm_panel.fill_button.text() == ""
        assert (len(memory), view.target_edit.raw_text(), controller.edits.payload["target"], view.document_dirty) == before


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
    with local_workbench(memory) as (view, controller):
        view.provenance.record_live_review_dictionary({"revision": REVISION, "game_version": "3.7.0"})
        install(view, source, target, alignments=alignments)
        view.tm_panel.check_button.click()
        summary = view.tm_panel.summary
        assert summary is not None
        assert (summary.fresh, summary.stale, summary.unmatched) == (0, 1, 2)
        assert summary.fillable == 0
        assert view.tm_panel.fill_button.isHidden()
        assert view.tm_panel.fill_button.isVisible() is False

        # Manual adoption in the panel remains available as reference.
        view.segments_page.segment_list.setCurrentRow(1)
        assert len(view.tm_panel.matches) == 1
        assert view.tm_panel.matches[0].match_kind == tm.TM_MATCH_EXACT
        card = first_hit_text(view.tm_panel)
        assert strings.TM_MATCH_EXACT in card
        assert strings.TM_BADGE_REFERENCE_ONLY in card
        assert "安可！" in card
        apply_first_hit(view.tm_panel)
        assert "安可！" in view.target_edit.raw_text() == controller.edits.payload["target"]

        # Moving Encore! to the end of the manuscript (prev matches, next disappeared) also stays reference-only.
        end_source = "剧情对话：Encore!"
        end_target = "Story line:"
        end_alignments = alignments_for(end_source, end_target, [("剧情对话：", "Story line:"), ("Encore!", "")])
        install(view, end_source, end_target, alignments=end_alignments)
        view.tm_panel.check_button.click()
        assert view.tm_panel.summary.fresh == 0
        assert view.tm_panel.summary.stale == 1
        assert view.tm_panel.fill_button.isHidden()


def test_provenance_unknown_shows_badge_and_never_enters_trusted_fill(qapp, memory) -> None:
    # Stored without terms_db_revision -> provenance_unknown even if context matches.
    memory.add("Second line.", "乙句。", "en", prev_source="First line.", origin="human_confirmed")
    with closing(ManuscriptView(ApiClient(None), translation_memory=memory)) as view:
        view.provenance.record_live_review_dictionary({"revision": REVISION, "source_commit": "c" * 40})
        install_two(view)
        view.segments_page.segment_list.setCurrentRow(1)
        match = view.tm_panel.matches[0]
        assert match.freshness == tm.TM_FRESHNESS_UNKNOWN
        assert match.needs_recheck is True
        assert tm.TM_STALE_PROVENANCE_UNKNOWN in match.stale_reasons
        card = first_hit_text(view.tm_panel)
        assert strings.TM_STALE_PROVENANCE_UNKNOWN in card
        assert strings.TM_MATCH_RECHECK.format(reasons=strings.TM_STALE_PROVENANCE_UNKNOWN) in card

        view.tm_panel.check_button.click()
        assert view.tm_panel.summary.fresh == 0
        assert view.tm_panel.summary.stale == 1
        assert view.tm_panel.summary.fillable == 0
        assert view.tm_panel.fill_button.isHidden()


def test_reconfirming_with_a_new_live_revision_overrides_basis_and_clears_old_game_version(
    qapp, memory
) -> None:
    source, target, alignments = two_segments()
    memory.add(
        "First line.", "甲句。", "en", next_source="Second line.",
        origin="human_confirmed", terms_db_revision=REVISION, game_version="3.7.0",
    )
    with closing(ManuscriptView(ApiClient(None), translation_memory=memory)) as view:
        # Live review dictionary has source_commit but no explicit game_version -> _game_version() must be None.
        install(view, source, target, alignments=alignments)
        view._term_basis = {"dictionary": {"revision": REVISION, "source_commit": "c" * 40}}
        assert view.status_summary()["dictionary"]["revision"] == REVISION
        view.provenance.record_live_review_dictionary({"revision": OTHER_REVISION, "source_commit": "d" * 40})
        assert view.provenance.game_version() is None
        # Live review dictionary takes precedence over stale _term_basis in both view and controller.
        assert view.provenance.terms_db_revision() == OTHER_REVISION
        assert view.provenance.tm_provenance() == (OTHER_REVISION, None)

        view.segments_page.segment_list.setCurrentRow(0)
        view.tm_panel.confirm_button.click()
        (entry,) = memory.entries()
        assert entry.terms_db_revision == OTHER_REVISION
        assert entry.game_version is None
        (match,) = memory.lookup_segment("First line.", "en", next_source="Second line.",
                                         current_terms_db_revision=OTHER_REVISION)
        assert match.freshness == tm.TM_FRESHNESS_VERIFIED


def test_overlong_neighbour_never_grants_context_exact_in_panel_or_reuse_check(qapp, memory) -> None:
    limit = tm.SOURCE_SCALARS[1]
    short = "First line."
    long_tail = "字" * (limit + 1)
    source = f"{short}\n\n{long_tail}"
    target = ""
    alignments = alignments_for(source, target, [(short, ""), (long_tail, "")])
    memory.add(short, "首句。", "en", origin="human_confirmed", terms_db_revision=REVISION)
    with closing(ManuscriptView(ApiClient(None), translation_memory=memory)) as view:
        view.provenance.record_live_review_dictionary({"revision": REVISION})
        install(view, source, target, alignments=alignments)
        view.segments_page.segment_list.setCurrentRow(0)
        assert view.tm_panel.matches[0].match_kind == tm.TM_MATCH_EXACT
        view.tm_panel.check_button.click()
        assert view.tm_panel.summary.fresh == 0
        assert view.tm_panel.summary.stale == 1
        assert view.tm_panel.fill_button.isHidden()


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
            view.tm_panel.check_button.click()
            assert view.tm_panel.summary.fillable == 1
            view.tm_panel.fill_button.click()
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
            view.undo_button.click()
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
    with closing(ManuscriptView(ApiClient(None), translation_memory=memory)) as view:
        view.provenance.record_live_review_dictionary({"revision": REVISION})
        install(view, source, target, alignments=alignments)
        view.segments_page.segment_list.setCurrentRow(1)
        active = view.tm_panel.active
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
        view.tm_panel.check_button.click()
        assert view.tm_panel.summary.fillable == 0
        assert view.tm_panel.summary.stale == 1
        view.segments_page.segment_list.setCurrentRow(1)
        assert [m.match_kind for m in view.tm_panel.matches] == [tm.TM_MATCH_EXACT]
        assert view.tm_panel.fill_button.isHidden()


@pytest.mark.parametrize("action, fail", [("undo", False), ("edit", False), ("undo", True)])
def test_stale_layer_one_after_fill_preserves_status(qapp, memory, hold_native_check, action, fail):
    async def scenario():
        memory.add("Second line.", "乙句。", "en", prev_source="First line.", origin="human_confirmed",
                   terms_db_revision=REVISION)
        started, release = hold_native_check(fail=fail)
        client = ApiClient("https://example.invalid")
        view = ManuscriptView(client, translation_memory=memory)
        try:
            view.provenance.record_live_review_dictionary({"revision": REVISION})
            install_two(view)
            view.tm_panel.check_button.click()
            view.tm_panel.fill_button.click()
            assert strings.TM_AUTO_CHECK_RUNNING in view.status_label.text()
            await asyncio.wait_for(started.wait(), timeout=2)
            task = view._controller.reviews.structure_task
            assert task is not None
            if action == "undo":
                view.undo_button.click()
                assert view._payload["target"] == view.target_edit.raw_text() == "甲句。"
                assert view.status_label.text() == strings.MANUSCRIPT_UNDONE
            else:
                view.target_edit.textCursor().insertText("！")
                view._refresh_derived()
                assert strings.TM_AUTO_CHECK_RUNNING in view.status_label.text()

            release.set()
            await asyncio.wait_for(task, timeout=2)
            assert view._controller.reviews.structure.phase == "idle"
            assert view._controller.reviews.structure.error is None
            if action == "undo":
                assert view.status_label.text() == strings.MANUSCRIPT_UNDONE
                assert strings.MANUSCRIPT_L1_CLEAN.format(checked=0) not in view.status_label.text()
            else:
                assert strings.TM_AUTO_CHECK_RUNNING not in view.status_label.text()
                assert view.status_label.text() == strings.MANUSCRIPT_L1_NOT_RUN
                assert strings.MANUSCRIPT_L1_NOT_RUN in view.layers_card.l1_status.text()
        finally:
            release.set()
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

    source, target, alignments = two_segments()
    memory.add(
        "Second line.", "乙句。", "en", prev_source="First line.",
        origin="human_confirmed", terms_db_revision=OTHER_REVISION, game_version="3.6.0",
    )

    workfile_path = tmp_path / "historical.wuwaterm"
    save_workfile(workfile_path, _historical_workfile_payload(source, target, alignments, old_revision=OTHER_REVISION))

    with closing(ManuscriptView(ApiClient(None), translation_memory=memory)) as view:
        assert view.open_path(workfile_path) is True
        # Even if a historical report is held/inspected on the view, live revision stays None.
        view._show_term_report(view._payload["history"][-1]["report"])
        assert view.provenance.terms_db_revision() is None
        assert view.provenance.tm_provenance() == (None, None)

        view.segments_track_button.click()
        view.segments_page.segment_list.setCurrentRow(1)
        show_memory(view)
        assert len(view.tm_panel.matches) == 1
        match = view.tm_panel.matches[0]
        assert match.freshness == tm.TM_FRESHNESS_UNKNOWN
        assert match.freshness != tm.TM_FRESHNESS_VERIFIED

        view.tm_panel.check_button.click()
        assert view.tm_panel.summary.fresh == 0
        assert view.tm_panel.summary.fillable == 0
        assert view.tm_panel.fill_button.isHidden()

        # Confirming segment 0 does NOT stamp the historical file's OTHER_REVISION onto the new TM row.
        view.segments_page.segment_list.setCurrentRow(0)
        view.tm_panel.confirm_button.click()
        new_entry = next(e for e in memory.entries() if e.source_text == "First line.")
        assert new_entry.terms_db_revision is None


def test_live_meta_game_version_change_marks_old_entries_known_stale_before_review(qapp, tmp_path, memory) -> None:
    """Scenario (c): live /v1/meta reporting source_game_version='3.7.0' makes old '3.6.0'
    entries known_stale (game_version_changed) immediately, even before any live /v1/reviews."""

    source, target, alignments = two_segments()
    memory.add(
        "Second line.", "乙句。", "en", prev_source="First line.",
        origin="human_confirmed", terms_db_revision=OTHER_REVISION, game_version="3.6.0",
    )
    workfile_path = tmp_path / "historical_360.wuwaterm"
    save_workfile(workfile_path, _historical_workfile_payload(source, target, alignments, old_revision=OTHER_REVISION))

    with closing(ManuscriptView(ApiClient(None), translation_memory=memory)) as view:
        assert view.open_path(workfile_path) is True
        view.set_service_meta(
            MetaResult.from_json(_meta_payload(source_commit="b" * 40, term_count=55, source_game_version="3.7.0"))
        )
        assert view.provenance.tm_provenance() == (None, "3.7.0")

        view.segments_track_button.click()
        view.segments_page.segment_list.setCurrentRow(1)
        show_memory(view)
        match = view.tm_panel.matches[0]
        assert match.freshness == tm.TM_FRESHNESS_STALE
        assert tm.TM_STALE_GAME_VERSION in match.stale_reasons
        assert strings.TM_STALE_GAME in first_hit_text(view.tm_panel)

        view.tm_panel.check_button.click()
        assert view.tm_panel.summary.fresh == 0
        assert view.tm_panel.summary.stale == 1
        assert view.tm_panel.summary.fillable == 0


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

    memory.add(
        "First line.", "甲句。", "en", next_source="Second line.",
        origin="human_confirmed", terms_db_revision=REVISION, game_version="3.7.0",
    )
    with closing(ManuscriptView(ApiClient(None), translation_memory=memory)) as view:
        initial_meta = _meta_payload(schema_version="1", source_commit="a" * 40, term_count=42, source_game_version="3.7.0")
        view.set_service_meta(MetaResult.from_json(initial_meta))
        view.provenance.record_live_review_dictionary({
            "schema_version": "1",
            "source_commit": "a" * 40,
            "term_count": 42,
            "revision": REVISION,
        })
        install_two(view)
        view.segments_page.segment_list.setCurrentRow(0)
        assert view.tm_panel.matches[0].freshness == tm.TM_FRESHNESS_VERIFIED

        updated_meta = {**initial_meta, **changed_field}
        view.set_service_meta(MetaResult.from_json(updated_meta))
        assert view.provenance.live_review_dictionary is None
        assert view.provenance.terms_db_revision() is None
        assert view.tm_panel.matches[0].freshness == tm.TM_FRESHNESS_UNKNOWN


def test_startup_silent_meta_and_live_review_end_to_end_tm_confirm_and_reuse(
    qapp, tmp_path, monkeypatch, memory
) -> None:
    """Scenario (e): MainWindow starting on ManuscriptView silently fetches /v1/meta; after a live
    /v1/reviews with matching fingerprint, confirming writes both terms_db_revision and game_version
    and enables verified_fresh batch fill and incremental translation skip."""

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
            install_two(view)
            view.review_button.click()
            assert view._controller.reviews.task is not None
            await asyncio.wait_for(view._controller.reviews.task, timeout=2.0)
            await asyncio.sleep(0)

            assert view.provenance.tm_provenance() == (REVISION, "3.7.0")
            view.segments_page.segment_list.setCurrentRow(0)
            show_memory(view)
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
            assert view.tm_panel.matches[0].freshness == tm.TM_FRESHNESS_VERIFIED

            view.tm_panel.check_button.click()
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


async def deliver_late(release):
    """Simulate an already dispatched response, even if the caller cancelled."""
    try:
        await release.wait()
    except asyncio.CancelledError:
        await asyncio.wait_for(release.wait(), timeout=5)


def test_endpoint_change_clears_live_provenance_and_blocks_late_old_meta_reply(
    qapp, tmp_path, monkeypatch, memory
) -> None:
    """Scenario (f): switching endpoint clears _meta / _live_review_dictionary at once,
    drops a slow in-flight /v1/meta from the old endpoint via generation guard, and clearing
    the endpoint or credential leaves live provenance empty."""

    async def scenario() -> None:
        monkeypatch.setattr(config_module, "app_data_dir", lambda: tmp_path)
        monkeypatch.setattr(main_window_module, "has_token", lambda: True)
        monkeypatch.setattr(status_view_module, "read_token", lambda: "wtd1.test")
        monkeypatch.setattr(status_view_module, "active_backend_name", lambda: "MemoryKeyring")
        monkeypatch.setattr(ClientConfig, "save", lambda self: None)

        old_meta_started = asyncio.Event()
        release_old_meta = asyncio.Event()
        new_meta_started = asyncio.Event()
        release_new_meta = asyncio.Event()
        calls = []
        delivered = []

        async def handler(request: httpx.Request) -> httpx.Response:
            host = request.url.host
            calls.append((host, request.url.path))
            if request.url.path == "/v1/meta":
                if host == "old.example.invalid":
                    if calls.count((host, "/v1/meta")) == 2:
                        old_meta_started.set()
                        await deliver_late(release_old_meta)
                    delivered.append(host)
                    return httpx.Response(200, json=_meta_payload(
                        source_commit="1" * 40, term_count=10, source_game_version="3.6.0", request_id="meta-old",
                    ))
                new_meta_started.set()
                await release_new_meta.wait()
                delivered.append(host)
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
            window.status_view.refresh_button.click()
            old_task = window.status_view._task
            await asyncio.wait_for(old_meta_started.wait(), timeout=2.0)

            # Switch to a new endpoint mid-flight -> immediately clears all live provenance.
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

            assert delivered == ["old.example.invalid", "old.example.invalid", "new.example.invalid"]
            assert [path for _, path in calls] == [
                "/v1/meta", "/v1/capabilities", "/v1/meta", "/v1/meta", "/v1/capabilities",
            ]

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
            window.settings_button.click()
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
            install_two(view)
            view.review_button.click()
            await asyncio.wait_for(review_started.wait(), timeout=2.0)

            release_review.set()
            if view._controller.reviews.task is not None:
                await asyncio.wait_for(view._controller.reviews.task, timeout=2.0)
            await asyncio.sleep(0)
            if window.status_view._task is not None:
                await asyncio.wait_for(window.status_view._task, timeout=2.0)

            # Refetch failed with 503, yet 3.7.0 is preserved and old dictionary is rejected.
            assert meta_calls == 2
            assert window._meta is not None and window._meta.source_game_version == "3.7.0"
            assert view.provenance.service_meta is not None and view.provenance.service_meta.source_game_version == "3.7.0"
            assert view.provenance.live_review_dictionary is None
            assert view.provenance.tm_provenance() == (None, "3.7.0")

            view.segments_page.segment_list.setCurrentRow(1)
            show_memory(view)
            assert view.tm_panel.matches[0].freshness == tm.TM_FRESHNESS_STALE
            view.tm_panel.check_button.click()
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

    async def scenario() -> None:
        current_token = "tok-A"
        monkeypatch.setattr(config_module, "app_data_dir", lambda: tmp_path)
        monkeypatch.setattr(main_window_module, "has_token", lambda: bool(current_token))
        monkeypatch.setattr(main_window_module, "read_token", lambda: current_token)
        monkeypatch.setattr(status_view_module, "read_token", lambda: current_token)
        monkeypatch.setattr(status_view_module, "active_backend_name", lambda: "MemoryKeyring")

        meta_tokens = []
        review_tokens = []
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
                await deliver_late(release_review)
                review_tokens.append(auth)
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
            install_two(view)

            # Start both an in-flight document review AND a segment-mode check_term under tok-A.
            view.review_button.click()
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
            window.settings_button.click()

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
            assert meta_tokens == ["Bearer tok-A", "Bearer tok-B"]
            assert review_tokens == ["Bearer tok-A"] * 2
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
            view.refresh_button.click()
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
    memory.add("First line.", "首句。", "en", next_source="Second line.", origin="human_confirmed",
               terms_db_revision=REVISION)
    with closing(ManuscriptView(ApiClient(None), translation_memory=memory)) as view:
        view.provenance.record_live_review_dictionary({"revision": REVISION})
        install_two(view)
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
            view.tm_panel.refresh()
            assert strings.TM_PANEL_UNUSABLE.split("{")[0] not in view.tm_panel.notice_label.text()
            view.tm_panel.check_button.click()
            assert view.tm_panel.summary is not None
            view.tm_panel.confirm_button.click()
            assert strings.TM_PANEL_CONFIRM_FAILED.split("{")[0] not in view.status_label.text()


def test_settings_dialog_credential_change_is_origin_scoped_and_immediate(
    qapp, tmp_path, monkeypatch, memory
) -> None:
    """Changing/deleting a token in SettingsDialog emits credentialChanged(origin):
    unrelated origins on Cancel must NOT interrupt active reviews/provenance, while
    changing the active origin invalidates provenance & cancels reviews immediately."""
    from PySide6.QtWidgets import QDialog, QMessageBox

    from wuwaterm_client.ui import settings_dialog as settings_dialog_module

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

        requests = []
        delivered = []
        review_started = asyncio.Event()
        release_review = asyncio.Event()

        async def handler(request: httpx.Request) -> httpx.Response:
            auth = request.headers.get("authorization", "")
            requests.append((request.url.path, auth))
            body = json.loads(request.content.decode("utf-8")) if request.content else {}
            if request.url.path == "/v1/meta":
                gv = "3.7.0" if auth.endswith("tok-a") else "3.8.0"
                return httpx.Response(200, json=_meta_payload(source_game_version=gv))
            if request.url.path == "/v1/capabilities":
                return httpx.Response(200, json={"api_version": "v1", "capabilities": ["document-translation-v1"], "request_id": "caps"})
            if request.url.path == "/v1/reviews":
                review_started.set()
                await deliver_late(release_review)
                delivered.append(auth)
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
            install_two(view)
            live_dict = {
                "revision": REVISION,
                "source_commit": window._meta.source_commit,
                "schema_version": window._meta.schema_version,
                "term_count": window._meta.term_count,
                "profile": window._meta.source_profile,
            }
            view.provenance.record_live_review_dictionary(live_dict)

            # Start an in-flight review on active origin https://a.example.
            view.review_button.click()
            task_a = view._controller.reviews.task
            await asyncio.wait_for(review_started.wait(), timeout=2.0)
            gen_before = view._controller.reviews.generation

            # 1. Edit & delete credential for another origin https://b.example, then Cancel.
            changes = []

            def _other_origin_exec(dlg: settings_dialog_module.SettingsDialog) -> int:
                nonlocal next_token
                dlg.base_url_edit.setText("https://b.example")
                next_token = "tok-b"
                dlg.enter_token_button.click()
                changes.append(tokens.get("https://b.example"))
                dlg.forget_token_button.click()
                changes.append(tokens.get("https://b.example"))
                return QDialog.DialogCode.Rejected

            monkeypatch.setattr(settings_dialog_module.SettingsDialog, "exec", _other_origin_exec)
            window.settings_button.click()
            assert changes == ["tok-b", None]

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
            view.review_button.click()
            task_b = view._controller.reviews.task
            await asyncio.wait_for(review_started.wait(), timeout=2.0)
            gen_before_2 = view._controller.reviews.generation
            seen_inside_exec: dict[str, object] = {}

            def _same_origin_exec(dlg: settings_dialog_module.SettingsDialog) -> int:
                nonlocal next_token
                next_token = "tok-a2"
                dlg.enter_token_button.click()
                seen_inside_exec["meta_is_none"] = window._meta is None
                seen_inside_exec["service_meta_is_none"] = view.provenance.service_meta is None
                seen_inside_exec["live_dict_is_none"] = view.provenance.live_review_dictionary is None
                seen_inside_exec["gen_bumped"] = view._controller.reviews.generation > gen_before_2
                return QDialog.DialogCode.Rejected

            monkeypatch.setattr(settings_dialog_module.SettingsDialog, "exec", _same_origin_exec)
            window.settings_button.click()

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
            assert view.provenance.live_review_dictionary is None
            assert delivered == ["Bearer tok-a"] * 2
            assert [path for path, _ in requests] == [
                "/v1/meta", "/v1/capabilities", "/v1/capabilities", "/v1/reviews",
                "/v1/capabilities", "/v1/reviews", "/v1/meta",
            ]
            assert requests[-1][1] == "Bearer tok-a2"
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


META = "/v1/meta"
CAPS = "/v1/capabilities"
TRANSLATE = "/v1/documents/translations"
UNAVAILABLE = 503
STARTUP = (META, CAPS, REVISION)


class Reply:
    """Pause one response after its request reaches the HTTP transport."""

    def __init__(self, value):
        self.value = value
        self.cancelled = asyncio.Event()
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def wait_started(self):
        await asyncio.wait_for(self.started.wait(), timeout=2)


@asynccontextmanager
async def identity_client(*script):
    """Check every request in arrival order, independently of response order."""
    received = []
    answered = []
    expected = [step.value if isinstance(step, Reply) else step for step in script]

    def path(value):
        if isinstance(value, dict):
            return "/v1/dictionary" if "revision" in value else META
        return value if value in (META, CAPS, TRANSLATE) else "/v1/dictionary"

    paths = [path(value) for value in expected]

    async def handler(request):
        index = len(received)
        received.append(request.url.path)
        assert received == paths[:index + 1]
        step = script[index]
        if isinstance(step, Reply):
            step.started.set()
            try:
                async with asyncio.timeout(5):
                    await step.release.wait()
            except asyncio.CancelledError:
                step.cancelled.set()
                await asyncio.wait_for(step.release.wait(), timeout=5)
        answered.append(index)
        value = expected[index]
        if isinstance(value, dict):
            return httpx.Response(200, json=value)
        if value == META:
            return httpx.Response(200, json=_meta_payload())
        if value == CAPS:
            return httpx.Response(200, json={
                "api_version": "v1", "request_id": "caps",
                "capabilities": ["dictionary-identity-v1", "document-translation-v1"],
            })
        if value == TRANSLATE:
            body = json.loads(request.content)
            assert [body["source"][r["start"]:r["end"]].strip() for r in body["scope"]] == ["Second line."]
            return ds.answer(request, lambda text: f"[MT:{text}]")
        if value == UNAVAILABLE:
            return httpx.Response(503, json={"error": {"code": "llm_unavailable"}, "request_id": "req-d"})
        return httpx.Response(200, json=_dictionary_payload(value))

    client = ApiClient("https://api.example.invalid", token_provider=lambda: "wtd1.test",
                       _test_transport=httpx.MockTransport(handler))
    try:
        yield client
        assert received == paths
        assert sorted(answered) == list(range(len(script)))
    finally:
        for step in script:
            if isinstance(step, Reply):
                step.release.set()
        await client.aclose()


@pytest.fixture
def identity_window(qapp, tmp_path, monkeypatch, memory):
    monkeypatch.setattr(config_module, "app_data_dir", lambda: tmp_path)
    monkeypatch.setattr(main_window_module, "has_token", lambda: True)
    monkeypatch.setattr(main_window_module, "open_translation_memory", lambda: memory)

    @asynccontextmanager
    async def open_window(*script):
        async with identity_client(*script) as client:
            monkeypatch.setattr(ApiClient, "from_config", classmethod(lambda cls, cfg: client))
            window = MainWindow(ClientConfig(base_url="https://api.example.invalid"))
            try:
                await asyncio.sleep(0)
                yield window
            finally:
                window.manuscript_view._controller.edits.mark_saved()
                window.close()

    return open_window


async def wait_for_identity(window):
    if window.status_view._task is not None:
        await asyncio.wait_for(window.status_view._task, timeout=2)
    if window._dictionary_task is not None:
        await asyncio.wait_for(window._dictionary_task, timeout=2)
    await asyncio.sleep(0)


def remember_second(memory, revision=REVISION, text="乙句。"):
    memory.add("Second line.", text, "en", prev_source="First line.", origin="human_confirmed",
               terms_db_revision=revision, game_version="3.7.0")


@asynccontextmanager
async def identity_workbench(memory, *script):
    async with identity_client(*script) as client:
        remember_second(memory)
        view = ManuscriptView(client, translation_memory=memory)
        try:
            install_two(view)
            yield view, view._controller.translator
        finally:
            view.close()


async def translate_and_check(view, expected):
    view.translate_button.click()
    await _settle_translation(view)
    assert view.target_edit.raw_text() == expected
    assert view._payload["target"] == expected


def test_the_served_dictionary_identity_is_live_provenance_without_a_review(qapp, memory):
    async def scenario():
        async with identity_workbench(memory, CAPS, REVISION) as (view, runner):
            assert view.provenance.terms_db_revision() is None
            await translate_and_check(view, "甲句。乙句。")
            assert view.provenance.terms_db_revision() == REVISION
            assert view.provenance.game_version() == "3.7.0"
            assert runner.last_tm_translation_summary["reused_segments"] == 1
            assert "记忆复用 1/1 段" in view.status_label.text()

    asyncio.run(scenario())


def test_a_confirmation_records_the_served_dictionary_identity(qapp, memory) -> None:
    """The identity reaches the memory, not only the status line: an entry the
    person confirms in a session that never ran a review is still recorded
    against the served revision, so a later session can classify it."""
    with closing(ManuscriptView(ApiClient(None), translation_memory=memory)) as view:
        install_two(view)
        view.provenance.apply_identity(DictionaryIdentityResult(
            revision=REVISION, schema_version="1", source_commit="a" * 40,
            source_game_version="3.7.0", term_count=42, request_id="req-dictionary",
        ))
        view.segments_page.segment_list.setCurrentRow(0)
        view.tm_panel.confirm_button.click()

        (entry,) = memory.entries()
        assert entry.source_text == "First line."
        assert entry.terms_db_revision == REVISION
        assert entry.game_version == "3.7.0"


def test_a_dictionary_edit_with_the_same_meta_tuple_still_makes_entries_stale(qapp, memory):
    """Only the revision changes. The tuple cannot distinguish a dictionary edit."""
    async def scenario():
        async with identity_workbench(memory, CAPS, OTHER_REVISION, TRANSLATE) as (view, runner):
            view.set_service_meta(MetaResult.from_json(_meta_payload(
                schema_version="1", source_commit="a" * 40, term_count=42, source_game_version="3.7.0",
            )))
            view.provenance.apply_identity(DictionaryIdentityResult(
                revision=OTHER_REVISION, schema_version="1", source_commit="a" * 40,
                source_game_version="3.7.0", term_count=42, request_id="req-dictionary",
            ))
            view.segments_page.segment_list.setCurrentRow(1)
            assert view.provenance.terms_db_revision() == OTHER_REVISION
            assert [match.freshness for match in view.tm_panel.matches] == [tm.TM_FRESHNESS_STALE]
            await translate_and_check(view, "甲句。 [MT:Second line.]")
            assert runner.last_tm_translation_summary is None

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
            install_two(view)
            view.review_button.click()
            await wait_for_review(view)
            assert asked.count("/v1/reviews") == 1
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
    with closing(ManuscriptView(ApiClient(None), translation_memory=memory)) as view:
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


def test_the_window_fetches_the_identity_with_the_meta_and_clears_it_on_failure(identity_window):
    async def scenario():
        async with identity_window(*STARTUP, META, CAPS, UNAVAILABLE) as window:
            await wait_for_identity(window)
            view = window.manuscript_view
            assert view.provenance.service_dictionary is not None
            assert view.provenance.terms_db_revision() == REVISION
            assert view.provenance.game_version() == "3.7.0"
            window.status_view.refresh_button.click()
            await wait_for_identity(window)
            assert_no_identity(view)

    asyncio.run(scenario())


def test_the_identity_wait_shows_cancel_and_cancelling_leaves_the_text_alone(qapp, memory):
    async def scenario():
        probe = Reply(REVISION)
        async with identity_workbench(memory, CAPS, probe) as (view, runner):
            view.translate_button.click()
            await probe.wait_started()
            task = runner.translate_task
            assert task is not None and not task.done()
            assert not view.cancel_button.isHidden() and view.cancel_button.isEnabled()
            assert not view.translate_button.isEnabled()
            assert view.status_label.text() == strings.MANUSCRIPT_TRANSLATE_PROVENANCE

            view.cancel_button.click()
            await asyncio.wait_for(probe.cancelled.wait(), timeout=2)
            assert view.status_label.text() == strings.MANUSCRIPT_TRANSLATE_PROVENANCE_CANCELLED
            assert view.cancel_button.isHidden() and view.translate_button.isEnabled()
            assert view.target_edit.raw_text() == "甲句。"
            probe.release.set()
            await asyncio.wait_for(task, timeout=2)
            assert runner.translate_task is None
            assert view.target_edit.raw_text() == "甲句。"
            assert not view.document_dirty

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
    with closing(ManuscriptView(ApiClient(None), translation_memory=memory)) as view:
        install_two(view)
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


def test_a_newer_meta_drops_the_identity_answer_that_was_already_in_flight(identity_window):
    async def scenario():
        old = Reply(REVISION)
        meta = _meta_payload(source_commit="b" * 40, term_count=43, source_game_version="3.8.0")
        new = _dictionary_payload(OTHER_REVISION, game_version="3.8.0", source_commit="b" * 40, term_count=43)
        async with identity_window(META, CAPS, old, meta, CAPS, new) as window:
            await old.wait_started()
            first_request = window._dictionary_task
            assert first_request is not None
            window.status_view.refresh_button.click()
            await wait_for_identity(window)
            provenance = window.manuscript_view.provenance
            assert provenance.service_dictionary.revision == OTHER_REVISION
            old.release.set()
            await asyncio.wait_for(first_request, timeout=2)
            assert provenance.service_dictionary.revision == OTHER_REVISION
            assert provenance.game_version() == "3.8.0"

    asyncio.run(scenario())


def test_the_same_workbench_notices_a_dictionary_swap_between_two_presses(qapp, memory):
    async def scenario():
        async with identity_workbench(memory, CAPS, REVISION, CAPS, OTHER_REVISION, TRANSLATE) as (view, _):
            await translate_and_check(view, "甲句。乙句。")
            install_two(view)
            await translate_and_check(view, "甲句。 [MT:Second line.]")

    asyncio.run(scenario())


def test_a_failed_dictionary_answer_does_not_reuse_the_cached_review_basis(qapp, memory):
    async def scenario():
        async with identity_workbench(memory, CAPS, UNAVAILABLE, TRANSLATE) as (view, _):
            view.provenance.record_live_review_dictionary({
                "schema_version": "1", "source_commit": "a" * 40, "term_count": 42, "revision": REVISION,
            })
            assert view.provenance.terms_db_revision() == REVISION
            await translate_and_check(view, "甲句。 [MT:Second line.]")
            assert_no_identity(view)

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
    with closing(ManuscriptView(ApiClient(None), translation_memory=memory)) as view:
        install_two(view)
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


def test_switching_to_an_endpoint_without_a_credential_asks_it_nothing(identity_window, monkeypatch):

    async def scenario():
        async with identity_window(*STARTUP) as window:
            await wait_for_identity(window)
            assert window.manuscript_view.provenance.service_dictionary is not None
            monkeypatch.setattr(main_window_module, "has_token", lambda: False)
            window._apply_settings(ClientConfig(base_url="https://b.example"))
            await asyncio.sleep(0)
            assert window._dictionary_task is None
            assert window.manuscript_view.provenance.service_dictionary is None

    asyncio.run(scenario())


def test_a_press_probe_outranks_a_background_identity_answer_already_in_flight(identity_window):
    async def scenario():
        late = Reply(REVISION)
        async with identity_window(META, CAPS, late) as window:
            await late.wait_started()
            view = window.manuscript_view
            view.provenance.apply_identity(DictionaryIdentityResult(
                revision=OTHER_REVISION, schema_version="1", source_commit="a" * 40,
                source_game_version="3.7.0", term_count=42, request_id="req-press",
            ))
            assert view.provenance.terms_db_revision() == OTHER_REVISION
            late.release.set()
            await wait_for_identity(window)
            assert view.provenance.terms_db_revision() == OTHER_REVISION
            assert view.provenance.service_dictionary.revision == OTHER_REVISION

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
        install_two(view)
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
    with closing(ManuscriptView(ApiClient(None), translation_memory=memory)) as view:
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


@pytest.mark.parametrize("cold_start", [False, True], ids=["warm", "cold"])
def test_failed_press_rejects_late_background_identity(identity_window, cold_start):
    async def scenario():
        late = Reply(REVISION)
        startup = [] if cold_start else STARTUP
        async with identity_window(*startup, META, CAPS, late, CAPS, UNAVAILABLE) as window:
            view = window.manuscript_view
            if not cold_start:
                await wait_for_identity(window)
                assert view.provenance.service_dictionary.revision == REVISION
                window.status_view.refresh_button.click()
            await late.wait_started()
            if cold_start:
                assert view.provenance.service_dictionary is None
                assert view.provenance.live_review_dictionary is None

            # Isolate the probe: no document translation should run here.
            assert await view._controller.refresh_live_dictionary_identity() is None
            assert_no_identity(view)
            late.release.set()
            await wait_for_identity(window)
            assert_no_identity(view)

    asyncio.run(scenario())


def assert_no_identity(view):
    assert view.provenance.service_dictionary is None
    assert view.provenance.live_review_dictionary is None
    assert view.provenance.terms_db_revision() is None


@pytest.mark.parametrize(
    "first, background_reply, foreground_reply, stored, model_calls",
    [
        # Both producers overlap. Background always finishes first.
        pytest.param("foreground", OTHER_REVISION, REVISION, REVISION, 1, id="late-foreground"),
        pytest.param("background", REVISION, OTHER_REVISION, OTHER_REVISION, 0, id="new-foreground"),
        pytest.param("background", UNAVAILABLE, OTHER_REVISION, OTHER_REVISION, 0, id="early-503"),
        pytest.param("capabilities", REVISION, OTHER_REVISION, REVISION, 1, id="probe-after-capabilities"),
    ],
)
def test_overlapping_dictionary_requests(
    identity_window, memory, tmp_path, first, background_reply, foreground_reply, stored, model_calls
):
    """Reserve the request ordinal at the dictionary GET, including after slow capabilities."""
    async def scenario():
        background = Reply(background_reply)
        foreground = Reply(CAPS if first == "capabilities" else foreground_reply)
        refresh = [META, CAPS, background]
        order = {
            "foreground": [CAPS, foreground, *refresh],
            "background": [*refresh, CAPS, foreground],
            "capabilities": [foreground, *refresh, foreground_reply],
        }
        remember_second(memory, stored, "旧乙句。" if first == "capabilities" else "乙句。")
        async with identity_window(*STARTUP, *order[first], *([TRANSLATE] * model_calls)) as window:
            await wait_for_identity(window)
            view = window.manuscript_view
            install_two(view)
            if first == "background":
                window.status_view.refresh_button.click()
                await background.wait_started()
                view.translate_button.click()
            else:
                view.translate_button.click()
                await foreground.wait_started()
                window.status_view.refresh_button.click()
            await foreground.wait_started()
            await background.wait_started()

            background.release.set()
            await wait_for_identity(window)
            if background_reply == UNAVAILABLE:
                assert view.provenance.service_dictionary is None
            else:
                assert view.provenance.service_dictionary.revision == background_reply

            foreground.release.set()
            await _settle_translation(view)
            assert view.provenance.service_dictionary.revision == OTHER_REVISION
            assert view.provenance.terms_db_revision() == OTHER_REVISION
            expected = "甲句。 [MT:Second line.]" if model_calls else "甲句。乙句。"
            assert view.target_edit.raw_text() == expected
            assert save_manuscript_as(view, tmp_path / "result.json")
            assert load_workfile(view.document_path)["target"] == expected
            assert [entry.terms_db_revision for entry in memory.entries()] == [stored]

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
    with local_workbench(memory) as (view, controller):
        load_with_doc(view, translated_doc(src_long, tgt_long))
        view.segments_track_button.click()
        view.target_edit.setFocus()
        view.target_edit.set_raw_cursor_offset(len(tgt_long.split("\n\n")[0]))
        view._caret_side = "target"
        view._follow_caret()
        view.tm_panel.confirm_button.click()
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
        view.tm_panel.confirm_button.click()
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
        view.tm_panel.confirm_requested.emit()
        doc = controller.edits.ownership
        assert [doc.target[slice(*row["target"])] for row in doc.query("memory") if row["confirmed"]] == ["Line 50 content"]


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
    with local_workbench(memory) as (view, controller):
        wf = manuscript.empty_workfile()
        wf.update(source=doc.source, target=doc.target, direction="en")
        show_memory(view)
        view._replace_document(wf, None)
        controller.edits.ownership = doc
        view.source_edit.set_raw_cursor_offset(src.index(paras[60]) + 5)
        view._caret_side = "source"
        view._follow_caret()
        view.tm_panel.apply_requested.emit(view.tm_panel.matches[0])
        target_paras = controller.edits.payload["target"].split("\n\n")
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
        controller.edits.ownership = doc2
        off501 = src2.index(paras2[501]) + 2
        before = controller.edits.active_memory_context("source", off501)
        view.tm_panel.check_button.click()
        after = controller.edits.active_memory_context("source", off501)
        assert before == after
        assert before[1] == paras2[500] and before[2] == paras2[502]
        assert before[0].index == after[0].index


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
        with local_workbench(memory) as (view, controller):
            wf = manuscript.empty_workfile()
            wf.update(source=doc.source, target=doc.target, direction="en")
            show_memory(view)
            view._replace_document(wf, None)
            controller.edits.ownership = doc
            view.source_edit.set_raw_cursor_offset(offset)
            view._caret_side = "source"
            view._follow_caret()
            assert view.tm_panel.confirm_button.isEnabled() is False
            view.tm_panel.confirm_requested.emit()
            assert len(memory) == 0
            assert view.status_label.text() == message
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
            show_memory(view)
            view._replace_document(wf, None)
            view._controller.edits.ownership = doc
            view.source_edit.set_raw_cursor_offset(1)
            view._caret_side = "source"
            view._follow_caret()
            view._refresh_tm_panel()
            pair = view.tm_panel.active.occurrence
            assert view._controller.edits.replaceable_target(pair) is None
            view.tm_panel.apply_requested.emit(view.tm_panel.matches[0])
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
    with local_workbench(memory) as (view, controller):
        wf = empty_workfile()
        wf.update(source=source, target=target, direction="en")
        show_memory(view)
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
        assert controller.edits.payload["target"] == "A1.\nA2.\nD. Dee.\nA3.\n\nB.\n\nC."

        # Paragraph 0 is refused for both confirm and apply.
        sc = view.source_edit.textCursor()
        sc.setPosition(0)
        view.source_edit.setTextCursor(sc)
        view._caret_side = "source"
        view._refresh_segments()
        view._refresh_tm_panel()
        assert not view.tm_panel.confirm_button.isEnabled()
        view.tm_panel.confirm_requested.emit()
        assert view.status_label.text() == strings.TM_PANEL_CONFIRM_NOT_READY
        assert len(memory.entries()) == 1

        # Realign paragraph 0 over the interleaved line: now confirmable, lockable, and isolated.
        s0_end = source.index("\n\n")
        t0_end = controller.edits.payload["target"].index("\n\n")
        controller.edits.ownership = ow.realign(
            controller.edits.ownership,
            [{"source": {"start": 0, "end": s0_end}, "target": {"start": 0, "end": t0_end}}],
        )
        view._refresh_segments()
        view._refresh_tm_panel()
        assert view.tm_panel.confirm_button.isEnabled()
        view.tm_panel.confirm_button.click()
        assert len(memory.entries()) == 2
        confirmed = {controller.edits.payload["target"][slice(*row["target"])]
                     for row in controller.edits.ownership.query("memory") if row["confirmed"]}
        assert confirmed == {"A1.\nA2.\nD. Dee.\nA3.", "B."}
        assert ow.translation_of(controller.edits.ownership, source.index("丙。"), source.index("丙。") + 2) == (
            controller.edits.payload["target"].index("C."), controller.edits.payload["target"].index("C.") + 2,
        )
        assert ow.translation_of(controller.edits.ownership, source.index("丁。"), source.index("丁。") + 2) == ()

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
        before_plan = ow.plan(controller.edits.ownership)
        assert before_plan.pending or before_plan.unresolved
        edits = controller.edits
        old = edits.ownership
        stop = (i_yi, i_yi + 3)
        edits.record_alignment(edits.ownership, action="omit", source=stop)
        assert view._payload["alignments"] is None
        assert list(stop) in ow.plan(edits.ownership).omitted
        view.undo_button.click()
        assert edits.ownership is old
        t_now = controller.edits.payload["target"]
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
        assert ow.translation_of(controller.edits.ownership, 0, 2) is None
        assert ow.translation_of(controller.edits.ownership, 8, 10) == (4, 10)
        edits.record_alignment(edits.ownership, "align", (0, 2), (0, 2))
        assert view._payload["alignments"] is None
        assert ow.translation_of(edits.ownership, 0, 2) == (0, 2)
        assert ow.translation_of(edits.ownership, 4, 6) is None
        assert ow.translation_of(edits.ownership, 8, 10) == (4, 10)
        edits.record_alignment(edits.ownership, "align", (4, 6), (4, 6))
        assert ow.translation_of(edits.ownership, 8, 10) is None
        edits.record_alignment(edits.ownership, "align", (8, 10), (8, 10))
        assert [ow.translation_of(edits.ownership, n, n + 2) for n in (0, 4, 8)] == [(0, 2), (4, 6), (8, 10)]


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

    with closing(ManuscriptView(ApiClient(None), translation_memory=memory)) as view:
        view.resize(1300, 800)
        view.show()
        show_memory(view)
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


def test_manager_stream_refreshes_partial_tail(qapp, memory, monkeypatch):
    from wuwaterm_client.ui.tm_dialog import _MemoryTable

    memory.add("共鸣", "First", "en")
    payload = json.loads(memory.export_tm_json().data)
    payload["entries"] = [dict(payload["entries"][0], source_text=f"共鸣{i}") for i in range(210)]
    memory.import_tm_json_bytes(json.dumps(payload).encode())
    model = _MemoryTable(memory, None)
    try:
        with closing(tm.ManagerRows(memory)) as rows:
            rows.incremental = True
            rows._STREAM_CHUNK = 13
            rows.load("共", None, None, lambda: False, None)
            assert not rows.step_scan(lambda: False)
            assert rows.count == 109
            model.receive(0, rows.page(0), rows.count)
            monkeypatch.setattr(model.reader, "_ensure_db", lambda: None)
            model.reader._do_page(rows, Event(), 0, prefetch=True)
            assert model.reader._pending_prefetch is None
            partial = rows.page(96)
            model.receive(96, partial, None)
            assert model.index(108, 0).data()
            while not rows.stream_done:
                rows.step_scan(lambda: False)
            changed = QSignalSpy(model.dataChanged)
            model.receive(-1, None, rows.count)
            assert [index.row() for index in changed.at(0)[:2]] == [96, 191]
            assert 96 not in model.pages
            model.receive(96, partial, None)
            requests = []
            monkeypatch.setattr(model.reader, "request", lambda start: requests.append(start) or [])
            assert model.index(109, 0).data() is None
            assert requests == [96]
            model.receive(96, rows.page(96), None)
            assert all(model.index(i, 0).data() for i in range(96, 192))
    finally:
        model.reader.stop()


def test_manager_clear_during_reload_and_failed_write_count(qapp, memory, monkeypatch):
    dialog = TranslationMemoryDialog(memory)
    try:
        _loaded(dialog)
        memory.add("甲", "First", "en")
        dialog._reload_rows(delay_s=5)
        calls = []
        monkeypatch.setattr(dialog._reader, "request_clear_count", lambda: calls.append("count"))
        monkeypatch.setattr(dialog, "_ask", lambda *args: calls.append("ask") or False)
        dialog._clear()
        dialog._clear()
        assert calls == ["count"]
        dialog._on_clear_count_ready(1)
        assert calls == ["count", "ask"]
        monkeypatch.setattr(dialog._reader, "submit_write", lambda *args: 42)
        dialog._begin_write("add", None)
        dialog._receive(dialog._reader.rows, -1, None, (1, 1, None))
        dialog._on_write_done(42, "add", None, tm.TmError("tm_duplicate_entry"))
        assert dialog.count_label.text() == strings.TM_ENTRY_COUNT.format(n=1)
    finally:
        dialog.close()


def test_manager_binds_actions_to_displayed_id_after_external_insert(qapp, memory, monkeypatch):
    memory.add("seed", "seed", "en")
    payload = json.loads(memory.export_tm_json().data)
    payload["entries"] = [dict(payload["entries"][0], source_text=f"source {i}") for i in range(100)]
    memory.import_tm_json_bytes(json.dumps(payload).encode())
    # Evict the reader's IDs while the view still displays the original page.
    monkeypatch.setattr(tm.ManagerRows, "_MAX_PAGE_ID_CACHE", 1)
    dialog = TranslationMemoryDialog(memory)
    try:
        _loaded(dialog)
        model = dialog.table.model()
        _until(lambda: model.index(96, 0).data() is not None)
        newest = memory.add("latest", "latest", "en")
        assert model.index(0, 0).data() == "source 99"
        dialog.table.selectRow(0)
        _until(dialog.edit_button.isEnabled)
        assert dialog._selected.id == newest.id - 1
        dialog.edit_button.click()
        assert dialog._editing == newest.id - 1
        assert dialog.source_edit.text() == model.index(0, 0).data()
        monkeypatch.setattr(dialog, "_ask", lambda *args: True)
        dialog.remove_button.click()
        _loaded(dialog)
        assert memory.entry(newest.id - 1) is None
        assert memory.entry(newest.id) == newest

        # Refreshing a page can replace the selected row without a selectionChanged signal.
        dialog.table.selectRow(0)
        _until(dialog.edit_button.isEnabled)
        dialog.edit_button.click()
        assert dialog._editing == newest.id
        replacement = memory.add("replacement", "replacement", "en")
        dialog._reader.request(0)
        _until(lambda: model.index(0, 0).data() == "replacement")
        _until(dialog.edit_button.isEnabled)
        assert dialog._selected.id == replacement.id
        assert not dialog.submit_button.isEnabled()
    finally:
        dialog.close()
