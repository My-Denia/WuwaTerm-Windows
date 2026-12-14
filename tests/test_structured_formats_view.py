"""The workbench side of the structured formats: drop, export and column switch.

``test_structured_formats.py`` proves the adapters are lossless and fail closed;
this file proves the view actually uses them — a dropped ``.srt``/``.csv``/
key-value ``.json`` replaces the document, the export writes the original
skeleton with the translation in it, and a column switch never silently throws
away a draft the owner already worked on.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from wuwaterm_client import strings
from wuwaterm_client.api import ApiClient
from wuwaterm_client.manuscript import empty_workfile
from wuwaterm_client.ui import manuscript_view as view_module
from wuwaterm_client.ui.manuscript_view import ManuscriptView

SRT = "\ufeff1\r\n00:00:01,000 --> 00:00:03,500 X1:100 X2:600\r\n今汐站在今州城头\r\n\r\n2\r\n00:00:04,000 --> 00:00:06,000\r\n天光已明\r\n"


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def _no_unpatched_modal(monkeypatch: pytest.MonkeyPatch) -> None:
    """A modal dialog nobody answered would hang a headless run: fail instead."""

    def refuse(*_args, **_kwargs):
        raise AssertionError("unexpected modal dialog in this headless test")

    monkeypatch.setattr(QMessageBox, "exec", refuse)


def _view(source: str = "src", target: str = "tgt") -> ManuscriptView:
    view = ManuscriptView(ApiClient(None))
    value = empty_workfile()
    value.update(source=source, target=target, direction="zh")
    view._set_payload(value)
    view._saved_payload = json.loads(json.dumps(view._payload))
    return view


def _fresh() -> ManuscriptView:
    view = ManuscriptView(ApiClient(None))
    view._set_payload(empty_workfile())
    view._saved_payload = empty_workfile()
    return view


def test_a_dropped_srt_replaces_the_document_and_keeps_its_skeleton(qapp, tmp_path: Path) -> None:
    path = tmp_path / "pv-ep01.srt"
    path.write_bytes(SRT.encode("utf-8"))
    view = _fresh()
    assert view.import_files([str(path)], "source")
    assert view.source_edit.raw_text() == "今汐站在今州城头\n\n天光已明"
    assert view.target_edit.raw_text() == ""
    assert view.document_path is None
    # Nothing of the import is on disk: leaving asks before it is thrown away.
    assert view.document_dirty
    assert view._workspace.structured is not None
    assert view.status_label.text() == strings.IMPORT_STRUCTURED_DONE.format(
        kind=strings.STRUCTURED_KIND_LABELS["srt"], segments=2
    )


def test_a_dropped_key_value_json_is_imported_while_a_manuscript_still_opens(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key_value = tmp_path / "strings.json"
    key_value.write_bytes('{"id": 9007199254740993, "hero": "今汐"}'.encode())
    view = _fresh()
    assert view.import_files([str(key_value)], "source")
    assert view.source_edit.raw_text() == "今汐"
    assert view._workspace.structured is not None

    manuscript = tmp_path / "saved.json"
    value = empty_workfile()
    value.update(source="原文", target="译文", direction="zh")
    from wuwaterm_client.manuscript import save_workfile

    save_workfile(manuscript, value)
    # Opening a manuscript replaces the imported draft, so leaving asks first
    # (the question itself is covered where ``confirm_discard`` lives).
    monkeypatch.setattr(view, "confirm_discard", lambda: True)
    assert view.import_files([str(manuscript)], "source")
    assert view.document_path == manuscript
    assert view._workspace.structured is None


def test_export_writes_the_original_srt_with_the_translation(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "pv-ep01.srt"
    path.write_bytes(SRT.encode("utf-8"))
    view = _fresh()
    assert view.import_files([str(path)], "source")
    view._replace_side("target", "Jinhsi stands atop Jinzhou\n\nDawn has broken")
    target = tmp_path / "pv-ep01-translated.srt"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a: (str(target), ""))
    assert view.export_structured()
    # Bytes, not text: ``read_text`` would fold the CRLF this export must keep.
    assert target.read_bytes() == (("\ufeff" + "\r\n".join([
        "1",
        "00:00:01,000 --> 00:00:03,500 X1:100 X2:600",
        "Jinhsi stands atop Jinzhou",
        "",
        "2",
        "00:00:04,000 --> 00:00:06,000",
        "Dawn has broken",
        "",
    ])).encode("utf-8"))
    assert view.status_label.text() == strings.MANUSCRIPT_EXPORT_STRUCTURED_DONE.format(
        kind=strings.STRUCTURED_KIND_LABELS["srt"]
    )


def test_a_shifted_draft_is_refused_before_any_file_is_written(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "pv-ep01.srt"
    path.write_bytes(SRT.encode("utf-8"))
    view = _fresh()
    assert view.import_files([str(path)], "source")
    # One paragraph for two cues: exporting would shift the second cue's text.
    view._replace_side("target", "Only one paragraph")
    target = tmp_path / "never-written.srt"
    opened: list[int] = []

    def dialog(*_args):
        opened.append(1)
        return str(target), ""

    monkeypatch.setattr(QFileDialog, "getSaveFileName", dialog)
    assert not view.export_structured()
    assert not target.exists()
    assert not opened  # refused before the picker, so nothing could be overwritten
    assert view.status_label.text() == strings.MANUSCRIPT_EXPORT_STRUCTURED_FAILED.format(
        reason=strings.STRUCTURED_ERRORS["structured_export_alignment_mismatch"]
    )


def test_export_without_an_imported_skeleton_says_so_and_writes_nothing(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    view = _view()
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a: (_ for _ in ()).throw(AssertionError))
    assert not view.export_structured()
    assert view.status_label.text() == strings.MANUSCRIPT_EXPORT_STRUCTURED_NONE


class _FakeColumnsDialog:
    """The column picker, answered without a window."""

    answer = (0, -1)
    accepted = True

    def __init__(self, *_args, **_kwargs) -> None:
        pass

    def exec(self):
        from PySide6.QtWidgets import QDialog

        return QDialog.DialogCode.Accepted if self.accepted else QDialog.DialogCode.Rejected

    def selection(self) -> tuple[int, int]:
        return type(self).answer

    def deleteLater(self) -> None:  # the view releases the picker itself
        pass


def test_switching_columns_reports_the_new_source_and_protects_edits(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # No header names a known column role, so the importer starts on the first
    # text column and switching is a real change of what gets translated.
    path = tmp_path / "cols.csv"
    path.write_bytes("甲,乙,丙\n今汐,天光已明,开场\n长离,棋局已成,过场\n".encode())
    view = _fresh()
    assert view.import_files([str(path)], "source")
    assert view.source_edit.raw_text() == "今汐\n\n长离"

    monkeypatch.setattr(view_module, "StructuredColumnsDialog", _FakeColumnsDialog)
    _FakeColumnsDialog.answer = (1, -1)
    # Untouched import: no question, the new column becomes the translatable one.
    assert view.choose_structured_columns()
    assert view.source_edit.raw_text() == "天光已明\n\n棋局已成"
    assert view._workspace.structured.source_col_index == 1
    assert view.target_edit.raw_text() == ""

    # An edited draft is not thrown away silently: the switch asks first.
    view._replace_side("target", "Opening\n\nTransition")
    asked: list[int] = []
    monkeypatch.setattr(view, "_confirm_structured_switch", lambda: asked.append(1) or False)
    _FakeColumnsDialog.answer = (0, -1)
    assert not view.choose_structured_columns()
    assert asked and view.source_edit.raw_text() == "天光已明\n\n棋局已成"
    assert view.target_edit.raw_text() == "Opening\n\nTransition"

    # Saying yes switches and says how many paragraphs it now holds.
    monkeypatch.setattr(view, "_confirm_structured_switch", lambda: True)
    assert view.choose_structured_columns()
    assert view.source_edit.raw_text() == "今汐\n\n长离"
    assert view.status_label.text() == strings.STRUCTURED_COLUMNS_DONE.format(count=2)


def test_importing_a_text_the_editors_cannot_show_leaves_the_draft_alone(
    qapp, tmp_path: Path
) -> None:
    # The adapter accepts the BOM; the real editor is what refuses it.
    path = tmp_path / "strings.json"
    path.write_bytes('{"hero": "\ufeff今汐"}'.encode("utf-8"))
    view = _view()
    assert not view.import_files([str(path)], "source")
    assert view.status_label.text() == strings.MANUSCRIPT_UNSUPPORTED_TEXT
    assert view.source_edit.raw_text() == "src" and view.target_edit.raw_text() == "tgt"
    assert view._workspace.structured is None


def test_switching_to_a_column_the_editors_cannot_show_keeps_draft_and_history(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Column 2 holds a byte-swapped BOM, which QTextDocument rewrites; the
    # importer only reads column 1, so the switch is what meets it.
    path = tmp_path / "cols.csv"
    path.write_bytes('speaker,source,other\n今汐,天光已明,"\ufffe"\n'.encode("utf-8"))
    view = _fresh()
    assert view.import_files([str(path)], "source")
    envelope = view._workspace.structured
    assert view.source_edit.raw_text() == "天光已明"
    # A translation gives the draft an undo history worth preserving.
    assert view._replace_side("target", "Dawn has broken")
    assert view._controller.can_undo()
    before = json.loads(json.dumps(view._payload))
    edits = view.target_edit.raw_text()

    monkeypatch.setattr(view_module, "StructuredColumnsDialog", _FakeColumnsDialog)
    _FakeColumnsDialog.answer = (2, -1)
    assert not view.choose_structured_columns()
    assert view.status_label.text() == strings.MANUSCRIPT_UNSUPPORTED_TEXT
    # Nothing was cleared: the draft, its skeleton and its undo history stand.
    assert view._payload == before
    assert view.source_edit.raw_text() == "天光已明" and view.target_edit.raw_text() == edits
    assert view._workspace.structured is envelope
    assert view._controller.can_undo()
    view._undo_replace()
    assert view.target_edit.raw_text() == ""


def test_column_switch_refuses_a_draft_that_is_not_a_table(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    view = _view()
    monkeypatch.setattr(view_module, "StructuredColumnsDialog", _FakeColumnsDialog)
    assert not view.choose_structured_columns()
    assert view.status_label.text() == strings.STRUCTURED_COLUMNS_NOT_TABLE

    path = tmp_path / "pv.srt"
    path.write_bytes(SRT.encode("utf-8"))
    assert view.import_files([str(path)], "source")
    assert not view.choose_structured_columns()
    assert view.status_label.text() == strings.STRUCTURED_COLUMNS_NOT_TABLE


def test_a_csv_partial_target_column_survives_the_import_and_its_export(
    qapp, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "terms.tsv"
    path.write_bytes("id\toriginal\ttranslated\tnote\n1\t今汐\tJinhsi\t主角\n2\t声骸\t\t术语\n".encode())
    view = _fresh()
    assert view.import_files([str(path)], "source")
    assert view.target_edit.raw_text() == "Jinhsi"
    assert view._payload["alignments"] is not None
    target = tmp_path / "terms-translated.tsv"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_a: (str(target), ""))
    # The half-filled column still lines up row for row.
    assert view.export_structured()
    assert target.read_bytes() == (
        "id\toriginal\ttranslated\tnote\n1\t今汐\tJinhsi\t主角\n2\t声骸\t\t术语\n"
    ).encode("utf-8")
