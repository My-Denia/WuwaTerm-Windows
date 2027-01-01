"""Real widgets exercise draft safety, review freshness and file operations."""
from __future__ import annotations

import asyncio
import copy
import hashlib
import itertools
import json
from pathlib import Path

import document_stream as ds
import httpx
import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QMimeData, QPoint, QPointF, Qt
from PySide6.QtGui import QInputMethodEvent, QTextCursor, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox, QScrollArea
from segment_fixture import alignment_rows

from wuwaterm_client.api import ApiClient
from wuwaterm_client.manuscript import (
    empty_workfile,
    load_workfile,
    load_workfile_with_digest,
    save_workfile,
)
from wuwaterm_client.ui.manuscript_view import LosslessEditor, ManuscriptView


def _opened_draft(value: dict) -> dict:
    """Expected editable fields after importing a document-mode manuscript."""
    return {**value, "format": "wuwaterm-manuscript-v8", "alignments": None,
            "semantic_decisions": [], "semantic_texts": [], "semantic_history": [],
            "segments": [], "segment_choice_history": [], "progress": {"current": None, "completed": []},
            "review_features": [], "format_envelope": None, "entity_profiles": []}


def on_disk(path, draft: dict) -> dict:
    """What the saved file holds of the draft's keys; a file names its own format."""
    saved = load_workfile(path)
    return {key: draft[key] if key == "format" else saved.get(key) for key in draft}


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def report(source: str, target: str) -> dict:
    term = "term"
    start = source.index(term)
    target_term = "词"
    target_start = target.rindex(target_term)
    def digest(value: str) -> str:
        return hashlib.sha256(value.encode()).hexdigest()
    return {
        "request_id": "example", "source_revision": digest(source), "target_revision": digest(target),
        "rule_version": "review-v2", "matcher_revision": "a" * 64,
        "dictionary": {"schema_version": "1", "source_commit": "b" * 40, "term_count": 1, "revision": "a" * 64},
        "coverage": {"evaluated": 1, "not_evaluated": 0, "rules": ["term"]},
        "findings": [{"id": f"{start}:{start + len(term)}:{term}", "rule_id": "term", "verdict": "confirmed_conflict",
                      "source_span": {"start": start, "end": start + len(term), "text": term},
                      "target_span": {"start": target_start, "end": target_start + 1, "text": target_term},
                      "candidates": [{"zh": "正确词", "en": "term", "category": "example", "sources": [], "candidate_id": "b" * 64}],
                      "candidates_truncated": False}], "truncated": False,
    }


def client_with(handler) -> ApiClient:
    """A service with no optional features enabled."""
    async def routed(request):
        if request.url.path == "/v1/capabilities":
            return httpx.Response(200, json={"api_version": "v1", "capabilities": [], "request_id": "probe"})
        result = handler(request)
        return await result if asyncio.iscoroutine(result) else result
    return ApiClient("https://example.invalid", token_provider=lambda: "test-token", _test_transport=httpx.MockTransport(routed))


def install(view: ManuscriptView, source: str, target: str, *, paragraph_protection: list[dict] | None = None) -> None:
    value = empty_workfile()
    value.update(source=source, target=target, direction="zh")
    if paragraph_protection is not None:
        value["paragraph_protection"] = paragraph_protection
    view._replace_document(value)
    view._update_controls()


@pytest.mark.parametrize("external", [False, True])
def test_clipboard_moves_a_specific_repeated_paragraph_or_pastes_plain_text(qapp, external):
    view = ManuscriptView(ApiClient(None))
    view._replace_document(dict(empty_workfile(), source="A\nA\nB", target="First\nSecond\nLast", direction="zh"))
    store = view._controller.edits
    assert store.record_alignment(store.ownership, "confirm")
    before = store.ownership.query("memory")
    editor = view.source_edit
    cursor = editor.textCursor()
    cursor.setPosition(0)
    cursor.setPosition(2, QTextCursor.MoveMode.KeepAnchor)
    editor.setTextCursor(cursor)
    clipboard = QApplication.clipboard()
    try:
        QTest.keyClick(editor, Qt.Key.Key_X, Qt.KeyboardModifier.ControlModifier)
        assert clipboard.text() == "A\n"
        if external:
            clipboard.setText("A\n")
        editor.moveCursor(QTextCursor.MoveOperation.End)
        QTest.keyClick(editor, Qt.Key.Key_Return)
        after_cut = store.ownership
        QTest.keyClick(editor, Qt.Key.Key_V, Qt.KeyboardModifier.ControlModifier)
        a, b, moved = store.ownership.query("memory")
        assert a["id"] == before[1]["id"] and a["target"] == [6, 12]
        assert b["id"] == before[2]["id"] and b["target"] == [13, 17]
        if external:
            assert not moved["trusted"] and moved["id"] != before[0]["id"]
        else:
            assert moved["trusted"] and moved["id"] == before[0]["id"] and moved["target"] == [0, 5]
        view._undo_replace()
        assert store.ownership is after_cut
    finally:
        clipboard.clear()
        view.close()


def test_real_qt_editor_preserves_normalised_characters_and_paste(qapp) -> None:
    editor = LosslessEditor()
    original = "A\r\nB\xa0C\u2028D\u2029😀"
    editor.set_raw_text(original)
    assert editor.toPlainText() == "A\nB C\nD\n😀"
    cursor = editor.textCursor()
    cursor.setPosition(1)
    cursor.insertText("!")
    assert editor.raw_text() == "A!\r\nB\xa0C\u2028D\u2029😀"
    cursor = editor.textCursor()
    cursor.setPosition(0)
    editor.setTextCursor(cursor)
    mime = QMimeData()
    mime.setText("new\r\nline\xa0")
    editor.insertFromMimeData(mime)
    assert editor.raw_text() == "new\r\nline\xa0A!\r\nB\xa0C\u2028D\u2029😀"
    editor.set_raw_text("A\r\n😀B")
    cursor = editor.textCursor()
    cursor.select(QTextCursor.SelectionType.Document)
    editor.setTextCursor(cursor)
    assert editor.createMimeDataFromSelection().text() == "A\r\n😀B"
    assert editor.select_raw_span({"start": 4, "end": 5, "text": "B"})
    assert editor.textCursor().selectedText() == "B"
    assert editor.textCursor().selectionStart() == len("A\n😀".encode("utf-16-le")) // 2


def test_save_reopen_long_document_preserves_original_bytes_semantics(qapp, tmp_path: Path, monkeypatch) -> None:
    view = ManuscriptView(ApiClient(None))
    source = "😀\r\n词\xa0" * 500
    target = "稿" * 2100
    install(view, source, target)
    path = tmp_path / "draft.json"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(path), ""))
    assert view.save_document()
    assert load_workfile(path)["source"] == source
    assert load_workfile(path)["target"] == target
    assert not view.review_button.isEnabled()
    reopened = ManuscriptView(ApiClient(None))
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *args: (str(path), ""))
    reopened.open_document()
    assert reopened.source_edit.raw_text() == source
    assert reopened.target_edit.raw_text() == target
    assert reopened._payload == reopened._controller.edits.saved_payload


def test_edit_after_save_replaces_only_the_obsolete_success_notice(qapp, tmp_path) -> None:
    from wuwaterm_client import strings

    view = ManuscriptView(ApiClient(None))
    install(view, "source", "target")
    view._path = tmp_path / "draft.json"
    assert view.save_document()
    assert view.status_label.text() == strings.MANUSCRIPT_SAVE_DONE
    view.source_edit.textCursor().insertText("!")
    assert view.document_dirty
    assert view.status_label.text() == strings.MANUSCRIPT_UNSAVED
    assert load_workfile(view._path)["source"] == "source"


def test_edit_after_real_save_failure_keeps_the_failure_and_length_notice(qapp, tmp_path) -> None:
    from wuwaterm_client import strings

    view = ManuscriptView(ApiClient(None))
    install(view, "x" * 2000, "target")
    view._path = tmp_path / "missing-directory" / "draft.json"
    assert not view.save_document()
    failure = view.status_label.text()
    assert failure.startswith(strings.MANUSCRIPT_SAVE_FAILED.split("{reason}")[0])
    view.source_edit.textCursor().insertText("!")
    assert view.document_dirty and view.status_label.text() == failure
    assert view.status_label.toolTip() == failure


def test_edit_after_choice_conflict_preserves_the_unresolved_notice(qapp, tmp_path, monkeypatch) -> None:
    from wuwaterm_client import strings

    source, target = "term", "词"
    prior = report(source, target)
    first = {"source": source, "direction": "zh", "source_span": prior["findings"][0]["source_span"],
             "scope": "positional", "choice": "not_a_term", "candidate": None,
             "basis": {"rule_version": "review-v2", "dictionary": prior["dictionary"],
                       "matcher_revision": prior["matcher_revision"]}}
    second = copy.deepcopy(first)
    second["source"] = "another block\n" + source
    second["source_span"]["start"] += len("another block\n")
    second["source_span"]["end"] += len("another block\n")
    value = empty_workfile()
    value.update(source=source + "\n" + source, target=target, direction="zh", choices=[first, second])
    path = tmp_path / "choices.json"
    save_workfile(path, value)
    original = path.read_bytes()
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_args: (str(path), ""))
    view = ManuscriptView(ApiClient(None))
    view.open_document()
    assert view.inspector_scroll.isVisibleTo(view)
    cursor = view.source_edit.textCursor()
    cursor.setPosition(len(source))
    cursor.setPosition(len(value["source"]), QTextCursor.MoveMode.KeepAnchor)
    cursor.removeSelectedText()
    assert not view.save_document()
    assert view.status_label.text() == strings.MANUSCRIPT_CHOICES_CONFLICT
    assert view.conflict_list.count() == 2
    view.target_edit.textCursor().insertText("!")
    assert view.status_label.text() == strings.MANUSCRIPT_CHOICES_CONFLICT
    assert view.conflict_list.count() == 2 and path.read_bytes() == original


def test_failed_save_cannot_replace_unsaved_current_document(qapp, tmp_path: Path, monkeypatch) -> None:
    from wuwaterm_client.services import workspace_io as module
    current = ManuscriptView(ApiClient(None))
    current.source_edit.insertPlainText("unsaved source")
    current.target_edit.insertPlainText("unsaved target")
    assert current._controller.edits.dirty
    incoming = empty_workfile()
    incoming.update(source="incoming", target="translation")
    path = tmp_path / "incoming.json"
    save_workfile(path, incoming)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *args: (str(path), ""))
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(tmp_path / "save.json"), ""))
    monkeypatch.setattr(QMessageBox, "exec", lambda self: QMessageBox.StandardButton.Save)
    def fail(*args):
        raise OSError("simulated save failure")
    monkeypatch.setattr(module, "save_workfile", fail)
    current.open_document()
    assert current.source_edit.raw_text() == "unsaved source"
    assert current.target_edit.raw_text() == "unsaved target"
    assert current._payload != current._controller.edits.saved_payload
    assert "保存失败" in current.status_label.text()


def test_opening_same_file_after_save_reads_the_new_disk_contents(qapp, tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "draft.json"
    original = empty_workfile()
    original.update(source="source", target="target")
    save_workfile(path, original)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *args: (str(path), ""))
    monkeypatch.setattr(QMessageBox, "exec", lambda self: QMessageBox.StandardButton.Save)
    view = ManuscriptView(ApiClient(None))
    reads = []
    monkeypatch.setattr("wuwaterm_client.ui.manuscript_view.load_workfile_with_digest",
                        lambda name: reads.append(name) or load_workfile_with_digest(name))
    view.open_document()
    assert reads == [str(path)]
    cursor = view.source_edit.textCursor()
    cursor.movePosition(QTextCursor.MoveOperation.End)
    cursor.insertText("!")
    assert view._payload != view._controller.edits.saved_payload
    view.open_document()
    assert view.source_edit.raw_text() == "source!"
    assert view._payload == view._controller.edits.saved_payload == on_disk(path, view._payload)


def test_opening_a_saved_manuscript_whose_translation_state_is_null_says_so(qapp, tmp_path: Path, monkeypatch) -> None:
    from wuwaterm_client import strings

    path = tmp_path / "draft.json"
    value = empty_workfile()
    value.update(source="source", target="target", translation_state={"version": 1})
    save_workfile(path, value)
    held = json.loads(path.read_text(encoding="utf-8"))
    held["translation_state"] = None
    path.write_text(json.dumps(held), encoding="utf-8")
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *args: (str(path), ""))
    view = ManuscriptView(ApiClient(None))
    view.open_document()
    assert view.source_edit.raw_text() == "source"
    assert strings.MANUSCRIPT_STATE_UNREADABLE in view.status_label.text()
    view.close()


def test_editing_an_imported_pair_marks_it_stale_and_undo_restores_the_link(qapp) -> None:
    view = ManuscriptView(ApiClient(None))
    value = empty_workfile()
    value.update(source="term", target="词", direction="zh", alignments=[
        {"source": {"start": 0, "end": 4, "text": "term"},
         "target": {"start": 0, "end": 1, "text": "词"}}
    ])
    view._replace_document(value)
    cursor = view.source_edit.textCursor()
    cursor.movePosition(QTextCursor.MoveOperation.End)
    cursor.insertText("!")
    edits = view._controller.edits
    assert edits.ownership.query("memory")[0]["trusted"] is False
    assert edits.ownership.planned.unresolved
    view._undo_replace()
    assert view._payload == _opened_draft(value)
    assert alignment_rows(edits.ownership) == value["alignments"]
    cursor = view.source_edit.textCursor()
    cursor.select(QTextCursor.SelectionType.Document)
    cursor.removeSelectedText()
    assert edits.ownership.query("memory") == []
    assert edits.ownership.target == "词"
    assert view._payload != view._controller.edits.saved_payload
    view._undo_replace()
    assert view._payload == _opened_draft(value)
    assert alignment_rows(edits.ownership) == value["alignments"]


def test_review_locates_second_occurrence_and_replaces_once_then_undoes(qapp) -> None:
    async def scenario():
        source, target = "😀 term", "😀词 / 词"
        async def handler(request):
            assert request.url.path == "/v1/reviews"
            return httpx.Response(200, json=report(source, target))
        client = client_with(handler)
        view = ManuscriptView(client)
        install(view, source, target)
        view._start_review()
        await view._controller.reviews.task
        await asyncio.sleep(0)
        assert view._report is not None
        view.terms_page.findings.setCurrentRow(0)
        view.terms_page.replacement_edit.clear()
        assert not view.terms_page.replace_button.isEnabled()
        view._replace_one()
        assert view.target_edit.raw_text() == target
        view.terms_page.replacement_edit.setText("正确词")
        assert view.terms_page.replace_button.isEnabled()
        cursor = view.target_edit.textCursor()
        assert cursor.selectedText() == "词"
        assert cursor.selectionStart() == len("😀词 / ".encode("utf-16-le")) // 2
        view._replace_one()
        assert view.target_edit.raw_text() == "😀词 / 正确词"
        assert view._report is None
        assert "过期" in view.report_label.text()
        view._undo_replace()
        assert view.target_edit.raw_text() == target
        assert view._report is None
        await client.aclose()
    asyncio.run(scenario())


def test_review_error_preserves_draft_and_displays_request_id(qapp) -> None:
    async def scenario():
        async def handler(request):
            return httpx.Response(429, json={"error": {"code": "rate_limited", "message": "unavailable"}, "request_id": "req-example"})
        client = client_with(handler)
        view = ManuscriptView(client)
        install(view, "term", "词")
        view._start_review()
        await view._controller.reviews.task
        await asyncio.sleep(0)
        assert "req-example" in view.request_id_label.text()
        assert view.source_edit.raw_text() == "term"
        assert view.target_edit.raw_text() == "词"
        assert view._report is None
        await client.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("old_status", [200, 429])
def test_old_response_cannot_be_displayed_after_edit_or_endpoint_change(qapp, old_status) -> None:
    async def scenario():
        gate = asyncio.Event()
        async def handler(request):
            try:
                await gate.wait()
            except asyncio.CancelledError:
                # A transport may finish after cancellation; model that race.
                await gate.wait()
            payload = report("term", "词") if old_status == 200 else {
                "error": {"code": "rate_limited", "message": "old error"}, "request_id": "old-request"}
            return httpx.Response(old_status, json=payload)
        client = client_with(handler)
        view = ManuscriptView(client)
        install(view, "term", "词")
        view._start_review()
        task = view._controller.reviews.task
        await asyncio.sleep(0)
        cursor = view.source_edit.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.insertText("!")
        edited = copy.deepcopy(view._payload)
        view.reset_for_endpoint_change()
        assert view._payload == edited
        gate.set()
        await task
        await asyncio.sleep(0)
        assert view._report is None
        assert view.source_edit.raw_text() == "term!"
        assert view.target_edit.raw_text() == "词"
        assert "old-request" not in view.request_id_label.text()
        await client.aclose()
    asyncio.run(scenario())


def test_full_import_edit_undo_save_review_and_endpoint_lifecycle(qapp, tmp_path: Path, monkeypatch) -> None:
    from wuwaterm_client import strings

    async def scenario():
        source, target = "😀 term", "😀词 / 词"
        prior = report(source, target)
        alignment = {"source": {"start": 0, "end": len(source), "text": source},
                     "target": {"start": 0, "end": len(target), "text": target}}
        finding = prior["findings"][0]
        choice = {"source": source, "direction": "zh", "source_span": finding["source_span"],
                  "scope": "positional", "choice": "not_a_term", "candidate": None,
                  "basis": {"rule_version": "review-v2", "dictionary": prior["dictionary"],
                            "matcher_revision": prior["matcher_revision"]}}
        value = empty_workfile()
        value.update(source=source, target=target, direction="zh", alignments=[alignment], choices=[choice],
                     history=[{"source": source, "target": target, "direction": "zh",
                               "alignments": [alignment], "report": prior}])
        path = tmp_path / "draft.json"
        save_workfile(path, value)
        async def handler(request):
            sent = json.loads(request.content)
            assert "resolutions" not in sent
            assert sent["alignments"] == []  # explicitly unlinked, never pair by position
            return httpx.Response(200, json=report(sent["source"], sent["target"]))
        client = client_with(handler)
        view = ManuscriptView(client)
        monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *args: (str(path), ""))
        view.open_document()
        assert view._payload == view._controller.edits.saved_payload == _opened_draft(value)
        assert view._report is None
        assert view.history_label.text() == strings.MANUSCRIPT_SAVED_DETAILS.format(choices=1, history=1)
        cursor = view.source_edit.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.insertText("!")
        assert view._controller.edits.ownership.query("memory")[0]["trusted"] is False
        assert view._payload["choices"] == value["choices"] and view._payload["history"] == value["history"]
        assert view._payload != view._controller.edits.saved_payload
        view._undo_replace()
        assert view._payload == view._controller.edits.saved_payload == _opened_draft(value) and view._report is None
        cursor = view.source_edit.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.insertText("!")
        view._select_ranges((0, len(source) + 1), (0, len(target)))
        choose_pair_action(view, "解除所选对应")
        assert view._payload["alignments"] is None
        assert view.save_document()
        assert on_disk(path, view._payload) == view._payload == view._controller.edits.saved_payload
        view._start_review()
        await view._controller.reviews.task
        await asyncio.sleep(0)
        assert view._report is not None
        assert view._payload["choices"] == value["choices"]
        assert view._payload["history"][0] == value["history"][0] and len(view._payload["history"]) == 2
        assert view._payload != view._controller.edits.saved_payload
        current = copy.deepcopy(view._payload)
        saved = copy.deepcopy(view._controller.edits.saved_payload)
        view.reset_for_endpoint_change()
        assert view._report is None and view._payload == current and view._controller.edits.saved_payload == saved
        await client.aclose()
    asyncio.run(scenario())


def test_cancel_before_request_starts_preserves_document(qapp) -> None:
    async def scenario():
        async def handler(request):
            raise AssertionError("cancelled before first step")
        client = client_with(handler)
        view = ManuscriptView(client)
        install(view, "term", "词")
        before = copy.deepcopy(view._payload)
        view._start_review()
        task = view._controller.reviews.task
        view._cancel_review()
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0)
        assert view._payload == before and view._report is None
        assert "取消" in view.report_label.text()
        await client.aclose()
    asyncio.run(scenario())


def _document_with_report(source: str, target: str) -> dict:
    previous = report(source, target)
    alignment = {"source": {"start": 0, "end": len(source), "text": source},
                 "target": {"start": 0, "end": len(target), "text": target}}
    result = empty_workfile()
    result.update(source=source, target=target, direction="zh", alignments=[alignment],
                  history=[{"source": source, "target": target, "direction": "zh",
                            "alignments": [alignment], "report": previous}])
    return result


def test_ime_selection_commit_and_document_undo_redo_keep_raw_and_metadata(qapp, tmp_path) -> None:
    from PySide6.QtWidgets import QPlainTextEdit
    source, target = "A\r\nb😀c\xa0d\u2028e\u2029term", "词"
    value = _document_with_report(source, target)
    view = ManuscriptView(ApiClient(None))
    view._replace_document(value)
    view._path = tmp_path / "draft.json"
    editor = view.source_edit
    reference = QPlainTextEdit()
    reference.setPlainText(source)
    for widget in (editor, reference):
        cursor = widget.textCursor()
        cursor.setPosition(2)
        cursor.setPosition(5, QTextCursor.MoveMode.KeepAnchor)
        widget.setTextCursor(cursor)
    before_undo = copy.deepcopy(view._controller.edits.history.undo)
    for widget in (editor, reference):
        QCoreApplication.sendEvent(widget, QInputMethodEvent("ni", []))
    assert editor.raw_text() == source
    assert view._payload == view._controller.edits.saved_payload == _opened_draft(value)
    assert view._controller.edits.history.undo == before_undo
    assert editor.toPlainText() == reference.toPlainText()
    assert editor.textCursor().position() == reference.textCursor().position()
    assert view.save_document() is False
    assert not view._path.exists()
    for widget in (editor, reference):
        event = QInputMethodEvent()
        event.setCommitString("你")
        QCoreApplication.sendEvent(widget, event)
    expected = "A\r\n你c\xa0d\u2028e\u2029term"
    assert editor.raw_text() == expected
    assert editor.toPlainText() == reference.toPlainText()
    assert view._controller.edits.ownership.query("memory")[0]["trusted"] is False
    assert view._payload["history"] == value["history"]
    QTest.keyClick(editor, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    assert view._payload == _opened_draft(value)
    assert view._payload == view._controller.edits.saved_payload and view._path == tmp_path / "draft.json"
    QTest.keyClick(editor, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)
    assert view._payload["source"] == expected
    assert view._payload["history"] == value["history"]
    assert view._payload != view._controller.edits.saved_payload
    view.undo_button.click()
    assert view._payload == _opened_draft(value)
    view.redo_button.click()
    assert view._payload["source"] == expected


def test_preedit_cancellation_and_relative_replacement_follow_qt(qapp) -> None:
    source = "ab😀cd term"
    view = ManuscriptView(ApiClient(None))
    value = _document_with_report(source, "词")
    view._replace_document(value)
    editor = view.source_edit
    cursor = editor.textCursor()
    cursor.setPosition(1)
    cursor.setPosition(4, QTextCursor.MoveMode.KeepAnchor)
    editor.setTextCursor(cursor)
    QCoreApplication.sendEvent(editor, QInputMethodEvent("ni", []))
    QCoreApplication.sendEvent(editor, QInputMethodEvent())
    assert editor.raw_text() == source and view._payload == _opened_draft(value)
    assert view._controller.edits.history.undo == []
    cursor = editor.textCursor()
    cursor.setPosition(1)
    editor.setTextCursor(cursor)
    event = QInputMethodEvent()
    event.setCommitString("字", -1, 1)
    QCoreApplication.sendEvent(editor, event)
    assert editor.raw_text() == "字b😀cd term"
    QTest.keyClick(editor, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    assert view._payload == _opened_draft(value)


@pytest.mark.parametrize("side", ["source", "target"])
@pytest.mark.parametrize("save_as", [False, True])
@pytest.mark.parametrize("resolution", ["cancel", "commit"])
def test_save_and_save_as_during_preedit_keep_focus_and_do_not_save(qapp, tmp_path, monkeypatch, side, save_as, resolution) -> None:
    async def scenario():
        from wuwaterm_client.config import ClientConfig
        from wuwaterm_client.ui import main_window, status_view

        source, target = "term", "词"
        async def handler(request):
            return httpx.Response(200, json=report(source, target))
        client = client_with(handler)
        monkeypatch.setattr(main_window, "has_token", lambda: False)
        monkeypatch.setattr(status_view, "read_token", lambda: None)
        monkeypatch.setattr(status_view, "active_backend_name", lambda: "test")
        window = main_window.MainWindow(ClientConfig(base_url="https://example.invalid"))
        window_api = window.api_client
        view = window.manuscript_view
        view.set_api_client(client)
        try:
            window.show_page(main_window.PAGE_TRANSLATE)
            window.resize(1100, 800)
            window.show()
            window.activateWindow()
            install(view, source, target)
            view._start_review()
            await view._controller.reviews.task
            await asyncio.sleep(0)
            assert view._review_state == "current" and view._report is not None
            view.terms_page.findings.setCurrentRow(0)
            path, alternate = tmp_path / "draft.json", tmp_path / "copy.json"
            view._path = path
            assert view.save_document()
            original_bytes = path.read_bytes()
            before = copy.deepcopy(view._payload)
            saved_before = copy.deepcopy(view._controller.edits.saved_payload)
            current_report = copy.deepcopy(view._report)
            request_id, generation = view.request_id_label.text(), view._controller.reviews.generation
            dialogs = []
            def choose_file(*_args):
                dialogs.append(True)
                return str(alternate), ""
            monkeypatch.setattr(QFileDialog, "getSaveFileName", choose_file)

            editor = getattr(view, f"{side}_edit")
            def save():
                if save_as:
                    QTest.keyClick(editor, Qt.Key.Key_S, Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)
                else:
                    QTest.mouseClick(view.save_button, Qt.MouseButton.LeftButton)
            cursor = editor.textCursor()
            cursor.movePosition(QTextCursor.MoveOperation.End)
            editor.setTextCursor(cursor)
            editor.setFocus()
            qapp.processEvents()
            assert editor.hasFocus()
            QCoreApplication.sendEvent(editor, QInputMethodEvent("zhong", []))
            assert editor._ime_active and not view.review_button.isEnabled()
            save()
            assert editor.hasFocus()
            assert editor._ime_active and view._payload == before
            assert view._controller.edits.saved_payload == saved_before and not view.review_button.isEnabled()
            assert view._report == current_report and view._review_state == "current"
            assert view._controller.reviews.generation == generation and view.request_id_label.text() == request_id
            assert view.terms_page.findings.currentRow() == 0 and view.terms_page.findings.count() == 1
            assert path.read_bytes() == original_bytes and not alternate.exists() and dialogs == []
            assert "完成或取消" in view.status_label.text()

            event = QInputMethodEvent()
            if resolution == "commit":
                event.setCommitString("中")
            QCoreApplication.sendEvent(editor, event)
            if resolution == "cancel":
                assert view._payload == before and view._report == current_report
                assert view._controller.reviews.generation == generation and view.request_id_label.text() == request_id
                assert view.review_button.isEnabled()
                QTest.keyClicks(editor, "x")
            added = "x" if resolution == "cancel" else "中"
            assert view._payload[side] == (source if side == "source" else target) + added
            assert view._review_state == "stale" and view._report is None
            save()
            saved_path = alternate if save_as else path
            assert on_disk(saved_path, view._payload) == view._payload == view._controller.edits.saved_payload
            assert dialogs == ([True] if save_as else [])
            if save_as:
                assert path.read_bytes() == original_bytes
            else:
                assert path.read_bytes() != original_bytes
        finally:
            window.hide()
            await client.aclose()
            await window_api.aclose()
            window.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            qapp.processEvents()
    asyncio.run(scenario())


def test_save_remains_reachable_by_keyboard_tab(qapp, tmp_path) -> None:
    view = ManuscriptView(ApiClient(None))
    try:
        install(view, "source", "target")
        path = tmp_path / "draft.json"
        view._path = path
        view.resize(1100, 800)
        view.show()
        view.activateWindow()
        view.open_button.setFocus()
        qapp.processEvents()
        assert view.open_button.hasFocus()
        QTest.keyClick(view.open_button, Qt.Key.Key_Tab)
        assert view.save_button.hasFocus()
        QTest.keyClick(view.save_button, Qt.Key.Key_Space)
        assert on_disk(path, view._payload) == view._payload == view._controller.edits.saved_payload
        QTest.keyClick(view.save_button, Qt.Key.Key_Tab)
        assert not view.save_button.hasFocus() and view.focusWidget().isVisible()
    finally:
        view.close()


def test_long_manuscript_scrolls_each_editor_without_scrolling_the_workbench(qapp) -> None:
    view = ManuscriptView(ApiClient(None))
    try:
        view.resize(640, 380)
        source = "source line\r\n" * 200
        target = "target line\n" * 200
        install(view, source, target)
        view.show()
        qapp.processEvents()
        inspector_scroll = view.findChild(QScrollArea)
        assert not inspector_scroll.isAncestorOf(view.source_edit)
        assert not inspector_scroll.isAncestorOf(view.target_edit)
        for editor in (view.source_edit, view.target_edit):
            bar = editor.verticalScrollBar()
            assert bar.maximum() > 0
            bar.setValue(0)
            pos = QPointF(editor.viewport().rect().center())
            wheel = QWheelEvent(pos, pos, QPoint(), QPoint(0, -120), Qt.MouseButton.NoButton,
                                Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
            QCoreApplication.sendEvent(editor.viewport(), wheel)
            assert bar.value() > 0
        assert view.source_edit.raw_text() == source
        assert view.target_edit.raw_text() == target
        assert not view.review_button.isEnabled()
        assert view.pair_button.isVisible()
    finally:
        view.close()


def test_compact_workbench_keeps_actions_and_both_editors_reachable(qapp, tmp_path, monkeypatch) -> None:
    from wuwaterm_client import theme

    previous_style = qapp.styleSheet()
    qapp.setStyleSheet(theme.load_stylesheet("dark"))
    client = client_with(lambda _request: httpx.Response(500))
    view = ManuscriptView(client)
    try:
        path = tmp_path / ("a-very-long-manuscript-name-" * 5 + "draft.json")
        value = empty_workfile()
        value.update(source="source", target="translation", direction="zh")
        save_workfile(path, value)
        monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_args: (str(path), ""))
        view.open_document()
        # Smaller than the manuscript area in a 683 x 384 logical window.
        view.resize(590, 340)
        view.show()
        qapp.processEvents()
        assert view.size().width() == 590
        assert view.document_title == path.name
        assert view.document_label.text() != path.name
        assert view.document_label.toolTip() == path.name
        assert view.document_label.accessibleName() == path.name
        assert view.editor_splitter.orientation() == Qt.Orientation.Horizontal
        assert not view.inspector.isVisible()
        for button in (view.new_button, view.open_button, view.save_button,
                       view.review_button, view.inspector_button,
                       view.direction_combo):
            assert button.isVisible()
            assert button.accessibleName() or (hasattr(button, "text") and button.text())
            assert view.rect().contains(button.mapTo(view, button.rect().bottomRight()))
        assert view.review_button.isEnabled()
        assert view.source_header_label.isVisible() and view.target_header_label.isVisible()
        assert view.source_edit.isVisible() and view.target_edit.isVisible()
        assert view.source_edit.height() > 0 and view.target_edit.height() > 0
        view.inspector_button.click()
        qapp.processEvents()
        assert view.inspector.isVisible()
        assert view.source_edit.isVisible() and view.target_edit.isVisible()
        assert view.source_edit.width() > 0 and view.target_edit.width() > 0
        view.inspector_button.click()
        assert not view.inspector.isVisible()
        # Height can change without a width transition; recompute both ways.
        view.resize(590, 700)
        qapp.processEvents()
        assert view.editor_splitter.orientation() == Qt.Orientation.Vertical
        view.resize(590, 340)
        qapp.processEvents()
        assert view.editor_splitter.orientation() == Qt.Orientation.Horizontal
    finally:
        view.close()
        asyncio.run(client.aclose())
        qapp.setStyleSheet(previous_style)


def test_short_full_window_keeps_both_editor_viewports_usable(qapp, monkeypatch) -> None:
    from wuwaterm_client import theme
    from wuwaterm_client.config import ClientConfig
    from wuwaterm_client.ui import main_window, status_view
    from wuwaterm_client.ui.components import clamp_to_workspace

    previous_style = qapp.styleSheet()
    qapp.setStyleSheet(theme.load_stylesheet("dark"))
    monkeypatch.setattr(main_window, "has_token", lambda: False)
    monkeypatch.setattr(status_view, "read_token", lambda: None)
    monkeypatch.setattr(status_view, "active_backend_name", lambda: "test")
    window = main_window.MainWindow(ClientConfig(base_url=None))
    try:
        minimum, _ = clamp_to_workspace(
            (683, 384), main_window.WINDOW_PREFERRED_MINIMUM,
            main_window.WINDOW_DEFAULT_SIZE, main_window.WINDOW_ABSOLUTE_MINIMUM)
        window.setMinimumSize(*minimum)
        window.resize(683, 384)
        window.show()
        qapp.processEvents()
        view = window.manuscript_view
        assert window.size().toTuple() == (683, 384)
        assert view.editor_splitter.orientation() == Qt.Orientation.Horizontal
        assert not view.inspector.isVisible()
        for editor in (view.source_edit, view.target_edit):
            assert editor.isVisible()
            assert editor.viewport().height() >= 90
        for button in (view.new_button, view.open_button, view.save_button,
                       view.review_button, view.inspector_button,
                       view.direction_combo):
            assert button.isVisibleTo(window)
            assert window.rect().contains(button.mapTo(window, button.rect().bottomRight()))
    finally:
        window.close()
        asyncio.run(window.api_client.aclose())
        qapp.setStyleSheet(previous_style)


def test_new_document_clears_short_translation_feedback(qapp, monkeypatch):
    from wuwaterm_client import strings

    async def scenario():
        client = client_with(lambda request: ds.answer(request, "漂泊者", kind="exact"))
        client._capabilities = frozenset({"document-translation-v1"})
        view = ManuscriptView(client)
        try:
            view.source_edit.insertPlainText("Rover")
            view.translate_button.click()
            await view._controller.translator.translate_task
            assert view.target_edit.raw_text() == "漂泊者"
            assert view.status_label.text() == strings.MANUSCRIPT_TRANSLATED
            assert view.undo_button.isEnabled()
            monkeypatch.setattr(QMessageBox, "exec", lambda box: QMessageBox.StandardButton.Discard)
            assert view.new_document()
            assert not view.undo_button.isEnabled()
            assert view.status_label.text() == "" and view.status_label.isHidden()
            assert view.copy_request_button.isHidden() and view.kind_badge.isHidden()
        finally:
            view.close()
            await client.aclose()

    asyncio.run(scenario())


def test_document_signal_and_title_follow_edits_save_open_and_new(qapp, tmp_path, monkeypatch) -> None:
    from wuwaterm_client import strings

    view = ManuscriptView(ApiClient(None))
    changes = []
    view.documentChanged.connect(lambda: changes.append((view.document_title, view.document_dirty)))
    assert view.document_title == strings.MANUSCRIPT_UNTITLED and not view.document_dirty
    view.source_edit.textCursor().insertText("a")
    assert changes[-1] == (strings.MANUSCRIPT_UNTITLED, True)
    count = len(changes)
    view.source_edit.textCursor().insertText("b")
    assert len(changes) > count
    path = tmp_path / "draft.json"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_args: (str(path), ""))
    assert view.save_document()
    assert changes[-1] == ("draft.json", False)
    view.source_edit.textCursor().insertText("c")
    monkeypatch.setattr(QMessageBox, "exec", lambda _box: QMessageBox.StandardButton.Discard)
    view.new_document()
    assert changes[-1] == (strings.MANUSCRIPT_UNTITLED, False)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_args: (str(path), ""))
    view.open_document()
    assert changes[-1] == ("draft.json", False)
    assert view.source_edit.raw_text() == "ab"


def test_missing_target_span_is_manual_and_lookup_uses_real_source(qapp) -> None:
    async def scenario():
        source, target = "term", "译文"
        payload = report(source, "词")
        payload["target_revision"] = hashlib.sha256(target.encode()).hexdigest()
        payload["findings"][0]["target_span"] = None
        payload["findings"][0]["rule_id"] = "review.term_pair"
        async def handler(request):
            return httpx.Response(200, json=payload)
        client = client_with(handler)
        view = ManuscriptView(client)
        try:
            view.resize(1100, 800)
            view.show()
            install(view, source, target)
            view._start_review()
            await view._controller.reviews.task
            await asyncio.sleep(0)
            qapp.processEvents()
            assert view.terms_page.findings.currentRow() == 0
            assert view.terms_page.manual_edit_label.isVisible()
            assert not view.terms_page.replacement_area.isVisible()
            assert not view.terms_page.replace_button.isEnabled()
            assert "term" in view.terms_page.finding_title.text()
            assert "正确词" in view.terms_page.candidates_label.text()
            assert "术语配对" in view.terms_page.finding_rule.text()
            requested = []
            view.lookup_requested.connect(requested.append)
            view.terms_page.lookup_button.click()
            assert requested == ["term"]
            assert view.target_edit.raw_text() == target
        finally:
            view.close()
            await client.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("verdict", ["verified_constraint", "confirmed_conflict"])
def test_replacement_action_requires_a_located_nonverified_finding(qapp, verdict) -> None:
    async def scenario():
        payload = report("term", "词")
        payload["findings"][0]["verdict"] = verdict
        async def handler(_request):
            return httpx.Response(200, json=payload)
        client = client_with(handler)
        view = ManuscriptView(client)
        try:
            view.resize(1100, 800)
            view.show()
            install(view, "term", "词")
            view._start_review()
            await view._controller.reviews.task
            await asyncio.sleep(0)
            qapp.processEvents()
            assert not view.terms_page.manual_edit_label.isVisible()
            assert view.terms_page.replacement_area.isVisible() == (verdict == "confirmed_conflict")
            if verdict == "confirmed_conflict":
                assert view.terms_page.replace_button.isEnabled()
        finally:
            view.close()
            await client.aclose()
    asyncio.run(scenario())


def test_successful_empty_review_does_not_say_unreviewed(qapp) -> None:
    from wuwaterm_client import strings

    async def scenario():
        payload = report("term", "词")
        payload["findings"] = []
        async def handler(_request):
            return httpx.Response(200, json=payload)
        client = client_with(handler)
        view = ManuscriptView(client)
        try:
            view.resize(1100, 800)
            view.show()
            install(view, "term", "词")
            view._start_review()
            await view._controller.reviews.task
            await asyncio.sleep(0)
            qapp.processEvents()
            assert view._review_state == "current"
            assert view.terms_page.finding_title.text() == strings.MANUSCRIPT_NO_FINDINGS
            assert not view.terms_page.findings.isVisible()
            assert "0" in view.report_label.text()
        finally:
            view.close()
            await client.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("side", ["source", "target"])
@pytest.mark.parametrize("selected", [False, True])
def test_current_report_survives_preedit_cancel_with_correct_locations(qapp, side, selected) -> None:
    async def scenario():
        source, target = "😀 term / term", "😀词 / 词"
        response = report(source, target)
        second = copy.deepcopy(response["findings"][0])
        start = source.rindex("term")
        second["id"] = f"{start}:{start + 4}:term"
        second["source_span"] = {"start": start, "end": start + 4, "text": "term"}
        second["target_span"] = {"start": 1, "end": 2, "text": "词"}
        response["findings"].append(second)
        response["coverage"]["evaluated"] = 2

        async def handler(request):
            return httpx.Response(200, json=response)

        client = client_with(handler)
        view = ManuscriptView(client)
        view.show()
        install(view, source[:-1], target)
        # Each keystroke past the typing pause, so "x" is its own undo step.
        view._controller.edits.clock = itertools.count(0, 5000).__next__
        cursor = view.source_edit.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.insertText("m")
        cursor.insertText("x")
        view.undo_button.click()
        assert view._payload["source"] == source
        view._start_review()
        await view._controller.reviews.task
        await asyncio.sleep(0)
        view.terms_page.findings.setCurrentRow(0)
        editor = getattr(view, f"{side}_edit")
        other = view.target_edit if side == "source" else view.source_edit
        cursor = editor.textCursor()
        if not selected:
            cursor.movePosition(QTextCursor.MoveOperation.End)
            editor.setTextCursor(cursor)

        # Compare the resulting caret with an editor that has no report: merely
        # restoring highlights must not move it after cancellation.
        reference = LosslessEditor()
        reference.set_raw_text(editor.raw_text())
        reference_cursor = reference.textCursor()
        reference_cursor.setPosition(cursor.anchor())
        reference_cursor.setPosition(cursor.position(), QTextCursor.MoveMode.KeepAnchor)
        reference.setTextCursor(reference_cursor)

        def highlight(widget):
            return [(item.cursor.selectionStart(), item.cursor.selectionEnd(), item.cursor.selectedText())
                    for item in widget.extraSelections()]

        original_highlights = (highlight(view.source_edit), highlight(view.target_edit))
        assert original_highlights[0][0][2] == "term"
        assert original_highlights[1][0][2] == "词"
        before = copy.deepcopy(view._payload)
        request_id = view.request_id_label.text()
        generation = view._controller.reviews.generation
        report_label = view.report_label.text()
        items = [view.terms_page.findings.model().index(i, 0).data() for i in range(view.terms_page.findings.count())]
        assert view.terms_page.replace_button.isEnabled() and view.undo_button.isEnabled() and view.redo_button.isEnabled()
        for widget in (editor, reference):
            QCoreApplication.sendEvent(widget, QInputMethodEvent("ni", []))
        assert view._review_state == "current" and view._report == response
        assert view._payload == before and view._controller.reviews.generation == generation
        assert view.request_id_label.text() == request_id and view.report_label.text() == report_label
        assert [view.terms_page.findings.model().index(i, 0).data() for i in range(view.terms_page.findings.count())] == items
        assert not view.terms_page.findings.isEnabled() and not view.terms_page.replace_button.isEnabled()
        assert not view.review_button.isEnabled() and not view.undo_button.isEnabled() and not view.redo_button.isEnabled()
        assert highlight(editor) == []
        assert highlight(other) == original_highlights[1 if side == "source" else 0]
        QTest.mouseClick(view.terms_page.findings.viewport(), Qt.MouseButton.LeftButton,
                         pos=view.terms_page.findings.visualRect(view.terms_page.findings.model().index(1, 0)).center())
        assert view.terms_page.findings.currentRow() == 0 and editor._ime_active

        for widget in (editor, reference):
            QCoreApplication.sendEvent(widget, QInputMethodEvent())
        assert editor.raw_text() == reference.raw_text() and view._payload == before
        assert (editor.textCursor().position(), editor.textCursor().anchor()) == (
            reference.textCursor().position(), reference.textCursor().anchor())
        assert view._review_state == "current" and view._report == response
        assert view._controller.reviews.generation == generation and view.request_id_label.text() == request_id
        assert view.report_label.text() == report_label and view.terms_page.findings.currentRow() == 0
        assert (highlight(view.source_edit), highlight(view.target_edit)) == original_highlights
        assert view.terms_page.findings.isEnabled() and view.review_button.isEnabled() and view.terms_page.replace_button.isEnabled()
        assert view.undo_button.isEnabled() and view.redo_button.isEnabled()

        view.terms_page.findings.setFocus()
        QTest.keyClick(view.terms_page.findings, Qt.Key.Key_Down)
        assert view.terms_page.findings.currentRow() == 1
        assert highlight(view.source_edit)[0][2] == "term"
        assert highlight(view.target_edit)[0][2] == "词"
        assert highlight(view.source_edit)[0][0] == len(source[:start].encode("utf-16-le")) // 2
        assert highlight(view.target_edit)[0][0] == 2
        await client.aclose()
    asyncio.run(scenario())


@pytest.mark.parametrize("side", ["source", "target"])
def test_committed_preedit_stales_current_report(qapp, side) -> None:
    async def scenario():
        source, target = "term", "词"
        async def handler(request):
            return httpx.Response(200, json=report(source, target))
        client = client_with(handler)
        view = ManuscriptView(client)
        install(view, source, target)
        view._start_review()
        await view._controller.reviews.task
        await asyncio.sleep(0)
        view.terms_page.findings.setCurrentRow(0)
        editor = getattr(view, f"{side}_edit")
        cursor = editor.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        editor.setTextCursor(cursor)
        QCoreApplication.sendEvent(editor, QInputMethodEvent("ni", []))
        assert view._review_state == "current" and view._report is not None
        event = QInputMethodEvent()
        event.setCommitString("字")
        QCoreApplication.sendEvent(editor, event)
        assert view._payload[side] == (source if side == "source" else target) + "字"
        assert view._review_state == "stale" and view._report is None and view.terms_page.findings.count() == 0
        assert not view.source_edit.extraSelections() and not view.target_edit.extraSelections()
        assert view.terms_page.findings.isEnabled() and view.review_button.isEnabled()
        await client.aclose()
    asyncio.run(scenario())


def test_keyboard_paste_delete_and_both_undo_routes_share_document_history(qapp) -> None:
    view = ManuscriptView(ApiClient(None))
    original = _document_with_report("term\r\n😀\xa0x", "词")
    view._replace_document(original)
    editor = view.source_edit
    cursor = editor.textCursor()
    cursor.movePosition(QTextCursor.MoveOperation.End)
    editor.setTextCursor(cursor)
    QApplication.clipboard().setText("p\r\nq\xa0")
    QTest.keyClick(editor, Qt.Key.Key_V, Qt.KeyboardModifier.ControlModifier)
    pasted = "term\r\n😀\xa0xp\r\nq\xa0"
    assert view._payload["source"] == pasted
    assert view._payload["history"] == original["history"]
    QTest.keyClick(editor, Qt.Key.Key_Backspace)
    assert view._payload["source"] == pasted[:-1]
    QTest.keyClick(editor, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
    assert view._payload["source"] == pasted
    view.undo_button.click()
    assert view._payload == _opened_draft(original) and view._payload == view._controller.edits.saved_payload
    view.redo_button.click()
    assert view._payload["source"] == pasted
    QTest.keyClick(editor, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)
    assert view._payload["source"] == pasted[:-1]
    assert view._payload["history"] == original["history"]


def test_replacement_then_edit_undo_preserves_later_report_history(qapp) -> None:
    async def scenario():
        source, target = "😀 term", "😀词 / 词"
        initial = _document_with_report(source, target)
        async def handler(request):
            return httpx.Response(200, json=report(source, target))
        client = client_with(handler)
        view = ManuscriptView(client)
        view._replace_document(initial)
        view._update_controls()
        view._start_review()
        await view._controller.reviews.task
        await asyncio.sleep(0)
        history = copy.deepcopy(view._payload["history"])
        assert len(history) == 2
        view.terms_page.findings.setCurrentRow(0)
        view._replace_one()
        assert view._payload["target"] == "😀词 / 正确词"
        cursor = view.source_edit.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.insertText("!")
        assert view._payload["source"] == source + "!"
        view.undo_button.click()
        assert view._payload["source"] == source and view._payload["target"] == "😀词 / 正确词"
        assert view._payload["history"] == history and view._report is None
        QTest.keyClick(view.target_edit, Qt.Key.Key_Z, Qt.KeyboardModifier.ControlModifier)
        assert view._payload["target"] == target
        assert alignment_rows(view._controller.edits.ownership) == initial["alignments"]
        assert view._payload["history"] == history and view._payload != view._controller.edits.saved_payload
        assert view._report is None and "过期" in view.report_label.text()
        await client.aclose()
    asyncio.run(scenario())


@pytest.mark.skipif(not __import__("os").environ.get("WUWATERM_WEB_ROOT") or not __import__("shutil").which("node"),
                    reason="requires Web checkout and Node")
def test_conflicting_imported_choices_require_explicit_undoable_removal(qapp, tmp_path, monkeypatch) -> None:
    import os
    import subprocess
    base, target = "😀 term", "词"
    prior = report(base, target)
    finding = prior["findings"][0]
    first = {"source": base, "direction": "zh", "source_span": finding["source_span"],
             "scope": "positional", "choice": "not_a_term", "candidate": None,
             "basis": {"rule_version": "review-v2", "dictionary": prior["dictionary"],
                       "matcher_revision": prior["matcher_revision"]}}
    second = copy.deepcopy(first)
    second["source"] = "another block\n" + base
    second["source_span"]["start"] += len("another block\n")
    second["source_span"]["end"] += len("another block\n")
    value = empty_workfile()
    value.update(source=base + "\n" + base, target=target, direction="zh", choices=[first, second],
                 history=[{"source": base, "target": target, "direction": "zh",
                           "alignments": None, "report": prior}])
    path = tmp_path / "draft.json"
    save_workfile(path, value)
    before_bytes = path.read_bytes()
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *args: (str(path), ""))
    view = ManuscriptView(ApiClient(None))
    view.open_document()
    assert view._payload == _opened_draft(value) and view._report is None
    cursor = view.source_edit.textCursor()
    cursor.setPosition(len(base.encode("utf-16-le")) // 2)
    cursor.setPosition(len((base + "\n" + base).encode("utf-16-le")) // 2, QTextCursor.MoveMode.KeepAnchor)
    cursor.removeSelectedText()
    assert view._payload["source"] == base and view._payload["choices"] == [first, second]
    assert view.save_document() is False
    assert "无法保存" in view.status_label.text() and path.read_bytes() == before_bytes
    assert view.conflict_list.count() == 2
    assert "不是术语" in view.conflict_list.model().index(0, 0).data()
    assert "原文" in view.conflict_list.model().index(1, 0).data()
    view.conflict_list.setCurrentRow(1)
    view.remove_choice_button.click()
    assert view._payload["choices"] == [first] and view._payload["history"] == value["history"]
    view.undo_button.click()
    assert view._payload["choices"] == [first, second] and view.conflict_list.count() == 2
    view.redo_button.click()
    assert view._payload["choices"] == [first] and view._payload["history"] == value["history"]
    assert view.save_document()
    assert on_disk(path, view._payload) == view._payload == view._controller.edits.saved_payload
    program = "import fs from 'node:fs'; import {parseWorkfile} from './lib/manuscript.js'; console.log(JSON.stringify(parseWorkfile(fs.readFileSync(process.argv[1], 'utf8'))));"
    parsed = subprocess.run(["node", "--input-type=module", "-e", program, str(path)],
                            cwd=os.environ["WUWATERM_WEB_ROOT"], capture_output=True, text=True, encoding="utf-8", check=True, timeout=20)
    assert json.loads(parsed.stdout) == load_workfile(path)
    assert (load_workfile(path)["choices"], load_workfile(path)["history"]) == ([first], view._payload["history"])


@pytest.mark.parametrize("answer", [QMessageBox.StandardButton.Save, QMessageBox.StandardButton.Discard, QMessageBox.StandardButton.Cancel])
def test_open_same_file_save_discard_cancel_preserves_disk_and_baseline(qapp, tmp_path, monkeypatch, answer) -> None:
    original = _document_with_report("term", "词")
    path = tmp_path / "draft.json"
    save_workfile(path, original)
    original_bytes = path.read_bytes()
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *args: (str(path), ""))
    monkeypatch.setattr(QMessageBox, "exec", lambda self: answer)
    view = ManuscriptView(ApiClient(None))
    view.open_document()
    cursor = view.source_edit.textCursor()
    cursor.movePosition(QTextCursor.MoveOperation.End)
    cursor.insertText("!")
    edited = copy.deepcopy(view._payload)
    assert view._payload != view._controller.edits.saved_payload
    view.open_document()
    assert view._path == path
    if answer == QMessageBox.StandardButton.Save:
        assert on_disk(path, edited) == edited and view._payload == view._controller.edits.saved_payload
        assert (view._payload["source"], view._payload["target"]) == (edited["source"], edited["target"])
        assert path.read_bytes() != original_bytes
    elif answer == QMessageBox.StandardButton.Discard:
        assert path.read_bytes() == original_bytes
        assert view._payload == view._controller.edits.saved_payload == _opened_draft(original)
    else:
        assert path.read_bytes() == original_bytes
        assert view._payload == edited and view._controller.edits.saved_payload == _opened_draft(original)


def test_actual_filesystem_failure_preserves_existing_path_bytes_and_dirty(qapp, tmp_path, monkeypatch) -> None:
    original = _document_with_report("term", "词")
    path = tmp_path / "draft.json"
    save_workfile(path, original)
    original_bytes = path.read_bytes()
    view = ManuscriptView(ApiClient(None))
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *args: (str(path), ""))
    view.open_document()
    cursor = view.source_edit.textCursor()
    cursor.movePosition(QTextCursor.MoveOperation.End)
    cursor.insertText("!")
    edited = copy.deepcopy(view._payload)
    missing_parent = tmp_path / "missing" / "draft.json"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(missing_parent), ""))
    assert view.save_document(save_as=True) is False
    assert "保存失败" in view.status_label.text()
    assert not missing_parent.exists()
    assert path.read_bytes() == original_bytes and view._path == path
    assert view._payload == edited and view._controller.edits.saved_payload == _opened_draft(original)


@pytest.mark.parametrize("operation", ["edit", "endpoint", "new", "second", "source_preedit", "target_preedit"])
@pytest.mark.parametrize("old_status", [200, 429])
def test_delayed_review_cannot_leave_busy_state_or_overwrite_new_state(qapp, operation, old_status) -> None:
    from wuwaterm_client import strings

    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()
        calls = 0
        async def handler(request):
            nonlocal calls
            calls += 1
            if calls == 1:
                started.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    await release.wait()
                if old_status == 429:
                    return httpx.Response(429, json={"error": {"code": "rate_limited", "message": "old"},
                                                     "request_id": "old-request"})
                old = report("term", "词")
                old["request_id"] = "old-request"
                return httpx.Response(200, json=old)
            latest = report("term", "词")
            latest["request_id"] = "new-request"
            return httpx.Response(200, json=latest)
        client = client_with(handler)
        view = ManuscriptView(client)
        install(view, "term", "词")
        view._controller.edits.mark_saved()
        view._start_review()
        old_task = view._controller.reviews.task
        await started.wait()
        assert view._review_state == "reviewing" and strings.MANUSCRIPT_REVIEWING in view.report_label.text()
        if operation == "edit":
            cursor = view.source_edit.textCursor()
            cursor.movePosition(QTextCursor.MoveOperation.End)
            cursor.insertText("!")
        elif operation == "endpoint":
            view.reset_for_endpoint_change()
        elif operation == "new":
            view.new_document()
        elif operation.endswith("_preedit"):
            editor = view.source_edit if operation == "source_preedit" else view.target_edit
            QCoreApplication.sendEvent(editor, QInputMethodEvent("ni", []))
            assert view._review_state == "stopped" and not view.cancel_button.isEnabled()
            release.set()
            await asyncio.gather(old_task, return_exceptions=True)
            await asyncio.sleep(0)
            assert view._review_state == "stopped" and view._report is None
            assert "old-request" not in view.request_id_label.text()
            QCoreApplication.sendEvent(editor, QInputMethodEvent())
        else:
            view._cancel_review()
            assert view._review_state == "cancelled" and "取消" in view.report_label.text()
            view._start_review()
            await view._controller.reviews.task
            await asyncio.sleep(0)
            assert view._review_state == "current" and view._report["request_id"] == "new-request"
        assert strings.MANUSCRIPT_REVIEWING not in view.report_label.text()
        assert not view.cancel_button.isEnabled()
        expected_payload = copy.deepcopy(view._payload)
        expected_saved = copy.deepcopy(view._controller.edits.saved_payload)
        expected_state = view._review_state
        expected_label = view.report_label.text()
        expected_request_id = view.request_id_label.text()
        expected_report = copy.deepcopy(view._report)
        expected_review_enabled = view.review_button.isEnabled()
        release.set()
        await asyncio.gather(old_task, return_exceptions=True)
        await asyncio.sleep(0)
        assert view._payload == expected_payload and view._controller.edits.saved_payload == expected_saved
        assert view._review_state == expected_state and view.report_label.text() == expected_label
        assert view.request_id_label.text() == expected_request_id and view._report == expected_report
        assert view.review_button.isEnabled() == expected_review_enabled
        assert not view.cancel_button.isEnabled()
        await client.aclose()
    asyncio.run(scenario())


def test_my377_double_enter_normalises_to_lf_and_creates_segmentation_paragraph_split(qapp) -> None:
    from wuwaterm_client.segmentation import pair_segments
    from segment_fixture import segment_text

    editor = LosslessEditor()
    rejected = []
    editor.editRejected.connect(lambda: rejected.append(True))
    editor.set_raw_text("今汐在今州。")
    cursor = editor.textCursor()
    cursor.movePosition(QTextCursor.MoveOperation.End)
    editor.setTextCursor(cursor)

    QTest.keyClicks(editor, "AB")
    QTest.keyClick(editor, Qt.Key.Key_Return)
    QTest.keyClick(editor, Qt.Key.Key_Return)

    assert rejected == []
    assert editor.raw_text() == "今汐在今州。AB\n\n"
    assert editor.textCursor().position() == len("今汐在今州。AB\n\n")

    QTest.keyClicks(editor, "CD")
    assert rejected == []
    assert editor.raw_text() == "今汐在今州。AB\n\nCD"
    segs = segment_text(editor.raw_text(), limit=8)
    assert len(segs) == 2
    pairs = pair_segments(editor.raw_text(), "Jinhsi in Jinzhou.\n\nCamellya in courtyard.")
    assert len(pairs) == 1 and pairs[0].status == "ready"


def test_my377_typing_after_imported_crlf_and_bare_cr_and_rejected_edit_preserves_cursor(qapp) -> None:
    # 1) Imported CRLF text stays lossless on typing and double Enter.
    editor = LosslessEditor()
    rejected = []
    editor.editRejected.connect(lambda: rejected.append(True))
    editor.set_raw_text("第一行\r\n第二行\r\n")
    cursor = editor.textCursor()
    cursor.movePosition(QTextCursor.MoveOperation.End)
    editor.setTextCursor(cursor)
    QTest.keyClick(editor, Qt.Key.Key_Return)
    QTest.keyClicks(editor, "Echo")
    assert rejected == []
    assert editor.raw_text() == "第一行\r\n第二行\r\n\nEcho"

    # 2) Imported bare CR text: typing normal text keeps bare CR; pressing Enter
    #    after bare CR does not collapse CR+LF into one newline or reject.
    editor.set_raw_text("今汐\r椿\r")
    cursor = editor.textCursor()
    cursor.movePosition(QTextCursor.MoveOperation.End)
    editor.setTextCursor(cursor)
    QTest.keyClick(editor, Qt.Key.Key_Return)
    commit = QInputMethodEvent()
    commit.setCommitString("红椿蕊")
    QCoreApplication.sendEvent(editor, commit)
    assert rejected == []
    assert editor.raw_text().startswith("今汐\r椿\r")
    assert editor.toPlainText() == "今汐\n椿\n\n红椿蕊"

    # 3) Genuine ambiguous duplicate-char edit (NBSP + ASCII space -> single space
    #    via QTextCursor) emits editRejected and keeps cursor near the edit, NOT at 0.
    raw = ("前文段落内容\n" * 40) + "心大人\xa0 调谐器"
    editor.resize(420, 180)
    editor.show()
    editor.set_raw_text(raw)
    qapp.processEvents()
    shown = editor.toPlainText()
    nbsp_pos = shown.rindex("心大人") + len("心大人")
    cursor = editor.textCursor()
    cursor.setPosition(nbsp_pos)
    cursor.setPosition(nbsp_pos + 2, QTextCursor.MoveMode.KeepAnchor)
    editor.setTextCursor(cursor)
    editor.verticalScrollBar().setValue(editor.verticalScrollBar().maximum())
    scroll_before = editor.verticalScrollBar().value()
    assert scroll_before > 0

    cursor.insertText(" ")
    assert len(rejected) == 1
    assert editor.raw_text() == raw
    assert editor.textCursor().position() >= nbsp_pos
    assert editor.textCursor().position() != 0
    assert editor.verticalScrollBar().value() == scroll_before
    editor.close()


def test_my365_short_manuscript_segment_status_and_progress_across_review_states(qapp, tmp_path: Path) -> None:
    from wuwaterm_client import strings
    from wuwaterm_client.ui.manuscript_view import TRACK_SEGMENTS

    async def scenario():
        source, target = "椿站在今州城外。", "Camellya stood outside Jinzhou."
        fail_next = False

        async def handler(_request):
            if fail_next:
                return httpx.Response(500, json={"error": {"code": "internal", "message": "err"}, "request_id": "r-err"})
            term_start = source.index("椿")
            t_start = target.index("Camellya")
            return httpx.Response(200, json={
                "request_id": "r-ok",
                "source_revision": hashlib.sha256(source.encode()).hexdigest(),
                "target_revision": hashlib.sha256(target.encode()).hexdigest(),
                "rule_version": "review-v2",
                "matcher_revision": "a" * 64,
                "dictionary": {"schema_version": "1", "source_commit": "b" * 40, "term_count": 1, "revision": "c" * 64},
                "coverage": {"evaluated": 1, "not_evaluated": 0, "rules": ["review.term_pair", "review.sentence_meaning"]},
                "findings": [{
                    "id": f"{term_start}:{term_start + 1}:椿",
                    "rule_id": "review.term_pair",
                    "verdict": "verified_constraint",
                    "source_span": {"start": term_start, "end": term_start + 1, "text": "椿"},
                    "target_span": {"start": t_start, "end": t_start + 8, "text": "Camellya"},
                    "candidates": [{"candidate_id": "d" * 64, "zh": "椿", "en": "Camellya", "category": "resonator", "sources": []}],
                    "candidates_truncated": False,
                }],
                "truncated": False,
            })

        client = client_with(handler)
        view = ManuscriptView(client)
        try:
            # 1) "none" (unreviewed draft): pending ("待审"), progress 0/1
            value = empty_workfile()
            value.update(source=source, target=target, direction="en")
            view._replace_document(value)
            view._update_controls()
            view._show_track(TRACK_SEGMENTS)
            assert view._review_state == "none"
            assert view._progress()[:2] == (0, 1)
            assert strings.MANUSCRIPT_SEGMENT_STATUS["pending"] in view.segments_page.segment_list.model().index(0, 0).data()
            assert strings.MANUSCRIPT_SEGMENT_STATUS["reviewed"] not in view.segments_page.segment_list.model().index(0, 0).data()

            # 2) "current": reviewed ("已审"), progress 1/1
            view._start_review()
            await view._controller.reviews.task
            await asyncio.sleep(0)
            view._refresh_segments()
            assert view._review_state == "current"
            assert view._progress()[:2] == (1, 1)
            assert strings.MANUSCRIPT_SEGMENT_STATUS["reviewed"] in view.segments_page.segment_list.model().index(0, 0).data()

            # Save with history so we can test "history" state on reopen
            saved_file = tmp_path / "short_history.json"
            view._path = saved_file
            assert view.save_document()

            # 3) "stale" (after editing target): stale ("需重新检查"), progress 0/1
            cursor = view.target_edit.textCursor()
            cursor.movePosition(QTextCursor.MoveOperation.End)
            cursor.insertText(" ")
            view._refresh_derived()
            view._refresh_segments()
            assert view._review_state == "stale"
            assert view._progress()[:2] == (0, 1)
            assert strings.MANUSCRIPT_SEGMENT_STATUS["stale"] in view.segments_page.segment_list.model().index(0, 0).data()

            # 4) "history" (reopened file with saved history report, unverified in session): pending ("待审"), 0/1
            view._controller.edits.mark_saved()
            assert view.open_path(saved_file)
            view._show_track(TRACK_SEGMENTS)
            view._refresh_segments()
            assert view._review_state == "history"
            assert view._progress()[:2] == (0, 1)
            assert strings.MANUSCRIPT_SEGMENT_STATUS["pending"] in view.segments_page.segment_list.model().index(0, 0).data()

            # 5) "error" (failed review request): failed ("未完成"), progress 0/1
            fail_next = True
            view._start_review()
            await view._controller.reviews.task
            await asyncio.sleep(0)
            view._refresh_segments()
            assert view._review_state == "error"
            assert view._progress()[:2] == (0, 1)
            assert strings.MANUSCRIPT_SEGMENT_STATUS["failed"] in view.segments_page.segment_list.model().index(0, 0).data()
        finally:
            await client.aclose()

    asyncio.run(scenario())


def test_long_manuscript_term_groups_filters_reasons_choice_and_single_occurrence_replace(qapp) -> None:
    from wuwaterm_client import strings
    from wuwaterm_client.ui.manuscript_view import TRACK_TERMS

    p1_s = "庭院深处，椿静静注视着枝头的红椿蕊。" + "今汐在城楼远望。" * 130
    p1_t = ("Deep in the courtyard, Camellya quietly watched the Red Petal on the branch. "
            + "Jinhsi looked afar from the tower. " * 38)
    p2_s = "雨后清晨，椿穿过回廊，厨下备着一碟香椿。" + "声骸在远处低鸣。" * 130
    p2_t = ("After the morning rain, Camelia crossed the corridor while Chinese toon was prepared. "
            + "Echoes hummed in the distance. " * 36)
    source = f"{p1_s}\n\n{p2_s}"
    target = f"{p1_t}\n\n{p2_t}"

    c_cam = {
        "candidate_id": "1" * 64, "zh": "椿", "en": "Camellya",
        "category": "resonator", "sources": [],
    }
    c_red = {
        "candidate_id": "2" * 64, "zh": "红椿蕊", "en": "Red Camellia",
        "category": "item", "sources": [],
    }

    def seg_report(s_core: str, t_core: str) -> dict:
        findings = []
        if "红椿蕊" in s_core:
            cs, ts = s_core.index("椿"), t_core.index("Camellya")
            rs, rts = s_core.index("红椿蕊"), t_core.index("Red Petal")
            findings.extend([
                {
                    "id": f"{cs}:{cs + 1}:椿", "rule_id": "review.term_pair",
                    "verdict": "verified_constraint",
                    "source_span": {"start": cs, "end": cs + 1, "text": "椿"},
                    "target_span": {"start": ts, "end": ts + 8, "text": "Camellya"},
                    "candidates": [c_cam], "candidates_truncated": False,
                },
                {
                    "id": f"{rs}:{rs + 3}:红椿蕊", "rule_id": "review.term_pair",
                    "verdict": "confirmed_conflict",
                    "source_span": {"start": rs, "end": rs + 3, "text": "红椿蕊"},
                    "target_span": {"start": rts, "end": rts + 9, "text": "Red Petal"},
                    "candidates": [c_red], "candidates_truncated": False,
                },
            ])
        else:
            cs, cts = s_core.index("椿"), t_core.index("Camelia")
            xs = s_core.index("香椿")
            findings.extend([
                {
                    "id": f"{cs}:{cs + 1}:椿", "rule_id": "review.term_pair",
                    "verdict": "confirmed_conflict",
                    "source_span": {"start": cs, "end": cs + 1, "text": "椿"},
                    "target_span": {"start": cts, "end": cts + 7, "text": "Camelia"},
                    "candidates": [c_cam], "candidates_truncated": False,
                },
                {
                    "id": f"{xs}:{xs + 2}:香椿", "rule_id": "review.term_pair",
                    "verdict": "not_evaluated",
                    "reason": "ordinary_word",
                    "source_span": {"start": xs, "end": xs + 2, "text": "香椿"},
                    "target_span": None,
                    "candidates": [], "candidates_truncated": False,
                },
            ])
        not_eval = sum(1 for f in findings if f["verdict"] == "not_evaluated")
        return {
            "request_id": "seg",
            "source_revision": hashlib.sha256(s_core.encode()).hexdigest(),
            "target_revision": hashlib.sha256(t_core.encode()).hexdigest(),
            "rule_version": "review-v2",
            "matcher_revision": "a" * 64,
            "dictionary": {"schema_version": "1", "source_commit": "b" * 40, "term_count": 2, "revision": "c" * 64},
            "coverage": {"evaluated": len(findings) - not_eval, "not_evaluated": not_eval,
                         "rules": ["review.term_pair", "review.sentence_meaning"]},
            "findings": findings,
            "truncated": False,
        }

    async def scenario():
        async def handler(request):
            body = json.loads(request.content)
            return httpx.Response(200, json=seg_report(body["source"], body["target"]))

        client = client_with(handler)
        view = ManuscriptView(client)
        view.resize(1440, 900)
        view.show()
        try:
            value = empty_workfile()
            value.update(source=source, target=target, direction="en")
            view._replace_document(value)
            view._update_controls()
            view._start_review()
            for _ in range(200):
                tasks = [t for t in (view._controller.reviews.task, view._controller.reviews.semantic_task) if t is not None and not t.done()]
                if not tasks:
                    await asyncio.sleep(0)
                    break
                await asyncio.wait(tasks)
            view._refresh_derived()
            view._show_track(TRACK_TERMS)
            qapp.processEvents()

            # Grouped view is default in long mode!
            assert view.terms_page.term_view_combo.currentData() == "grouped"
            assert view.terms_page.findings.isVisible()
            rows_text = [view.terms_page.findings.model().index(r, 0).data() for r in range(view.terms_page.findings.count())]
            assert len(rows_text) == 4
            assert any("红椿蕊" in t for t in rows_text)
            assert any("香椿" in t and "普通词义" in t for t in rows_text)
            assert view.select_finding_index(0)
            assert "椿 · 2 处" in view.terms_page.terms_note.text()
            assert "Camellya ×1 · Camelia ×1" in view.terms_page.terms_note.text()

            # Filter by not_evaluated -> selects 香椿 and displays localized ordinary_word explanation
            view.terms_page.term_filter_combo.setCurrentIndex(view.terms_page.term_filter_combo.findData("not_evaluated"))
            qapp.processEvents()
            assert view.terms_page.finding_title.text() == "香椿"
            assert "普通词义" in view.terms_page.finding_verdict.text()
            assert view.terms_page.finding_reason.isVisible()
            assert strings.MANUSCRIPT_NOT_EVALUATED_DETAIL["ordinary_word"] == view.terms_page.finding_reason.text()

            # Reset filter to "all", select segment #2's "椿 -> Camelia" occurrence in the result list
            view.terms_page.term_filter_combo.setCurrentIndex(view.terms_page.term_filter_combo.findData("all"))
            qapp.processEvents()
            camelia_row = next(
                r for r in range(view.terms_page.findings.count())
                if "#2" in view.terms_page.findings.model().index(r, 0).data() and "Camelia" in view.terms_page.findings.model().index(r, 0).data()
            )
            view.terms_page.findings.setCurrentRow(camelia_row)
            qapp.processEvents()

            # Highlights exact segment #2 source/target spans and binds choice + single-occurrence replace
            assert view.source_edit.textCursor().selectedText() == "椿"
            assert view.source_edit.raw_cursor_offset() == source.rindex("椿", 0, source.index("香椿"))
            assert view.target_edit.textCursor().selectedText() == "Camelia"

            # Record per-occurrence choice on segment #2's 椿 ONLY
            assert view.terms_page.choice_button.isEnabled()
            view.terms_page.choice_combo.setCurrentIndex(0)
            view.terms_page.choice_button.click()
            assert len(view._payload["segments"][0]["choices"]) == 0
            assert len(view._payload["segments"][1]["choices"]) == 1

            # Replace single occurrence ("Camelia" -> "Camellya") in segment #2 ONLY
            assert view.terms_page.replacement_edit.text() == "Camellya"
            view._replace_one()
            assert "Camelia" not in view.target_edit.raw_text()
            assert view.target_edit.raw_text().count("Camellya") == 2
            assert "Red Petal" in view.target_edit.raw_text()
        finally:
            view.close()
            await client.aclose()

    asyncio.run(scenario())



def _long_term_workbench(qapp, source: str, target: str, handler):
    """A reviewed long manuscript on the term track, plus its client for closing."""
    from wuwaterm_client.ui.manuscript_view import TRACK_TERMS

    async def run():
        client = client_with(handler)
        view = ManuscriptView(client)
        view.resize(1440, 900)
        view.show()
        value = empty_workfile()
        value.update(source=source, target=target, direction="en")
        view._replace_document(value)
        view._update_controls()
        view._start_review()
        for _ in range(400):
            tasks = [t for t in (view._controller.reviews.task, view._controller.reviews.semantic_task) if t is not None and not t.done()]
            if not tasks:
                await asyncio.sleep(0)
                break
            await asyncio.wait(tasks)
        view._refresh_derived()
        view._show_track(TRACK_TERMS)
        qapp.processEvents()
        return client, view

    return asyncio.run(run())


def _segment_report(s_core: str, t_core: str, findings: list[dict]) -> dict:
    not_eval = sum(1 for f in findings if f["verdict"] == "not_evaluated")
    digest = lambda text: hashlib.sha256(text.encode()).hexdigest()  # noqa: E731
    return {
        "request_id": "seg",
        "source_revision": digest(s_core),
        "target_revision": digest(t_core),
        "rule_version": "review-v2",
        "matcher_revision": "a" * 64,
        "dictionary": {"schema_version": "1", "source_commit": "b" * 40, "term_count": 1, "revision": "c" * 64},
        "coverage": {"evaluated": len(findings) - not_eval, "not_evaluated": not_eval,
                     "rules": ["review.term_pair", "review.sentence_meaning"]},
        "findings": findings,
        "truncated": False,
    }


def _two_paragraph_term_case(term: str, first: str, second: str, verdicts: tuple[str, str]) -> tuple[str, str]:
    source = (f"庭院深处，{term}静静注视着枝头。" + "今汐在城楼远望。" * 130
              + "\n\n" + f"雨后清晨，{term}穿过回廊。" + "声骸在远处低鸣。" * 130)
    target = (f"Deep in the courtyard, {first} quietly watched the branch. " + "Jinhsi looked afar. " * 130
              + "\n\n" + f"After the morning rain, {second} crossed the corridor. " + "Echoes hummed. " * 130)
    return source, target


def test_pending_filter_shows_an_inconsistent_group_that_holds_a_place_to_check(qapp) -> None:
    """Invariant 1 (filter clarity): a group whose status word is 不一致 because two
    renderings disagree is still unresolved work. Filtering by 待处理 must show it —
    an actionable 待确认 place inside it may never disappear behind the status."""
    from wuwaterm_client import strings

    candidate = {"candidate_id": "1" * 64, "zh": "椿", "en": "Camellya", "category": "resonator", "sources": []}
    source, target = _two_paragraph_term_case("椿", "Camellya", "Camelia", ("verified_constraint", "needs_review"))

    def handler(request):
        body = json.loads(request.content)
        s_core, t_core = body["source"], body["target"]
        if "椿" not in s_core or ("Camellya" not in t_core and "Camelia" not in t_core):
            return httpx.Response(200, json=_segment_report(s_core, t_core, []))
        start = s_core.index("椿")
        if "Camellya" in t_core:
            at, verdict = t_core.index("Camellya"), "verified_constraint"
            end = at + len("Camellya")
        else:
            at, verdict = t_core.index("Camelia"), "needs_review"
            end = at + len("Camelia")
        findings = [{"id": f"{start}:{start + 1}:椿", "rule_id": "review.term_pair", "verdict": verdict,
                     "source_span": {"start": start, "end": start + 1, "text": "椿"},
                     "target_span": {"start": at, "end": end, "text": t_core[at:end]},
                     "candidates": [candidate], "candidates_truncated": False}]
        return httpx.Response(200, json=_segment_report(s_core, t_core, findings))

    client, view = _long_term_workbench(qapp, source, target, handler)
    try:
        assert [g["status"] for g in view._terms.groups] == ["inconsistent"]
        assert view._terms.groups[0]["pending_count"] == 1

        view.terms_page.term_filter_combo.setCurrentIndex(view.terms_page.term_filter_combo.findData("pending"))
        qapp.processEvents()
        rows = [view.terms_page.findings.model().index(r, 0).data() for r in range(view.terms_page.findings.count())]
        assert rows, "the 待处理 filter must not be empty while a 待确认 place exists"
        assert strings.MANUSCRIPT_TERM_FILTER_EMPTY not in view.terms_page.finding_title.text()
        assert len(rows) == 2 and "椿 · 2 处" in view.terms_page.terms_note.text()
        assert any(strings.MANUSCRIPT_VERDICT_NEEDS_REVIEW in row and "#2" in row for row in rows)
    finally:
        view.close()
        asyncio.run(client.aclose())


def test_replacing_one_occurrence_never_leaves_a_header_claiming_the_term_is_settled(qapp) -> None:
    """Invariant 2 (post-edit honesty): a single-occurrence replace invalidates its
    segment, so the group header and the review bar may not go on saying 已确认 /
    已完成 across a manuscript whose ready segment still owes a check."""
    from wuwaterm_client import segment_records as sr
    from wuwaterm_client import strings

    candidate = {"candidate_id": "1" * 64, "zh": "调谐器", "en": "Tuner", "category": "item", "sources": []}
    source, target = _two_paragraph_term_case("调谐器", "the Tuner", "the Tuner",
                                              ("verified_constraint", "verified_constraint"))

    def handler(request):
        body = json.loads(request.content)
        s_core, t_core = body["source"], body["target"]
        if "调谐器" not in s_core or "Tuner" not in t_core:
            return httpx.Response(200, json=_segment_report(s_core, t_core, []))
        start = s_core.index("调谐器")
        at = t_core.index("Tuner")
        findings = [{"id": f"{start}:{start + 3}:调谐器", "rule_id": "review.term_pair",
                     "verdict": "verified_constraint",
                     "source_span": {"start": start, "end": start + 3, "text": "调谐器"},
                     "target_span": {"start": at, "end": at + 5, "text": "Tuner"},
                     "candidates": [candidate], "candidates_truncated": False}]
        return httpx.Response(200, json=_segment_report(s_core, t_core, findings))

    client, view = _long_term_workbench(qapp, source, target, handler)
    try:
        assert [g["status"] for g in view._terms.groups] == ["confirmed"]
        assert [g["count"] for g in view._terms.groups] == [2]
        # Default "仅看未处理" filter hides confirmed groups until switched to "all".
        assert view.terms_page.term_filter_combo.currentData() == "unhandled"
        assert view.terms_page.findings.count() == 0
        assert view.terms_page.finding_title.text() == strings.MANUSCRIPT_TERM_FILTER_UNHANDLED_EMPTY.format(count=2)
        view.terms_page.term_filter_combo.setCurrentIndex(view.terms_page.term_filter_combo.findData("all"))
        qapp.processEvents()

        parts = sr.parts_of(view._payload)
        for index in (0, 1):
            parts = sr.set_finished(parts, index, True)
        view._controller.edits.put_parts(parts)
        view._refresh_derived()
        qapp.processEvents()
        assert strings.MANUSCRIPT_SEGMENTS_FINISHED.format(count=2) in view.semantic_page.semantic_progress.text()

        target_row = next(r for r in range(view.terms_page.findings.count())
                          if "#2" in view.terms_page.findings.model().index(r, 0).data())
        view.terms_page.findings.setCurrentRow(target_row)
        qapp.processEvents()
        view.terms_page.replacement_edit.setText("Calibrator")
        view._replace_one()
        qapp.processEvents()
        view._refresh_derived()
        qapp.processEvents()

        parts = sr.parts_of(view._payload)
        # The replaced occurrence is in segment #2; that record alone is pending.
        assert parts.segments[1]["status"] == "pending"
        assert all(record["status"] == "done" for i, record in enumerate(parts.segments) if i != 1)

        # The remaining occurrence must show the missing check in its group.
        assert view.terms_page.findings.count() == 1 and view.terms_page.terms_note.isVisible()
        header = view.terms_page.terms_note.text()
        assert strings.MANUSCRIPT_TERM_GROUP_STATUS["confirmed"] not in header
        assert strings.MANUSCRIPT_TERM_FILTER_PENDING in header
        assert strings.MANUSCRIPT_TERM_GROUP_UNVERIFIED.format(count=1, segments="#2") in header

        status = view.semantic_page.semantic_progress.text()
        assert strings.MANUSCRIPT_SEGMENTS_FINISHED.format(count=2) not in status
        assert strings.MANUSCRIPT_SEGMENTS_FINISHED.format(count=1) in status
    finally:
        view.close()
        asyncio.run(client.aclose())


# ---- P2 #2: a reopened saved manuscript's term results are not 已确认 ----

def _one_place_term_manuscript() -> tuple[str, str]:
    """A long manuscript whose 椿 appears exactly once, so its group has one place."""
    return ("庭院深处，椿静静注视着枝头。" + "今汐在城楼远望。" * 300,
            "Deep in the courtyard, Camellya quietly watched the branch. " + "Jinhsi looked afar. " * 300)


def _one_place_term_handler(candidate: dict, *, verdict: str, matcher: dict,
                            reason: str | None = None):
    """Core stand-in: one finding for 椿 -> Camellya at the matcher revision in ``matcher``."""
    def handler(request):
        body = json.loads(request.content)
        s_core, t_core = body["source"], body["target"]
        findings = []
        if "椿" in s_core and "Camellya" in t_core:
            start, at = s_core.index("椿"), t_core.index("Camellya")
            finding = {"id": f"{start}:{start + 1}:椿", "rule_id": "review.term_pair", "verdict": verdict,
                       "source_span": {"start": start, "end": start + 1, "text": "椿"},
                       "target_span": {"start": at, "end": at + len("Camellya"), "text": "Camellya"},
                       "candidates": [candidate], "candidates_truncated": False}
            if reason is not None:
                finding["reason"] = reason
            findings.append(finding)
        report = _segment_report(s_core, t_core, findings)
        report["matcher_revision"] = matcher["value"]
        return httpx.Response(200, json=report)
    return handler


def _term_rows(view) -> tuple[list[str], list[str]]:
    rows = [view.terms_page.findings.model().index(r, 0).data() for r in range(view.terms_page.findings.count())]
    return [view.terms_page.finding_title.toolTip()], rows


def _run_review(view) -> None:
    async def run():
        view._start_review()
        for _ in range(400):
            tasks = [t for t in (view._controller.reviews.task, view._controller.reviews.semantic_task) if t is not None and not t.done()]
            if not tasks:
                await asyncio.sleep(0)
                break
            await asyncio.wait(tasks)
    asyncio.run(run())


def _reopen_saved(view, tmp_path: Path, name: str) -> None:
    """Write the workbench out and open it again: a new session without a basis."""
    path = tmp_path / name
    save_workfile(path, view._payload)
    view._controller.edits.mark_saved()
    assert view.open_path(path)
    assert view._controller.edits.saved_payload == view._payload


def test_a_reopened_saved_manuscript_shows_its_terms_as_pending_not_confirmed(qapp, tmp_path) -> None:
    """P2 #2: a saved v3/v4 result is still listed — 按术语分组 and 按出现顺序, with its
    translation — but never as 已确认 before the session checks the live basis; its
    places are 待处理 work and a later basis makes them 需重新检查, not 已确认."""
    from wuwaterm_client import strings
    from wuwaterm_client.ui.manuscript_view import TRACK_TERMS

    candidate = {"candidate_id": "1" * 64, "zh": "椿", "en": "Camellya", "category": "resonator", "sources": []}
    source, target = _one_place_term_manuscript()
    matcher = {"value": "a" * 64}
    handler = _one_place_term_handler(candidate, verdict="verified_constraint", matcher=matcher)
    client, view = _long_term_workbench(qapp, source, target, handler)
    try:
        # 1) Checked basis: the place is verified (hidden under default "unhandled", shown under "all").
        assert view._term_basis is not None
        assert view.terms_page.findings.count() == 0
        view.terms_page.term_filter_combo.setCurrentIndex(view.terms_page.term_filter_combo.findData("all"))
        qapp.processEvents()
        headers, places = _term_rows(view)
        assert len(headers) == 1 and len(places) == 1
        assert strings.MANUSCRIPT_TERM_GROUP_STATUS["confirmed"] in headers[0] and "Camellya ×1" in headers[0]
        assert strings.MANUSCRIPT_TERM_SAVED_NOTE not in headers[0]
        assert strings.MANUSCRIPT_VERDICT_VERIFIED in places[0]

        # 2) Reopened before any check: saved results, listed under default "unhandled", and never 已确认.
        _reopen_saved(view, tmp_path, "saved-terms.json")
        assert view._term_basis is None
        qapp.processEvents()
        group = view._terms.groups[0]
        assert (group["status"], group["pending_count"]) == ("pending", 1)
        assert group["distribution_text"] == "Camellya ×1"
        headers, places = _term_rows(view)
        assert len(headers) == 1 and len(places) == 1, headers + places
        assert group["saved_count"] == 1
        assert "椿 · 1 处" in headers[0] and "Camellya ×1" in headers[0]
        assert strings.MANUSCRIPT_TERM_GROUP_STATUS_SAVED in headers[0], headers[0]
        assert strings.MANUSCRIPT_TERM_SAVED_NOTE in headers[0], headers[0]
        assert strings.MANUSCRIPT_TERM_GROUP_STATUS["confirmed"] not in headers[0], headers[0]
        assert strings.MANUSCRIPT_TERM_SAVED_NOTE in places[0], places[0]
        assert strings.MANUSCRIPT_VERDICT_VERIFIED not in places[0], places[0]

        # The 已确认 filter cannot reach it; 待处理 must, or the places would vanish.
        view.terms_page.term_filter_combo.setCurrentIndex(view.terms_page.term_filter_combo.findData("confirmed"))
        qapp.processEvents()
        assert view.terms_page.findings.count() == 0
        assert view.terms_page.finding_title.text() == strings.MANUSCRIPT_TERM_FILTER_EMPTY
        view.terms_page.term_filter_combo.setCurrentIndex(view.terms_page.term_filter_combo.findData("pending"))
        qapp.processEvents()
        headers, places = _term_rows(view)
        assert len(headers) == 1 and len(places) == 1, headers + places
        assert strings.MANUSCRIPT_TERM_SAVED_NOTE in headers[0]

        # 按出现顺序: the row names the saved state instead of a verdict it cannot vouch for.
        view.terms_page.term_filter_combo.setCurrentIndex(view.terms_page.term_filter_combo.findData("all"))
        qapp.processEvents()
        view.terms_page.term_view_combo.setCurrentIndex(view.terms_page.term_view_combo.findData("order"))
        qapp.processEvents()
        assert view.terms_page.findings.isVisible()
        row_text = view.terms_page.findings.model().index(0, 0).data()
        assert "Camellya" in row_text and strings.MANUSCRIPT_TERM_SAVED_NOTE in row_text, row_text
        assert strings.MANUSCRIPT_VERDICT_VERIFIED not in row_text, row_text
        # The occurrence detail names the check, not 术语通过.
        assert view.terms_page.finding_verdict.text() == strings.MANUSCRIPT_TERM_GROUP_STATUS_SAVED

        # 3) The live check restores 已确认: hidden under "unhandled", shown under "all".
        _run_review(view)
        qapp.processEvents()
        assert view._term_basis is not None
        headers, places = _term_rows(view)
        assert strings.MANUSCRIPT_TERM_GROUP_STATUS["confirmed"] in headers[0], headers[0]
        assert strings.MANUSCRIPT_TERM_SAVED_NOTE not in headers[0]
        row_text = view.terms_page.findings.model().index(0, 0).data()
        assert strings.MANUSCRIPT_VERDICT_VERIFIED in row_text and strings.MANUSCRIPT_TERM_SAVED_NOTE not in row_text
        assert view.terms_page.finding_verdict.text() == strings.MANUSCRIPT_VERDICT_VERIFIED

        # 4) A basis the records were not computed under: 需重新检查, still not 已确认.
        view._term_basis = {**view._term_basis, "matcher_revision": "e" * 64}
        view._show_segment_term_report()
        qapp.processEvents()
        assert [g["status"] for g in view._terms.groups] == ["pending"]
        headers, places = _term_rows(view)
        assert strings.MANUSCRIPT_TERM_GROUP_STATUS["confirmed"] not in headers[0] and strings.MANUSCRIPT_TERM_FILTER_PENDING in headers[0], headers[0]
        assert strings.MANUSCRIPT_TERM_SAVED_NOTE not in headers[0]
        assert strings.MANUSCRIPT_FINDING_RECHECK in places[0] and strings.MANUSCRIPT_VERDICT_VERIFIED in places[0], places[0]
        # The same place in order view carries 需重新检查 next to the saved verdict.
        row_text = view.terms_page.findings.model().index(0, 0).data()
        assert strings.MANUSCRIPT_FINDING_RECHECK in row_text, row_text
        assert strings.MANUSCRIPT_TERM_SAVED_NOTE not in row_text, row_text
    finally:
        view.close()
        asyncio.run(client.aclose())


def test_a_saved_not_a_term_choice_is_recorded_but_never_confirmed_before_the_check(qapp, tmp_path) -> None:
    """A confirmed 不是术语 choice settles the place only under a checked basis.
    Reopened, the place keeps its choice and reads 已保存，待确认, not 已确认."""
    from wuwaterm_client import strings

    candidate = {"candidate_id": "1" * 64, "zh": "椿", "en": "Camellya", "category": "resonator", "sources": []}
    source, target = _one_place_term_manuscript()
    matcher = {"value": "a" * 64}
    handler = _one_place_term_handler(candidate, verdict="not_evaluated", matcher=matcher,
                                      reason="not_a_term")
    client, view = _long_term_workbench(qapp, source, target, handler)
    try:
        assert [g["status"] for g in view._terms.groups] == ["not_evaluated"]
        view.terms_page.term_view_combo.setCurrentIndex(view.terms_page.term_view_combo.findData("order"))
        qapp.processEvents()
        assert view.terms_page.findings.currentRow() == 0

        # Record 不是术语 and let the next check confirm it against the live basis.
        view.terms_page.choice_combo.setCurrentIndex(view.terms_page.choice_combo.findText(strings.MANUSCRIPT_CHOICE_NOT_TERM))
        view.terms_page.choice_button.click()
        qapp.processEvents()
        _run_review(view)
        qapp.processEvents()
        record = view._payload["segments"][0]
        assert [(c["choice"], c["confirmed"]) for c in record["choices"]] == [("not_a_term", True)]
        assert record["status"] == "done"
        assert [g["status"] for g in view._terms.groups] == ["confirmed"]
        view.terms_page.term_filter_combo.setCurrentIndex(view.terms_page.term_filter_combo.findData("all"))
        view.terms_page.term_view_combo.setCurrentIndex(view.terms_page.term_view_combo.findData("grouped"))
        qapp.processEvents()
        headers, places = _term_rows(view)
        assert strings.MANUSCRIPT_TERM_GROUP_STATUS["confirmed"] in headers[0], headers[0]
        assert strings.MANUSCRIPT_TERM_SAVED_NOTE not in headers[0] and places
        assert strings.MANUSCRIPT_FINDING_CHOSEN in places[0], places[0]
        assert "未评估（已标记为非术语）" in places[0], places[0]

        # Reopened: the saved result keeps its recorded decision and is not 已确认.
        _reopen_saved(view, tmp_path, "saved-not-a-term.json")
        qapp.processEvents()
        group = view._terms.groups[0]
        assert (group["status"], group["pending_count"]) == ("pending", 1)
        assert group["occurrences"][0]["choice"]["confirmed"] is True
        headers, places = _term_rows(view)
        assert strings.MANUSCRIPT_TERM_GROUP_STATUS_SAVED in headers[0], headers[0]
        assert group["saved_count"] == 1
        assert strings.MANUSCRIPT_TERM_GROUP_STATUS["confirmed"] not in headers[0], headers[0]
        assert strings.MANUSCRIPT_TERM_SAVED_NOTE in places[0], places[0]
        assert strings.MANUSCRIPT_FINDING_CHOSEN in places[0], places[0]
        assert strings.MANUSCRIPT_VERDICT_VERIFIED not in places[0], places[0]

        view.terms_page.term_view_combo.setCurrentIndex(view.terms_page.term_view_combo.findData("order"))
        qapp.processEvents()
        row_text = view.terms_page.findings.model().index(0, 0).data()
        assert strings.MANUSCRIPT_TERM_SAVED_NOTE in row_text, row_text
        assert "未评估（已标记为非术语）" not in row_text, row_text
        assert "已记录选择" in row_text, row_text
        assert view.terms_page.finding_verdict.text() == strings.MANUSCRIPT_TERM_GROUP_STATUS_SAVED
    finally:
        view.close()
        asyncio.run(client.aclose())


def test_conflicting_choices_have_undoable_resolve_and_save_plus_txt_export(
    qapp, tmp_path: Path, monkeypatch
) -> None:
    """Conflict save refusal offers one-click undoable resolution+save and plain-text export."""
    from wuwaterm_client import strings
    from wuwaterm_client.manuscript import parse_workfile

    source, target = "term", "词"
    prior = report(source, target)
    first = {
        "source": source,
        "direction": "zh",
        "source_span": prior["findings"][0]["source_span"],
        "scope": "positional",
        "choice": "not_a_term",
        "candidate": None,
        "basis": {
            "rule_version": "review-v2",
            "dictionary": prior["dictionary"],
            "matcher_revision": prior["matcher_revision"],
        },
    }
    second = copy.deepcopy(first)
    second["source"] = "another block\n" + source
    second["source_span"]["start"] += len("another block\n")
    second["source_span"]["end"] += len("another block\n")
    workfile_path = tmp_path / "conflict.json"
    txt_path = tmp_path / "prose.txt"
    payload = empty_workfile()
    payload.update({
        "source": source + "\n" + source,
        "target": target,
        "direction": "zh",
        "choices": [first, second],
    })
    save_workfile(workfile_path, payload)
    original_bytes = workfile_path.read_bytes()

    view = ManuscriptView(ApiClient(None))
    try:
        assert view.open_path(workfile_path)
        cursor = view.source_edit.textCursor()
        cursor.setPosition(len(source))
        cursor.setPosition(len(payload["source"]), QTextCursor.MoveMode.KeepAnchor)
        cursor.removeSelectedText()

        assert not view.save_document()
        assert view.status_label.text() == strings.MANUSCRIPT_CHOICES_CONFLICT
        assert view.resolve_conflicts_save_button.isVisibleTo(view)
        assert view.export_prose_button.isVisibleTo(view)
        assert workfile_path.read_bytes() == original_bytes

        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_args: (str(workfile_path), ""))
        assert not view.export_prose()
        assert view.status_label.text() == strings.MANUSCRIPT_EXPORT_PROSE_OVER_MANUSCRIPT
        assert workfile_path.read_bytes() == original_bytes

        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_args: (str(txt_path), ""))
        assert view.export_prose()
        assert txt_path.read_text(encoding="utf-8") == "term\n\n---\n\n词"
        assert workfile_path.read_bytes() == original_bytes

        view.resolve_conflicts_save_button.click()
        qapp.processEvents()
        assert not view.conflict_label.isVisibleTo(view)
        saved = parse_workfile(workfile_path.read_text(encoding="utf-8"))
        assert saved["source"] == "term"
        assert saved["choices"] == []

        view.undo_button.click()
        qapp.processEvents()
        assert len(view._payload["choices"]) == 2
        assert view._payload["source"] == "term"

        # Cancelled and failed writes must leave the conflicting choices available
        # to resolve individually and preserve the redo from the successful save.
        view._path = None
        assert not view.save_document()
        assert view.conflict_list.count() == 2
        view.conflict_list.setCurrentRow(0)
        for name in ("", str(tmp_path)):  # cancelled picker, then a directory (write fails)
            monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_args: (name, ""))
            view.resolve_conflicts_save_button.click()
            assert view.document_path is None
            assert view._payload["choices"] == [first, second]
            assert view.conflict_list.isVisibleTo(view)
            assert view.conflict_list.currentRow() == 0
            assert view.redo_button.isEnabled()
        view._remove_conflicting_choice()
        assert view._payload["choices"] == [second]
    finally:
        view.close()


def test_pairing_is_available_on_demand_for_short_text(qapp) -> None:
    view = ManuscriptView(ApiClient(None))
    try:
        view.source_edit.insertPlainText("Rover")
        assert view.pair_button.isHidden() and view.conflict_list is None
        assert "Ctrl+Shift+M" in {action.shortcut().toString() for action in view.actions()}
        view.source_edit.insertPlainText("\nJinhsi")
        assert not view.pair_button.isHidden()
    finally:
        view.close()


def test_primary_cta_switches_by_manuscript_state(qapp) -> None:
    from wuwaterm_client import strings

    view = ManuscriptView(ApiClient(None))
    try:
        assert view.translate_button.objectName() == "primaryButton"
        assert view.review_button.objectName() == "commandButton"
        assert view.translate_button.text() == strings.MANUSCRIPT_TRANSLATE

        install(view, "今汐", "")
        assert view.translate_button.objectName() == "primaryButton"
        assert view.translate_button.property("iconColor") == "accent-fg"
        assert view.review_button.objectName() == "commandButton"
        assert view.translate_button.text() == strings.MANUSCRIPT_TRANSLATE

        install(view, "今汐", "Jinhsi")
        assert view.translate_button.text() == "核对对应" and view.translate_button.isEnabled()
        assert view.translate_button.objectName() == "primaryButton"
        edits = view._controller.edits
        assert edits.record_alignment(edits.ownership, "confirm")
        view._update_controls()
        assert view.review_button.objectName() == "primaryButton"
        assert view.translate_button.objectName() == "commandButton"
        assert view.translate_button.property("iconColor") == ""
        assert view.translate_button.text() == strings.MANUSCRIPT_TRANSLATE
    finally:
        view.close()


def test_more_details_is_collapsed_by_default(qapp) -> None:
    view = ManuscriptView(ApiClient(None))
    try:
        assert not view.details_button.isChecked()
        assert not view.more_details.isVisible()
    finally:
        view.close()


def test_typing_on_both_sides_preserves_non_crossing_alignments(qapp) -> None:
    view = ManuscriptView(ApiClient(None))
    try:
        value = empty_workfile()
        value.update(
            source="Alpha. Beta.",
            target="甲。 乙。",
            direction="en",
            alignments=[
                {"source": {"start": 0, "end": 6, "text": "Alpha."}, "target": {"start": 0, "end": 2, "text": "甲。"}},
                {"source": {"start": 7, "end": 12, "text": "Beta."}, "target": {"start": 3, "end": 5, "text": "乙。"}},
            ],
        )
        view._replace_document(value)
        view.source_edit.insertPlainText("00 ")
        view.target_edit.insertPlainText("前 ")
        rows = view._controller.edits.ownership.query("memory")
        assert not rows[0]["trusted"]
        assert rows[1]["trusted"] and rows[1]["source"] == [10, 15] and rows[1]["target"] == [5, 7]
    finally:
        view.close()


def test_reopening_find_respects_an_explicit_selection_and_never_steals_the_next_keystroke(qapp) -> None:
    view = ManuscriptView(ApiClient(None))
    try:
        view.resize(1100, 800)
        view.show()
        original = "🌙 Echo first. Echo here. Echo again."
        value = empty_workfile()
        value.update(source="回音。", target=original, direction="en")
        view._replace_document(value)
        qapp.processEvents()
        edit = view.target_edit
        edit.setFocus()
        QTest.keyClick(edit, Qt.Key.Key_H, Qt.KeyboardModifier.ControlModifier)
        view.find_bar.find_query_edit.setText("Echo")
        assert view.find_bar.current_match().start == original.index("Echo")
        # Select left to right. The caret is after the word, not at its start.
        edit.setFocus()
        at = original.index("Echo here")
        edit.set_raw_cursor_offset(at)
        for _ in "Echo":
            QTest.keyClick(edit, Qt.Key.Key_Right, Qt.KeyboardModifier.ShiftModifier)
        assert edit.raw_selection() == (at, at + 4)
        QTest.keyClick(edit, Qt.Key.Key_H, Qt.KeyboardModifier.ControlModifier)
        view.find_bar.find_replace_edit.setText("Sound")
        view.find_bar.find_replace_one_button.click()
        changed = original.replace("Echo here", "Sound here")
        assert edit.raw_text() == changed
        edit.setFocus()
        edit.set_raw_cursor_offset(len(changed))
        QTest.keyClicks(edit, " XYZ")
        view._refresh_derived()
        assert view._payload["target"] == changed + " XYZ"
        assert edit.raw_selection() is None
        assert edit.raw_cursor_offset() == len(changed) + 4
        assert not view.find_bar.find_replace_one_button.isEnabled()
    finally:
        view.close()


def test_find_and_replace_bar_shortcuts_navigation_scoped_replace_and_undo(qapp) -> None:
    from wuwaterm_client import strings

    view = ManuscriptView(ApiClient(None))
    try:
        view.resize(1100, 800)
        view.show()
        source = "段一：椿。\n\n段二：椿与椿。"
        target = "Para 1: 😀 Camelia.\n\nPara 2: Camelia and Camelia."
        value = empty_workfile()
        value.update(source=source, target=target, direction="en")
        view._replace_document(value)
        view._update_controls()
        qapp.processEvents()

        # Ctrl+F opens Find bar without expanding Replace row
        view.target_edit.setFocus()
        QTest.keyClick(view.target_edit, Qt.Key.Key_F, Qt.KeyboardModifier.ControlModifier)
        qapp.processEvents()
        assert view.find_bar.isVisible() and not view.find_bar.find_replace_row.isVisible()
        assert view.find_bar.find_side_combo.currentData() == "target"

        view.find_bar.find_query_edit.setText("camelia")
        qapp.processEvents()
        assert view.find_bar.find_count_label.text() == strings.FIND_BAR_COUNT.format(current=1, total=3)
        assert view.target_edit.textCursor().selectedText() == "Camelia"

        # Enter -> next match, Shift+Enter -> previous match
        QTest.keyClick(view.find_bar.find_query_edit, Qt.Key.Key_Return)
        assert view.find_bar.find_count_label.text() == strings.FIND_BAR_COUNT.format(current=2, total=3)
        QTest.keyClick(view.find_bar.find_query_edit, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
        assert view.find_bar.find_count_label.text() == strings.FIND_BAR_COUNT.format(current=1, total=3)

        # Ctrl+H expands Replace row; single replace updates only match #1 and supports Undo
        QTest.keyClick(view.find_bar.find_query_edit, Qt.Key.Key_H, Qt.KeyboardModifier.ControlModifier)
        qapp.processEvents()
        assert view.find_bar.find_replace_row.isVisible()
        view.find_bar.find_replace_edit.setText("Camellya")
        view.find_bar.find_replace_one_button.click()
        qapp.processEvents()
        assert view._payload["target"] == "Para 1: 😀 Camellya.\n\nPara 2: Camelia and Camelia."
        assert view.find_bar.find_count_label.text() == strings.FIND_BAR_COUNT.format(current=1, total=2)

        # Scoped segment replace replaces only segment #2's occurrences (after moving caret to segment 2)
        view.target_edit.set_raw_cursor_offset(view._payload["target"].index("Para 2"))
        view.find_bar.refresh_matches()
        view.find_bar.find_replace_segment_button.click()
        qapp.processEvents()
        assert view._payload["target"] == "Para 1: 😀 Camellya.\n\nPara 2: Camellya and Camellya."

        # Undo steps back cleanly through scoped replace and single replace
        view._undo_replace()
        assert view._payload["target"] == "Para 1: 😀 Camellya.\n\nPara 2: Camelia and Camelia."
        view._undo_replace()
        assert view._payload["target"] == target

        # Esc closes Find bar and clears extra selections
        QTest.keyClick(view.find_bar.find_query_edit, Qt.Key.Key_Escape)
        qapp.processEvents()
        assert not view.find_bar.isVisible()
        assert view.target_edit.extraSelections() == []
    finally:
        view.close()


def test_find_and_replace_scoped_second_segment_keeps_segment_and_noop_replace_does_not_claim_undo(qapp) -> None:
    from wuwaterm_client import strings

    view = ManuscriptView(ApiClient(None))
    try:
        view.resize(1100, 800)
        view.show()
        source = f"段一：椿。{'甲' * 1500}\n\n段二：椿与椿与椿。{'甲' * 1500}"
        target = f"Para 1: Camelia. {'x' * 1500}\n\nPara 2: Camelia, Camelia, Camelia. {'x' * 1500}"
        seg1_prefix = f"Para 1: Camelia. {'x' * 1500}\n\n"
        value = empty_workfile()
        value.update(
            source=source,
            target=target,
            direction="en",
        )
        view._replace_document(value)
        view._update_controls()
        qapp.processEvents()
        assert len(view._controller.edits.current_pairs()) == 2

        view.target_edit.setFocus()
        QTest.keyClick(view.target_edit, Qt.Key.Key_H, Qt.KeyboardModifier.ControlModifier)
        qapp.processEvents()
        view.find_bar.find_query_edit.setText("Camelia")
        view.find_bar.find_scope_check.setChecked(True)
        para2_offset = target.index("Para 2")
        view.target_edit.set_raw_cursor_offset(para2_offset)
        view.find_bar.refresh_matches()
        assert view.find_bar.find_count_label.text() == strings.FIND_BAR_COUNT.format(current=1, total=3)

        # Identical replacement produces no edit, pushes no undo history, and does not claim undo.
        view.find_bar.find_replace_edit.setText("Camelia")
        view.find_bar.find_replace_one_button.click()
        qapp.processEvents()
        assert not view._controller.edits.can_undo()
        assert view.status_label.text() != strings.FIND_BAR_REPLACED_ONE
        assert view._payload["target"] == target

        # Consecutive single replacements in segment #2 stay scoped to segment #2 without touching segment #1.
        view.target_edit.set_raw_cursor_offset(para2_offset)
        view.find_bar.refresh_matches()
        view.find_bar.find_replace_edit.setText("Camellya")
        view.find_bar.find_replace_one_button.click()
        qapp.processEvents()
        assert view._payload["target"] == seg1_prefix + f"Para 2: Camellya, Camelia, Camelia. {'x' * 1500}"
        assert view.find_bar.find_count_label.text() == strings.FIND_BAR_COUNT.format(current=1, total=2)
        assert len(view.find_bar.matches) == 2 and all(m.start > para2_offset for m in view.find_bar.matches)

        view.find_bar.find_replace_one_button.click()
        qapp.processEvents()
        assert view._payload["target"] == seg1_prefix + f"Para 2: Camellya, Camellya, Camelia. {'x' * 1500}"
        assert view.find_bar.find_count_label.text() == strings.FIND_BAR_COUNT.format(current=1, total=1)
        assert len(view.find_bar.matches) == 1 and view.find_bar.matches[0].start > para2_offset

        # Scoped segment replace finishes only segment #2's last match, leaving segment #1 untouched.
        view.find_bar.find_replace_segment_button.click()
        qapp.processEvents()
        assert view._payload["target"] == seg1_prefix + f"Para 2: Camellya, Camellya, Camellya. {'x' * 1500}"
        assert view.find_bar.matches == []
        assert not view.find_bar.find_replace_segment_button.isEnabled()

        # Undo restores match in segment #2 without jumping scope back to segment #1.
        view._undo_replace()
        assert view._payload["target"] == seg1_prefix + f"Para 2: Camellya, Camellya, Camelia. {'x' * 1500}"
        assert len(view.find_bar.matches) == 1 and view.find_bar.matches[0].start > para2_offset
    finally:
        view.close()


def _make_d1_long_manuscript_scenario(qapp, paragraphs_s: list[str], paragraphs_t: list[str]):
    """Build a reviewed long manuscript with distinct terms per paragraph."""
    c_cam = {"candidate_id": "1" * 64, "zh": "椿", "en": "Camellya", "category": "resonator", "sources": []}
    c_red = {"candidate_id": "2" * 64, "zh": "红椿蕊", "en": "Red Camellia", "category": "item", "sources": []}
    c_jin = {"candidate_id": "3" * 64, "zh": "今汐", "en": "Jinhsi", "category": "resonator", "sources": []}

    def seg_findings(s_core: str, t_core: str) -> list[dict]:
        findings: list[dict] = []
        if "红椿蕊" in s_core:
            rs, rts = s_core.index("红椿蕊"), t_core.index("Red Petal")
            findings.append({
                "id": f"{rs}:{rs + 3}:红椿蕊",
                "rule_id": "review.term_pair",
                "verdict": "confirmed_conflict",
                "source_span": {"start": rs, "end": rs + 3, "text": "红椿蕊"},
                "target_span": {"start": rts, "end": rts + 9, "text": "Red Petal"},
                "candidates": [c_red],
                "candidates_truncated": False,
            })
        elif "今汐" in s_core and "Jinsi" in t_core:
            js, jts = s_core.index("今汐"), t_core.index("Jinsi")
            findings.append({
                "id": f"{js}:{js + 2}:今汐",
                "rule_id": "review.term_pair",
                "verdict": "confirmed_conflict",
                "source_span": {"start": js, "end": js + 2, "text": "今汐"},
                "target_span": {"start": jts, "end": jts + 5, "text": "Jinsi"},
                "candidates": [c_jin],
                "candidates_truncated": False,
            })
        elif "椿" in s_core and "Camelia" in t_core:
            cs, cts = s_core.index("椿"), t_core.index("Camelia")
            findings.append({
                "id": f"{cs}:{cs + 1}:椿",
                "rule_id": "review.term_pair",
                "verdict": "confirmed_conflict",
                "source_span": {"start": cs, "end": cs + 1, "text": "椿"},
                "target_span": {"start": cts, "end": cts + 7, "text": "Camelia"},
                "candidates": [c_cam],
                "candidates_truncated": False,
            })
        return findings

    async def handler(request):
        body = json.loads(request.content)
        return httpx.Response(200, json=_segment_report(body["source"], body["target"], seg_findings(body["source"], body["target"])))

    return _long_term_workbench(qapp, "\n\n".join(paragraphs_s), "\n\n".join(paragraphs_t), handler), handler


def test_long_manuscript_finding_row_ids_stable_after_prepending_paragraph(qapp) -> None:
    p1_s = "庭院深处，枝头垂着红椿蕊。" + "风声轻拂古道。" * 140
    p1_t = "Deep in the courtyard, Red Petal hung from the branch. " + "Wind brushed the old road. " * 45
    p2_s = "雨后清晨，椿静静走过回廊。" + "露水落在青石上。" * 140
    p2_t = "After the morning rain, Camelia walked through the hall. " + "Dew fell on the stone. " * 45
    p0_s = "序章启幕，今汐立于高台。" + "星辰映照长夜。" * 140
    p0_t = "Prologue opens, Jinsi stood on the terrace. " + "Stars lit the long night. " * 45

    (client, view), handler = _make_d1_long_manuscript_scenario(qapp, [p1_s, p2_s], [p1_t, p2_t])
    try:
        assert view.terms_page.findings.source_model.rowCount() == 2
        row0_before = view.terms_page.findings.source_model.row_at(0)
        row1_before = view.terms_page.findings.source_model.row_at(1)
        assert row0_before is not None and row1_before is not None
        assert row0_before.row_id is not None and row1_before.row_id is not None
        assert row0_before.row_id != view._report["findings"][0]["id"]
        assert row1_before.row_id != view._report["findings"][1]["id"]
        # Select second finding (p2's 椿) before prepending a new paragraph.
        assert view.select_finding_index(1)
        assert view.current_finding_index() == 1

        # Prepend p0 with real edit ranges so p1/p2 reuse cached records while shifting record index and doc offsets.
        async def prepend_and_review():
            value = copy.deepcopy(view._payload)
            value["source"] = f"{p0_s}\n\n{value['source']}"
            value["target"] = f"{p0_t}\n\n{value['target']}"
            view._apply_edit(
                value,
                edits=[("source", 0, 0, len(p0_s) + 2), ("target", 0, 0, len(p0_t) + 2)],
            )
            # Keep typing before the debounced review list comes back.
            view.target_edit.set_raw_cursor_offset(0)
            view.target_edit.insertPlainText("T")
            view.target_edit.insertPlainText("he ")
            view._start_review()
            for _ in range(400):
                tasks = [t for t in (view._controller.reviews.task, view._controller.reviews.semantic_task) if t is not None and not t.done()]
                if not tasks:
                    await asyncio.sleep(0)
                    break
                await asyncio.wait(tasks)
            view._refresh_derived()
            qapp.processEvents()

        asyncio.run(prepend_and_review())

        assert view.terms_page.findings.source_model.rowCount() == 3
        row_p0 = view.terms_page.findings.source_model.row_at(0)
        row_p1 = view.terms_page.findings.source_model.row_at(1)
        row_p2 = view.terms_page.findings.source_model.row_at(2)
        assert row_p0 is not None and row_p1 is not None and row_p2 is not None
        assert row_p1.row_id == row0_before.row_id
        assert row_p2.row_id == row1_before.row_id
        assert row_p0.row_id not in {row_p1.row_id, row_p2.row_id}

        # Quiet refresh across _invalidate_report preserves the selected finding by stable row_id (now index 2).
        assert view.current_finding_index() == 2
        assert view.terms_page.finding_title.text() == "椿"
    finally:
        view.close()
        asyncio.run(client.aclose())


def test_identical_paragraphs_and_duplicate_document_findings_have_unique_row_ids(qapp) -> None:
    same_s = "雨后清晨，椿静静走过回廊。" + "露水落在青石上。" * 140
    same_t = "After the morning rain, Camelia walked through the hall. " + "Dew fell on the stone. " * 45

    (client, view), _handler = _make_d1_long_manuscript_scenario(qapp, [same_s, same_s], [same_t, same_t])
    try:
        assert view.terms_page.findings.source_model.rowCount() == 2
        r0 = view.terms_page.findings.source_model.row_at(0)
        r1 = view.terms_page.findings.source_model.row_at(1)
        assert r0 is not None and r1 is not None
        assert r0.row_id is not None and r1.row_id is not None
        assert r0.row_id != r1.row_id
        assert view.terms_page.findings.source_model.row_for_id(r0.row_id) == 0
        assert view.terms_page.findings.source_model.row_for_id(r1.row_id) == 1

        assert view.terms_page.findings.proxy_row_for_id(r0.row_id) != view.terms_page.findings.proxy_row_for_id(r1.row_id)
    finally:
        view.close()
        asyncio.run(client.aclose())

    # Document mode: duplicate source spans must still get distinct stable row_ids without using finding["id"].
    doc_view = ManuscriptView(ApiClient(None))
    try:
        payload = empty_workfile()
        payload.update(source="椿在庭院。", target="Camelia in yard.", direction="en")
        doc_view._replace_document(payload)
        dup_finding_a = {
            "id": "same-id",
            "rule_id": "review.term_pair",
            "verdict": "confirmed_conflict",
            "source_span": {"start": 0, "end": 1, "text": "椿"},
            "target_span": {"start": 0, "end": 7, "text": "Camelia"},
            "candidates": [],
            "candidates_truncated": False,
        }
        dup_finding_b = copy.deepcopy(dup_finding_a)
        digest = hashlib.sha256(b"doc").hexdigest()
        doc_report = {
            "request_id": "doc-dup",
            "source_revision": digest,
            "target_revision": digest,
            "rule_version": "review-v2",
            "matcher_revision": "a" * 64,
            "dictionary": {"schema_version": "1", "source_commit": "b" * 40, "term_count": 1, "revision": "c" * 64},
            "coverage": {"evaluated": 2, "not_evaluated": 0, "rules": ["review.term_pair"]},
            "findings": [dup_finding_a, dup_finding_b],
            "truncated": False,
        }
        doc_view._controller.host.show_term_report(doc_report)
        dr0 = doc_view.terms_page.findings.source_model.row_at(0)
        dr1 = doc_view.terms_page.findings.source_model.row_at(1)
        assert dr0 is not None and dr1 is not None
        assert dr0.row_id is not None and dr1.row_id is not None
        assert dr0.row_id != dr1.row_id
        # Both entries also survive grouping. Compact storage would reject
        # duplicate spans and silently drop the whole short-document group.
        assert len(doc_view._terms.groups) == 1
        for i, place in enumerate(doc_view._terms.groups[0]["occurrences"]):
            assert place is doc_view._terms.places[i]
        assert doc_view._terms.groups[0]["count"] == 2
        assert dr0.row_id != "same-id" and dr1.row_id != "same-id"
        assert doc_view.terms_page.findings.source_model.row_for_id(dr0.row_id) == 0
        assert doc_view.terms_page.findings.source_model.row_for_id(dr1.row_id) == 1
    finally:
        doc_view.close()


def test_proxy_filtered_findings_decisions_and_actions_target_selected_finding(qapp) -> None:
    from dataclasses import replace

    p1_s = "庭院深处，枝头垂着红椿蕊。" + "风声轻拂古道。" * 140
    p1_t = "Deep in the courtyard, Red Petal hung from the branch. " + "Wind brushed the old road. " * 45
    p2_s = "雨后清晨，椿静静走过回廊。" + "露水落在青石上。" * 140
    p2_t = "After the morning rain, Camelia walked through the hall. " + "Dew fell on the stone. " * 45

    (client, view), _handler = _make_d1_long_manuscript_scenario(qapp, [p1_s, p2_s], [p1_t, p2_t])
    try:
        # Switch to order view and temporarily enable proxy filtering so proxy row 0 maps to source row 1 (finding 1).
        view.terms_page.term_view_combo.setCurrentIndex(view.terms_page.term_view_combo.findData("order"))
        qapp.processEvents()
        def focus_second():
            rows = list(view.terms_page.findings.source_model)
            rows[1] = replace(rows[1], filter_keys=frozenset({"all", "proxy_only_second"}))
            view.terms_page.findings.apply_rows(rows)

        focus_second()
        view.terms_page.findings.set_filter_key("proxy_only_second")
        assert view.terms_page.findings.count() == 1
        assert view.terms_page.findings.source_row_for_proxy(0) == 1

        # Select proxy row 0 -> business finding index must be 1, not 0.
        view.terms_page.findings.setCurrentRow(0)
        qapp.processEvents()
        assert view.terms_page.findings.currentRow() == 0
        assert view.current_finding_index() == 1
        assert not view.is_finding_visible(0)
        assert view.is_finding_visible(1)
        assert view.terms_page.finding_title.text() == "椿"
        assert view.terms_page.replacement_edit.text() == "Camellya"

        # Lookup uses finding 1.
        looked_up: list[str] = []
        view.lookup_requested.connect(looked_up.append)
        view._request_lookup()
        assert looked_up == ["椿"]

        # Count the visible matches. Caret following still uses the original finding.
        view._update_tracks()
        assert "1 / 1" in view.finding_count.text()
        finding1_span = view._report["findings"][1]["source_span"]
        view._highlight_finding_at("source", finding1_span["start"])
        assert view.terms_page.findings.currentRow() == 0
        assert view.current_finding_index() == 1

        # IME composition end restores highlight for finding 1 (not finding 0).
        view.source_edit._ime_active = False
        view.target_edit._ime_active = False
        view._on_composition_changed()
        sels = view.source_edit.extraSelections()
        assert sels
        assert sels[0].cursor.selectedText() == "椿"

        # Choose term writes choice to segment 1 ONLY (not segment 0).
        view.terms_page.choice_combo.setCurrentIndex(0)
        view.terms_page.choice_button.click()
        qapp.processEvents()
        assert len(view._payload["segments"][0]["choices"]) == 0
        assert len(view._payload["segments"][1]["choices"]) == 1

        # Re-apply proxy filter (filtering out source row 0) to verify unchoose and replace also target finding 1.
        focus_second()
        view.terms_page.findings.set_filter_key(None)
        view.terms_page.findings.set_filter_key("proxy_only_second")
        assert view.terms_page.findings.count() == 1
        assert view.select_finding_index(1)
        assert view.terms_page.findings.currentRow() == 0
        assert view.current_finding_index() == 1

        view._unchoose_term()
        qapp.processEvents()
        assert len(view._payload["segments"][0]["choices"]) == 0
        assert len(view._payload["segments"][1]["choices"]) == 0

        focus_second()
        view.terms_page.findings.set_filter_key(None)
        view.terms_page.findings.set_filter_key("proxy_only_second")
        assert view.select_finding_index(1)
        view._replace_one()
        assert "Camelia" not in view.target_edit.raw_text()
        assert "Camellya" in view.target_edit.raw_text()
        assert "Red Petal" in view.target_edit.raw_text()
    finally:
        view.close()
        asyncio.run(client.aclose())


def test_switching_order_keeps_the_exact_selected_term_and_manual_replacement(qapp) -> None:
    client, view = _make_d2_multi_status_scenario(qapp)
    try:
        view.terms_page.term_filter_combo.setCurrentIndex(view.terms_page.term_filter_combo.findData("all"))
        assert view.select_finding_index(3)
        fid = view.terms_page.findings.current_row_id()
        view.terms_page.replacement_edit.setText("My choice")
        source = view.source_edit.raw_selection()
        target = view.target_edit.raw_selection()
        for mode in ("order", "grouped"):
            view.terms_page.term_view_combo.setCurrentIndex(view.terms_page.term_view_combo.findData(mode))
            qapp.processEvents()
            assert view.terms_page.findings.current_row_id() == fid
            assert view.terms_page.findings.current_source_row() == 3
            assert view.terms_page.findings.count() == len(view._report["findings"])
            assert view.terms_page.replacement_edit.text() == "My choice"
            assert view.source_edit.raw_selection() == source and view.target_edit.raw_selection() == target
            shown = [view.terms_page.findings.source_row_for_proxy(i) for i in range(view.terms_page.findings.count())]
            expected = [p["finding_index"] for g in view._terms.groups for p in g["occurrences"]]
            assert shown == (expected if mode == "grouped" else list(range(len(expected))))
            assert "椿 · 2 处" in view.terms_page.terms_note.text()
            assert "原文上下文" in view.terms_page.findings.current_row_data().tooltip
    finally:
        view.close()
        asyncio.run(client.aclose())


def _make_d2_multi_status_scenario(qapp):
    """Long manuscript with confirmed, pending/inconsistent, and not_evaluated term groups."""
    c_cam = {"candidate_id": "1" * 64, "zh": "椿", "en": "Camellya", "category": "resonator", "sources": []}
    c_red = {"candidate_id": "2" * 64, "zh": "红椿蕊", "en": "Red Camellia", "category": "item", "sources": []}
    c_jin = {"candidate_id": "3" * 64, "zh": "今汐", "en": "Jinhsi", "category": "resonator", "sources": []}
    c_echo = {"candidate_id": "4" * 64, "zh": "声骸", "en": "Echo", "category": "core_term", "sources": []}

    p0_s = "序章启幕，今汐立于高台。" + "星辰映照长夜。" * 140
    p0_t = "Prologue opens, Jinhsi stood on the terrace. " + "Stars lit the long night. " * 45
    p1_s = "庭院深处，枝头垂着红椿蕊。" + "风声轻拂古道。" * 140
    p1_t = "Deep in the courtyard, Red Petal hung from the branch. " + "Wind brushed the old road. " * 45
    p2_s = "雨后清晨，椿静静走过回廊。" + "露水落在青石上。" * 140
    p2_t = "After the morning rain, Camelia walked through the hall. " + "Dew fell on the stone. " * 45
    p3_s = "夜色将尽，椿再次望向远山，声骸微鸣。" + "林间晚风吹过。" * 140
    p3_t = "As night faded, Camellya looked toward the distant hills, unheard sound. " + "Evening breeze blew. " * 45

    def seg_findings(s_core: str, t_core: str) -> list[dict]:
        items: list[dict] = []
        if "今汐" in s_core and "Jinhsi" in t_core:
            s0, t0 = s_core.index("今汐"), t_core.index("Jinhsi")
            items.append({
                "id": f"{s0}:{s0 + 2}:今汐",
                "rule_id": "review.term_pair",
                "verdict": "verified_constraint",
                "source_span": {"start": s0, "end": s0 + 2, "text": "今汐"},
                "target_span": {"start": t0, "end": t0 + 6, "text": "Jinhsi"},
                "candidates": [c_jin],
                "candidates_truncated": False,
            })
        if "红椿蕊" in s_core and "Red Petal" in t_core:
            s0, t0 = s_core.index("红椿蕊"), t_core.index("Red Petal")
            items.append({
                "id": f"{s0}:{s0 + 3}:红椿蕊",
                "rule_id": "review.term_pair",
                "verdict": "needs_review",
                "source_span": {"start": s0, "end": s0 + 3, "text": "红椿蕊"},
                "target_span": {"start": t0, "end": t0 + 9, "text": "Red Petal"},
                "candidates": [c_red],
                "candidates_truncated": False,
            })
        if "椿" in s_core and "红椿蕊" not in s_core:
            s0 = s_core.index("椿")
            if "Camelia" in t_core:
                t0 = t_core.index("Camelia")
                items.append({
                    "id": f"{s0}:{s0 + 1}:椿",
                    "rule_id": "review.term_pair",
                    "verdict": "confirmed_conflict",
                    "source_span": {"start": s0, "end": s0 + 1, "text": "椿"},
                    "target_span": {"start": t0, "end": t0 + 7, "text": "Camelia"},
                    "candidates": [c_cam],
                    "candidates_truncated": False,
                })
            elif "Camellya" in t_core:
                t0 = t_core.index("Camellya")
                items.append({
                    "id": f"{s0}:{s0 + 1}:椿",
                    "rule_id": "review.term_pair",
                    "verdict": "verified_constraint",
                    "source_span": {"start": s0, "end": s0 + 1, "text": "椿"},
                    "target_span": {"start": t0, "end": t0 + 8, "text": "Camellya"},
                    "candidates": [c_cam],
                    "candidates_truncated": False,
                })
        if "声骸" in s_core:
            s0 = s_core.index("声骸")
            items.append({
                "id": f"{s0}:{s0 + 2}:声骸",
                "rule_id": "review.term_pair",
                "verdict": "not_evaluated",
                "reason": "ordinary_word",
                "source_span": {"start": s0, "end": s0 + 2, "text": "声骸"},
                "target_span": None,
                "candidates": [],
                "candidates_truncated": False,
            })
        return items

    async def handler(request):
        body = json.loads(request.content)
        return httpx.Response(200, json=_segment_report(body["source"], body["target"], seg_findings(body["source"], body["target"])))

    return _long_term_workbench(
        qapp,
        "\n\n".join([p0_s, p1_s, p2_s, p3_s]),
        "\n\n".join([p0_t, p1_t, p2_t, p3_t]),
        handler,
    )


def test_term_filter_switching_uses_proxy_without_model_reset_or_set_row_hidden(
    qapp, monkeypatch: pytest.MonkeyPatch
) -> None:
    client, view = _make_d2_multi_status_scenario(qapp)
    try:
        # One occurrence per row. Status filters include every member of the group.
        assert view.terms_page.findings.source_model.rowCount() == 5
        assert len(view._terms.groups) == 4
        for rank, group in enumerate(view._terms.groups):
            rows = [view.terms_page.findings.source_model.row_at(p["finding_index"]) for p in group["occurrences"]]
            assert all(row.group == rank and "all" in row.filter_keys for row in rows)
            assert len({row.filter_keys for row in rows}) == 1

        resets: list[str] = []
        view.terms_page.findings.source_model.modelReset.connect(lambda: resets.append("findings.src"))
        view.terms_page.findings.proxy_model.modelReset.connect(lambda: resets.append("findings.proxy"))

        def forbid_set_rows(*_a, **_kw):
            raise AssertionError("filter switch must not call set_rows()")

        def forbid_set_row_hidden(*_a, **_kw):
            raise AssertionError("filter switch must not call setRowHidden()")

        monkeypatch.setattr(view.terms_page.findings, "set_rows", forbid_set_rows)
        monkeypatch.setattr(view.terms_page.findings, "setRowHidden", forbid_set_row_hidden)

        # Results arrive in batches. Later occurrences never jump ahead of
        # earlier ones in the same group, even before the first filter change.
        rows = [view.terms_page.findings.source_row_for_proxy(i) for i in range(view.terms_page.findings.count())]
        assert rows == sorted(rows, key=lambda i: (view.terms_page.findings.source_model.row_at(i).group, i))

        # Cycle across all filter keys in grouped mode and order mode with zero modelReset.
        for mode in ("grouped", "order"):
            view.terms_page.term_view_combo.setCurrentIndex(view.terms_page.term_view_combo.findData(mode))
            qapp.processEvents()
            for key in ("all", "confirmed", "inconsistent", "pending", "not_evaluated", "unhandled"):
                view.terms_page.term_filter_combo.setCurrentIndex(view.terms_page.term_filter_combo.findData(key))
                qapp.processEvents()
                assert resets == [], f"unexpected reset under mode={mode}, filter={key}: {resets}"
                assert view.terms_page.findings.count() > 0
                visible = [view.terms_page.findings.source_row_for_proxy(i) for i in range(view.terms_page.findings.count())]
                if mode == "grouped":
                    assert visible == sorted(visible, key=lambda i: (view.terms_page.findings.source_model.row_at(i).group, i))
                else:
                    assert visible == sorted(visible)

        # When current finding is filtered out, existing rule selects the first matching item.
        view.terms_page.term_view_combo.setCurrentIndex(view.terms_page.term_view_combo.findData("order"))
        view.terms_page.term_filter_combo.setCurrentIndex(view.terms_page.term_filter_combo.findData("all"))
        qapp.processEvents()
        # Finding 0 is 今汐 (confirmed); switching to unhandled hides it and must select first unhandled (finding 1: 红椿蕊).
        assert view.select_finding_index(0)
        assert view.terms_page.finding_title.text() == "今汐"
        view.terms_page.term_filter_combo.setCurrentIndex(view.terms_page.term_filter_combo.findData("unhandled"))
        qapp.processEvents()
        assert view.current_finding_index() == 1
        assert view.terms_page.finding_title.text() == "红椿蕊"
        assert resets == []

        # Under a non-all filter ("inconsistent"), decision targets the selected finding (segment 2's 椿, not segment 0).
        view.terms_page.term_filter_combo.setCurrentIndex(view.terms_page.term_filter_combo.findData("inconsistent"))
        qapp.processEvents()
        assert view.terms_page.findings.count() == 2  # both occurrences of 椿
        assert view.current_finding_index() == 2
        assert view.terms_page.finding_title.text() == "椿"
        assert resets == []
        view.terms_page.choice_combo.setCurrentIndex(0)
        view.terms_page.choice_button.click()
        qapp.processEvents()
        assert len(view._payload["segments"][0]["choices"]) == 0
        assert len(view._payload["segments"][1]["choices"]) == 0
        assert len(view._payload["segments"][2]["choices"]) == 1
        assert resets == []
    finally:
        view.close()
        asyncio.run(client.aclose())


def test_single_decision_updates_all_affected_rows_in_same_term_group_incrementally(qapp) -> None:
    from wuwaterm_client import strings

    client, view = _make_d2_multi_status_scenario(qapp)
    try:
        view.terms_page.term_filter_combo.setCurrentIndex(view.terms_page.term_filter_combo.findData("all"))
        qapp.processEvents()

        def cam_rows():
            group = next(g for g in view._terms.groups if g["surface"] == "椿")
            return [view.terms_page.findings.source_model.row_at(p["finding_index"]) for p in group["occurrences"]]

        rows = cam_rows()
        assert len(rows) == 2 and all("inconsistent" in row.filter_keys for row in rows)
        resets = []
        view.terms_page.findings.source_model.modelReset.connect(lambda: resets.append(1))
        assert view.select_finding_index(2)
        view.terms_page.choice_combo.setCurrentIndex(0)
        view.terms_page.choice_button.click()
        qapp.processEvents()
        assert resets == []
        chosen, other = cam_rows()
        assert strings.MANUSCRIPT_FINDING_CHOSEN in chosen.text
        assert strings.MANUSCRIPT_FINDING_CHOSEN not in other.text
        assert chosen.filter_keys == other.filter_keys
        assert view.terms_page.replacement_area.isVisible()
        view.terms_page.replace_button.click()
        qapp.processEvents()
        view._refresh_derived()
        qapp.processEvents()
        sibling, = cam_rows()
        assert sibling.row_id == other.row_id
        assert "inconsistent" not in sibling.filter_keys and "pending" in sibling.filter_keys
        assert view.terms_page.findings.select_row_id(sibling.row_id)
        assert "#3" in view.terms_page.terms_note.text()
        view._undo_replace()
        qapp.processEvents()
        view._refresh_derived()
        qapp.processEvents()
        restored = cam_rows()
        assert len(restored) == 2 and all("inconsistent" in row.filter_keys for row in restored)
    finally:
        view.close()
        asyncio.run(client.aclose())


def test_group_summary_updates_without_moving_or_resizing_occurrences(qapp) -> None:
    client, view = _make_d2_multi_status_scenario(qapp)
    try:
        view.resize(1280, 760)
        view.show()
        view.terms_page.term_filter_combo.setCurrentIndex(view.terms_page.term_filter_combo.findData("all"))
        assert view.select_finding_index(2)
        qapp.processEvents()
        listing = view.terms_page.findings
        selected = listing.current_row_id()
        height = listing.visualRect(listing.currentIndex()).height()
        resets, changes = [], []
        listing.source_model.modelReset.connect(lambda: resets.append(1))
        listing.source_model.dataChanged.connect(lambda *args: changes.append(1))
        view._term_basis = None
        view._show_segment_term_report()
        qapp.processEvents()
        assert not resets and changes
        assert listing.current_row_id() == selected and listing.visualRect(listing.currentIndex()).height() == height
        assert view.terms_page.terms_note.isVisible() and "已保存" in view.terms_page.terms_note.text()
        assert listing.viewport().height() >= 2 * height > 0
    finally:
        view.close()
        asyncio.run(client.aclose())


def test_order_mode_filter_switch_from_top_keeps_selected_finding_in_viewport(qapp) -> None:
    from wuwaterm_client import strings

    view = ManuscriptView(ApiClient(None))
    try:
        view.resize(1280, 520)
        view.show()
        parts_s = [f"条目{i}内容" for i in range(9)]
        parts_t = [f"Entry{i} text" for i in range(9)]
        source = "，".join(parts_s)
        target = ", ".join(parts_t)
        payload = empty_workfile()
        payload.update(source=source, target=target, direction="en")
        view._replace_document(payload)

        findings = []
        for i in range(9):
            s_tok = f"条目{i}"
            t_tok = f"Entry{i}"
            s_pos = source.index(s_tok)
            t_pos = target.index(t_tok)
            findings.append({
                "id": f"{s_pos}:{s_pos + len(s_tok)}:{s_tok}",
                "rule_id": "review.term_pair",
                "verdict": "verified_constraint" if i < 6 else "confirmed_conflict",
                "source_span": {"start": s_pos, "end": s_pos + len(s_tok), "text": s_tok},
                "target_span": {"start": t_pos, "end": t_pos + len(t_tok), "text": t_tok},
                "candidates": [{
                    "candidate_id": f"{i + 1:064x}",
                    "zh": s_tok,
                    "en": t_tok,
                    "category": "item",
                    "sources": [],
                }],
                "candidates_truncated": False,
            })
        digest = hashlib.sha256(b"order-top-anchor").hexdigest()
        view._controller.host.show_term_report({
            "request_id": "order-top-anchor",
            "source_revision": digest,
            "target_revision": digest,
            "rule_version": "review-v2",
            "matcher_revision": "a" * 64,
            "dictionary": {"schema_version": "1", "source_commit": "b" * 40, "term_count": 9, "revision": "c" * 64},
            "coverage": {"evaluated": 9, "not_evaluated": 0, "rules": ["review.term_pair"]},
            "findings": findings,
            "truncated": False,
        })
        view.terms_page.findings.setFixedHeight(190)
        qapp.processEvents()

        assert view._effective_term_view() == "order"
        assert view.terms_page.term_filter_combo.currentData() == "unhandled"
        assert view.terms_page.findings.count() == 3
        view.terms_page.findings.setCurrentRow(-1)
        assert view.terms_page.finding_title.text() == strings.MANUSCRIPT_FINDING_PROMPT
        view.terms_page.findings.setCurrentRow(0)
        assert view.terms_page.findings.verticalScrollBar().value() == 0
        assert view.current_finding_index() == 6

        resets: list[int] = []
        view.terms_page.findings.source_model.modelReset.connect(lambda: resets.append(1))
        view.terms_page.findings.proxy_model.modelReset.connect(lambda: resets.append(1))

        view.terms_page.term_filter_combo.setCurrentIndex(view.terms_page.term_filter_combo.findData("all"))
        qapp.processEvents()

        assert resets == []
        assert view.terms_page.findings.count() == 9
        assert view.current_finding_index() == 6
        assert view.terms_page.findings.currentRow() == 6
        rect = view.terms_page.findings.visualRect(view.terms_page.findings.proxy_model.index(6, 0))
        vp = view.terms_page.findings.viewport().rect()
        assert rect.isValid()
        assert rect.top() >= 0 and rect.bottom() <= vp.bottom()
    finally:
        view.close()


# ---- v6: paragraph protection through edits, undo and save ------------------

def _protection(index: int, text: str, *, origin: str = "manual", source_hash=None, direction=None) -> dict:
    return {"target_index": index, "target_hash": hashlib.sha256(text.encode()).hexdigest(),
            "origin": origin, "source_hash": source_hash, "direction": direction}


def _open_seeded(view: ManuscriptView, tmp_path: Path, source: str, target: str, units: list[dict]) -> None:
    """Open a v8 workfile carrying seeded machine ownership through the real ``open_path`` entry."""
    from wuwaterm_client.document.ownership import Document
    from wuwaterm_client.document.state import encode
    from wuwaterm_client.manuscript import serialize_workfile

    path = tmp_path / "seeded.v8.json"
    payload = {
        **empty_workfile(),
        "source": source,
        "target": target,
        "direction": "en",
        "translation_state": encode(Document.seed(source, target, units), draft=False),
    }
    path.write_text(serialize_workfile(payload), encoding="utf-8")
    assert view.open_path(path)


def test_target_edit_remaps_protection_and_undo_redo_carry_it(qapp) -> None:

    view = ManuscriptView(ApiClient(None))
    entry = _protection(1, "P1", origin="confirmed", source_hash="a" * 64, direction="en-zh")
    install(view, "S0\n\nS1\n\nS2", "P0\n\nP1\n\nP2", paragraph_protection=[entry])
    assert {r["target_index"] for r in view._controller.edits.ownership.protection()} == {1}

    inserted = "New\n\n"
    view._apply_edit({"target": inserted + "P0\n\nP1\n\nP2"},
                     edits=[("target", 0, 0, len(inserted))])
    assert {r["target_index"] for r in view._controller.edits.ownership.protection()} == {0, 2}
    moved = view._controller.edits.ownership.protection()
    assert [(item["target_index"], item["origin"]) for item in moved] == [(0, "manual"), (2, "confirmed")]
    assert next(item for item in moved if item["origin"] == "confirmed")["source_hash"] == "a" * 64

    view._undo_replace()
    assert {r["target_index"] for r in view._controller.edits.ownership.protection()} == {1}
    assert view._controller.edits.ownership.protection() == [entry]
    view._redo_edit()
    assert {r["target_index"] for r in view._controller.edits.ownership.protection()} == {0, 2}


def test_deleting_a_paragraph_above_moves_protection_back(qapp) -> None:

    view = ManuscriptView(ApiClient(None))
    entry = _protection(1, "P1")
    install(view, "S0\n\nS1", "P0\n\nP1", paragraph_protection=[entry])
    assert {r["target_index"] for r in view._controller.edits.ownership.protection()} == {1}
    view._apply_edit({"target": "P1"},
                     edits=[("target", 0, len("P0\n\n"), 0)])
    assert {r["target_index"] for r in view._controller.edits.ownership.protection()} == {0}
    saved = view._controller.edits.ownership.protection()
    assert saved[0]["target_index"] == 0 and saved[0]["target_hash"] == entry["target_hash"]
    view._undo_replace()
    assert {r["target_index"] for r in view._controller.edits.ownership.protection()} == {1}


def test_a_failed_save_keeps_the_open_protection(qapp, tmp_path: Path, monkeypatch) -> None:
    from wuwaterm_client.manuscript import WorkfileError

    view = ManuscriptView(ApiClient(None))
    stale = _protection(0, "old", origin="confirmed", source_hash="c" * 64, direction="en-zh")
    install(view, "S0", "old", paragraph_protection=[stale])
    # A failed save must keep the live edit, never restore a stale file anchor.
    view.target_edit.selectAll()
    view.target_edit.insertPlainText("P0")
    assert view._controller.edits.ownership.protection() == [_protection(0, "P0")]
    view._path = tmp_path / "draft.json"

    def refuse(*_args, **_kwargs):
        raise WorkfileError("workfile_too_large", "too large")

    monkeypatch.setattr("wuwaterm_client.services.workspace_io.save_workfile", refuse)
    assert not view.save_document()
    assert view._controller.edits.ownership.protection() == [_protection(0, "P0")]
    assert not (tmp_path / "draft.json").exists()


def test_a_successful_save_anchors_protection_and_updates_memory(qapp, tmp_path: Path) -> None:
    view = ManuscriptView(ApiClient(None))
    install(view, "S0", "P0", paragraph_protection=[
        _protection(0, "old", origin="confirmed", source_hash="c" * 64, direction="en-zh")])
    view._path = tmp_path / "draft.json"
    assert view.save_document()
    written = load_workfile(view._path)
    assert written["paragraph_protection"][0]["target_hash"] == hashlib.sha256(b"P0").hexdigest()
    assert written["paragraph_protection"][0]["origin"] == "manual"
    assert written["paragraph_protection"][0]["source_hash"] is None
    assert view._controller.edits.ownership.protection() == written["paragraph_protection"]


def test_consistency_only_sees_linked_occurrences_and_their_protection(qapp) -> None:
    view = ManuscriptView(ApiClient(None))
    install(view, "S0\n\nS1", "T0\n\nT1", paragraph_protection=[_protection(1, "T1")])
    edits = view._controller.edits
    from wuwaterm_client import consistency_lqa as clqa

    def scan():
        return clqa.scan_consistency_lqa(view._controller.consistency_snapshot())

    assert scan().scanned_segments == 0
    assert edits.record_alignment(edits.ownership, "align", (4, 6), (4, 6)) is not None
    paired = scan()
    assert paired.scanned_segments == 1
    _, (s, e), (t, u), protected = paired.snapshot.review[0]
    assert (edits.ownership.source[s:e], edits.ownership.target[t:u], protected) == ("S1", "T1", True)
    view._undo_replace()
    assert scan().scanned_segments == 0


def test_a_whole_single_paragraph_replacement_keeps_protection_as_manual(qapp) -> None:
    """Selecting all of one paragraph and rewriting it is a human edit: it
    downgrades the entry, it does not clear protection."""

    view = ManuscriptView(ApiClient(None))
    original = _protection(0, "Jinhsi", origin="confirmed", source_hash="c" * 64, direction="en-zh")
    install(view, "S0", "Jinhsi", paragraph_protection=[original])
    assert {r["target_index"] for r in view._controller.edits.ownership.protection()} == {0}
    view._apply_edit({"target": "Rover"},
                     edits=[("target", 0, len("Jinhsi"), len("Rover"))])
    assert {r["target_index"] for r in view._controller.edits.ownership.protection()} == {0}
    assert view._controller.edits.ownership.protection() == [
        _protection(0, "Rover")
    ]
    view._undo_replace()
    assert view._controller.edits.ownership.protection() == [original]


def test_only_an_explicit_whole_document_retranslation_clears_protection(qapp) -> None:
    from wuwaterm_client.document.ownership import Document

    view = ManuscriptView(ApiClient(None))
    install(view, "S0", "P0\n\nP1", paragraph_protection=[_protection(0, "P0")])
    assert {r["target_index"] for r in view._controller.edits.ownership.protection()} == {0}
    landing = Document.seed(
        "S0", "Whole new text", [dict(start=0, end=2, left=0, right=len("Whole new text"), drafted=True)]
    )
    view._apply_edit({"target": "Whole new text"}, landing=landing)
    assert {r["target_index"] for r in view._controller.edits.ownership.protection()} == set()
    assert view._controller.edits.ownership.protection() == []
    view._undo_replace()
    assert {r["target_index"] for r in view._controller.edits.ownership.protection()} == {0}


def test_a_manual_batch_change_protects_edited_units_and_keeps_an_untouched_confirmation(qapp) -> None:
    view = ManuscriptView(ApiClient(None))
    source = "S0\n\nS1\n\nS2"
    before = "Yanyang: A\n\nConfirmed: B\n\nYanyang: C"
    after = "Yangyang: A\n\nConfirmed: B\n\nYangyang: C"
    entry = _protection(1, "Confirmed: B", origin="confirmed", source_hash="a" * 64, direction="en-zh")
    install(view, source, before, paragraph_protection=[entry])
    assert {r["target_index"] for r in view._controller.edits.ownership.protection()} == {1}
    first = len(before) - len("Yanyang: C")
    edits = [("target", first, len(before), len("Yangyang: C")),
             ("target", 0, len("Yanyang: A"), len("Yangyang: A"))]
    editor = view.target_edit
    cursor = editor.textCursor()
    cursor.setPosition(before.index("Confirmed") + 9)
    cursor.setPosition(before.index("Confirmed"), QTextCursor.MoveMode.KeepAnchor)
    editor.setTextCursor(cursor)
    view._apply_edit({"target": after}, edits=edits)
    assert editor.selected_raw_text() == "Confirmed" and editor.raw_cursor_offset() == after.index("Confirmed")
    approved = view._controller.edits.ownership.protection()
    assert approved == [_protection(0, "Yangyang: A"), entry, _protection(2, "Yangyang: C")]
    view._undo_replace()
    assert view._controller.edits.ownership.protection() == [entry]
    assert editor.selected_raw_text() == "Confirmed" and editor.raw_cursor_offset() == before.index("Confirmed")
    view._redo_edit()
    assert editor.selected_raw_text() == "Confirmed" and editor.raw_cursor_offset() == after.index("Confirmed")


def test_splitting_a_hand_edited_paragraph_with_enter_keeps_both_halves_protected_against_unify(
    qapp, tmp_path: Path
) -> None:
    """Edit paragraph 2 -> Enter -> Enter (split into two paragraphs): both
    halves stay protected from consistency unification, and survive save/reopen."""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from wuwaterm_client import consistency_lqa as clqa

    view = ManuscriptView(ApiClient(None))
    try:
        src = "秧秧：第一句。\n\n秧秧：看这里，快走。\n\n秧秧：第三句。"
        tgt = "Yangyang: First.\n\nYanyang: look here, hurry.\n\nYanyang: Third."
        _open_seeded(view, tmp_path, src, tgt, [
            dict(start=0, end=7, left=0, right=16, drafted=True),
            dict(start=9, end=18, left=18, right=44, drafted=True),
            dict(start=20, end=27, left=46, right=61, drafted=True),
        ])
        view.show()
        qapp.processEvents()

        # Step 1: edit a word in paragraph 2 (0-based index 1) via the real editor widget.
        pos = view.target_edit.raw_text().index("here")
        view.target_edit.set_raw_cursor_offset(pos)
        QTest.keyClicks(view.target_edit, "over ")
        qapp.processEvents()
        assert {r["target_index"] for r in view._controller.edits.ownership.protection()} == {1}

        # Step 2: press Enter twice in the middle of paragraph 2 to split it into two paragraphs.
        split_pos = view.target_edit.raw_text().index("hurry.")
        view.target_edit.set_raw_cursor_offset(split_pos)
        QTest.keyClick(view.target_edit, Qt.Key.Key_Return)
        qapp.processEvents()
        assert {r["target_index"] for r in view._controller.edits.ownership.protection()} == {1}
        QTest.keyClick(view.target_edit, Qt.Key.Key_Return)
        qapp.processEvents()
        assert {r["target_index"] for r in view._controller.edits.ownership.protection()} == {1, 2}

        # Split source paragraph 2 as well so paragraphs align 4-to-4 for consistency unification.
        s_split = view.source_edit.raw_text().index("快走。")
        view.source_edit.set_raw_cursor_offset(s_split)
        QTest.keyClick(view.source_edit, Qt.Key.Key_Return)
        QTest.keyClick(view.source_edit, Qt.Key.Key_Return)
        qapp.processEvents()
        assert {r["target_index"] for r in view._controller.edits.ownership.protection()} == {1, 2}

        # Step 3: run '统一译名' (consistency unification); only unprotected paragraph 3 changes.
        req = clqa.ConsistencyPropagationRequest(
            kind="source_rendering_inconsistency", source="秧秧", chosen_target="Yangyang",
        )
        view._open_consistency_preview(req, "秧秧", "Yangyang")
        qapp.processEvents()
        preview = view.consistency_card.active_preview
        assert preview is not None
        assert [item.segment_index for item in preview.patches] == [3]
        assert any(s.segment_index == 1 and s.reason == "protected" for s in preview.skipped_segments)
        view.consistency_card.preview_apply_button.click()
        qapp.processEvents()
        assert "Yanyang: look over here," in view.target_edit.raw_text()
        assert "Yangyang: Third." in view.target_edit.raw_text()

        # Save and reopen: protection on both split halves survives round-trip.
        saved_path = tmp_path / "split.wuwaterm.json"
        view._path = saved_path
        assert view.save_document()
        reopened = ManuscriptView(ApiClient(None))
        try:
            assert reopened.open_path(saved_path)
            assert {1, 2}.issubset({r["target_index"] for r in reopened._controller.edits.ownership.protection()})
        finally:
            reopened.cancel_background_work(clear_recovery_draft=True)
            reopened.close()
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


def test_v8_reopen_and_recovery_keep_confirmed_protection_and_resave(qapp, tmp_path: Path) -> None:
    """Reopening a v8 workfile or restoring a recovery draft with confirmed
    paragraph_protection keeps that paragraph protected and confirmed on resave."""
    from wuwaterm_client.document.ownership import Document
    from wuwaterm_client.document.state import encode
    from wuwaterm_client.manuscript import serialize_workfile
    from wuwaterm_client.recovery import RecoveryState

    src = "秧秧：第一句。\n\n秧秧：第二句。\n\n秧秧：第三句。"
    tgt = "Yangyang: First.\n\nYanyang: Second.\n\nYanyang: Third."
    doc = Document.seed(src, tgt, [
        dict(start=0, end=7, left=0, right=16, drafted=True),
        dict(start=9, end=16, left=18, right=34, drafted=True),
        dict(start=18, end=25, left=36, right=51, drafted=True),
    ])
    doc = doc.change("approve", ids=[doc.query("memory")[1]["id"]], direction="zh-en")
    entry = _protection(1, "Yanyang: Second.", origin="confirmed",
                        source_hash=hashlib.sha256("秧秧：第二句。".encode()).hexdigest(), direction="zh-en")
    payload = {
        **empty_workfile(),
        "source": src,
        "target": tgt,
        "direction": "en",
        "paragraph_protection": [entry],
        "translation_state": encode(doc, draft=False),
    }
    path = tmp_path / "confirmed.v8.json"
    path.write_text(serialize_workfile(payload), encoding="utf-8")

    view = ManuscriptView(ApiClient(None))
    try:
        assert view.open_path(path)
        assert {r["target_index"] for r in view._controller.edits.ownership.protection()} == {1}
        resaved = tmp_path / "resaved.v8.json"
        view._path = resaved
        assert view.save_document()
        assert load_workfile(resaved)["paragraph_protection"] == []
        assert view.open_path(resaved)
        assert view._controller.edits.ownership.protection() == [entry]

        # Recovery draft with translation_state + paragraph_protection keeps protection too,
        # and an unsaved hand-edit written by _save_recovery_snapshot survives restore.
        draft_payload = {k: v for k, v in payload.items() if k != "translation_state"}
        recovered = ManuscriptView(ApiClient(None))
        try:
            recovered._restore_recovery_draft(RecoveryState(
                status="valid", payload=draft_payload, source_path=None,
                translation_state=payload["translation_state"],
            ))
            assert {r["target_index"] for r in recovered._controller.edits.ownership.protection()} == {1}

            pos = recovered.target_edit.raw_text().index("Third")
            recovered.target_edit.set_raw_cursor_offset(pos)
            recovered.target_edit.textCursor().insertText("HAND ")
            assert {r["target_index"] for r in recovered._controller.edits.ownership.protection()} == {1, 2}
            draft_path = tmp_path / "crash-draft.json"
            recovered._recovery_path = draft_path
            assert recovered._save_recovery_snapshot()
            assert recovered._drafts.wait()
            from wuwaterm_client.recovery import load_recovery
            loaded_draft = load_recovery(draft_path)
            recovered2 = ManuscriptView(ApiClient(None))
            try:
                recovered2._restore_recovery_draft(loaded_draft)
                assert {r["target_index"] for r in recovered2._controller.edits.ownership.protection()} == {1, 2}
            finally:
                recovered2.cancel_background_work(clear_recovery_draft=True)
                recovered2.close()
        finally:
            recovered.cancel_background_work(clear_recovery_draft=True)
            recovered.close()
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


def test_unify_find_replace_and_direction_toggle_preserve_protection_semantics(qapp, tmp_path: Path) -> None:
    """Automatic rewrites (consistency unify, find-bar replace on target) keep
    machine paragraphs unprotected and hand paragraphs protected; toggling
    direction keeps hand-edit protection intact."""
    from wuwaterm_client import consistency_lqa as clqa

    view = ManuscriptView(ApiClient(None))
    try:
        src = "秧秧：第一句。\n\n秧秧：第二句。\n\n秧秧：第三句。"
        tgt = "Yangyang: First.\n\nYanyang: Second.\n\nYanyang: Third."
        _open_seeded(view, tmp_path, src, tgt, [
            dict(start=0, end=7, left=0, right=16, drafted=True),
            dict(start=9, end=16, left=18, right=34, drafted=True),
            dict(start=18, end=25, left=36, right=51, drafted=True),
        ])

        # Applying the user-selected rendering is a manual correction.
        req = clqa.ConsistencyPropagationRequest(
            kind="source_rendering_inconsistency", source="秧秧", chosen_target="Yangyang",
        )
        view._open_consistency_preview(req, "秧秧", "Yangyang")
        assert view.consistency_card.active_preview is not None
        view._apply_active_consistency_preview(
            tuple(item.segment_index for item in view.consistency_card.active_preview.patches)
        )
        assert {r["target_index"] for r in view._controller.edits.ownership.protection()} == {1, 2}

        # Hand-editing paragraph 2 after unification protects paragraph 2.
        pos = view.target_edit.raw_text().index("Second")
        view.target_edit.set_raw_cursor_offset(pos)
        view.target_edit.textCursor().insertText("HAND ")
        assert {r["target_index"] for r in view._controller.edits.ownership.protection()} == {1, 2}

        # A later find-bar replacement keeps both corrections protected.
        view.find_bar.find_side_combo.setCurrentIndex(view.find_bar.find_side_combo.findData("target"))
        view.find_bar.find_query_edit.setText("Third")
        view.find_bar.find_replace_edit.setText("3rd")
        view.find_bar.refresh_matches()
        view.find_bar.replace_current()
        assert {r["target_index"] for r in view._controller.edits.ownership.protection()} == {1, 2}

        view.find_bar.find_query_edit.setText("HAND")
        view.find_bar.find_replace_edit.setText("EDITED")
        view.find_bar.refresh_matches()
        view.find_bar.replace_current()
        assert {r["target_index"] for r in view._controller.edits.ownership.protection()} == {1, 2}

        # Switching direction away and back keeps hand-edit protection intact.
        idx = view.direction_combo.currentIndex()
        view.direction_combo.setCurrentIndex(1 - idx)
        assert {r["target_index"] for r in view._controller.edits.ownership.protection()} == {1, 2}
        view.direction_combo.setCurrentIndex(idx)
        assert {r["target_index"] for r in view._controller.edits.ownership.protection()} == {1, 2}
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


@pytest.mark.parametrize("channel", ["paste", "lf", "crlf"])
@pytest.mark.parametrize("replacement", ["乙\n\n甲\n\n丙", "新\n\n甲\n\n丙"])
def test_whole_target_import_needs_pairing_even_with_unchanged_counts(qapp, tmp_path, channel, replacement):
    from wuwaterm_client.document.ownership import plan, translations_of

    view = ManuscriptView(ApiClient(None))
    spans = [(0, 1), (3, 4), (6, 7)]
    try:
        _open_seeded(view, tmp_path, "A\n\nB\n\nC", "甲\n\n乙\n\n丙", [
            dict(start=a, end=b, left=a, right=b, drafted=True) for a, b in spans
        ])
        if channel == "paste":
            QApplication.clipboard().setText(replacement)
            assert view.paste_as("target")
        else:
            path = tmp_path / "translated.txt"
            if channel == "crlf":
                replacement = replacement.replace("\n", "\r\n")
            path.write_bytes(replacement.encode())
            assert view.import_files([str(path)], "target")
        edits = view._controller.edits
        assert translations_of(edits.ownership, spans) == [None] * 3
        assert plan(edits.ownership).unresolved and not plan(edits.ownership).pending
        view._undo_replace()
        assert translations_of(edits.ownership, spans) == spans
        view._redo_edit()
        assert translations_of(edits.ownership, spans) == [None] * 3
        assert edits.record_alignment(edits.ownership, "confirm")
        assert translations_of(edits.ownership, spans) == (
            [(0, 1), (5, 6), (10, 11)] if channel == "crlf" else spans)
    finally:
        view.cancel_background_work(clear_recovery_draft=True)


def test_equal_target_lines_do_not_share_a_confirmation_on_replacement(qapp, tmp_path):
    approved = _protection(1, "同", origin="confirmed", source_hash="c" * 64, direction="en-zh")
    view = ManuscriptView(ApiClient(None))
    try:
        install(view, "A\n\nB\n\nC", "同\n\n同\n\n丙", paragraph_protection=[approved])
        path = tmp_path / "target.txt"
        path.write_text("同\n\n同\n\n新", encoding="utf-8")
        assert view.import_files([str(path)], "target")
        assert {r["target_index"] for r in view._controller.edits.ownership.protection()} == {0, 1, 2}
        QApplication.clipboard().setText("同\n\n同\n\n改")
        assert view.paste_as("target")
        assert {r["target_index"] for r in view._controller.edits.ownership.protection()} == {0, 1, 2}
    finally:
        view.cancel_background_work(clear_recovery_draft=True)


def test_whole_target_paste_and_import_carry_line_protection(qapp, tmp_path: Path) -> None:
    """An imported side is protected but never inherits confirmations by position."""

    src = "秧秧：第一句。\n\n秧秧：第二句。\n\n秧秧：第三句。"
    tgt = "Yangyang: First.\n\nYanyang: Second.\n\nYanyang: Third."
    view = ManuscriptView(ApiClient(None))
    try:
        _open_seeded(view, tmp_path, src, tgt, [
            dict(start=0, end=9, left=0, right=18, drafted=True),
            dict(start=9, end=18, left=18, right=36, drafted=True),
            dict(start=18, end=25, left=36, right=51, drafted=True),
        ])
        QApplication.clipboard().setText("Yangyang: First.\n\nYanyang: Second EDITED.\n\nYanyang: Third.")
        assert view.paste_as("target")
        assert {r["target_index"] for r in view._controller.edits.ownership.protection()} == {0, 1, 2}

        confirmed = _protection(1, "P1", origin="confirmed", source_hash="c" * 64, direction="en-zh")
        install(view, "S0\n\nS1\n\nS2", "P0\n\nP1\n\nP2", paragraph_protection=[confirmed])
        QApplication.clipboard().setText("P0\n\nP1\n\nP2 pasted")
        assert view.paste_as("target")
        assert {r["target_index"] for r in view._controller.edits.ownership.protection()} == {0, 1, 2}
        assert [e["origin"] for e in view._controller.edits.ownership.protection()] == [
            "manual", "manual", "manual"
        ]
        txt_path = tmp_path / "target.txt"
        txt_path.write_text("P0\n\nP1\n\nP2 imported", encoding="utf-8")
        assert view.import_files([str(txt_path)], "target")
        assert {r["target_index"] for r in view._controller.edits.ownership.protection()} == {0, 1, 2}
        assert all(e["origin"] == "manual" for e in view._controller.edits.ownership.protection())
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


def test_retranslate_prompts_only_when_target_range_overlaps_protected_paragraphs(qapp, tmp_path: Path) -> None:
    """Whole-doc and range retranslation check ownership over the target range
    being overwritten: cancel preserves unsaved hand edits, unrelated ranges do
    not prompt."""
    view = ManuscriptView(ApiClient(None))
    try:
        src = "甲。\n\n乙。\n\n丙。"
        tgt = "A.\n\nB.\n\nC."
        _open_seeded(view, tmp_path, src, tgt, [
            dict(start=0, end=2, left=0, right=2, drafted=True),
            dict(start=4, end=6, left=4, right=6, drafted=True),
            dict(start=8, end=10, left=8, right=10, drafted=True),
        ])
        # Hand-edit paragraph 2 without saving.
        pos = view.target_edit.raw_text().index("B.")
        view.target_edit.set_raw_cursor_offset(pos)
        view.target_edit.textCursor().insertText("HAND ")
        assert {r["target_index"] for r in view._controller.edits.ownership.protection()} == {1}

        prompts: list[int] = []
        launched: list[tuple] = []
        view._confirm_retranslate_protected = lambda n: (prompts.append(n), False)[1]
        view._controller.translator._launch = lambda run: launched.append(run)

        # Whole-document retranslation overlaps paragraph 2 -> prompts and cancels.
        view._controller.translator.translate_range(0, len(src), whole=True)
        assert prompts == [1] and not launched
        assert "HAND B." in view._payload["target"]

        # Unrelated range (paragraph 3) does not prompt and launches immediately.
        prompts.clear()
        view._controller.translator.translate_range(8, 10)
        assert prompts == [] and len(launched) == 1

        # Confirming the prompt allows whole-document retranslation to proceed.
        launched.clear()
        view._confirm_retranslate_protected = lambda n: (prompts.append(n), True)[1]
        view._controller.translator.translate_range(0, len(src), whole=True)
        assert prompts == [1] and len(launched) == 1
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


def test_goto_official_term_finding_maps_filtered_proxy_rows_and_expands_hidden(qapp) -> None:
    """Jumping to an official term finding under the default 'unhandled' filter
    maps business finding indices through the filter proxy, expands the filter
    to 'all' for hidden confirmed findings, and refreshes the offered
    replacement when a quiet re-check advances selection to another finding."""
    client, view = _make_d2_multi_status_scenario(qapp)
    try:
        # Findings in source order: 0=今汐 (confirmed, hidden under unhandled),
        # 1=红椿蕊 (needs_review), 2=椿 (confirmed_conflict), 3=椿 (verified), 4=声骸 (not_evaluated).
        assert view.terms_page.term_filter_combo.currentData() == "unhandled"
        assert view.terms_page.findings.count() == 4
        assert not view.is_finding_visible(0)

        # Visible findings under 'unhandled' must select the exact business finding, not offset by hidden row 0.
        for term, expected_idx, expected_replacement in (
            ("红椿蕊", 1, "Red Camellia"),
            ("椿", 2, "Camellya"),
            ("声骸", 4, ""),
        ):
            view._goto_official_term_finding(term)
            qapp.processEvents()
            assert view.terms_page.term_filter_combo.currentData() == "unhandled"
            assert view.current_finding_index() == expected_idx
            assert view.terms_page.finding_title.text() == term
            assert view.terms_page.replacement_edit.text() == expected_replacement
            assert view.terms_page.findings.current_row_id() == view._terms.places[expected_idx]["row_id"]

        # Hidden confirmed finding ('今汐', index 0) must expand the filter to 'all' instead of landing on '红椿蕊'.
        view._goto_official_term_finding("今汐")
        qapp.processEvents()
        assert view.terms_page.term_filter_combo.currentData() == "all"
        assert view.current_finding_index() == 0
        assert view.terms_page.finding_title.text() == "今汐"
        assert view.terms_page.replacement_edit.text() == "Jinhsi"
        assert view.source_edit.selected_raw_text() == "今汐"
        assert view.target_edit.selected_raw_text() == "Jinhsi"
        assert view.terms_page.findings.current_row_id() == view._terms.places[0]["row_id"]

        # Replacing the first unhandled finding and re-checking quietly advances
        # selection to the next finding ('椿'); both direct Replace and F7 -> Replace
        # must write '椿's own candidate ('Camellya'), never the previous 'Red Camellia'.
        async def recheck(target_view: ManuscriptView) -> None:
            target_view._start_review()
            for _ in range(400):
                tasks = [t for t in (target_view._controller.reviews.task, target_view._controller.reviews.semantic_task) if t is not None and not t.done()]
                if not tasks:
                    await asyncio.sleep(0)
                    break
                await asyncio.wait(tasks)
            target_view._refresh_derived()
            qapp.processEvents()

        for press_f7 in (False, True):
            c2, v2 = _make_d2_multi_status_scenario(qapp)
            try:
                v2._goto_official_term_finding("红椿蕊")
                qapp.processEvents()
                assert v2.terms_page.replacement_edit.text() == "Red Camellia"
                v2._replace_one()
                assert "Red Camellia" in v2.target_edit.raw_text()
                assert "Red Petal" not in v2.target_edit.raw_text()

                asyncio.run(recheck(v2))
                assert v2.terms_page.finding_title.text() == "椿"
                assert v2.terms_page.replacement_edit.text() == "Camellya"
                if press_f7:
                    # Opening the inspector rewraps the two columns. A correct
                    # selection can still end up outside the new viewport.
                    v2.resize(970, 640)
                    v2.work_splitter.setSizes([680, 283])
                    qapp.processEvents()
                    old_width = v2.work_splitter.sizes()[1]
                    v2.set_inspector_visible(False)
                    qapp.processEvents()
                    v2._step_term_problem(1)
                    qapp.processEvents()
                    assert v2.work_splitter.sizes()[1] == old_width
                    for editor in (v2.source_edit, v2.target_edit):
                        assert editor.viewport().rect().intersects(editor.cursorRect())
                    assert v2.terms_page.finding_title.text() == "椿"
                    assert v2.terms_page.replacement_edit.text() == "Camellya"

                v2._replace_one()
                raw = v2.target_edit.raw_text()
                assert "Camelia" not in raw
                assert raw.count("Red Camellia") == 1
                assert raw.count("Camellya") == 2
            finally:
                v2.close()
                asyncio.run(c2.aclose())

        # Repro 1: when only '椿' remains unhandled, editing its paragraph and re-checking
        # must preserve a manual replacement for the same finding instead of clearing/resetting it.
        c3, v3 = _make_d2_multi_status_scenario(qapp)
        try:
            clean_src = v3._payload["source"].replace("，声骸微鸣", "")
            clean_tgt = v3._payload["target"].replace("Red Petal", "Red Camellia")
            v3._apply_edit({"source": clean_src, "target": clean_tgt})
            asyncio.run(recheck(v3))
            assert v3.terms_page.finding_title.text() == "椿"
            assert v3.terms_page.replacement_edit.text() == "Camellya"
            v3.terms_page.replacement_edit.setText("Manual Camellya")
            edited_tgt = v3._payload["target"].replace("walked through the hall.", "walked through the quiet hall.")
            v3._apply_edit({"target": edited_tgt})
            asyncio.run(recheck(v3))
            assert v3.terms_page.finding_title.text() == "椿"
            assert v3.terms_page.replacement_edit.text() == "Manual Camellya"
        finally:
            v3.close()
            asyncio.run(c3.aclose())

        # Rechecking a selection keeps that place. Switching back explicitly
        # must still switch the offered replacement, even without an edit.
        c4, v4 = _make_d2_multi_status_scenario(qapp)
        try:
            v4._goto_official_term_finding("红椿蕊")
            qapp.processEvents()
            assert v4.terms_page.replacement_edit.text() == "Red Camellia"
            edited_p0 = v4._payload["target"].replace("Prologue opens,", "Prologue now opens,")
            v4._apply_edit({"target": edited_p0})
            asyncio.run(recheck(v4))
            assert v4.terms_page.finding_title.text() == "红椿蕊"
            v4._goto_official_term_finding("椿")
            qapp.processEvents()
            assert v4.terms_page.finding_title.text() == "椿"
            assert v4.terms_page.replacement_edit.text() == "Camellya"
            asyncio.run(recheck(v4))
            assert v4.terms_page.finding_title.text() == "椿"
            assert v4.terms_page.replacement_edit.text() == "Camellya"
            v4._goto_official_term_finding("红椿蕊")
            qapp.processEvents()
            assert v4.terms_page.finding_title.text() == "红椿蕊"
            assert v4.terms_page.replacement_edit.text() == "Red Camellia"
            v4._replace_one()
            raw4 = v4.target_edit.raw_text()
            assert "Red Camellia" in raw4
            assert "Red Petal" not in raw4
            assert raw4.count("Camellya") == 1
        finally:
            v4.close()
            asyncio.run(c4.aclose())

        # Repro 3 (short doc): replacing a multi-candidate term ('今汐') with an equal-length
        # multi-candidate term ('秧秧') at the same span must clear the manual replacement.
        def short_report(src: str, tgt: str) -> dict:
            term = "今汐" if src.startswith("今汐") else "秧秧"
            cands = (
                [
                    {"candidate_id": "a" * 64, "zh": term, "en": "Jinhsi" if term == "今汐" else "Yangyang", "category": "resonator", "sources": []},
                    {"candidate_id": "b" * 64, "zh": term, "en": "Jinxi" if term == "今汐" else "Yanyang", "category": "resonator", "sources": []},
                ]
            )
            return {
                "request_id": f"short-{term}",
                "source_revision": "1" * 64,
                "target_revision": "2" * 64,
                "rule_version": "review-v2",
                "matcher_revision": "a" * 64,
                "dictionary": {"schema_version": "1", "source_commit": "b" * 40, "term_count": 2, "revision": "a" * 64},
                "coverage": {"evaluated": 1, "not_evaluated": 0, "rules": ["term"]},
                "findings": [{
                    "id": f"0:2:{term}",
                    "rule_id": "review.term_pair",
                    "verdict": "needs_review",
                    "source_span": {"start": 0, "end": 2, "text": term},
                    "target_span": {"start": 0, "end": 6, "text": "Person"},
                    "candidates": cands,
                    "candidates_truncated": False,
                }],
                "truncated": False,
            }

        v5 = ManuscriptView(ApiClient(None))
        try:
            install(v5, "今汐走过。", "Person walked by.")
            v5._controller.host.show_term_report(short_report("今汐走过。", "Person walked by."))
            assert v5.terms_page.finding_title.text() == "今汐"
            assert v5.terms_page.replacement_edit.text() == ""
            v5.terms_page.replacement_edit.setText("My Jinhsi")
            v5._apply_edit({"source": "秧秧走过。"})
            v5._controller.host.show_term_report(short_report("秧秧走过。", "Person walked by."))
            assert v5.terms_page.finding_title.text() == "秧秧"
            assert v5.terms_page.replacement_edit.text() == ""
        finally:
            v5.close()
    finally:
        view.close()
        asyncio.run(client.aclose())


def test_opening_sparse_long_manuscript_remaps_selected_segment_and_roundtrips(qapp, tmp_path: Path) -> None:
    """Opening a >512-segment sparse Web workfile remaps progress.current before
    selecting the segment row, preserves results/protection across save/reopen,
    and notices when >512 checked results exceed the file cap."""
    from wuwaterm_client import manuscript, segment_records as sr, segmentation as seg, strings

    src = "\n\n".join(f"第{i+1}段。" + "甲" * 1000 for i in range(520))
    tgt = "\n\n".join(f"Para {i+1}. " + "a" * 1000 for i in range(520))
    pairs = seg.pair_segments(src, tgt)
    assert len(pairs) == 520
    cur_idx, done_idx = 510, 517
    p_cur, p_done = pairs[cur_idx], pairs[done_idx]
    basis = {
        "rule_version": "review-v2",
        "dictionary": {"schema_version": "1", "source_commit": "a" * 40, "term_count": 1, "revision": "b" * 64},
        "matcher_revision": "c" * 64,
    }
    web_payload = {
        **manuscript.empty_workfile(),
        "source": src, "target": tgt, "direction": "en",
        "segments": [
            {
                "index": 0, "segmentation_version": "segmentation-v1",
                "source_start": p_cur.source.core_start, "source_end": p_cur.source.core_end,
                "target_start": p_cur.target.core_start, "target_end": p_cur.target.core_end,
                "source_hash": sr.content_hash(src[p_cur.source.core_start:p_cur.source.core_end]),
                "target_hash": sr.content_hash(tgt[p_cur.target.core_start:p_cur.target.core_end]),
                "status": "pending", "direction": None, "alignment_input": None,
                "basis": None, "result": None, "choices": [],
            },
            {
                "index": 1, "segmentation_version": "segmentation-v1",
                "source_start": p_done.source.core_start, "source_end": p_done.source.core_end,
                "target_start": p_done.target.core_start, "target_end": p_done.target.core_end,
                "source_hash": sr.content_hash(src[p_done.source.core_start:p_done.source.core_end]),
                "target_hash": sr.content_hash(tgt[p_done.target.core_start:p_done.target.core_end]),
                "status": "done", "direction": "en",
                "alignment_input": "automatic",
                "basis": basis,
                "result": {"truncated": False, "evaluated": 0, "not_evaluated": 0, "findings": []},
                "choices": [],
            },
        ],
        "segment_choice_history": [],
        "progress": {"current": 0, "completed": [1]},
    }
    path = tmp_path / "web-sparse.json"
    path.write_text(manuscript.serialize_workfile(web_payload), encoding="utf-8")
    view = ManuscriptView(ApiClient(None))
    try:
        assert view.open_path(path)
        assert not view.document_dirty
        assert view.bookmarked_segment() == cur_idx
        assert view.segments_page.segment_list.currentRow() == cur_idx
        assert view._payload["progress"] == {"current": cur_idx, "completed": [done_idx]}
        assert view._payload["segments"][done_idx]["status"] == "done"
        assert view.save_document()
        assert view.status_label.text() == strings.MANUSCRIPT_SAVE_DONE
        saved_disk = json.loads(path.read_text(encoding="utf-8"))
        assert len(saved_disk["segments"]) == 2 and saved_disk["progress"] == {"current": 0, "completed": [1]}

        # >512 checked segments: saving reports left-out checks.
        done_template = {k: view._payload["segments"][done_idx][k] for k in ("status", "direction", "basis", "result")}
        view._payload["segments"] = [
            {**r, **done_template,
             "alignment_input": "automatic"}
            for r in view._payload["segments"]
        ]
        assert view.save_document()
        assert strings.MANUSCRIPT_SAVE_CHECKS_LEFT_OUT in view.status_label.text()
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


def test_pasted_pairing_status_is_part_of_undo_and_redo(qapp, tmp_path, monkeypatch):
    from wuwaterm_client.ui.pairing import PairingDialog

    view = ManuscriptView(ApiClient(None))
    try:
        view._replace_document(dict(empty_workfile(), source="A\n\nB", direction="en"), None)
        edits = view._controller.edits
        assert view._replace_side("target", "乙\n\n甲")
        assert edits.ownership.inferred
        view._undo_replace()
        assert not edits.ownership.inferred
        view._redo_edit()
        assert edits.ownership.inferred
        shown = edits.ownership
        assert len(edits.ownership.planned.proposed) == 2
        path = tmp_path / "pairing.json"
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(path), ""))
        assert view.save_document()
        assert not view.document_dirty
        view.translate_button.click()
        picker = view.findChild(PairingDialog)
        assert picker and picker.isVisible()
        for lane in picker.lists:
            lane.setCurrentIndex(lane.model().index(1))
        picker.choose("locate")
        assert view.source_edit.textCursor().selectedText() == "B"
        assert view.target_edit.textCursor().selectedText() == "甲"
        assert not view.document_dirty and edits.ownership is shown
        view.translate_button.click()
        next(d for d in view.findChildren(PairingDialog) if d.isVisible()).choose("confirm")
        assert view.document_dirty
        assert not edits.ownership.inferred
        assert not edits.record_alignment(shown, "confirm")
        view._undo_replace()
        assert edits.ownership.inferred
        view._redo_edit()
        assert not edits.ownership.inferred
        assert view.save_document()
        assert view.open_path(path)
        assert not edits.ownership.inferred
        assert not edits.record_alignment(shown, "confirm")
    finally:
        view.cancel_background_work(clear_recovery_draft=True)


def test_picked_term_previews_only_the_selected_occurrence_and_preserves_typing(qapp):
    source = "\n\n".join("甲术" + str(i) + "文" * 1100 for i in range(3))
    target = "\n\n".join("Old " + str(i) + "x" * 1050 for i in range(3))

    async def handler(request):
        body = json.loads(request.content)
        candidates = [dict(candidate_id=str(i) * 64, zh="甲术", en=name, category="skill", sources=[])
                      for i, name in enumerate(("Alpha", "Bravo"), 1)]
        finding = dict(id="0:2:甲术", rule_id="review.term_pair", verdict="confirmed_conflict",
                       source_span=dict(start=0, end=2, text="甲术"), target_span=dict(start=0, end=3, text="Old"),
                       candidates=candidates, candidates_truncated=False)
        return httpx.Response(200, json=_segment_report(body["source"], body["target"], [finding]))

    client, view = _long_term_workbench(qapp, source, target, handler)
    try:
        view.terms_page.term_filter_combo.setCurrentIndex(view.terms_page.term_filter_combo.findData("all"))
        view.terms_page.findings.setCurrentRow(1)
        combo = view.terms_page.choice_combo
        assert combo.count() == 3 and not view.terms_page.replacement_edit.text()
        combo.setCurrentIndex(1)
        combo.activated.emit(1)
        assert view.terms_page.replacement_edit.text() == "Bravo" and not view.terms_page.replacement_area.isHidden()
        assert view.target_edit.raw_text() == target
        view.terms_page.replacement_edit.selectAll()
        QTest.keyClicks(view.terms_page.replacement_edit, "Custom")
        combo.setCurrentIndex(0)
        combo.activated.emit(0)
        assert view.terms_page.replacement_edit.text() == "Custom"
        assert "Old" in view.terms_page.finding_pair.text()
        QTest.keyClick(view.terms_page.replacement_edit, Qt.Key.Key_Return)
        assert view.target_edit.raw_text() == target.replace("Old 1", "Custom 1")
        view._undo_replace()
        assert view.target_edit.raw_text() == target
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()
        asyncio.run(client.aclose())


def choose_pair_action(view, name):
    menu = view.pair_button.menu()
    menu.aboutToShow.emit()
    action = next(a for a in menu.actions() if a.text().startswith(name))
    assert action.isEnabled()
    action.trigger()


def test_pair_disputed_selections_without_replacing_text(qapp, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMenu
    from wuwaterm_client.document.ownership import Document, edit, plan, translation_of

    doc = Document.seed("甲\n甲\n乙", "X\nY\nZ", [
        dict(start=i, end=i+1, left=i, right=i+1, drafted=True) for i in (0, 2, 4)])
    doc = edit(edit(doc, "source", 0, 4, ""), "source", 1, 1, "\n甲")
    view = ManuscriptView(ApiClient(None))
    try:
        view._replace_document(dict(empty_workfile(), source=doc.source, target=doc.target, direction="en"), None, read=doc)
        edits = view._controller.edits
        # Re-pairing may displace a previous match. It never quietly reassigns it.
        from wuwaterm_client.document.ownership import realign
        changed = realign(doc.fork(), [{"source": {"start": 2, "end": 3}, "target": {"start": 4, "end": 5}}])
        assert translation_of(changed, 2, 3) == (4, 5)
        assert translation_of(changed, 0, 1) is None
        assert plan(changed).unresolved
        view._select_ranges((2, 3), (2, 3))
        menu = QMenu(view)
        view.target_edit.selectionMenu.emit(menu)
        action = next(a for a in menu.actions() if a.text() == "将两侧选区配对")
        action.trigger()
        assert translation_of(edits.ownership, 2, 3) == (2, 3)
        assert view.document_dirty
        assert edits.ownership.target == "X\nY\nZ"
        view._undo_replace()
        assert edits.ownership is doc
        assert translation_of(doc, 2, 3) == () and translation_of(doc, 0, 1) == (4, 5)
        view._redo_edit()
        path = tmp_path / "manual.json"
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(path), ""))
        assert view.save_document()
        assert view.open_path(path)
        assert translation_of(edits.ownership, 2, 3) == (2, 3)
        reopened = edits.ownership
        action.trigger()
        assert edits.ownership is reopened
    finally:
        view.cancel_background_work(clear_recovery_draft=True)


def test_pair_menu_arbitrary_groups_omissions_recovery_and_undo(qapp, tmp_path, monkeypatch):
    from wuwaterm_client.document.ownership import plan, translation_of

    source = "甲😀乙\n\n甲\n\n甲\n\n尾"
    target = "Tail\n\nA\n\nB\n\nA"
    view = ManuscriptView(ApiClient(None))
    try:
        view._replace_document(dict(empty_workfile(), source=source, target=target, direction="en"), None)
        edits = view._controller.edits

        def pair(s, t):
            view._select_ranges(s, t)
            choose_pair_action(view, "将两侧选区配对")
            assert translation_of(edits.ownership, *s) == t

        pair((0, 2), (6, 10))   # a selection ending after a non-BMP character, two target paragraphs
        pair((5, 9), (12, 13))  # repeated source paragraphs share the last A
        pair((11, 12), (0, 4))  # reordered
        view._select_ranges((2, 3), (0, 0))
        choose_pair_action(view, "跳过")
        finished = edits.ownership
        assert plan(finished).omitted == [[2, 3]]
        assert not plan(finished).pending and not plan(finished).unresolved
        assert len(plan(finished).done) == 3
        choose_pair_action(view, "下一处已跳过")
        assert view.source_edit.selected_raw_text() == "乙"
        assert not view.target_edit.selected_raw_text()
        choose_pair_action(view, "留待翻译")
        assert not plan(edits.ownership).omitted
        view._undo_replace()
        assert edits.ownership is finished
        view._select_ranges((5, 9), (0, 0))
        choose_pair_action(view, "解除所选对应")
        assert translation_of(edits.ownership, 5, 9) is None
        assert translation_of(edits.ownership, 0, 2) == (6, 10)
        assert plan(edits.ownership).unresolved == [[5, 9]]
        view._undo_replace()
        assert edits.ownership is finished
        view._redo_edit()
        assert translation_of(edits.ownership, 5, 9) is None
        view._undo_replace()
        path = tmp_path / "groups.json"
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(path), ""))
        assert view.save_document() and view.open_path(path)
        assert edits.ownership.info["id"] == finished.info["id"]
        assert edits.ownership.query("memory") == finished.query("memory")
        assert (view.source_edit.raw_text(), view.target_edit.raw_text()) == (source, target)
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


def test_pairing_dialog_keeps_open_across_split_skip_queue_and_history(qapp, tmp_path, monkeypatch):
    from PySide6.QtCore import QItemSelection, QItemSelectionModel
    from wuwaterm_client.ui.pairing import PairingDialog

    view = ManuscriptView(ApiClient(None))
    try:
        repeated = "甲" * 150 + "😀"
        source, target = f"{repeated}\n\n{repeated}\n\n乙\n\n丙", "Same\n\nSame\n\nThird"
        view._replace_document(dict(empty_workfile(), source=source, target=target, direction="en"), None)
        store = view._controller.edits
        view._show_pairing()
        panel = view.findChild(PairingDialog)
        assert panel and panel.isVisible()

        def select(side, start, end=None):
            box = panel.lists[side]
            selection = QItemSelection(box.model().index(start), box.model().index(start if end is None else end))
            box.selectionModel().select(selection, QItemSelectionModel.SelectionFlag.ClearAndSelect)

        def action(key):
            button = panel.buttons[key]
            assert button.isEnabled() and not button.isHidden()
            button.click()
            qapp.processEvents()

        def state():
            return [(row["kind"], row["other"]) for row in panel.lanes[0]]

        select(0, 0, 1)
        select(1, 0)
        assert panel.previews[0].toPlainText() == f"{repeated}\n\n{repeated}"
        action("align")
        assert panel.isVisible() and len(panel.lanes[0]) == 3
        action("undo")
        assert len(panel.lanes[0]) == 4
        action("redo")
        select(0, 0)
        assert panel.previews[1].toPlainText() == "Same"
        action("release")
        assert len(panel.lanes[0]) == 4
        select(0, 1)
        action("omit")
        select(0, 0)
        select(1, 0, 1)
        action("align")
        select(0, 2)
        select(1, 1)
        action("align")
        select(0, 3)
        action("pending")
        assert state() == [("linked", 0), ("omitted", None), ("linked", 1), ("pending", None)]
        action("close")
        path = tmp_path / "paired.json"
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(path), ""))
        assert view.save_document()
        before = store.ownership
        assert view.open_path(path)
        assert store.ownership.query("layout") == before.query("layout")
        assert (store.ownership.source, store.ownership.target) == (source, target)
        assert store.record_alignment(before, "release", (0, len(source))) is None
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


def test_check_one_pair_then_follow_a_crossed_link_without_selecting_both_sides(qapp):
    from wuwaterm_client.ui.pairing import PairingDialog

    view = ManuscriptView(ApiClient(None))
    try:
        source = "今汐抵达今州。\n\n漂泊者停下脚步。\n\n今汐抵达今州。"
        target = "Jinhsi arrived.\n\nThe Rover stopped.\n\nJinhsi arrived."
        view._replace_document(dict(empty_workfile(), source=source, target=target, direction="en"))
        view._show_pairing()
        panel = view.findChild(PairingDialog)
        qapp.processEvents()
        from PySide6.QtTest import QSignalSpy

        def shortcut(button, key, modifiers=Qt.KeyboardModifier.NoModifier):
            clicked = QSignalSpy(panel.buttons[button].clicked)
            QTest.keyClick(panel.lists[0], key, modifiers)
            assert clicked.count() or clicked.wait(1000)

        def selection():
            return [[i.row() for i in body.selectedIndexes()] for body in panel.lists]

        shortcut("next", Qt.Key.Key_F4)
        assert selection() == [[0], []]
        panel.buttons["clear"].click()
        shortcut("next", Qt.Key.Key_F4)
        assert selection() == [[0], []]
        assert panel.buttons["align"].text() == "确认这一对"
        shortcut("align", Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier)
        assert panel.lanes[0][0]["kind"] == "linked"
        shortcut("next", Qt.Key.Key_F4)
        assert selection() == [[1], []]
        right = panel.lists[1]
        right.setCurrentIndex(right.model().index(2))
        panel.buttons["align"].click()
        assert panel.lanes[0][1]["other"] == 2
        left = panel.lists[0]
        left.setCurrentIndex(left.model().index(1))
        assert "预览第 3 段" in panel.labels[1].text()
        panel.buttons["locate"].click()
        assert view.source_edit.selected_raw_text() == "漂泊者停下脚步。"
        assert view.target_edit.raw_selection() == (target.rindex("Jinhsi"), len(target))
        view._undo_replace()
        assert view._controller.edits.ownership.query("layout")[0][1]["kind"] == "proposal"
        assert (view.source_edit.raw_text(), view.target_edit.raw_text()) == (source, target)
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


@pytest.mark.parametrize("side", [0, 1])
def test_pair_one_highlight_to_the_displayed_partner_and_keep_every_character(qapp, side):
    from wuwaterm_client.ui.pairing import PairingDialog

    view = ManuscriptView(ApiClient(None))
    try:
        source = "甲🙂中\r\n\r\n乙🌙末"
        target = "one🌙A\r\n\r\ntwo🌙end"
        view._replace_document(dict(empty_workfile(), source=source, target=target, direction="en"))
        view._show_pairing()
        panel = view.findChild(PairingDialog)
        qapp.processEvents()
        body = panel.lists[side]
        body.setCurrentIndex(body.model().index(1))
        QTest.keyClick(body, Qt.Key.Key_Up, Qt.KeyboardModifier.ShiftModifier)
        assert panel.previews[side].raw_text() == (source, target)[side]
        assert not panel.buttons["align"].isVisible()
        body.setCurrentIndex(body.model().index(1))
        assert not panel.lists[1 - side].selectionModel().hasSelection()
        assert "预览第 2 段" in panel.labels[1 - side].text()
        preview = panel.previews[side]
        cur = preview.textCursor()
        cur.setPosition(preview.position_of_raw_offset((1, 3)[side]))
        cur.setPosition(preview.position_of_raw_offset((2, 4)[side]), QTextCursor.MoveMode.KeepAnchor)
        preview.setTextCursor(cur)
        assert preview.selected_raw_text() == "🌙"
        assert panel.buttons["align"].isVisible()
        panel.buttons["align"].click()
        trusted = [u for u in panel.document.query("memory") if u["trusted"]]
        assert len(trusted) == 1
        assert source[slice(*trusted[0]["source"])] == ("🌙", "乙🌙末")[side]
        assert target[slice(*trusted[0]["target"])] == ("two🌙end", "🌙")[side]
        panel.buttons["undo"].click()
        assert panel.document is panel.initial
        assert (view.source_edit.raw_text(), view.target_edit.raw_text()) == (source, target)
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


def test_preview_can_pair_two_fragments_without_losing_the_rest_or_the_first_selection(qapp):
    from PySide6.QtCore import QItemSelection, QItemSelectionModel
    from wuwaterm_client.ui.pairing import PairingDialog

    view = ManuscriptView(ApiClient(None))
    try:
        source, target = "甲🙂中\r\n\r\n乙🙂末", "one🌙A\r\n\r\ntwo🌙end"
        view._replace_document(dict(empty_workfile(), source=source, target=target, direction="en"))
        view._show_pairing()
        panel = view.findChild(PairingDialog)
        qapp.processEvents()
        original = panel.document.query("layout")
        for lane, preview, a, b in zip(panel.lists, panel.previews, [1, 3], [9, 13]):
            lane.selectionModel().select(
                QItemSelection(lane.model().index(0), lane.model().index(1)),
                QItemSelectionModel.SelectionFlag.ClearAndSelect,
            )
            cursor = preview.textCursor()
            cursor.setPosition(preview.position_of_raw_offset(b))
            cursor.setPosition(preview.position_of_raw_offset(a), QTextCursor.MoveMode.KeepAnchor)
            preview.setTextCursor(cursor)
        assert panel.previews[0].selected_raw_text() == source[1:9]
        assert panel.previews[1].selected_raw_text() == target[3:13]
        assert not panel.buttons["order"].isVisible()
        assert panel.buttons["align"].isVisible()
        panel.buttons["align"].click()
        qapp.processEvents()
        units = panel.document.query("memory")
        assert [(u["source"], u["target"]) for u in units if u["trusted"]] == [([1, 9], [3, 13])]
        assert panel.document.planned.done == [
            {"start": 1, "end": 9, "origin": "human", "target": target[3:13]},
        ]
        assert panel.document.planned.unresolved == [[0, 1], [9, 10]]
        assert (view.source_edit.raw_text(), view.target_edit.raw_text()) == (source, target)
        panel.buttons["undo"].click()
        assert panel.document.query("layout") == original
        panel.buttons["redo"].click()
        assert panel.document.query("memory") == units
        panel.lists[0].setCurrentIndex(panel.lists[0].model().index(0))
        panel.buttons["clear"].click()
        assert not any(body.selectionModel().hasSelection() for body in panel.lists)
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


def test_missing_echo_goes_to_the_paired_passage_without_selecting_or_replacing_it(qapp):
    from wuwaterm_client.document.ownership import Document

    source, target = "Echoes\nEcho", "🌙声骸\n没有写出名字"
    doc = Document.seed(source, target, [
        dict(start=0, end=6, left=0, right=3, drafted=True),
        dict(start=7, end=11, left=4, right=len(target), drafted=True),
    ])
    candidate = dict(en="Echo", zh="声骸", candidate_id="c" * 64, category="item", sources=[])
    report = _segment_report(source, target, [
        dict(id=f"e{a}", rule_id="review.term_pair", verdict=verdict,
             source_span=dict(text=source[a:b], start=a, end=b), target_span=hit,
             candidates=[candidate], candidates_truncated=False)
        for a, b, verdict, hit in [
            (0, 6, "verified_constraint", dict(text="声骸", start=1, end=3)),
            (7, 11, "needs_review", None),
        ]
    ])
    view = ManuscriptView(ApiClient(None))
    try:
        data = dict(empty_workfile(), source=source, target=target, direction="zh")
        view._replace_document(data, read=doc)
        view._controller.host.show_term_report(report)
        group, = view._terms.groups
        assert group["status"] == "inconsistent"
        view.resize(1350, 825)
        view.show()
        qapp.processEvents()
        assert view.terms_page.findings.isVisible()
        row = view.terms_page.findings.proxy_row_for_source(1)
        QTest.mouseClick(view.terms_page.findings.viewport(), Qt.MouseButton.LeftButton,
                         pos=view.terms_page.findings.visualRect(view.terms_page.findings.proxy_model.index(row, 0)).center())
        qapp.processEvents()
        assert view.current_finding_index() == 1
        place = view._terms.places[1]
        assert place["target_context"] == "没有写出名字"
        assert place["target_span"] is None
        assert view.target_edit.raw_cursor_offset() == 4
        assert not view.target_edit.textCursor().hasSelection()
        view.terms_page.replacement_edit.setText("不准回填")
        assert not view.terms_page.replace_button.isEnabled()
        view._replace_one()
        assert view.target_edit.raw_text() == target

        # The same two strings pasted without links cannot supply a partner.
        view._replace_document(dict(data))
        view._controller.host.show_term_report(report)
        assert view._terms.places[1]["passage"] is None
    finally:
        view.close()


def test_dialogs_and_menu_release_document_objects(qapp, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QDialog

    from wuwaterm_client.translation_memory import TranslationMemory

    view = ManuscriptView(ApiClient(None), translation_memory=TranslationMemory(tmp_path / "pairs.db"))
    monkeypatch.setattr(QDialog, "exec", lambda _dialog: QDialog.DialogCode.Rejected)
    monkeypatch.setattr(QMessageBox, "exec", lambda _box: QMessageBox.StandardButton.Cancel)
    for _ in range(2):
        view.show_tm_dialog()
        view.show_termbase_dialog()
        view.edit_entity_profiles()
        assert not view._confirm_retranslate_protected(1)
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        assert not view.findChildren(QDialog)

    view.source_edit.insertPlainText("正文")
    view.source_edit.selectAll()
    menu = view.pair_button.menu()
    menu.aboutToShow.emit()
    assert view.pair_action in menu.actions() and len(menu.actions()) > 1
    menu.aboutToHide.emit()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not menu.actions()
    menu.aboutToShow.emit()
    assert view.pair_action in menu.actions()
    view._replace_document(empty_workfile())
    assert not menu.actions()


def test_hidden_term_rows_and_uncached_progress_stay_idle(qapp):
    view = ManuscriptView(ApiClient(None))
    view._replace_document(dict(empty_workfile(), source="term", target="词", direction="zh"))
    view._open_inspector(view.reference_scroll)
    view._show_term_report(report("term", "词"))
    assert view._terms.places and not view.terms_page.findings.source_model.rowCount()
    view._open_inspector(view.inspector_scroll)
    assert view.terms_page.findings.source_model.rowCount() == 1
    view._controller.edits._review = None
    assert view._progress() is None
    assert not view._derived_timer.isActive()
