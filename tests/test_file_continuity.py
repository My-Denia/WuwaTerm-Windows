"""Drop, clipboard, recent files and work-position restore on real widgets."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import httpx
import pytest
from PySide6.QtCore import QCoreApplication, QMimeData, QPoint, QPointF, Qt, QTimer, QUrl
from PySide6.QtGui import QDragEnterEvent, QDropEvent, QInputMethodEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from wuwaterm_client import file_io, strings
from wuwaterm_client.api import ApiClient
from wuwaterm_client.config import ClientConfig, config_path
from wuwaterm_client.document.state import decode
from wuwaterm_client.manuscript import empty_workfile, load_workfile, save_workfile
from wuwaterm_client.ui.main_window import MainWindow
from wuwaterm_client.ui.manuscript_view import MAX_IMPORT_BYTES, ManuscriptView


@pytest.mark.parametrize(("version", "fixture"), [
    (1, "valid-v1-from-v4.json"),
    (2, "valid-all-parts.json"),
    (3, "valid-v3-hash-not-current.json"),
    (3, "valid-v3-2000-core-8-offered.json"),
    (4, "valid-v4-document-dense.json"),
    (5, "valid-v5-segments-ambiguous.json"),
    (6, "valid-v6-protected.json"),
    (7, "valid-v7-one-profile.json"),
])
def test_untouched_legacy_file_upgrades_only_on_save(qapp, tmp_path, contract_source, version, fixture) -> None:
    folder = 4 if version == 1 else version
    raw = (contract_source("web") / "contracts" / f"manuscript-v{folder}" / fixture).read_bytes()
    path = tmp_path / "draft.json"
    path.write_bytes(raw)
    old = load_workfile(path)
    assert old["format"] == f"wuwaterm-manuscript-v{version}"
    view = ManuscriptView(ApiClient(None))
    try:
        assert view.open_path(path) and not view.document_dirty
        assert path.read_bytes() == raw
        assert view.save_document() and not view.document_dirty
        saved = load_workfile(path)
        assert len(saved) == 18 and saved["format"] == "wuwaterm-manuscript-v8"
        assert saved["translation_state"]["version"] == 3 and saved["alignments"] is None
        for key in old.keys() - {"format", "alignments", "paragraph_protection"}:
            assert saved[key] == old[key], key
        restored = decode(saved["translation_state"], saved["source"], saved["target"], saved["paragraph_protection"])
        assert restored is not None
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


def _save_doc(tmp_path: Path, name: str, source: str, target: str) -> Path:
    path = tmp_path / name
    save_workfile(path, {**empty_workfile(), "source": source, "target": target, "direction": "zh"})
    return path


def _view(tmp_path: Path, source: str = "src", target: str = "tgt") -> ManuscriptView:
    view = ManuscriptView(ApiClient(None))
    if source or target:
        path = _save_doc(tmp_path, f"seed-{abs(hash((source, target))) % 100000}.json", source, target)
        assert view.open_path(path)
    return view


def _drop(widget, *files: Path, text: str | None = None) -> None:
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(f)) for f in files])
    if text is not None:
        mime.setText(text)
    target = widget.viewport() if hasattr(widget, "viewport") else widget
    enter = QDragEnterEvent(QPoint(5, 5), Qt.DropAction.CopyAction, mime,
                            Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(target, enter)
    assert enter.isAccepted()
    event = QDropEvent(QPointF(5, 5), Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton,
                       Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(target, event)
    assert event.isAccepted()
    QCoreApplication.processEvents()


def _window() -> MainWindow:
    window = MainWindow(ClientConfig(base_url="https://example.invalid"))
    window.resize(1200, 700)
    window.show()
    QCoreApplication.processEvents()
    return window


def _menu_actions(window: MainWindow):
    window.recent_menu.aboutToShow.emit()
    return list(window.recent_menu.actions())


@pytest.mark.parametrize("with_text", [False, True])
@pytest.mark.parametrize("side", ["source", "target"])
def test_text_file_drop_replaces_that_side_as_one_undoable_edit(qapp, tmp_path, side, with_text) -> None:
    view = ManuscriptView(ApiClient(None))
    view.source_edit.insertPlainText("src")
    view.target_edit.insertPlainText("tgt")
    other = "target" if side == "source" else "source"
    before_other = getattr(view, f"{other}_edit").raw_text()
    path = tmp_path / "in.txt"
    path.write_bytes("\ufeff新\r\n文".encode())
    _drop(getattr(view, f"{side}_edit"), path, text=str(path) if with_text else None)
    assert getattr(view, f"{side}_edit").raw_text() == "新\r\n文"
    assert getattr(view, f"{other}_edit").raw_text() == before_other
    assert view.document_dirty and view.document_path is None
    assert str(path) not in view.source_edit.raw_text() + view.target_edit.raw_text()
    view.undo_button.click()
    assert getattr(view, f"{side}_edit").raw_text() == ("src" if side == "source" else "tgt")


def test_drops_on_toolbar_workfile_inspector_edge_size_plain_text_and_ime(qapp, tmp_path) -> None:
    view = _view(tmp_path)
    md = tmp_path / "in.md"
    md.write_text("# 标题", encoding="utf-8")
    _drop(view.toolbar, md)
    assert view.source_edit.raw_text() == "# 标题" and view.target_edit.raw_text() == "tgt"

    work = _save_doc(tmp_path, "w.json", "S", "T")
    view_w = _view(tmp_path)
    _drop(view_w.target_edit, work, text=str(work))
    assert view_w.document_path == work and view_w.source_edit.raw_text() == "S" and not view_w.document_dirty

    # Rejected drops explain why and change nothing.
    for name, data, message, second in (
        ("bad.txt", b"\xff\xfe\x00bad", strings.IMPORT_NOT_UTF8, False),
        ("big.txt", b"a" * (MAX_IMPORT_BYTES + 1), strings.IMPORT_TOO_LARGE, False),
        ("a.txt", b"a", strings.IMPORT_ONE_FILE_ONLY, True),
        ("a.exe", b"a", strings.IMPORT_UNSUPPORTED_TYPE, False),
    ):
        v = _view(tmp_path)
        p = tmp_path / name
        p.write_bytes(data)
        files = [p]
        if second:
            extra = tmp_path / "two.txt"
            extra.write_text("x")
            files.append(extra)
        _drop(v.source_edit, *files)
        assert v.status_label.text() == message
        assert (v.source_edit.raw_text(), v.target_edit.raw_text()) == ("src", "tgt") and not v.document_dirty

    # Exactly 1 MiB accepted.
    edge = tmp_path / "edge.txt"
    edge.write_bytes(b"a" * MAX_IMPORT_BYTES)
    v_edge = _view(tmp_path)
    v_edge.import_files([str(edge)], "source")
    assert len(v_edge.source_edit.raw_text()) == MAX_IMPORT_BYTES

    # Plain-text drag is left to Qt (not treated as file drop).
    v_plain = ManuscriptView(ApiClient(None))
    v_plain.show()
    dropped = []
    v_plain.source_edit.filesDropped.connect(lambda *args: dropped.append(args))
    mime = QMimeData()
    mime.setText("typed")
    vp = v_plain.source_edit.viewport()
    enter = QDragEnterEvent(QPoint(5, 5), Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(vp, enter)
    QApplication.sendEvent(vp, QDropEvent(QPointF(5, 5), Qt.DropAction.CopyAction, mime, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier))
    QCoreApplication.processEvents()
    assert enter.isAccepted() and dropped == [] and v_plain.status_label.text() != strings.IMPORT_UNSUPPORTED_TYPE

    # Drop on inspector input targets manuscript source instead of typing path.
    v_insp = _view(tmp_path)
    v_insp.show()
    body = tmp_path / "body.txt"
    body.write_text("body")
    _drop(v_insp.terms_page.replacement_edit, body, text=str(body))
    assert v_insp.terms_page.replacement_edit.text() == "" and v_insp.source_edit.raw_text() == "body"

    # Dropped file refused during active IME composition.
    v_ime = _view(tmp_path)
    QCoreApplication.sendEvent(v_ime.source_edit, QInputMethodEvent("ni", []))
    v_ime.import_files([str(body)], "source")
    assert v_ime.source_edit.raw_text() == "src"
    QCoreApplication.sendEvent(v_ime.source_edit, QInputMethodEvent())


def test_clipboard_paste_copy_and_new_from_clipboard_flows(qapp, tmp_path, monkeypatch) -> None:
    v_file = ManuscriptView(ApiClient(None))
    body = tmp_path / "in.txt"
    body.write_text("body")
    mime = QMimeData()
    mime.setUrls([QUrl.fromLocalFile(str(body))])
    v_file.target_edit.insertFromMimeData(mime)
    QCoreApplication.processEvents()
    assert v_file.target_edit.raw_text() == "body"

    view = _view(tmp_path)
    QApplication.clipboard().setText("clip\r\nline")
    assert view.paste_as("target") and view.target_edit.raw_text() == "clip\r\nline" and view.source_edit.raw_text() == "src"
    view.undo_button.click()
    assert view.target_edit.raw_text() == "tgt"
    assert view.paste_as("source") and view.source_edit.raw_text() == "clip\r\nline"
    QApplication.clipboard().clear()
    assert not view.paste_as("source") and view.status_label.text() == strings.CLIPBOARD_EMPTY

    v_copy = _view(tmp_path, "s", "a\r\nb\xa0c")
    QApplication.clipboard().clear()
    assert v_copy.copy_target() and QApplication.clipboard().text() == "a\r\nb\xa0c"

    # New from clipboard: cancel keeps draft; discard resets and fills source undoably.
    v_new = _view(tmp_path)
    v_new.target_edit.textCursor().insertText("!")
    QApplication.clipboard().setText("fresh")
    monkeypatch.setattr(QMessageBox, "exec", lambda _box: QMessageBox.StandardButton.Cancel)
    assert not v_new.new_from_clipboard() and v_new.source_edit.raw_text() == "src"
    monkeypatch.setattr(QMessageBox, "exec", lambda _box: QMessageBox.StandardButton.Discard)
    assert v_new.new_from_clipboard()
    assert (v_new.source_edit.raw_text(), v_new.target_edit.raw_text(), v_new.document_path) == ("fresh", "", None)
    v_new.undo_button.click()
    assert v_new.source_edit.raw_text() == ""


def test_backup_prose_export_and_recent_files_lifecycle(qapp, tmp_path, monkeypatch) -> None:
    window = _window()
    view = window.manuscript_view
    try:
        original = _save_doc(tmp_path, "draft.json", "今汐\r\n", "Jinshi")
        initial = original.read_bytes()
        assert view.open_path(original)
        view.target_edit.selectAll()
        view.target_edit.insertPlainText("Jinhsi")
        text = tmp_path / "backup.txt"
        monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_: (str(text), ""))
        actions = window.menuBar().actions()[0].menu().actions()
        next(a for a in actions if a.text() == strings.MANUSCRIPT_EXPORT_PROSE).trigger()
        assert text.read_bytes() == "今汐\r\n\n\n---\n\nJinhsi".encode()
        assert view.document_path == original and view.document_dirty and original.read_bytes() == initial
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        window.hide()
        window.deleteLater()
        qapp.processEvents()

    # Recent menu: missing suffix, escaping '&', vanished entry stays, remove missing, clear, save_as lists.
    w2 = _window()
    a = _save_doc(tmp_path, "R&D.json", "x", "y")
    b = _save_doc(tmp_path, "b.json", "x", "y")
    assert [x.text() for x in _menu_actions(w2)] == [strings.RECENT_NONE]
    w2.manuscript_view.open_path(a)
    assert _menu_actions(w2)[0].text().startswith("R&&D.json")
    w2.manuscript_view.open_path(b)
    assert [e.path for e in ClientConfig.load().recent] == [str(b), str(a)]

    # Entry vanished after menu built: triggers notice and stays listed.
    actions = _menu_actions(w2)
    b.unlink()
    actions[0].trigger()
    assert w2.manuscript_view.status_label.text() == strings.RECENT_FILE_MISSING.format(name="b.json")
    assert [e.path for e in ClientConfig.load().recent] == [str(b), str(a)]

    actions = _menu_actions(w2)
    assert actions[0].text().endswith(strings.RECENT_MISSING_SUFFIX) and not actions[0].isEnabled()
    assert actions[1].isEnabled() and actions[1].toolTip() == str(a)
    next(x for x in actions if x.text() == strings.RECENT_REMOVE_MISSING).trigger()
    assert [e.path for e in ClientConfig.load().recent] == [str(a)]
    next(x for x in _menu_actions(w2) if x.text() == strings.RECENT_CLEAR).trigger()
    assert ClientConfig.load().recent == () and w2.config.recent == ()

    target = tmp_path / "new.json"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a: (str(target), ""))
    assert w2.manuscript_view.save_document(save_as=True)
    assert [e.path for e in ClientConfig.load().recent] == [str(target)]
    w2.close()


def test_reopening_restores_cursor_scroll_panel_width_clamping_and_close_memory(qapp, tmp_path) -> None:
    window = _window()
    long_text = "\r\n".join(f"line {n} 词" for n in range(400))
    a = _save_doc(tmp_path, "a.json", long_text, long_text)
    b = _save_doc(tmp_path, "b.json", "other", "other")
    view = window.manuscript_view
    view.open_path(a)
    view.inspector.show()
    QCoreApplication.processEvents()
    offset = len("\r\n".join(f"line {n} 词" for n in range(250))) + 3
    view.source_edit.set_raw_cursor_offset(offset)
    view.source_edit.setFocus()
    with view.scroll_sync.suspended():
        view.source_edit.verticalScrollBar().setValue(120)
        view.target_edit.verticalScrollBar().setValue(60)
    view.work_splitter.setSizes([700, 290])
    QCoreApplication.processEvents()
    view.open_path(b)
    QCoreApplication.processEvents()
    (entry_a,) = [e for e in ClientConfig.load().recent if e.path == str(a)]
    assert entry_a.cursor.side == "source" and entry_a.cursor.offset == offset
    assert (entry_a.scroll.source, entry_a.scroll.target) == (120, 60) and entry_a.panel_width == 290
    view.work_splitter.setSizes([800, 300])
    next(x for x in _menu_actions(window) if x.text().startswith("a.json")).trigger()
    QCoreApplication.processEvents()
    assert view.source_edit.raw_cursor_offset() == offset
    assert (view.source_edit.verticalScrollBar().value(), view.target_edit.verticalScrollBar().value()) == (120, 60)
    assert view.work_splitter.sizes()[1] == 290

    view.target_edit.set_raw_cursor_offset(4)
    view.target_edit.setFocus()
    window.close()
    assert ClientConfig.load().recent[0].cursor.offset == 4

    # Untitled draft is not listed; restoring past EOF clamps.
    w_empty = _window()
    w_empty.close()
    v_short = _view(tmp_path, "abc", "def")
    v_short.restore_work_position({"cursor": {"side": "target", "offset": 999}, "scroll": {"source": 9, "target": 9},
                                   "panel_width": None, "selected_issue_id": None})
    QCoreApplication.processEvents()
    assert v_short.target_edit.raw_cursor_offset() == 3


def test_pending_issue_selection_and_invalid_anchor_rejection(qapp, tmp_path) -> None:
    from test_manuscript_semantic import issue, semantic_report

    view = _view(tmp_path, "src", "abc")
    view.set_inspector_visible(True)
    pair = view._controller.edits.current_pairs()[0]
    issues = [issue("src", "abc", target_quote=letter) for letter in "ab"]
    view._controller.reviews.store_semantic(pair, semantic_report("src", "abc", issues))
    second = view._session.issues()[1]
    anchor = view._issue_anchor(second)

    view.restore_work_position({"selected_issue_id": anchor})
    view._select_pending_issue()
    assert view.work_position()["selected_issue_id"] == anchor
    assert view.semantic_page.semantic_list.currentRow() == 1
    view.semantic_page.semantic_list.setCurrentRow(0)
    view.restore_work_position({"selected_issue_id": anchor})
    view._select_pending_issue()
    assert view.semantic_page.semantic_list.currentRow() == 0

    for stored in (second.issue["fingerprint"], "0" * 16 + "|" + view._occurrence(second)):
        v2 = _view(tmp_path, "src", "abc")
        v2.set_inspector_visible(True)
        pair2 = v2._controller.edits.current_pairs()[0]
        v2._controller.reviews.store_semantic(pair2, semantic_report("src", "abc", issues))
        v2.restore_work_position({"selected_issue_id": stored})
        v2._select_pending_issue()
        assert v2.semantic_page.semantic_list.currentRow() == -1


@pytest.mark.parametrize("spelling", ["urls", "text"])
@pytest.mark.parametrize("action", ["source", "target", "new"])
def test_a_copied_file_never_becomes_manuscript_text(qapp, tmp_path, action, spelling, monkeypatch) -> None:
    path = tmp_path / "private-directory" / "draft.txt"
    path.parent.mkdir()
    path.write_text("body", encoding="utf-8")
    mime = QMimeData()
    if spelling == "urls":
        mime.setUrls([QUrl.fromLocalFile(str(path))])
    else:
        mime.setText(QUrl.fromLocalFile(str(path)).toString())
    QApplication.clipboard().setMimeData(mime)
    view = _view(tmp_path)
    try:
        assert view.new_from_clipboard() if action == "new" else view.paste_as(action)
    finally:
        QApplication.clipboard().clear()
    side = "source" if action == "new" else action
    assert getattr(view, f"{side}_edit").raw_text() == "body"
    out = tmp_path / "out.json"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a: (str(out), ""))
    assert view.save_document(save_as=True)
    serialized = out.read_text(encoding="utf-8")
    assert "private-directory" not in serialized and json.dumps(str(path))[1:-1] not in serialized


def test_copied_file_path_never_reaches_review_saved_file_or_damaged_settings(qapp, tmp_path, monkeypatch) -> None:
    from test_manuscript_semantic import SOURCE, TARGET, Server, make_view, settle

    async def scenario() -> None:
        path = tmp_path / "private-directory" / "draft.txt"
        path.parent.mkdir()
        path.write_text("body", encoding="utf-8")
        server = Server(capabilities=())
        view = make_view(server, SOURCE, TARGET)
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(path))])
        QApplication.clipboard().setMimeData(mime)
        try:
            view.paste_as("source")
        finally:
            QApplication.clipboard().clear()
        view.review_button.click()
        await settle(view)
        assert server.sent("/v1/reviews")[0]["source"] == "body"

    asyncio.run(scenario())

    # Saved workfile never contains its own path; recent list stores it.
    window = _window()
    out = tmp_path / "private-folder-name" / "draft.json"
    out.parent.mkdir()
    window.manuscript_view.source_edit.textCursor().insertText("text")
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a: (str(out), ""))
    assert window.manuscript_view.save_document(save_as=True)
    raw = out.read_text(encoding="utf-8")
    for text in ("private-folder-name", str(tmp_path)):
        assert text not in raw and json.dumps(text)[1:-1] not in raw
    stored = json.loads(config_path().read_text(encoding="utf-8"))["recent"]
    assert [Path(entry["path"]) for entry in stored] == [out]
    window.close()

    # Damaged settings file is never overwritten by opening a manuscript.
    damaged = b'{"base_url": "https://example.invalid", '
    config_path().parent.mkdir(parents=True, exist_ok=True)
    config_path().write_bytes(damaged)
    w_damaged = _window()
    w_damaged.manuscript_view.open_path(_save_doc(tmp_path, "a.json", "x", "y"))
    w_damaged.close()
    assert config_path().read_bytes() == damaged


@pytest.mark.parametrize("make", [
    file_io.create_temp_file,
    file_io.create_temp_dir,
    lambda folder, prefix: file_io.atomic_write_bytes(folder / "out.txt", b"text"),
])
def test_a_folder_that_refuses_new_files_is_reported_after_one_try(tmp_path, monkeypatch, make) -> None:
    tries = []

    def refuse(path, *args, **kwargs):
        tries.append(path)
        raise PermissionError(13, "denied", path)

    monkeypatch.setattr(os, "open", refuse)
    monkeypatch.setattr(os, "mkdir", refuse)
    with pytest.raises(PermissionError):
        make(tmp_path, ".prefix.")
    assert len(tries) == 1


def test_only_a_taken_name_is_tried_again_and_not_for_ever(tmp_path, monkeypatch) -> None:
    tries = []

    def taken(path, *args, **kwargs):
        tries.append(path)
        raise FileExistsError(17, "exists", path)

    monkeypatch.setattr(os, "open", taken)
    with pytest.raises(FileExistsError):
        file_io.create_temp_file(tmp_path, ".prefix.")
    assert len(tries) == len(set(tries)) == 64


def test_switch_zoom_scheduled_drop_and_window_close_cancel_lookup(qapp, tmp_path, monkeypatch, preserve_theme) -> None:
    window = _window()
    view = window.manuscript_view
    assert view.open_path(_save_doc(tmp_path, "a.json", "hello", "world"))
    view.source_edit.set_raw_cursor_offset(3)
    writes: list[ClientConfig] = []
    monkeypatch.setattr(ClientConfig, "save", lambda config: writes.append(config))
    assert view.open_path(_save_doc(tmp_path, "b.json", "B", "B"))
    qapp.processEvents()
    assert len(writes) == 1 and writes[0].recent[1].cursor.offset == 3

    before = len(writes)
    for _ in range(3):
        QTest.keyClick(window, Qt.Key.Key_Equal, Qt.KeyboardModifier.ControlModifier)
    assert len(writes) == before
    QTest.qWait(400)
    assert len(writes) == before + 1 and writes[-1].zoom_percent == 130
    QTest.keyClick(window, Qt.Key.Key_Minus, Qt.KeyboardModifier.ControlModifier)
    view.retrieval_bar.memory_check.click()
    assert len(writes) == before + 2 and writes[-1] == window.config
    QTest.keyClick(window, Qt.Key.Key_Minus, Qt.KeyboardModifier.ControlModifier)
    window.close()
    assert writes[-1].zoom_percent == 110 and len(writes) == before + 3

    # Scheduled drop/scroll do not follow document switch or close.
    v_sched = _view(tmp_path)
    calls, pending = [], []
    with monkeypatch.context() as patch:
        patch.setattr(QTimer, "singleShot", lambda delay, context, callback: pending.append(callback))
        patch.setattr(v_sched, "import_files", lambda *_: calls.append("drop"))
        v_sched.restore_work_position({"scroll": {"source": 1}})
        v_sched.source_edit.filesDropped.emit(["old.srt"], "source")
        scroll, drop = pending
        assert v_sched.new_document()
        scroll()
        drop()
        assert not calls
        pending.clear()
        v_sched.source_edit.filesDropped.emit(["closed.srt"], "source")
        (drop,) = pending
        v_sched.close()
        drop()
        assert not calls

    # Window close cancels active terms lookup.
    async def check_close_cancel() -> None:
        started, cancelled = asyncio.Event(), asyncio.Event()

        async def slow_handler(_request: httpx.Request) -> httpx.Response:
            started.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cancelled.set()
                raise
            return httpx.Response(200, json={})

        w_cancel = _window()
        client = ApiClient("https://test", token_provider=lambda: "tok", _test_transport=httpx.MockTransport(slow_handler))
        w_cancel.terms_view.set_api_client(client)
        w_cancel.terms_view.query_edit.setText("今汐")
        w_cancel.terms_view.search_button.click()
        await asyncio.wait_for(started.wait(), timeout=5)
        w_cancel.close()
        await asyncio.wait_for(cancelled.wait(), timeout=5)
        await client.aclose()

    asyncio.run(check_close_cancel())
