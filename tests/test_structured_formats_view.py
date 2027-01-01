"""Windows Qt view tests for structured import/export, displayability, and column switching."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from PySide6.QtWidgets import QDialog, QFileDialog, QMessageBox

from wuwaterm_client.api import ApiClient
from wuwaterm_client.manuscript import empty_workfile, save_workfile
from wuwaterm_client.ui import manuscript_view as view_module
from wuwaterm_client.ui.manuscript_view import ManuscriptView

SRT = "1\r\n00:00:01,000 --> 00:00:03,500\r\n今汐\r\n\r\n2\r\n00:00:04,000 --> 00:00:06,000\r\n天光已明\r\n"


@pytest.fixture(autouse=True)
def _no_unpatched_modal(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args, **_kwargs):
        raise AssertionError("unexpected modal dialog in headless test")

    monkeypatch.setattr(QMessageBox, "exec", refuse)


def _fresh() -> ManuscriptView:
    view = ManuscriptView(ApiClient(None))
    view.new_document()
    return view


def _import_text(view: ManuscriptView, tmp_path: Path, side: str, text: str, name: str) -> bool:
    path = tmp_path / name
    path.write_bytes(text.encode("utf-8"))
    return view.import_files([str(path)], side)


class _FakeColumnsDialog:
    answer = (0, -1)
    accepted = True

    def __init__(self, *_args, **_kwargs) -> None:
        pass

    def exec(self):
        return QDialog.DialogCode.Accepted if self.accepted else QDialog.DialogCode.Rejected

    def selection(self) -> tuple[int, int]:
        return type(self).answer

    def deleteLater(self) -> None:
        pass


def test_drop_import_export_cancel_and_write_failure_preserve_files(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    srt_path = tmp_path / "pv-ep01.srt"
    srt_path.write_bytes(SRT.encode("utf-8"))
    view = _fresh()
    assert view.import_files([str(srt_path)], "source")
    assert view.source_edit.raw_text() == "今汐\n\n天光已明"
    assert view.document_path is None and view.document_dirty

    # Shifted paragraph count refuses BEFORE opening the save dialog.
    assert _import_text(view, tmp_path, "target", "Only one paragraph", "one.txt")
    opened = []
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a: opened.append(1) or ("", ""))
    assert not view.export_structured()
    assert not opened

    # Cancelling the save dialog writes nothing.
    assert _import_text(view, tmp_path, "target", "Jinhsi\n\nDawn", "two.txt")
    # Even equal counts are not evidence for an external translation.
    assert not view.export_structured()
    assert not opened
    edits = view._controller.edits
    assert edits.record_alignment(edits.ownership, "confirm")
    out_path = tmp_path / "pv-ep01-translated.srt"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a: ("", ""))
    assert not view.export_structured()
    assert not out_path.exists()

    # Successful export writes translated SRT; failed write preserves existing file.
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a: (str(out_path), ""))
    assert view.export_structured()
    saved_bytes = out_path.read_bytes()
    assert b"Jinhsi\r\n\r\n2\r\n" in saved_bytes

    monkeypatch.setattr(os, "replace", lambda *_a: (_ for _ in ()).throw(OSError("disk full")))
    assert not view.export_structured()
    assert out_path.read_bytes() == saved_bytes


@pytest.mark.parametrize("filename", ["saved.json", "saved.WuwaTerm"])
def test_json_import_vs_manuscript_open_clears_structured_state(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, filename: str
) -> None:
    kv_path = tmp_path / "strings.json"
    kv_path.write_bytes('{"hero": "今汐"}'.encode("utf-8"))
    view = _fresh()
    assert view.import_files([str(kv_path)], "source")
    assert view.source_edit.raw_text() == "今汐"

    manuscript_path = tmp_path / filename
    payload = empty_workfile()
    payload.update(source="原文", target="译文", direction="zh")
    save_workfile(manuscript_path, payload)
    monkeypatch.setattr(view, "confirm_discard", lambda: True)
    assert view.import_files([str(manuscript_path)], "source")
    assert view.document_path == manuscript_path
    assert (view.source_edit.raw_text(), view.target_edit.raw_text()) == ("原文", "译文")
    # Structured export is unavailable once replaced by a regular manuscript.
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a: (_ for _ in ()).throw(AssertionError))
    assert not view.export_structured()


def test_undisplayable_text_refuses_import_and_preserves_undo_on_column_switch(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Inner BOM is accepted by the JSON parser but rejected by LosslessEditor.can_display.
    bad_json = tmp_path / "bom.json"
    bad_json.write_bytes('{"hero": "\ufeff今汐"}'.encode("utf-8"))
    view = _fresh()
    assert _import_text(view, tmp_path, "source", "existing", "existing.txt")
    assert not view.import_files([str(bad_json)], "source")
    assert view.source_edit.raw_text() == "existing"

    # Column 2 contains \ufffe, which Qt normalizes: column switch must refuse
    # before discarding the current draft or its undo history.
    csv_path = tmp_path / "cols.csv"
    csv_path.write_bytes('speaker,source,other\n今汐,天光已明,"\ufffe"\n'.encode("utf-8"))
    view2 = _fresh()
    assert view2.import_files([str(csv_path)], "source")
    assert view2.source_edit.raw_text() == "天光已明"
    assert view2.import_files([str(tmp_path / "tgt.txt")], "target") is False
    tgt_file = tmp_path / "tgt.txt"
    tgt_file.write_text("Dawn has broken", encoding="utf-8")
    assert view2.import_files([str(tgt_file)], "target")
    assert view2.target_edit.raw_text() == "Dawn has broken"

    monkeypatch.setattr(view_module, "StructuredColumnsDialog", _FakeColumnsDialog)
    _FakeColumnsDialog.accepted = True
    _FakeColumnsDialog.answer = (2, -1)
    assert not view2.choose_structured_columns()
    assert view2.source_edit.raw_text() == "天光已明"
    assert view2.target_edit.raw_text() == "Dawn has broken"
    assert view2.undo_button.isEnabled()
    view2.undo_button.click()
    assert view2.target_edit.raw_text() == ""


def test_column_switch_protects_edited_draft_and_rejects_non_tables(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    csv_path = tmp_path / "cols.csv"
    csv_path.write_bytes("甲,乙,丙\n今汐,天光已明,开场\n长离,棋局已成,过场\n".encode("utf-8"))
    view = _fresh()
    assert view.import_files([str(csv_path)], "source")
    assert view.source_edit.raw_text() == "今汐\n\n长离"

    monkeypatch.setattr(view_module, "StructuredColumnsDialog", _FakeColumnsDialog)
    _FakeColumnsDialog.accepted = True
    _FakeColumnsDialog.answer = (1, -1)
    assert view.choose_structured_columns()
    assert view.source_edit.raw_text() == "天光已明\n\n棋局已成"

    # Edited draft triggers confirmation; declining preserves edits, accepting switches.
    assert _import_text(view, tmp_path, "target", "Opening\n\nTransition", "edited.txt")
    asked = []
    monkeypatch.setattr(view, "_confirm_structured_switch", lambda: asked.append(1) or False)
    _FakeColumnsDialog.answer = (0, -1)
    assert not view.choose_structured_columns()
    assert asked and view.source_edit.raw_text() == "天光已明\n\n棋局已成"

    monkeypatch.setattr(view, "_confirm_structured_switch", lambda: True)
    assert view.choose_structured_columns()
    assert view.source_edit.raw_text() == "今汐\n\n长离"

    # Non-table structured file (SRT) rejects column switch.
    srt_path = tmp_path / "pv.srt"
    srt_path.write_bytes(SRT.encode("utf-8"))
    monkeypatch.setattr(view, "confirm_discard", lambda: True)
    assert view.import_files([str(srt_path)], "source")
    assert not view.choose_structured_columns()


@pytest.mark.parametrize(("name", "text"), [("lines.srt", SRT), ("terms.csv", "source,target\n今汐,Jinhsi\n")])
def test_import_alone_arms_first_structured_draft(qapp, tmp_path, name, text):
    from wuwaterm_client.recovery import load_recovery

    path = tmp_path / "draft-own.json"
    view = ManuscriptView(ApiClient(None), recovery_path=path)
    try:
        assert _import_text(view, tmp_path, "source", text, name)
        assert view._recovery_timer.isActive() and view._recovery_timer.interval() == 1500
        view._recovery_timer.timeout.emit()
        assert view._drafts.wait()
        payload = load_recovery(path).payload
        assert payload["source"] == view._payload["source"]
        assert payload["format_envelope"] == view._payload["format_envelope"]
    finally:
        view.cancel_background_work(clear_recovery_draft=True)


@pytest.mark.parametrize("route", ["import", "cleared", "recovery", "reopen", "missing", "damaged"])
def test_only_verified_table_slots_claim_a_new_translation(qapp, tmp_path, route):
    from wuwaterm_client.document.state import file_fields
    from wuwaterm_client.manuscript import parse_workfile, serialize_workfile
    from wuwaterm_client.recovery import RecoveryState

    view = _fresh()
    edits = view._controller.edits
    if route == "cleared":
        # A complete column seeds units instead of supplying sparse alignments.
        assert _import_text(view, tmp_path, "source", "source,target\n甲,Old\n乙,Two\n", "pairs.csv")
        cursor = view.target_edit.textCursor()
        cursor.setPosition(0)
        cursor.setPosition(5, cursor.MoveMode.KeepAnchor)
        cursor.removeSelectedText()
    elif route == "import":
        assert _import_text(view, tmp_path, "source", "source,target\n甲,\n乙,Two\n", "pairs.csv")
    else:
        assert _import_text(view, tmp_path, "source", "source\ttarget\n甲\t\n乙\tTwo\n", "pairs.tsv")
        draft = route == "recovery"
        value = dict(edits.payload, **file_fields(edits.ownership, draft=draft))
        if draft:
            view._restore_recovery_draft(RecoveryState("valid", payload=value))
        else:
            value = parse_workfile(serialize_workfile(value))
            if route == "missing":
                value["format_envelope"] = None
            elif route == "damaged":
                value["format_envelope"]["source_slots_sha256"] = "0" * 64
            view._replace_document(value)

    verified = route not in ("missing", "damaged")
    assert (edits.payload["format_envelope"] is not None) == verified
    neighbor = edits.ownership.query("memory")[1]["id"]
    view.target_edit.insertPlainText("One\n\n")
    assert view.target_edit.raw_text() == "One\n\nTwo"
    view.undo_button.click()
    assert view.target_edit.raw_text() == "Two"
    view.redo_button.click()
    assert view.target_edit.raw_text() == "One\n\nTwo"
    first, second = edits.ownership.query("memory")
    assert (second["id"], second["target"], second["origin"]) == (neighbor, [5, 8], "imported")
    assert first["confirmed"] is None
    assert first["trusted"] is verified
    assert first["target"] == ([0, 3] if verified else None)
    assert edits.ownership.query("plan")["unresolved"] == ([] if verified else [[0, 1]])
    if verified:
        content, _ = view_module.build_structured_export(edits.ownership, view._structured)
        delimiter = "," if route in ("import", "cleared") else "\t"
        assert content.decode() == "source,target\n甲,One\n乙,Two\n".replace(",", delimiter)
