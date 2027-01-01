"""My terms (reference): the dialog, the workbench panel and what they promise.

Real widgets, offscreen. The store is a real file in a temporary folder; the
only things replaced are the system file pickers and the confirmation box,
which need a person.
"""
from __future__ import annotations

import json

import httpx
import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QFrame, QLabel, QPushButton

from wuwaterm_client import strings
from wuwaterm_client import termbase as tb
from wuwaterm_client import translation_memory as tm
from wuwaterm_client import theme
from wuwaterm_client.api import ApiClient
from wuwaterm_client.config import ClientConfig
from wuwaterm_client.manuscript import empty_workfile
from wuwaterm_client.ui.main_window import MainWindow
from wuwaterm_client.ui.manuscript_view import TRACK_SEGMENTS, ManuscriptView
from wuwaterm_client.ui.termbase_dialog import MyTermsPanel, TermbaseDialog, refusal_text

STAMP = "2026-11-25T00:00:00Z"


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def store(tmp_path) -> tb.TermbaseStore:
    return tb.TermbaseStore(tmp_path / "termbase.json", clock=lambda: STAMP)


def fill(dialog: TermbaseDialog, source: str, target: str, *, direction: str = "en", kind: str = "community_term",
         note: str = "") -> None:
    dialog.source_edit.setText(source)
    dialog.target_edit.setText(target)
    dialog.note_edit.setText(note)
    dialog.direction_combo.setCurrentIndex(dialog.direction_combo.findData(direction))
    dialog.kind_combo.setCurrentIndex(dialog.kind_combo.findData(kind))


def rows(dialog: TermbaseDialog) -> list[list[str]]:
    table = dialog.table
    return [[table.item(r, c).text() for c in range(table.columnCount())] for r in range(table.rowCount())]


def answer(dialog: TermbaseDialog, *replies: bool) -> list[str]:
    asked: list[str] = []
    queue = list(replies)

    def ask(text, _confirm, _keep):
        asked.append(text)
        return queue.pop(0)

    dialog._ask = ask  # the confirmation box needs a person
    return asked


# -- the dialog -------------------------------------------------------------------


def test_the_dialog_says_a_term_is_the_persons_own_reference_and_where_it_lives(qapp, store) -> None:
    dialog = TermbaseDialog(store)
    text = dialog.reference_label.text()
    assert strings.TERMBASE_HIT_BADGE in text and strings.TERMBASE_REFERENCE_NOTE in text
    # Default-off sending: nothing leaves unless the user explicitly opts in;
    # the boundaries that still hold unconditionally are no manuscript write
    # and the separate credential store.
    assert "不写入稿件" in text and "凭据" in text
    assert "默认不发送" in text and "显式开启" in text
    assert "模型端点或 API 服务端" in text
    assert dialog.empty_label.isHidden() is False and dialog.windowTitle() == strings.TERMBASE_DIALOG_TITLE


def test_add_edit_and_delete_save_the_local_file_each_time(qapp, store) -> None:
    dialog = TermbaseDialog(store)
    changes: list[int] = []
    dialog.changed.connect(lambda: changes.append(len(store)))

    fill(dialog, "主C", "main DPS", note="role shorthand")
    dialog._submit()
    fill(dialog, "burst window", "爆发窗口", direction="zh", kind="preferred_term")
    dialog._submit()
    assert rows(dialog) == [["主C", "main DPS", strings.TERMBASE_DIRECTION_EN, strings.TERMBASE_KIND_COMMUNITY, "role shorthand"],
                            ["burst window", "爆发窗口", strings.TERMBASE_DIRECTION_ZH, strings.TERMBASE_KIND_PREFERRED, ""]]
    assert tb.TermbaseStore(store.path).entries == store.entries and len(store) == 2
    assert dialog.source_edit.text() == "" and dialog.notice_label.text() == strings.TERMBASE_NOTICE_ADDED

    # Edit the first entry: the form fills, the button changes, the id stays.
    dialog.table.selectRow(0)
    dialog._edit_selected()
    assert dialog.source_edit.text() == "主C" and dialog.submit_button.text() == strings.TERMBASE_UPDATE
    assert dialog.form_title.text() == strings.TERMBASE_EDIT_TITLE.format(id="tb-001")
    dialog.target_edit.setText("primary DPS")
    dialog.kind_combo.setCurrentIndex(dialog.kind_combo.findData("do_not_translate"))
    dialog._submit()
    assert store.entries[0]["id"] == "tb-001" and store.entries[0]["target"] == "primary DPS"
    assert store.entries[0]["kind"] == "do_not_translate"
    assert dialog.submit_button.text() == strings.TERMBASE_ADD and dialog.notice_label.text() == strings.TERMBASE_NOTICE_UPDATED

    # Cancelling an edit leaves the entry alone.
    dialog.table.selectRow(1)
    dialog._edit_selected()
    dialog.target_edit.setText("changed")
    dialog._cancel_edit()
    assert store.entries[1]["target"] == "爆发窗口" and dialog.source_edit.text() == ""

    # Delete asks first; "keep" deletes nothing, "delete" does and saves.
    asked = answer(dialog, False, True)
    dialog.table.selectRow(1)
    dialog._remove_selected()
    assert len(store) == 2
    dialog._remove_selected()
    assert [e["source"] for e in store.entries] == ["主C"] and asked[0] == strings.TERMBASE_REMOVE_CONFIRM.format(source="burst window")
    assert tb.TermbaseStore(store.path).entries == store.entries
    assert changes == [1, 2, 2, 1]


def test_return_in_a_field_submits_the_form_and_presses_no_button(qapp, store) -> None:
    dialog = TermbaseDialog(store)
    dialog.show()
    for edit, source in ((dialog.source_edit, "主C"), (dialog.target_edit, "副C"), (dialog.note_edit, "回能")):
        fill(dialog, source, "rendering")
        edit.setFocus()
        QTest.keyClick(edit, Qt.Key.Key_Return)
        # Added, selected in the list, and the form is ready for the next one.
        assert store.entries[-1]["source"] == source
        assert dialog.submit_button.text() == strings.TERMBASE_ADD and dialog.cancel_edit_button.isHidden()
        assert dialog.source_edit.text() == "" and dialog.target_edit.text() == ""
    assert len(store) == 3

    # Updating with Return leaves edit mode.
    dialog.table.selectRow(0)
    dialog._edit_selected()
    dialog.target_edit.setText("main DPS")
    dialog.target_edit.setFocus()
    QTest.keyClick(dialog.target_edit, Qt.Key.Key_Return)
    assert store.entries[0]["target"] == "main DPS" and len(store) == 3
    assert dialog.submit_button.text() == strings.TERMBASE_ADD and dialog.source_edit.text() == ""
    dialog.close()


def test_return_on_a_form_that_cannot_be_saved_keeps_the_message_and_the_typing(qapp, store) -> None:
    dialog = TermbaseDialog(store)
    dialog.show()
    fill(dialog, "主C", "main DPS")
    dialog._submit()
    dialog.table.selectRow(0)  # a row is selected, so Edit is enabled
    assert dialog.edit_button.isEnabled()
    fill(dialog, "half typed", "")
    dialog.source_edit.setFocus()
    QTest.keyClick(dialog.source_edit, Qt.Key.Key_Return)
    assert dialog.form_error.is_showing()
    assert dialog.form_error.text() == strings.TERMBASE_FIELD_REQUIRED.format(field=strings.TERMBASE_FIELD_TARGET)
    assert dialog.source_edit.text() == "half typed" and dialog.submit_button.text() == strings.TERMBASE_ADD
    assert len(store) == 1 and store.entries[0]["source"] == "主C"
    # A message on screen survives Return too: no button, the banner's included, is pressed.
    broken = store.path.parent / "broken.json"
    broken.write_bytes(b"{")
    assert dialog.import_path(broken) is False and dialog.banner.is_showing()
    dialog.source_edit.setFocus()
    QTest.keyClick(dialog.source_edit, Qt.Key.Key_Return)
    assert dialog.banner.is_showing() and strings.TERMBASE_IMPORT_FAILED in dialog.banner.message_text
    assert dialog.source_edit.text() == "half typed"
    assert not [b for b in dialog.findChildren(QPushButton) if b.autoDefault() or b.isDefault()]
    dialog.close()


def test_a_form_that_cannot_be_saved_says_why_and_writes_nothing(qapp, store) -> None:
    dialog = TermbaseDialog(store)
    fill(dialog, "  ", "x")
    dialog._submit()
    assert dialog.form_error.is_showing() and strings.TERMBASE_FIELD_REQUIRED.format(field=strings.TERMBASE_FIELD_SOURCE) in dialog.form_error.text()
    fill(dialog, "a", "")
    dialog._submit()
    assert strings.TERMBASE_FIELD_REQUIRED.format(field=strings.TERMBASE_FIELD_TARGET) in dialog.form_error.text()
    dialog.source_edit.setMaxLength(1000)
    fill(dialog, "x" * 121, "t")
    dialog._submit()
    assert strings.TERMBASE_FIELD_TOO_LONG.format(field=strings.TERMBASE_FIELD_SOURCE, max=120) == dialog.form_error.text()
    assert not store.path.exists() and len(store) == 0
    # The note is optional, and fields are trimmed.
    fill(dialog, "  主C  ", " main DPS ")
    dialog._submit()
    assert store.entries[0]["source"] == "主C" and store.entries[0]["target"] == "main DPS" and store.entries[0]["note"] == ""


def test_a_failed_save_keeps_the_list_as_it_was(qapp, store, monkeypatch) -> None:
    import os

    dialog = TermbaseDialog(store)
    fill(dialog, "a", "b")
    dialog._submit()
    before = store.path.read_bytes()
    monkeypatch.setattr(os, "replace", lambda *_a: (_ for _ in ()).throw(OSError(28, "No space left on device")))
    fill(dialog, "c", "d")
    dialog._submit()
    assert "No space left on device" in dialog.form_error.text() and str(store.path) not in dialog.form_error.text()
    assert store.path.read_bytes() == before and rows(dialog) == [["a", "b", strings.TERMBASE_DIRECTION_EN, strings.TERMBASE_KIND_COMMUNITY, ""]]


def test_a_full_termbase_refuses_one_more_entry_in_words(qapp, store) -> None:
    store.replace(tb.validate_termbase({
        "format": tb.TERMBASE_FORMAT, "schema_version": 1, "updated_at": STAMP,
        "entries": [{"id": f"tb-{i:04d}", "source": f"s{i}", "target": "t", "direction": "en", "kind": "community_term",
                     "note": "", "updated_at": STAMP} for i in range(2000)]}))
    dialog = TermbaseDialog(store)
    fill(dialog, "one more", "t")
    dialog._submit()
    assert dialog.form_error.text() == strings.TERMBASE_LIST_FULL and len(store) == 2000


def test_import_replaces_only_after_the_person_agrees_and_refuses_a_bad_file_whole(qapp, store, tmp_path, monkeypatch) -> None:
    dialog = TermbaseDialog(store)
    fill(dialog, "keep me", "x")
    dialog._submit()
    incoming = tb.serialize_termbase(tb.validate_termbase({
        "format": tb.TERMBASE_FORMAT, "schema_version": 1, "updated_at": STAMP,
        "entries": [{"id": "tb-001", "source": "今汐", "target": "Jinhsi", "direction": "en", "kind": "do_not_translate",
                     "note": "", "updated_at": STAMP}]}))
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

    # A refused file changes nothing, names the reason and the location, and does not ask.
    bad = tmp_path / "bad.json"
    bad.write_text(incoming.decode().replace('"direction": "en"', '"direction": "xx"'), encoding="utf-8")
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: (str(bad), ""))
    asked = answer(dialog)
    before = store.path.read_bytes()
    assert dialog.import_file() is False
    assert dialog.banner.is_showing() and strings.TERMBASE_IMPORT_FAILED in dialog.banner.message_text
    assert strings.TERMBASE_ERROR_INVALID_CONTENT in dialog.banner.message_text and "entries[0].direction" in dialog.banner.message_text
    assert store.path.read_bytes() == before and asked == []
    # Cancelling the picker does nothing.
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: ("", ""))
    assert dialog.import_file() is False


def test_export_writes_the_canonical_file_to_the_chosen_path(qapp, store, tmp_path, monkeypatch) -> None:
    dialog = TermbaseDialog(store)
    fill(dialog, "主C", "main DPS")
    dialog._submit()
    target = tmp_path / "out" / "mine.json"
    target.parent.mkdir()
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (str(target), ""))
    assert dialog.export_file() is True
    assert target.read_bytes() == tb.serialize_termbase(store.termbase) == store.path.read_bytes()
    assert dialog.notice_label.text() == strings.TERMBASE_NOTICE_EXPORTED.format(n=1)
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *a, **k: (str(tmp_path / "missing" / "x.json"), ""))
    assert dialog.export_file() is False and dialog.banner.is_showing()


def test_an_unusable_local_file_blocks_edits_and_is_only_replaced_on_purpose(qapp, tmp_path) -> None:
    path = tmp_path / "termbase.json"
    path.write_bytes(b'{"format": "wuwaterm-termbase-v1", "schema_version": 1, "entries": []}')
    original = path.read_bytes()
    dialog = TermbaseDialog(tb.TermbaseStore(path, clock=lambda: STAMP))
    assert dialog.banner.is_showing() and "不会被覆盖" in dialog.banner.message_text
    assert not dialog.source_edit.isEnabled() and not dialog.submit_button.isEnabled()
    assert not dialog.reset_button.isHidden() and not dialog.export_button.isEnabled()
    dialog._submit()
    assert path.read_bytes() == original
    answer(dialog, False, True)
    dialog._reset()
    assert path.read_bytes() == original
    dialog._reset()
    assert dialog.store.usable and dialog.source_edit.isEnabled() and dialog.reset_button.isHidden()
    assert tb.TermbaseStore(path).entries == []


def test_importing_over_an_unusable_file_says_what_will_be_written(qapp, tmp_path) -> None:
    path = tmp_path / "termbase.json"
    path.write_bytes(b"{")
    dialog = TermbaseDialog(tb.TermbaseStore(path, clock=lambda: STAMP))
    chosen = tmp_path / "terms.json"
    chosen.write_bytes(tb.serialize_termbase(tb.validate_termbase({
        "format": tb.TERMBASE_FORMAT, "schema_version": 1, "updated_at": STAMP,
        "entries": [{"id": f"tb-{i:03d}", "source": f"词{i}", "target": f"w{i}", "direction": "en",
                     "kind": "community_term", "note": "", "updated_at": STAMP} for i in (1, 2)]})))
    asked = answer(dialog, False, True)
    assert dialog.import_path(chosen) is False and path.read_bytes() == b"{"
    assert dialog.import_path(chosen) is True
    assert asked == [strings.TERMBASE_REPLACE_UNUSABLE_PROMPT.format(n=2)] * 2
    assert "2 条" in asked[0] and "空术语表" not in asked[0]
    assert path.read_bytes() == chosen.read_bytes() and dialog.store.usable


def test_every_refusal_code_has_its_own_message_and_no_file_content(qapp) -> None:
    messages = {refusal_text(tb.TermbaseError(code)) for code in tb.TERMBASE_ERROR_CODES}
    assert len(messages) == len(tb.TERMBASE_ERROR_CODES)
    assert refusal_text(OSError("boom")) == strings.TERMBASE_FILE_UNREADABLE_IO


def test_every_field_of_the_dialog_is_attached_to_its_label(qapp, store) -> None:
    dialog = TermbaseDialog(store)
    buddies = {label.buddy() for label in dialog.findChildren(QLabel) if label.buddy() is not None}
    assert {dialog.source_edit, dialog.target_edit, dialog.note_edit, dialog.direction_combo, dialog.kind_combo} <= buddies


# -- the workbench ------------------------------------------------------------------


def seeded(store: tb.TermbaseStore) -> tb.TermbaseStore:
    store.add(source="主C", target="main DPS", direction="en", kind="community_term", note="Community role shorthand.")
    store.add(source="今汐", target="Jinhsi", direction="en", kind="do_not_translate")
    store.add(source="burst window", target="爆发窗口", direction="zh", kind="preferred_term")
    return store


def make_view(store: tb.TermbaseStore, requests: list | None = None) -> ManuscriptView:
    seen = requests if requests is not None else []

    async def routed(request):
        seen.append(request)
        return httpx.Response(404, json={"error": {"code": "invalid_request", "message": "not found"}, "request_id": "x"})

    client = ApiClient("https://example.invalid", token_provider=lambda: "test-token", _test_transport=httpx.MockTransport(routed))
    return ManuscriptView(client, None, termbase_store=store)


def install(view: ManuscriptView, source: str, target: str, direction: str) -> None:
    value = empty_workfile()
    value.update(source=source, target=target, direction=direction)
    view._replace_document(value)
    view._refresh_my_terms()


def test_the_workbench_lists_the_terms_found_in_the_source_text_for_the_current_direction(qapp, store) -> None:
    view = make_view(seeded(store))
    panel = view.my_terms
    assert panel.title_label.text() == strings.TERMBASE_TITLE
    install(view, "今汐是主C，今汐强。", "", "en")
    assert panel.hit_texts() == []
    view._open_inspector(view.reference_scroll)
    assert [m.entry["id"] for m in panel.matches.matches] == ["tb-002", "tb-001"]
    shown = panel.hit_texts()
    assert shown[0].startswith("今汐 → Jinhsi") and strings.TERMBASE_KIND_DO_NOT_TRANSLATE in shown[0]
    assert strings.TERMBASE_HIT_OCCURRENCES.format(n=2) in shown[0]
    assert "主C → main DPS" in shown[1] and "Community role shorthand." in shown[1]
    assert panel.reference_label.text() == strings.TERMBASE_HIT_BADGE
    assert strings.TERMBASE_ENTRY_COUNT.format(n=3) in panel.count_label.text()
    assert strings.TERMBASE_HIT_COUNT.format(n=2) in panel.count_label.text()
    assert panel.basis_label.text() == strings.TERMBASE_MATCH_BASIS.format(direction=strings.TERMBASE_DIRECTION_EN)

    # The other direction reads only its own entries.
    view.direction_combo.setCurrentIndex(view.direction_combo.findData("zh"))
    QTest.qWait(450)
    assert panel.hit_texts() == [] and panel.notice_label.text() == strings.TERMBASE_HITS_NONE
    assert panel.basis_label.text() == strings.TERMBASE_MATCH_BASIS.format(direction=strings.TERMBASE_DIRECTION_ZH)
    view.source_edit.selectAll()
    view.source_edit.insertPlainText("Open the Burst Window now")
    QTest.qWait(450)
    assert panel.hit_texts() and "burst window → 爆发窗口" in panel.hit_texts()[0]


def test_target_edit_keeps_source_hits_but_refreshes_consistency(qapp, store, monkeypatch) -> None:
    view = make_view(seeded(store))
    view.set_inspector_visible(True)
    install(view, "今汐是主C。", "Jinhsi.", "en")
    view._open_inspector(view.reference_scroll)
    hits = view.my_terms.findChildren(QFrame, "termbaseHit")
    assert len(hits) == 2
    monkeypatch.setattr(tb, "match_termbase", lambda *_: pytest.fail("rematched unchanged source"))
    monkeypatch.setattr(view.subtitle_qa_card, "reset", lambda: pytest.fail("reset non-subtitle draft"))
    view.target_edit.selectAll()
    view.target_edit.insertPlainText("A different name.")
    edits = view._controller.edits
    assert edits.record_alignment(edits.ownership, "confirm")
    view._refresh_derived()
    view._open_inspector(view.inspector_scroll)
    assert view.my_terms.findChildren(QFrame, "termbaseHit") == hits
    assert view._consistency_scan.snapshot.document.target == "A different name."


def test_typing_in_the_source_updates_the_hits_after_a_pause(qapp, store) -> None:
    view = make_view(seeded(store))
    install(view, "", "", "zh")
    view._open_inspector(view.reference_scroll)
    assert panel_text(view) == strings.TERMBASE_HITS_NONE
    view.source_edit.setFocus()
    QTest.keyClicks(view.source_edit, "Open the burst window")
    assert view.my_terms.matches.matches == ()  # not on every keystroke
    QTest.qWait(450)
    assert [m.entry["id"] for m in view.my_terms.matches.matches] == ["tb-003"]


def panel_text(view: ManuscriptView) -> str:
    return view.my_terms.notice_label.text()


def test_an_empty_or_unreadable_termbase_is_said_in_the_panel(qapp, tmp_path) -> None:
    empty = make_view(tb.TermbaseStore(tmp_path / "a.json"))
    assert panel_text(empty) == strings.TERMBASE_HITS_EMPTY_BASE
    bad = tmp_path / "b.json"
    bad.write_bytes(b"{")
    broken = make_view(tb.TermbaseStore(bad))
    assert "不会被覆盖" in panel_text(broken) and bad.read_bytes() == b"{"


def test_changes_in_the_dialog_reach_the_panel_at_once(qapp, store, monkeypatch) -> None:
    view = make_view(store)
    install(view, "今汐在这里", "", "en")
    assert view.my_terms.hit_texts() == []

    def open_dialog(self):
        fill(self, "今汐", "Jinhsi")
        self._submit()
        return 0

    monkeypatch.setattr(TermbaseDialog, "exec", open_dialog)
    view.my_terms.manage_button.click()
    assert [m.entry["source"] for m in view.my_terms.matches.matches] == ["今汐"]
    assert "今汐 → Jinhsi" in view.my_terms.hit_texts()[0]


def test_the_panel_collapses_to_its_title_line_and_never_widens_the_inspector(qapp, store) -> None:
    view = make_view(seeded(store))
    view.resize(1100, 700)
    view.show()
    install(view, "今汐是主C，守岸人负责回能。", "", "en")
    view._open_inspector(view.reference_scroll)
    QTest.qWait(100)
    panel = view.my_terms
    assert panel.is_expanded() and panel.isVisible() and len(panel.hit_texts()) == 2
    assert view.reference_scroll.horizontalScrollBar().maximum() == 0
    panel.toggle_button.click()
    assert not panel.is_expanded() and not panel.reference_label.isVisible() and not panel._hits_host.isVisible()
    assert panel.count_label.isVisible() and strings.TERMBASE_HIT_COUNT.format(n=2) in panel.count_label.text()
    panel.toggle_button.click()
    assert panel.is_expanded() and panel._hits_host.isVisible()
    # Only a handful of hits are drawn; the rest are counted.
    many = tb.TermbaseStore(store.path.parent / "many.json")
    for i in range(8):
        many.add(source=f"词{i}", target=f"w{i}", direction="en", kind="community_term")
    crowded = MyTermsPanel(many)
    crowded.set_context("".join(f"词{i}" for i in range(8)), "en")
    assert len(crowded.hit_texts()) == 5 and strings.TERMBASE_HITS_MORE.format(n=3) in crowded.notice_label.text()
    view.close()


def test_the_dialog_fits_a_small_workspace(qapp, store) -> None:
    assert TermbaseDialog(store).minimumSizeHint().height() <= 640


def test_the_edit_menu_opens_my_terms(qapp, monkeypatch, tmp_path) -> None:
    opened: list[int] = []
    monkeypatch.setattr(ManuscriptView, "show_termbase_dialog", lambda self: opened.append(1))
    window = MainWindow(config=ClientConfig())
    try:
        edit_menu = next(a.menu() for a in window.menuBar().actions() if a.menu() and a.text() == strings.MENU_EDIT)
        action = next(a for a in edit_menu.actions() if a.text() == strings.TERMBASE_MENU)
        action.trigger()
        assert opened == [1]
    finally:
        window.close()


# -- what a termbase never does, on real widgets --------------------------------------------


def test_terms_never_reach_a_request_or_a_saved_manuscript(qapp, store, tmp_path) -> None:
    requests: list = []
    view = make_view(seeded(store), requests)
    install(view, "今汐是主C", "Jinhsi is the main DPS", "en")
    dialog = TermbaseDialog(store)
    fill(dialog, "SECRET-SURFACE", "SECRET-RENDERING", note="SECRET-NOTE")
    dialog._submit()
    view._refresh_my_terms()
    assert requests == []  # not even a capability probe left because of a term
    saved = tmp_path / "doc.wuwaterm"
    from wuwaterm_client.manuscript import save_workfile

    save_workfile(saved, view._payload)
    text = saved.read_text(encoding="utf-8")
    assert "SECRET" not in text and "termbase" not in text.lower()
    assert "Jinhsi" in text and "main DPS" in text  # the manuscript's own target text is all that is in the file
    assert "Community role shorthand." not in text
    assert [p.name for p in tmp_path.iterdir() if p.suffix == ".wuwaterm"] == ["doc.wuwaterm"]
    assert not hasattr(view._controller, "termbase") and "termbase" not in json.dumps(view._payload).lower()


# -- light and dark -----------------------------------------------------------------------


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
        panel.setFixedWidth(280)  # the narrowest inspector
        panel.show()
        QTest.qWait(50)
        assert panel.isVisible() and panel.hit_texts()
        for label in panel.findChildren(QLabel):
            if label.isVisible() and label.text():
                assert label.width() <= panel.width(), label.text()
                assert label.sizeHint().height() <= label.height() or label.wordWrap(), label.text()
        for card in panel._hits_host.findChildren(QFrame, "termbaseHit"):
            assert card.geometry().right() <= panel.width() and card.height() >= card.minimumSizeHint().height()
        dialog = TermbaseDialog(seeded(store))
        dialog.resize(640, 560)
        dialog.show()
        QTest.qWait(50)
        for widget in (dialog.source_edit, dialog.target_edit, dialog.note_edit, dialog.direction_combo, dialog.kind_combo,
                       dialog.submit_button, dialog.import_button, dialog.export_button, dialog.close_button, dialog.table):
            assert widget.isVisible() and widget.geometry().right() <= dialog.width() and widget.geometry().bottom() <= dialog.height()
            assert widget.width() >= widget.minimumSizeHint().width(), widget.objectName() or type(widget).__name__
        dialog.close()
        panel.close()
    finally:
        qapp.setStyleSheet("")


def test_promote_to_personal_termbase_prefills_from_term_finding_semantic_and_editor(qapp, store, monkeypatch) -> None:
    from PySide6.QtGui import QTextCursor
    from wuwaterm_client import semantic_session as sessions
    from wuwaterm_client.ui.manuscript_view import TRACK_SEMANTIC, TRACK_TERMS

    view = make_view(store)
    source = "椿在城楼。椿停下。"
    target = "Camelia stood on the tower. Camelia stopped."
    install(view, source, target, "en")

    captured: list[dict[str, str]] = []

    def fake_exec(self):
        captured.append({
            "source": self.source_edit.text(),
            "target": self.target_edit.text(),
            "direction": self.direction_combo.currentData(),
            "kind": self.kind_combo.currentData(),
        })
        self._submit()
        return 1

    monkeypatch.setattr(TermbaseDialog, "exec", fake_exec)

    # 1) Term finding promote (uses replacement_edit when edited, else finding target)
    report = {
        "request_id": "r-promote",
        "source_revision": "a" * 64,
        "target_revision": "b" * 64,
        "rule_version": "review-v2",
        "matcher_revision": "c" * 64,
        "dictionary": {"schema_version": "1", "source_commit": "d" * 40, "term_count": 1, "revision": "e" * 64},
        "coverage": {"evaluated": 1, "not_evaluated": 0, "rules": ["review.term_pair"]},
        "findings": [{
            "id": "0:1:椿",
            "rule_id": "review.term_pair",
            "verdict": "confirmed_conflict",
            "source_span": {"start": 0, "end": 1, "text": "椿"},
            "target_span": {"start": 0, "end": 7, "text": "Camelia"},
            "candidates": [{"candidate_id": "f" * 64, "zh": "椿", "en": "Camellya", "category": "resonator", "sources": []}],
            "candidates_truncated": False,
        }],
        "truncated": False,
    }
    view._show_term_report(report)
    view._show_track(TRACK_TERMS)
    view.terms_page.findings.setCurrentRow(0)
    view.terms_page.replacement_edit.setText("Camellya")
    assert view.terms_page.promote_term_button.isVisibleTo(view) and view.terms_page.promote_term_button.isEnabled()
    view.terms_page.promote_term_button.click()
    assert captured[-1] == {"source": "椿", "target": "Camellya", "direction": "en", "kind": "preferred_term"}
    assert store.entries[-1]["source"] == "椿" and store.entries[-1]["target"] == "Camellya"
    assert store.entries[-1]["kind"] == "preferred_term"
    # Promoting to personal termbase never auto-replaces homographs in the manuscript.
    assert view._payload["target"] == target

    # 2) Semantic review detail card promote
    view._controller.reviews.capabilities = frozenset({"semantic-review-v1"})
    result = sessions.SegmentResult(
        sent_source=source,
        sent_target=target,
        source_core=(0, len(source)),
        target_core=(0, len(target)),
        report={"status": "complete", "review_version": "semantic-review-v1"},
    )
    result.issues = [
        sessions.LiveIssue(
            issue={
                "id": "sem-1",
                "fingerprint": "1" * 32,
                "category": "term_sense",
                "confidence": "high",
                "source_span": {"start": 5, "end": 6, "text": "椿"},
                "target_span": {"start": 28, "end": 35, "text": "Camelia"},
                "source_excerpt": "椿",
                "target_excerpt": "Camelia",
                "rationale": "r",
                "suggestion": {
                    "target_span": {"start": 28, "end": 35, "text": "Camelia"},
                    "replacement": "Camellya",
                    "term_effect": "none",
                },
                "suggestion_withheld": None,
                "alternatives": [],
                "segment_index": 0,
            },
            segment_index=0,
            source_revision=sessions.revision(source),
            target_revision=sessions.revision(target),
            term_basis={"dictionary_revision": "e" * 64, "matcher_revision": "c" * 64},
            result=result,
        )
    ]
    view._session.add(result)
    view._refresh_semantic()
    view._show_track(TRACK_SEMANTIC)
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


def _tm_promote_view(store: tb.TermbaseStore, memory: tm.TranslationMemory) -> ManuscriptView:
    return ManuscriptView(ApiClient(None), None, termbase_store=store, translation_memory=memory)


def _install_and_edit(view: ManuscriptView, source: str, machine: str, edited: str) -> None:
    """Open a document holding the machine rendering, then edit the target once.

    Opening through ``_replace_document`` is what captures the pre-edit
    baseline the promotion offer compares against.
    """
    value = empty_workfile()
    value.update(source=source, target=machine, direction="en")
    from wuwaterm_client.document.ownership import Document
    doc = Document.seed(source, machine, [
        dict(start=0, end=len(source), left=0, right=len(machine), drafted=True)])
    view._replace_document(value, None, read=doc)
    view.target_edit.selectAll()
    view.target_edit.insertPlainText(edited)
    view._refresh_tm_panel()


def test_tm_confirmation_offers_one_click_termbase_promotion_and_writes_on_click(qapp, store, tmp_path) -> None:
    memory = tm.TranslationMemory(tmp_path / "tm.sqlite3", clock=lambda: STAMP)
    view = _tm_promote_view(store, memory)
    try:
        _install_and_edit(
            view,
            "我们决定先前往《黑海岸》集合。",
            'We decided to gather at "Dark Coast" first.',
            'We decided to gather at "Black Shores" first.',
        )
        assert view.tm_promote_bar.isHidden()
        view.tm_panel.confirm_button.click()
        assert len(memory) == 1
        # The offer is shown with the pair named, and writing nothing yet.
        assert not view.tm_promote_bar.isHidden()
        assert view.tm_promote_label.text() == strings.TM_PROMOTE_HINT.format(
            source="黑海岸", target="Black Shores")
        assert view.tm_promote_button.text() == strings.TM_PROMOTE_ADD_BUTTON
        assert len(store) == 0

        view.tm_promote_button.click()
        assert view.tm_promote_bar.isHidden()
        assert [(e["source"], e["target"], e["kind"]) for e in store.entries] == [
            ("黑海岸", "Black Shores", "preferred_term")]
        assert view.status_label.text() == strings.TM_PROMOTE_DONE_ADD.format(
            source="黑海岸", target="Black Shores")
        view._open_inspector(view.reference_scroll)
        assert any("黑海岸 → Black Shores" in text for text in view.my_terms.hit_texts())

        # Confirming the same text again offers nothing: it is the new baseline.
        view._refresh_tm_panel()
        view.tm_panel.confirm_button.click()
        assert view.tm_promote_bar.isHidden() and len(store) == 1
    finally:
        view.close()


def test_tm_promotion_offer_updates_an_existing_entry_in_place(qapp, store, tmp_path) -> None:
    store.add(source="主C", target="Main Carry", direction="en", kind="preferred_term", note="primary role")
    store.add(source="主C", target="Main Attacker", direction="en", kind="community_term", note="alt phrasing")
    memory = tm.TranslationMemory(tmp_path / "tm.sqlite3", clock=lambda: STAMP)
    view = _tm_promote_view(store, memory)
    try:
        _install_and_edit(
            view,
            "今汐作为主C出场。",
            "Jinhsi enters as Main Carry.",
            "Jinhsi enters as Main DPS.",
        )
        view.tm_panel.confirm_button.click()
        assert not view.tm_promote_bar.isHidden()
        assert view.tm_promote_label.text() == strings.TM_PROMOTE_HINT_UPDATE.format(
            source="主C", target="Main DPS")
        assert view.tm_promote_button.text() == strings.TM_PROMOTE_UPDATE_BUTTON

        view.tm_promote_button.click()
        assert view.tm_promote_bar.isHidden()
        entries = store.entries
        assert [e["id"] for e in entries] == ["tb-001", "tb-002"]
        assert entries[0]["target"] == "Main DPS" and entries[0]["note"] == "primary role"
        assert entries[1]["target"] == "Main Attacker" and entries[1]["note"] == "alt phrasing"
        assert view.status_label.text() == strings.TM_PROMOTE_DONE_UPDATE.format(
            source="主C", target="Main DPS")
    finally:
        view.close()


def test_tm_promotion_offer_can_be_dismissed_without_writing(qapp, store, tmp_path) -> None:
    memory = tm.TranslationMemory(tmp_path / "tm.sqlite3", clock=lambda: STAMP)
    view = _tm_promote_view(store, memory)
    try:
        _install_and_edit(view, "共鸣回路", "Resonance Circuit", "Forte Circuit")
        view.tm_panel.confirm_button.click()
        assert not view.tm_promote_bar.isHidden()
        view.tm_promote_dismiss_button.click()
        assert view.tm_promote_bar.isHidden()
        assert len(store) == 0 and len(memory) == 1
        assert view.status_label.text() == strings.TM_PANEL_CONFIRMED.format(count=1)
    finally:
        view.close()


def test_no_promotion_offer_for_a_rewrite_or_an_unusable_termbase(qapp, store, tmp_path) -> None:
    memory = tm.TranslationMemory(tmp_path / "tm.sqlite3", clock=lambda: STAMP)
    view = _tm_promote_view(store, memory)
    try:
        _install_and_edit(
            view,
            "今汐在空中释放技能，对前方造成高额伤害。",
            "Jinhsi casts her skill in mid-air, dealing high damage ahead.",
            "While airborne, Jinhsi unleashes a burst that heavily strikes enemies in front of her.",
        )
        view.tm_panel.confirm_button.click()
        assert len(memory) == 1
        assert view.tm_promote_bar.isHidden() and len(store) == 0
    finally:
        view.close()

    broken_path = tmp_path / "broken.json"
    broken_path.write_bytes(b"{")
    broken_store = tb.TermbaseStore(broken_path, clock=lambda: STAMP)
    assert not broken_store.usable
    other_memory = tm.TranslationMemory(tmp_path / "tm2.sqlite3", clock=lambda: STAMP)
    broken_view = _tm_promote_view(broken_store, other_memory)
    try:
        _install_and_edit(
            broken_view,
            "我们决定先前往《黑海岸》集合。",
            'We decided to gather at "Dark Coast" first.',
            'We decided to gather at "Black Shores" first.',
        )
        broken_view.tm_panel.confirm_button.click()
        assert len(other_memory) == 1
        assert broken_view.tm_promote_bar.isHidden()
        assert broken_path.read_bytes() == b"{"
    finally:
        broken_view.close()

# -- review fixes: stale offers, caret race, per-segment baselines --------------------


def test_termbase_dialog_change_hides_a_pending_promotion_offer(qapp, store, tmp_path, monkeypatch) -> None:
    memory = tm.TranslationMemory(tmp_path / "tm.sqlite3", clock=lambda: STAMP)
    view = _tm_promote_view(store, memory)
    try:
        _install_and_edit(
            view,
            "我们决定先前往《黑海岸》集合。",
            'We decided to gather at "Dark Coast" first.',
            'We decided to gather at "Black Shores" first.',
        )
        view.tm_panel.confirm_button.click()
        assert not view.tm_promote_bar.isHidden()

        def open_dialog(self):
            fill(self, "弹窗里加的词", "dialog entry")
            self._submit()
            return 0

        monkeypatch.setattr(TermbaseDialog, "exec", open_dialog)
        view.my_terms.manage_button.click()
        # The dialog changed the termbase, so the pending offer is stale and gone.
        assert view.tm_promote_bar.isHidden()
        assert [(e["source"], e["target"]) for e in store.entries] == [("弹窗里加的词", "dialog entry")]
    finally:
        view.close()


def test_caret_timer_flush_on_confirm_keeps_the_offer_visible(qapp, store, tmp_path) -> None:
    memory = tm.TranslationMemory(tmp_path / "tm.sqlite3", clock=lambda: STAMP)
    view = _tm_promote_view(store, memory)
    try:
        _install_and_edit(view, "共鸣回路", "Resonance Circuit", "Forte Circuit")
        # A caret-follow is pending when the person confirms well inside the
        # 300 ms pause; the confirmation must flush it, not be flashed by it.
        view._caret_timer.start()
        assert view._caret_timer.isActive()
        view.tm_panel.confirm_button.click()
        assert not view._caret_timer.isActive()
        assert not view.tm_promote_bar.isHidden()
        # Even a manual caret-follow for the same segment keeps the offer.
        view._follow_caret()
        assert not view.tm_promote_bar.isHidden()
        assert len(store) == 0
    finally:
        view.close()


def _two_segment_tm_view(store: tb.TermbaseStore, memory: tm.TranslationMemory):
    """A long document whose first and third segments share one source text.

    Short documents pair as a single segment, so the filler paragraph puts
    this over the long-mode threshold and each paragraph is its own segment:
    indexes 0 and 2 then have identical source cores with distinct baselines.
    """
    view = _tm_promote_view(store, memory)
    seg_source = "《黑海岸》。"
    machine = 'Visit "Dark Coast".'
    source = seg_source + "\n\n" + "甲" * 2100 + "\n\n" + seg_source
    target = machine + "\n\n" + "乙" * 2100 + "\n\n" + machine
    value = empty_workfile()
    value.update(source=source, target=target, direction="en")
    from wuwaterm_client.document.ownership import Document, plan
    pairs = plan(Document.reopen(source, target)).proposed
    read = Document.seed(source, target, [
        dict(start=r["source"]["start"], end=r["source"]["end"], left=r["target"]["start"],
             right=r["target"]["end"], drafted=True) for r in pairs])
    view._replace_document(value, None, read=read)
    view._show_track(TRACK_SEGMENTS)
    assert view.segments_page.segment_list.count() == 3
    return view, seg_source, machine


def test_same_source_segments_do_not_share_a_baseline_and_replace_path_still_offers(qapp, store, tmp_path) -> None:

    memory = tm.TranslationMemory(tmp_path / "tm.sqlite3", clock=lambda: STAMP)
    view, seg_source, machine = _two_segment_tm_view(store, memory)
    try:
        # Edit only the third segment and confirm it: its baseline is its own.
        payload_target = view._payload["target"]
        second = payload_target.index(machine, 1)
        view.target_edit.select_raw_span(dict(start=second, end=len(payload_target), text=payload_target[second:]))
        view.target_edit.insertPlainText('Visit "Black Shores".')
        view._refresh_segments()
        view.segments_page.segment_list.setCurrentRow(2)
        view._refresh_tm_panel()
        view.tm_panel.confirm_button.click()
        assert not view.tm_promote_bar.isHidden()
        view.tm_promote_dismiss_button.click()
        assert view.tm_promote_bar.isHidden() and len(store) == 0

        # Confirming the untouched first segment offers nothing.
        view.segments_page.segment_list.setCurrentRow(0)
        view._refresh_tm_panel()
        view.tm_panel.confirm_button.click()
        assert view.tm_promote_bar.isHidden() and len(store) == 0

        # A find/replace-style programmatic rewrite of segment 0 (the entry
        # point FindReplaceBar uses) keeps the pre-edit baseline, so the
        # confirmation after it still offers the lexical save.
        raw = view._payload["target"]
        start = raw.index("Dark Coast")
        changed = raw[:start] + "Black Shores" + raw[start + len("Dark Coast"):]
        view._apply_edit({"target": changed}, edits=[("target", start, start + len("Dark Coast"), len("Black Shores"))])
        view._refresh_segments()
        view.segments_page.segment_list.setCurrentRow(0)
        view._refresh_tm_panel()
        view.tm_panel.confirm_button.click()
        assert not view.tm_promote_bar.isHidden()
        assert view.tm_promote_label.text() == strings.TM_PROMOTE_HINT.format(
            source="黑海岸", target="Black Shores")
    finally:
        view.close()


def test_single_segment_machine_write_does_not_wash_another_segments_baseline(qapp, store, tmp_path) -> None:
    from wuwaterm_client.ui.manuscript_view import _WorkbenchHostAdapter

    memory = tm.TranslationMemory(tmp_path / "tm.sqlite3", clock=lambda: STAMP)
    view, seg_source, machine = _two_segment_tm_view(store, memory)
    try:
        # The person edits segment 0 (unconfirmed) …
        target = view._payload["target"]
        start0 = target.index("Dark Coast")
        view.target_edit.select_raw_span(dict(start=start0, end=start0 + len("Dark Coast"), text="Dark Coast"))
        view.target_edit.insertPlainText("Black Shores")
        # … then a run/machine write lands on segment 2 only.
        raw = view._payload["target"]
        start2 = raw.index(machine, 1)
        replacement = 'Visit "Black Shores".'
        changed = raw[:start2] + replacement + raw[start2 + len(machine):]
        adapter = _WorkbenchHostAdapter(view)
        from wuwaterm_client.document.ownership import land_over, mark
        doc = view._controller.edits.ownership
        scope = doc.source.rindex(seg_source), len(doc.source)
        sent = mark(doc, 1, [scope], over=(start2, start2 + len(machine)))
        landed = land_over(sent, 1, doc.source, *scope, replacement).document
        assert landed.target == changed
        assert adapter.apply_target_edits(
            landed, [("target", start2, start2 + len(machine), len(replacement))])
        # Undoing the run restores the original owner. Confirming its unchanged
        # text must not offer the inverse of the machine edit as a personal term.
        view._undo_replace()
        assert view._payload["target"] == raw
        view._refresh_segments()
        view.segments_page.segment_list.setCurrentRow(2)
        view._refresh_tm_panel()
        view.tm_panel.confirm_button.click()
        assert view.tm_promote_bar.isHidden()
        assert len(memory) == 1

        view._refresh_segments()
        view.segments_page.segment_list.setCurrentRow(0)
        view._refresh_tm_panel()
        view.tm_panel.confirm_button.click()
        assert not view.tm_promote_bar.isHidden()
        assert view.tm_promote_label.text() == strings.TM_PROMOTE_HINT.format(
            source="黑海岸", target="Black Shores")
    finally:
        view.close()


def test_termbase_dialog_save_and_preview_callback_and_wrong_document_guard(qapp, store) -> None:
    # Standalone dialog hides save-and-preview; manuscript context shows it.
    standalone = TermbaseDialog(store)
    try:
        assert standalone.submit_and_preview_button.isHidden()
    finally:
        standalone.close()

    captured: list[tb.TermbaseEntry] = []
    dialog = TermbaseDialog(store, on_save_and_preview=captured.append)
    try:
        assert not hasattr(dialog, "save_and_preview_requested")
        assert not hasattr(dialog, "saved_preview_entry")
        assert not dialog.submit_and_preview_button.isHidden()
        fill(dialog, "主C", "main DPS", direction="en", kind="preferred_term")
        # Ordinary submit saves entry without firing save-and-preview callback.
        dialog._submit()
        assert len(store) == 1 and captured == []

        # Save-and-preview saves entry, closes dialog, and passes exact saved entry identity.
        fill(dialog, "副C", "sub-DPS", direction="en", kind="preferred_term")
        dialog._submit_and_preview()
        assert len(store) == 2
        assert len(captured) == 1
        assert captured[0]["id"] == store.entries[-1]["id"]
        assert captured[0]["source"] == "副C"
        assert captured[0]["target"] == "sub-DPS"
    finally:
        dialog.close()

    # Identity callback guards: switching doc, editing revision, or changing direction drops stale preview callback.
    view = make_view(store)
    try:
        install(view, "副C：第一段。\n\n副C：第二段。", "Sub: First.\n\nSub: Second.", "en")
        old_identity = view._current_manuscript_identity()

        # 1. Editing the same draft bumps revision -> old identity rejected.
        edited = {"target": "Sub: First edited.\n\nSub: Second."}
        outcome = view._controller.edits.apply_edit(edited)
        view._finish(outcome, editors=True)
        assert view._open_termbase_entry_preview(captured[0], expected_identity=old_identity) is None
        assert view.consistency_card.active_preview is None

        # 2. Flipping direction -> previous identity rejected.
        pre_dir_identity = view._current_manuscript_identity()
        view.direction_combo.setCurrentIndex(view.direction_combo.findData("zh"))
        assert view._open_termbase_entry_preview(captured[0], expected_identity=pre_dir_identity) is None
        assert view.consistency_card.active_preview is None

        # 3. Switching to another document -> previous identity rejected.
        pre_doc_identity = view._current_manuscript_identity()
        other = empty_workfile()
        other.update(source="副C：另一稿。", target="Sub: Other.", direction="en")
        view._replace_document(other, None)
        assert view._open_termbase_entry_preview(captured[0], expected_identity=pre_doc_identity) is None
        assert view.consistency_card.active_preview is None
        assert view.consistency_card.preview_host.isHidden()
        assert view.target_edit.raw_text() == "Sub: Other."
    finally:
        view.close()
