"""My terms (reference): the dialog, the workbench panel and what they promise."""
from __future__ import annotations

import os
from pathlib import Path

import httpx
import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QFileDialog, QFrame, QLabel, QPushButton

from wuwaterm_client import manuscript, strings, termbase as tb, theme, translation_memory as tm
from wuwaterm_client.api import ApiClient
from wuwaterm_client.config import ClientConfig
from wuwaterm_client.document.ownership import Document, plan
from wuwaterm_client.document.state import encode
from wuwaterm_client.manuscript import empty_workfile
from wuwaterm_client.ui.main_window import MainWindow
from wuwaterm_client.ui.manuscript_view import ManuscriptView
from wuwaterm_client.ui.termbase_dialog import MyTermsPanel, TermbaseDialog, refusal_text

STAMP = "2026-11-25T00:00:00Z"


@pytest.fixture
def store(tmp_path) -> tb.TermbaseStore:
    return tb.TermbaseStore(tmp_path / "termbase.json", clock=lambda: STAMP)


def fill(
    dialog: TermbaseDialog,
    source: str,
    target: str,
    *,
    direction: str = "en",
    kind: str = "community_term",
    note: str = "",
) -> None:
    dialog.source_edit.setText(source)
    dialog.target_edit.setText(target)
    dialog.note_edit.setText(note)
    dialog.direction_combo.setCurrentIndex(dialog.direction_combo.findData(direction))
    dialog.kind_combo.setCurrentIndex(dialog.kind_combo.findData(kind))


def rows(dialog: TermbaseDialog) -> list[list[str]]:
    model = dialog.table.model()
    return [[str(model.index(r, c).data() or "") for c in range(model.columnCount())] for r in range(model.rowCount())]


def answer(dialog: TermbaseDialog, *replies: bool) -> list[str]:
    asked: list[str] = []
    queue = list(replies)

    def ask(text, _confirm, _keep):
        asked.append(text)
        return queue.pop(0)

    dialog._ask = ask
    return asked


def seeded(store: tb.TermbaseStore) -> tb.TermbaseStore:
    store.add(source="主C", target="main DPS", direction="en", kind="community_term", note="Community role shorthand.")
    store.add(source="今汐", target="Jinhsi", direction="en", kind="do_not_translate")
    store.add(source="burst window", target="爆发窗口", direction="zh", kind="preferred_term")
    return store


def make_view(store: tb.TermbaseStore, requests: list | None = None, memory: tm.TranslationMemory | None = None) -> ManuscriptView:
    seen = requests if requests is not None else []

    async def routed(request):
        seen.append(request)
        return httpx.Response(404, json={"error": {"code": "invalid_request", "message": "not found"}, "request_id": "x"})

    client = ApiClient("https://example.invalid", token_provider=lambda: "test-token", _test_transport=httpx.MockTransport(routed))
    return ManuscriptView(client, None, termbase_store=store, translation_memory=memory)


def open_draft(view: ManuscriptView, tmp_path: Path, source: str, target: str, direction: str, *, doc: Document | None = None) -> Path:
    value = {**empty_workfile(), "source": source, "target": target, "direction": direction}
    if doc is not None:
        value["translation_state"] = encode(doc)
    path = tmp_path / f"draft-{abs(hash((source, target, direction))) % 100000}.wuwaterm"
    manuscript.save_workfile(path, value)
    orig = view.confirm_discard
    view.confirm_discard = lambda: True
    try:
        assert view.open_path(path)
    finally:
        view.confirm_discard = orig
    return path


def open_inspector(view: ManuscriptView, page) -> None:
    view.inspector.setCurrentWidget(page)
    view.set_inspector_visible(True)


# -- the dialog -------------------------------------------------------------------


def test_dialog_reference_note_buddies_refusal_codes_and_size(qapp, store) -> None:
    dialog = TermbaseDialog(store)
    text = dialog.reference_label.text()
    assert strings.TERMBASE_HIT_BADGE in text and strings.TERMBASE_REFERENCE_NOTE in text
    assert all(tok in text for tok in ("不写入稿件", "凭据", "默认不发送", "显式开启", "模型端点或 API 服务端"))
    assert dialog.empty_label.isHidden() is False and dialog.windowTitle() == strings.TERMBASE_DIALOG_TITLE
    assert dialog.minimumSizeHint().height() <= 640

    buddies = {label.buddy() for label in dialog.findChildren(QLabel) if label.buddy() is not None}
    assert {dialog.source_edit, dialog.target_edit, dialog.note_edit, dialog.direction_combo, dialog.kind_combo} <= buddies

    messages = {refusal_text(tb.TermbaseError(code)) for code in tb.TERMBASE_ERROR_CODES}
    assert len(messages) == len(tb.TERMBASE_ERROR_CODES)
    assert refusal_text(OSError("boom")) == strings.TERMBASE_FILE_UNREADABLE_IO


def test_add_edit_and_delete_save_the_local_file_each_time(qapp, store) -> None:
    dialog = TermbaseDialog(store)
    changes: list[int] = []
    dialog.changed.connect(lambda: changes.append(len(store)))

    fill(dialog, "主C", "main DPS", note="role shorthand")
    dialog.submit_button.click()
    fill(dialog, "burst window", "爆发窗口", direction="zh", kind="preferred_term")
    dialog.submit_button.click()
    assert rows(dialog) == [
        ["主C", "main DPS", strings.TERMBASE_DIRECTION_EN, strings.TERMBASE_KIND_COMMUNITY, "role shorthand"],
        ["burst window", "爆发窗口", strings.TERMBASE_DIRECTION_ZH, strings.TERMBASE_KIND_PREFERRED, ""],
    ]
    assert tb.TermbaseStore(store.path).entries == store.entries and len(store) == 2
    assert dialog.source_edit.text() == "" and dialog.notice_label.text() == strings.TERMBASE_NOTICE_ADDED

    dialog.table.selectRow(0)
    dialog.edit_button.click()
    assert dialog.source_edit.text() == "主C" and dialog.submit_button.text() == strings.TERMBASE_UPDATE
    assert dialog.form_title.text() == strings.TERMBASE_EDIT_TITLE.format(id="tb-001")
    dialog.target_edit.setText("primary DPS")
    dialog.kind_combo.setCurrentIndex(dialog.kind_combo.findData("do_not_translate"))
    dialog.submit_button.click()
    assert store.entries[0]["id"] == "tb-001" and store.entries[0]["target"] == "primary DPS"
    assert store.entries[0]["kind"] == "do_not_translate"
    assert dialog.submit_button.text() == strings.TERMBASE_ADD and dialog.notice_label.text() == strings.TERMBASE_NOTICE_UPDATED

    dialog.table.selectRow(1)
    dialog.edit_button.click()
    dialog.target_edit.setText("changed")
    dialog.cancel_edit_button.click()
    assert store.entries[1]["target"] == "爆发窗口" and dialog.source_edit.text() == ""

    asked = answer(dialog, False, True)
    dialog.table.selectRow(1)
    dialog.remove_button.click()
    assert len(store) == 2
    dialog.remove_button.click()
    assert [e["source"] for e in store.entries] == ["主C"]
    assert asked[0] == strings.TERMBASE_REMOVE_CONFIRM.format(source="burst window")
    assert tb.TermbaseStore(store.path).entries == store.entries and changes == [1, 2, 2, 1]


def test_return_key_submits_valid_edits_and_preserves_invalid_typing(qapp, store) -> None:
    dialog = TermbaseDialog(store)
    dialog.show()
    for edit, source in ((dialog.source_edit, "主C"), (dialog.target_edit, "副C"), (dialog.note_edit, "回能")):
        fill(dialog, source, "rendering")
        edit.setFocus()
        QTest.keyClick(edit, Qt.Key.Key_Return)
        assert store.entries[-1]["source"] == source
        assert dialog.submit_button.text() == strings.TERMBASE_ADD and dialog.cancel_edit_button.isHidden()
        assert dialog.source_edit.text() == "" and dialog.target_edit.text() == ""
    assert len(store) == 3

    dialog.table.selectRow(0)
    dialog.edit_button.click()
    dialog.target_edit.setText("main DPS")
    dialog.target_edit.setFocus()
    QTest.keyClick(dialog.target_edit, Qt.Key.Key_Return)
    assert store.entries[0]["target"] == "main DPS" and len(store) == 3
    assert dialog.submit_button.text() == strings.TERMBASE_ADD and dialog.source_edit.text() == ""

    dialog.table.selectRow(0)
    assert dialog.edit_button.isEnabled()
    fill(dialog, "half typed", "")
    dialog.source_edit.setFocus()
    QTest.keyClick(dialog.source_edit, Qt.Key.Key_Return)
    assert dialog.form_error.is_showing()
    assert dialog.form_error.text() == strings.TERMBASE_FIELD_REQUIRED.format(field=strings.TERMBASE_FIELD_TARGET)
    assert dialog.source_edit.text() == "half typed" and dialog.submit_button.text() == strings.TERMBASE_ADD

    broken = store.path.parent / "broken.json"
    broken.write_bytes(b"{")
    assert dialog.import_path(broken) is False and dialog.banner.is_showing()
    dialog.source_edit.setFocus()
    QTest.keyClick(dialog.source_edit, Qt.Key.Key_Return)
    assert dialog.banner.is_showing() and strings.TERMBASE_IMPORT_FAILED in dialog.banner.message_text
    assert dialog.source_edit.text() == "half typed"
    assert not [b for b in dialog.findChildren(QPushButton) if b.autoDefault() or b.isDefault()]
    dialog.close()


def test_form_validation_disk_failure_and_capacity_limit(qapp, store, monkeypatch) -> None:
    dialog = TermbaseDialog(store)
    fill(dialog, "  ", "x")
    dialog.submit_button.click()
    assert dialog.form_error.is_showing() and strings.TERMBASE_FIELD_REQUIRED.format(field=strings.TERMBASE_FIELD_SOURCE) in dialog.form_error.text()
    fill(dialog, "a", "")
    dialog.submit_button.click()
    assert strings.TERMBASE_FIELD_REQUIRED.format(field=strings.TERMBASE_FIELD_TARGET) in dialog.form_error.text()
    dialog.source_edit.setMaxLength(1000)
    fill(dialog, "x" * 121, "t")
    dialog.submit_button.click()
    assert strings.TERMBASE_FIELD_TOO_LONG.format(field=strings.TERMBASE_FIELD_SOURCE, max=120) == dialog.form_error.text()
    assert not store.path.exists() and len(store) == 0

    fill(dialog, "  主C  ", " main DPS ")
    dialog.submit_button.click()
    assert store.entries[0]["source"] == "主C" and store.entries[0]["target"] == "main DPS" and store.entries[0]["note"] == ""

    before = store.path.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", lambda *_a: (_ for _ in ()).throw(OSError(28, "No space left on device")))
        fill(dialog, "c", "d")
        dialog.submit_button.click()
    assert "No space left on device" in dialog.form_error.text() and str(store.path) not in dialog.form_error.text()
    assert store.path.read_bytes() == before and len(rows(dialog)) == 1

    store.replace(tb.validate_termbase({
        "format": tb.TERMBASE_FORMAT, "schema_version": 1, "updated_at": STAMP,
        "entries": [{"id": f"tb-{i:04d}", "source": f"s{i}", "target": "t", "direction": "en", "kind": "community_term",
                     "note": "", "updated_at": STAMP} for i in range(2000)],
    }))
    full_dialog = TermbaseDialog(store)
    fill(full_dialog, "one more", "t")
    full_dialog.submit_button.click()
    assert full_dialog.form_error.text() == strings.TERMBASE_LIST_FULL and len(store) == 2000


def test_import_export_and_unusable_file_recovery(qapp, store, tmp_path, monkeypatch) -> None:
    dialog = TermbaseDialog(store)
    fill(dialog, "keep me", "x")
    dialog.submit_button.click()
    incoming = tb.serialize_termbase(tb.validate_termbase({
        "format": tb.TERMBASE_FORMAT, "schema_version": 1, "updated_at": STAMP,
        "entries": [{"id": "tb-001", "source": "今汐", "target": "Jinhsi", "direction": "en", "kind": "do_not_translate",
                     "note": "", "updated_at": STAMP}],
    }))
    chosen = tmp_path / "terms.json"
    chosen.write_bytes(incoming)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: (str(chosen), ""))
    changes: list[int] = []
    dialog.changed.connect(lambda: changes.append(1))

    asked = answer(dialog, False, True)
    dialog.import_file()
    assert [e["source"] for e in store.entries] == ["keep me"] and not changes
    assert asked == [strings.TERMBASE_REPLACE_PROMPT.format(n=1)]
    dialog.import_file()
    assert [e["source"] for e in store.entries] == ["今汐"] and changes == [1]
    assert tb.TermbaseStore(store.path).entries == store.entries
    assert dialog.notice_label.text() == strings.TERMBASE_NOTICE_IMPORTED.format(n=1) and rows(dialog)[0][0] == "今汐"

    bad = tmp_path / "bad.json"
    bad.write_text(incoming.decode().replace('"direction": "en"', '"direction": "xx"'), encoding="utf-8")
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: (str(bad), ""))
    asked = answer(dialog)
    before = store.path.read_bytes()
    assert dialog.import_file() is False
    assert dialog.banner.is_showing() and strings.TERMBASE_IMPORT_FAILED in dialog.banner.message_text
    assert strings.TERMBASE_ERROR_INVALID_CONTENT in dialog.banner.message_text and "entries[0].direction" in dialog.banner.message_text
    assert store.path.read_bytes() == before and asked == []
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: ("", ""))
    assert dialog.import_file() is False

    # Export writes canonical bytes and surfaces I/O error on missing folder.
    target = tmp_path / "out" / "mine.json"
    target.parent.mkdir()
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (str(target), ""))
    assert dialog.export_file() is True
    assert target.read_bytes() == tb.serialize_termbase(store.termbase) == store.path.read_bytes()
    assert dialog.notice_label.text() == strings.TERMBASE_NOTICE_EXPORTED.format(n=1)
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (str(tmp_path / "missing" / "x.json"), ""))
    assert dialog.export_file() is False and dialog.banner.is_showing()

    # Unusable local file blocks edits until explicit reset or confirmed import.
    unusable = tmp_path / "unusable.json"
    unusable.write_bytes(b'{"format": "wuwaterm-termbase-v1", "schema_version": 1, "entries": []}')
    original = unusable.read_bytes()
    locked = TermbaseDialog(tb.TermbaseStore(unusable, clock=lambda: STAMP))
    assert locked.banner.is_showing() and "不会被覆盖" in locked.banner.message_text
    assert not locked.source_edit.isEnabled() and not locked.submit_button.isEnabled()
    assert not locked.reset_button.isHidden() and not locked.export_button.isEnabled()
    locked.submit_button.click()
    assert unusable.read_bytes() == original
    answer(locked, False, True)
    locked.reset_button.click()
    assert unusable.read_bytes() == original
    locked.reset_button.click()
    assert locked.store.usable and locked.source_edit.isEnabled() and locked.reset_button.isHidden()
    assert tb.TermbaseStore(unusable).entries == []

    # Importing over unusable file names entry count before overwriting.
    corrupt = tmp_path / "corrupt.json"
    corrupt.write_bytes(b"{")
    corrupt_dlg = TermbaseDialog(tb.TermbaseStore(corrupt, clock=lambda: STAMP))
    two = tmp_path / "two.json"
    two.write_bytes(tb.serialize_termbase(tb.validate_termbase({
        "format": tb.TERMBASE_FORMAT, "schema_version": 1, "updated_at": STAMP,
        "entries": [{"id": f"tb-{i:03d}", "source": f"词{i}", "target": f"w{i}", "direction": "en",
                     "kind": "community_term", "note": "", "updated_at": STAMP} for i in (1, 2)],
    })))
    asked = answer(corrupt_dlg, False, True)
    assert corrupt_dlg.import_path(two) is False and corrupt.read_bytes() == b"{"
    assert corrupt_dlg.import_path(two) is True
    assert asked == [strings.TERMBASE_REPLACE_UNUSABLE_PROMPT.format(n=2)] * 2
    assert "2 条" in asked[0] and "空术语表" not in asked[0]
    assert corrupt.read_bytes() == two.read_bytes() and corrupt_dlg.store.usable


# -- the workbench ------------------------------------------------------------------


def test_workbench_termbase_panel_direction_typing_collapse_menu_and_isolation(qapp, store, tmp_path, monkeypatch) -> None:
    requests: list = []
    view = make_view(seeded(store), requests)
    panel = view.my_terms
    assert panel.title_label.text() == strings.TERMBASE_TITLE

    open_draft(view, tmp_path, "今汐是主C，今汐强。", "", "en")
    assert panel.hit_texts() == []
    open_inspector(view, view.reference_scroll)
    assert [m.entry["id"] for m in panel.matches.matches] == ["tb-002", "tb-001"]
    shown = panel.hit_texts()
    assert shown[0].startswith("今汐 → Jinhsi") and strings.TERMBASE_KIND_DO_NOT_TRANSLATE in shown[0]
    assert strings.TERMBASE_HIT_OCCURRENCES.format(n=2) in shown[0]
    assert "主C → main DPS" in shown[1] and "Community role shorthand." in shown[1]
    assert panel.reference_label.text() == strings.TERMBASE_HIT_BADGE
    assert strings.TERMBASE_ENTRY_COUNT.format(n=3) in panel.count_label.text()
    assert strings.TERMBASE_HIT_COUNT.format(n=2) in panel.count_label.text()
    assert panel.basis_label.text() == strings.TERMBASE_MATCH_BASIS.format(direction=strings.TERMBASE_DIRECTION_EN)

    # Switching direction and typing updates hits after debounce (not on every keystroke).
    view.direction_combo.setCurrentIndex(view.direction_combo.findData("zh"))
    QTest.qWait(450)
    assert panel.hit_texts() == [] and panel.notice_label.text() == strings.TERMBASE_HITS_NONE
    assert panel.basis_label.text() == strings.TERMBASE_MATCH_BASIS.format(direction=strings.TERMBASE_DIRECTION_ZH)
    view.source_edit.selectAll()
    view.source_edit.setFocus()
    QTest.keyClicks(view.source_edit, "Open the Burst Window")
    assert panel.matches.matches == ()
    QTest.qWait(450)
    assert [m.entry["id"] for m in panel.matches.matches] == ["tb-003"]
    assert "burst window → 爆发窗口" in panel.hit_texts()[0]

    # Collapse to title line & never widen inspector; >5 hits are capped and counted.
    view.resize(1100, 700)
    view.show()
    open_draft(view, tmp_path, "今汐是主C，守岸人负责回能。", "Jinhsi is the main DPS", "en")
    open_inspector(view, view.reference_scroll)
    QTest.qWait(100)
    assert panel.is_expanded() and panel.isVisible() and len(panel.hit_texts()) == 2
    assert view.reference_scroll.horizontalScrollBar().maximum() == 0
    panel.toggle_button.click()
    assert not panel.is_expanded() and not panel.reference_label.isVisible()
    assert not any(c.isVisible() for c in panel.findChildren(QFrame, "termbaseHit"))
    assert panel.count_label.isVisible() and strings.TERMBASE_HIT_COUNT.format(n=2) in panel.count_label.text()
    panel.toggle_button.click()
    assert panel.is_expanded() and any(c.isVisible() for c in panel.findChildren(QFrame, "termbaseHit"))

    # Empty / unreadable termbase notices.
    assert make_view(tb.TermbaseStore(tmp_path / "a.json")).my_terms.notice_label.text() == strings.TERMBASE_HITS_EMPTY_BASE
    bad = tmp_path / "b.json"
    bad.write_bytes(b"{")
    assert "不会被覆盖" in make_view(tb.TermbaseStore(bad)).my_terms.notice_label.text() and bad.read_bytes() == b"{"

    # Terms never reach network requests or saved manuscript files.
    dialog = TermbaseDialog(store)
    fill(dialog, "SECRET-SURFACE", "SECRET-RENDERING", note="SECRET-NOTE")
    dialog.submit_button.click()
    assert requests == []
    saved_path = view.document_path
    assert saved_path is not None and view.save_document()
    text = saved_path.read_text(encoding="utf-8")
    assert "SECRET" not in text and "termbase" not in text.lower()
    assert "Jinhsi" in text and "main DPS" in text and "Community role shorthand." not in text

    # >5 hits show 5 cards + remainder count.
    many = tb.TermbaseStore(tmp_path / "many.json")
    for i in range(8):
        many.add(source=f"词{i}", target=f"w{i}", direction="en", kind="community_term")
    crowded = MyTermsPanel(many)
    crowded.set_context("".join(f"词{i}" for i in range(8)), "en")
    assert len(crowded.hit_texts()) == 5 and strings.TERMBASE_HITS_MORE.format(n=3) in crowded.notice_label.text()
    view.close()

    # Edit menu opens My Terms dialog.
    opened: list[int] = []
    monkeypatch.setattr(ManuscriptView, "show_termbase_dialog", lambda self: opened.append(1))
    window = MainWindow(config=ClientConfig())
    try:
        edit_menu = next(a.menu() for a in window.menuBar().actions() if a.menu() and a.text() == strings.MENU_EDIT)
        next(a for a in edit_menu.actions() if a.text() == strings.TERMBASE_MENU).trigger()
        assert opened == [1]
    finally:
        window.close()


def test_target_edit_keeps_source_hits_and_dialog_changes_refresh_panel(qapp, store, tmp_path, monkeypatch) -> None:
    view = make_view(seeded(store))
    open_draft(view, tmp_path, "今汐是主C。", "Jinhsi.", "en")
    open_inspector(view, view.reference_scroll)
    hits = view.my_terms.findChildren(QFrame, "termbaseHit")
    assert len(hits) == 2
    assert view.my_terms._text == ""
    assert view._controller.edits.ownership._source is None
    with monkeypatch.context() as patch:
        patch.setattr(tb, "match_termbase", lambda *_: pytest.fail("rematched unchanged source"))
        patch.setattr(view.subtitle_qa_card, "reset", lambda: pytest.fail("reset non-subtitle draft"))
        view.target_edit.selectAll()
        view.target_edit.insertPlainText("A different name.")
        QTest.qWait(450)
        assert view.my_terms.findChildren(QFrame, "termbaseHit") == hits
    view.close()

    fresh_store = tb.TermbaseStore(tmp_path / "fresh.json", clock=lambda: STAMP)
    view2 = make_view(fresh_store)
    open_draft(view2, tmp_path, "今汐在这里", "", "en")
    assert view2.my_terms.hit_texts() == []

    def open_dialog(self):
        fill(self, "今汐", "Jinhsi")
        self.submit_button.click()
        return 0

    monkeypatch.setattr(TermbaseDialog, "exec", open_dialog)
    view2.my_terms.manage_button.click()
    assert [m.entry["source"] for m in view2.my_terms.matches.matches] == ["今汐"]
    assert "今汐 → Jinhsi" in view2.my_terms.hit_texts()[0]
    view2.close()


def _luminance(color: str) -> float:
    r, g, b = (int(color[i:i + 2], 16) / 255 for i in (1, 3, 5))
    lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in (r, g, b)]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _contrast(a: str, b: str) -> float:
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


@pytest.mark.parametrize("scheme", [theme.SCHEME_LIGHT, theme.SCHEME_DARK])
def test_hits_and_dialog_are_legible_and_unclipped_in_both_themes(qapp, store, scheme) -> None:
    tokens = theme.TOKENS_BY_SCHEME[scheme]
    assert _contrast(tokens["text-primary"], tokens["bg-sunken"]) >= 7
    assert _contrast(tokens["text-secondary"], tokens["bg-sunken"]) >= 4.5
    assert "@" not in theme.load_stylesheet(scheme) and "#termbaseHit" in theme.load_stylesheet(scheme)
    qapp.setStyleSheet(theme.load_stylesheet(scheme))
    try:
        panel = MyTermsPanel(seeded(store))
        panel.set_context("今汐是主C，今汐强。", "en")
        panel.setFixedWidth(280)
        panel.show()
        QTest.qWait(50)
        assert panel.isVisible() and panel.hit_texts()
        for label in panel.findChildren(QLabel):
            if label.isVisible() and label.text():
                assert label.width() <= panel.width(), label.text()
                assert label.sizeHint().height() <= label.height() or label.wordWrap(), label.text()
        for card in panel.findChildren(QFrame, "termbaseHit"):
            assert card.geometry().right() <= panel.width() and card.height() >= card.minimumSizeHint().height()
        dialog = TermbaseDialog(seeded(store))
        dialog.resize(640, 560)
        dialog.show()
        QTest.qWait(50)
        for widget in (
            dialog.source_edit, dialog.target_edit, dialog.note_edit, dialog.direction_combo, dialog.kind_combo,
            dialog.submit_button, dialog.import_button, dialog.export_button, dialog.close_button, dialog.table,
        ):
            assert widget.isVisible() and widget.geometry().right() <= dialog.width() and widget.geometry().bottom() <= dialog.height()
            assert widget.width() >= widget.minimumSizeHint().width()
        dialog.close()
        panel.close()
    finally:
        qapp.setStyleSheet("")


def test_promote_to_personal_termbase_prefills_from_editor_and_review(qapp, store, tmp_path, monkeypatch) -> None:
    from wuwaterm_client import semantic_session as sessions

    view = make_view(store)
    source = "椿在城楼。椿停下。"
    target = "Camelia stood on the tower. Camelia stopped."
    open_draft(view, tmp_path, source, target, "en")

    captured: list[dict[str, str]] = []

    def fake_exec(self):
        captured.append({
            "source": self.source_edit.text(),
            "target": self.target_edit.text(),
            "direction": self.direction_combo.currentData(),
            "kind": self.kind_combo.currentData(),
        })
        self.submit_button.click()
        return 1

    monkeypatch.setattr(TermbaseDialog, "exec", fake_exec)

    # 1) Term finding promote (uses replacement_edit when edited)
    report = {
        "request_id": "r-promote", "source_revision": "a" * 64, "target_revision": "b" * 64,
        "rule_version": "review-v2", "matcher_revision": "c" * 64,
        "dictionary": {"schema_version": "1", "source_commit": "d" * 40, "term_count": 1, "revision": "e" * 64},
        "coverage": {"evaluated": 1, "not_evaluated": 0, "rules": ["review.term_pair"]},
        "findings": [{
            "id": "0:1:椿", "rule_id": "review.term_pair", "verdict": "confirmed_conflict",
            "source_span": {"start": 0, "end": 1, "text": "椿"},
            "target_span": {"start": 0, "end": 7, "text": "Camelia"},
            "candidates": [{"candidate_id": "f" * 64, "zh": "椿", "en": "Camellya", "category": "resonator", "sources": []}],
            "candidates_truncated": False,
        }],
        "truncated": False,
    }
    view._show_term_report(report)
    view.terms_track_button.click()
    view.terms_page.findings.setCurrentRow(0)
    view.terms_page.replacement_edit.setText("Camellya")
    assert view.terms_page.promote_term_button.isVisibleTo(view) and view.terms_page.promote_term_button.isEnabled()
    view.terms_page.promote_term_button.click()
    assert captured[-1] == {"source": "椿", "target": "Camellya", "direction": "en", "kind": "preferred_term"}
    assert view.target_edit.raw_text() == target

    # 2) Semantic review detail card promote
    view.set_capabilities(frozenset({"semantic-review-v1"}))
    result = sessions.SegmentResult(
        sent_source=source, sent_target=target, source_core=(0, len(source)), target_core=(0, len(target)),
        report={"status": "complete", "review_version": "semantic-review-v1"},
    )
    result.issues = [sessions.LiveIssue(
        issue={
            "id": "sem-1", "fingerprint": "1" * 32, "category": "term_sense", "confidence": "high",
            "source_span": {"start": 5, "end": 6, "text": "椿"},
            "target_span": {"start": 28, "end": 35, "text": "Camelia"},
            "source_excerpt": "椿", "target_excerpt": "Camelia", "rationale": "r",
            "suggestion": {"target_span": {"start": 28, "end": 35, "text": "Camelia"}, "replacement": "Camellya", "term_effect": "none"},
            "suggestion_withheld": None, "alternatives": [], "segment_index": 0,
        },
        segment_index=0, source_revision=sessions.revision(source), target_revision=sessions.revision(target),
        term_basis={"dictionary_revision": "e" * 64, "matcher_revision": "c" * 64}, result=result,
    )]
    view._session.add(result)
    view._refresh_semantic()
    view.semantic_track_button.click()
    view.semantic_page.semantic_list.setCurrentRow(0)
    assert view.semantic_page.semantic_promote_button.isVisibleTo(view) and view.semantic_page.semantic_promote_button.isEnabled()
    view.semantic_page.semantic_promote_button.click()
    assert captured[-1] == {"source": "椿", "target": "Camellya", "direction": "en", "kind": "preferred_term"}

    # 3) Editor selection promote button
    sc = view.source_edit.textCursor()
    sc.setPosition(2)
    sc.setPosition(4, QTextCursor.MoveMode.KeepAnchor)
    view.source_edit.setTextCursor(sc)
    tc = view.target_edit.textCursor()
    tc.setPosition(17)
    tc.setPosition(26, QTextCursor.MoveMode.KeepAnchor)
    view.target_edit.setTextCursor(tc)
    view.promote_editor_button.click()
    assert captured[-1] == {"source": "城楼", "target": "the tower", "direction": "en", "kind": "preferred_term"}
    view.close()


# -- one-click promotion after a TM confirmation ---------------------------------


def _install_and_edit(view: ManuscriptView, tmp_path: Path, source: str, machine: str, edited: str) -> None:
    doc = Document.seed(source, machine, [dict(start=0, end=len(source), left=0, right=len(machine), drafted=True)])
    open_draft(view, tmp_path, source, machine, "en", doc=doc)
    view.target_edit.selectAll()
    view.target_edit.insertPlainText(edited)
    QTest.qWait(350)


def test_tm_confirmation_promotion_add_update_dismiss_and_exclusions(qapp, store, tmp_path, monkeypatch) -> None:
    memory = tm.TranslationMemory(tmp_path / "tm.sqlite3", clock=lambda: STAMP)
    view = ManuscriptView(ApiClient(None), None, termbase_store=store, translation_memory=memory)
    try:
        # 1) Add new entry from edited confirmation
        _install_and_edit(
            view, tmp_path,
            "我们决定先前往《黑海岸》集合。",
            'We decided to gather at "Dark Coast" first.',
            'We decided to gather at "Black Shores" first.',
        )
        assert view.tm_promote_bar.isHidden()
        view.tm_panel.confirm_button.click()
        assert len(memory) == 1 and not view.tm_promote_bar.isHidden() and len(store) == 0
        assert view.tm_promote_label.text() == strings.TM_PROMOTE_HINT.format(source="黑海岸", target="Black Shores")
        assert view.tm_promote_button.text() == strings.TM_PROMOTE_ADD_BUTTON

        view.tm_promote_button.click()
        assert view.tm_promote_bar.isHidden()
        assert [(e["source"], e["target"], e["kind"]) for e in store.entries] == [("黑海岸", "Black Shores", "preferred_term")]
        assert view.status_label.text() == strings.TM_PROMOTE_DONE_ADD.format(source="黑海岸", target="Black Shores")
        open_inspector(view, view.reference_scroll)
        assert any("黑海岸 → Black Shores" in text for text in view.my_terms.hit_texts())

        # Reconfirming same text offers nothing
        view.tm_panel.confirm_button.click()
        assert view.tm_promote_bar.isHidden() and len(store) == 1

        # 2) Update existing entry in place
        store.add(source="主C", target="Main Carry", direction="en", kind="preferred_term", note="primary role")
        store.add(source="主C", target="Main Attacker", direction="en", kind="community_term", note="alt phrasing")
        _install_and_edit(view, tmp_path, "今汐作为主C出场。", "Jinhsi enters as Main Carry.", "Jinhsi enters as Main DPS.")
        view.tm_panel.confirm_button.click()
        assert not view.tm_promote_bar.isHidden()
        assert view.tm_promote_label.text() == strings.TM_PROMOTE_HINT_UPDATE.format(source="主C", target="Main DPS")
        assert view.tm_promote_button.text() == strings.TM_PROMOTE_UPDATE_BUTTON
        view.tm_promote_button.click()
        assert view.tm_promote_bar.isHidden()
        assert store.entries[1]["target"] == "Main DPS" and store.entries[1]["note"] == "primary role"
        assert store.entries[2]["target"] == "Main Attacker" and store.entries[2]["note"] == "alt phrasing"
        assert view.status_label.text() == strings.TM_PROMOTE_DONE_UPDATE.format(source="主C", target="Main DPS")

        # 3) Dismiss without writing & dialog mutation hides pending offer
        _install_and_edit(view, tmp_path, "共鸣回路", "Resonance Circuit", "Forte Circuit")
        view.tm_panel.confirm_button.click()
        assert not view.tm_promote_bar.isHidden()
        view.tm_promote_dismiss_button.click()
        assert view.tm_promote_bar.isHidden() and len(store) == 3

        _install_and_edit(view, tmp_path, "共鸣回路", "Resonance Circuit", "Forte Circuit")
        view.tm_panel.confirm_button.click()
        assert not view.tm_promote_bar.isHidden()

        def open_dialog(self):
            fill(self, "弹窗里加的词", "dialog entry")
            self.submit_button.click()
            return 0

        monkeypatch.setattr(TermbaseDialog, "exec", open_dialog)
        view.my_terms.manage_button.click()
        assert view.tm_promote_bar.isHidden()
        assert store.entries[-1]["source"] == "弹窗里加的词"

        # 4) Full rewrite offers nothing
        _install_and_edit(
            view, tmp_path,
            "今汐在空中释放技能，对前方造成高额伤害。",
            "Jinhsi casts her skill in mid-air, dealing high damage ahead.",
            "While airborne, Jinhsi unleashes a burst that heavily strikes enemies in front of her.",
        )
        view.tm_panel.confirm_button.click()
        assert view.tm_promote_bar.isHidden()
    finally:
        view.close()

    # 5) Unusable termbase offers nothing and leaves file untouched
    broken_path = tmp_path / "broken.json"
    broken_path.write_bytes(b"{")
    broken_view = ManuscriptView(
        ApiClient(None), None,
        termbase_store=tb.TermbaseStore(broken_path, clock=lambda: STAMP),
        translation_memory=tm.TranslationMemory(tmp_path / "tm2.sqlite3", clock=lambda: STAMP),
    )
    try:
        _install_and_edit(
            broken_view, tmp_path,
            "我们决定先前往《黑海岸》集合。",
            'We decided to gather at "Dark Coast" first.',
            'We decided to gather at "Black Shores" first.',
        )
        broken_view.tm_panel.confirm_button.click()
        assert broken_view.tm_promote_bar.isHidden() and broken_path.read_bytes() == b"{"
    finally:
        broken_view.close()


def _two_segment_tm_view(store: tb.TermbaseStore, memory: tm.TranslationMemory, tmp_path: Path):
    view = ManuscriptView(ApiClient(None), None, termbase_store=store, translation_memory=memory)
    seg_source = "《黑海岸》。"
    machine = 'Visit "Dark Coast".'
    source = seg_source + "\n\n" + "甲" * 2100 + "\n\n" + seg_source
    target = machine + "\n\n" + "乙" * 2100 + "\n\n" + machine
    pairs = plan(Document.reopen(source, target)).proposed
    read = Document.seed(source, target, [
        dict(start=r["source"]["start"], end=r["source"]["end"], left=r["target"]["start"],
             right=r["target"]["end"], drafted=True) for r in pairs
    ])
    open_draft(view, tmp_path, source, target, "en", doc=read)
    view.segments_track_button.click()
    assert view.segments_page.segment_list.count() == 3
    return view, seg_source, machine


def test_same_source_segments_keep_distinct_baselines_across_find_replace_and_machine_undo(qapp, store, tmp_path) -> None:
    memory = tm.TranslationMemory(tmp_path / "tm.sqlite3", clock=lambda: STAMP)
    view, seg_source, machine = _two_segment_tm_view(store, memory, tmp_path)
    try:
        raw = view.target_edit.raw_text()
        second = raw.index(machine, 1)
        view.target_edit.select_raw_span(dict(start=second, end=len(raw), text=raw[second:]))
        view.target_edit.insertPlainText('Visit "Black Shores".')
        QTest.qWait(350)
        view.segments_page.segment_list.setCurrentRow(2)
        view.tm_panel.confirm_button.click()
        assert not view.tm_promote_bar.isHidden()
        view.tm_promote_dismiss_button.click()
        assert view.tm_promote_bar.isHidden() and len(store) == 0

        # Untouched segment 0 offers nothing
        view.segments_page.segment_list.setCurrentRow(0)
        view.tm_panel.confirm_button.click()
        assert view.tm_promote_bar.isHidden() and len(store) == 0

        # Find/replace on segment 0 keeps pre-edit baseline so confirming offers lexical save
        view.find_bar.open_bar(replace=True, side="target")
        view.find_bar.find_query_edit.setText("Dark Coast")
        view.find_bar.find_replace_edit.setText("Black Shores")
        view.find_bar.find_replace_one_button.click()
        QTest.qWait(350)
        view.segments_page.segment_list.setCurrentRow(0)
        view.tm_panel.confirm_button.click()
        assert not view.tm_promote_bar.isHidden()
        assert view.tm_promote_label.text() == strings.TM_PROMOTE_HINT.format(source="黑海岸", target="Black Shores")
    finally:
        view.close()

    # Single-segment machine write undo does not wash another segment's baseline
    from wuwaterm_client.document.ownership import land_over, mark
    from wuwaterm_client.ui.manuscript_view import _WorkbenchHostAdapter

    memory2 = tm.TranslationMemory(tmp_path / "tm2.sqlite3", clock=lambda: STAMP)
    view2, seg_source, machine = _two_segment_tm_view(store, memory2, tmp_path)
    try:
        target = view2.target_edit.raw_text()
        start0 = target.index("Dark Coast")
        view2.target_edit.select_raw_span(dict(start=start0, end=start0 + len("Dark Coast"), text="Dark Coast"))
        view2.target_edit.insertPlainText("Black Shores")
        raw = view2.target_edit.raw_text()
        start2 = raw.index(machine, 1)
        replacement = 'Visit "Black Shores".'
        adapter = _WorkbenchHostAdapter(view2)
        doc = view2._controller.edits.ownership
        scope = doc.source.rindex(seg_source), len(doc.source)
        sent = mark(doc, 1, [scope], over=(start2, start2 + len(machine)))
        landed = land_over(sent, 1, doc.source, *scope, replacement).document
        assert adapter.apply_target_edits(landed, [("target", start2, start2 + len(machine), len(replacement))])
        view2.undo_button.click()
        assert view2.target_edit.raw_text() == raw
        QTest.qWait(350)
        view2.segments_page.segment_list.setCurrentRow(2)
        view2.tm_panel.confirm_button.click()
        assert view2.tm_promote_bar.isHidden() and len(memory2) == 1

        view2.segments_page.segment_list.setCurrentRow(0)
        view2.tm_panel.confirm_button.click()
        assert not view2.tm_promote_bar.isHidden()
        assert view2.tm_promote_label.text() == strings.TM_PROMOTE_HINT.format(source="黑海岸", target="Black Shores")
    finally:
        view2.close()


def test_termbase_dialog_save_and_preview_callback_and_wrong_document_guard(qapp, store, tmp_path) -> None:
    standalone = TermbaseDialog(store)
    try:
        assert standalone.submit_and_preview_button.isHidden()
    finally:
        standalone.close()

    captured: list[tb.TermbaseEntry] = []
    dialog = TermbaseDialog(store, on_save_and_preview=captured.append)
    try:
        assert not dialog.submit_and_preview_button.isHidden()
        fill(dialog, "主C", "main DPS", direction="en", kind="preferred_term")
        dialog.submit_button.click()
        assert len(store) == 1 and captured == []

        fill(dialog, "副C", "sub-DPS", direction="en", kind="preferred_term")
        dialog.submit_and_preview_button.click()
        assert len(store) == 2 and len(captured) == 1
        assert captured[0]["id"] == store.entries[-1]["id"]
        assert (captured[0]["source"], captured[0]["target"]) == ("副C", "sub-DPS")
    finally:
        dialog.close()

    view = make_view(store)
    try:
        open_draft(view, tmp_path, "副C：第一段。\n\n副C：第二段。", "Sub: First.\n\nSub: Second.", "en")
        old_identity = view._current_manuscript_identity()

        view.target_edit.selectAll()
        view.target_edit.insertPlainText("Sub: First edited.\n\nSub: Second.")
        assert view._open_termbase_entry_preview(captured[0], expected_identity=old_identity) is None
        assert view.consistency_card.active_preview is None

        pre_dir_identity = view._current_manuscript_identity()
        view.direction_combo.setCurrentIndex(view.direction_combo.findData("zh"))
        assert view._open_termbase_entry_preview(captured[0], expected_identity=pre_dir_identity) is None
        assert view.consistency_card.active_preview is None

        pre_doc_identity = view._current_manuscript_identity()
        open_draft(view, tmp_path, "副C：另一稿。", "Sub: Other.", "en")
        assert view._open_termbase_entry_preview(captured[0], expected_identity=pre_doc_identity) is None
        assert view.consistency_card.active_preview is None
        assert view.consistency_card.preview_host.isHidden()
        assert view.target_edit.raw_text() == "Sub: Other."
    finally:
        view.close()


def test_dialog_table_model_handles_2000_entries_with_tooltips_and_selection(qapp, store) -> None:
    from PySide6.QtCore import QAbstractTableModel
    from PySide6.QtWidgets import QTableView

    from wuwaterm_client import consistency_lqa as clqa

    store.replace(tb.validate_termbase({
        "format": tb.TERMBASE_FORMAT,
        "schema_version": 1,
        "updated_at": STAMP,
        "entries": [
            {
                "id": f"tb-{i + 1:04d}",
                "source": "星声" if i == 0 else f"词条{i}",
                "target": f"Rendering {i}",
                "direction": "en",
                "kind": "preferred_term",
                "note": f"note-{i}",
                "updated_at": STAMP,
            }
            for i in range(2000)
        ],
    }))
    official = clqa.build_official_term_index([clqa.KnownOfficialTerm(zh="星声", en="Astrite")])
    dialog = TermbaseDialog(store, official_terms=official)
    try:
        assert isinstance(dialog.table, QTableView)
        model = dialog.table.model()
        assert isinstance(model, QAbstractTableModel)
        assert model.rowCount() == 2000 and model.columnCount() == 5
        assert model.index(0, 0).data(Qt.ItemDataRole.UserRole) == "tb-0001"
        assert "Astrite" in str(model.index(0, 0).data(Qt.ItemDataRole.ToolTipRole))
        assert model.index(1999, 4).data(Qt.ItemDataRole.DisplayRole) == "note-1999"
        dialog.table.selectRow(1999)
        dialog.edit_button.click()
        assert dialog.source_edit.text() == "词条1999"
    finally:
        dialog.close()
