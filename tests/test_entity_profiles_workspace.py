"""Entity profiles (v7) in the workbench: edit, undo, save, open, recovery."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from PySide6.QtWidgets import QFileDialog, QMessageBox

from wuwaterm_client import manuscript, strings
from wuwaterm_client.api import ApiClient
from wuwaterm_client.manuscript import empty_workfile, load_workfile, save_workfile
from wuwaterm_client.recovery import load_recovery
from wuwaterm_client.services.workspace_io import build_prose_export, has_recovery_content
from wuwaterm_client.ui.entity_profiles_dialog import EntityProfilesDialog
from wuwaterm_client.ui.manuscript_view import ManuscriptView
from wuwaterm_client.ui.structured_columns_dialog import StructuredColumnsDialog

PROFILE = {"name": "今汐", "rendering": "Jinhsi", "pronoun": "she", "address": ""}


def _legacy_file(version: int, **fields) -> dict:
    value = {
        "format": f"wuwaterm-manuscript-v{version}", "source": "今汐", "target": "Jinhsi",
        "direction": "zh", "alignments": None, "choices": [], "history": [],
        "semantic_decisions": [], "semantic_texts": [], "semantic_history": [],
        "segments": [], "segment_choice_history": [], "progress": {"current": None, "completed": []},
        "review_features": [], "format_envelope": None, "paragraph_protection": [],
    }
    return {**value, **fields}


def _open_clean(view: ManuscriptView, tmp_path: Path, name: str = "base.wuwaterm", **extra) -> Path:
    path = tmp_path / name
    save_workfile(path, {**empty_workfile(), "source": "今汐", "target": "Jinhsi", "direction": "zh", **extra})
    assert view.open_path(path)
    return path


def _accept_with(monkeypatch, profile: dict | None = None, *, clear: bool = False) -> None:
    def fake_exec(dialog: EntityProfilesDialog) -> int:
        if clear:
            dialog.clear_profiles()
        elif profile is not None:
            dialog.add_profile(profile)
        dialog.accept()
        return dialog.result()

    monkeypatch.setattr(EntityProfilesDialog, "exec", fake_exec)


def _saved_copy(view: ManuscriptView, path: Path, monkeypatch) -> dict:
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_args: (str(path), ""))
    assert view.save_document(save_as=True)
    return load_workfile(path)


def test_profiles_recovery_content_and_prose_export_isolation() -> None:
    assert has_recovery_content({**empty_workfile(), "entity_profiles": [dict(PROFILE)]})
    assert not has_recovery_content(empty_workfile())
    payload = {**empty_workfile(), "source": "今汐", "target": "Jinhsi", "direction": "zh", "entity_profiles": [dict(PROFILE)]}
    assert build_prose_export(payload) == "今汐\n\n---\n\nJinhsi".encode("utf-8")


def test_profile_edit_undo_redo_save_and_parts_preservation(qapp, tmp_path: Path, monkeypatch) -> None:
    view = ManuscriptView(ApiClient(None))
    _open_clean(view, tmp_path)
    _accept_with(monkeypatch, {**PROFILE, "name": " 今汐 "})
    view.edit_entity_profiles()
    assert view.document_dirty
    assert view.status_label.text() == strings.ENTITY_PROFILES_SAVED.format(count=1)

    view.undo_button.click()
    assert not view.document_dirty
    assert _saved_copy(view, tmp_path / "undone.wuwaterm", monkeypatch)["entity_profiles"] == []

    view.redo_button.click()
    saved = _saved_copy(view, tmp_path / "v8.wuwaterm", monkeypatch)
    assert not view.document_dirty
    assert saved["format"] == manuscript.WORKFILE_FORMAT_V8
    assert saved["entity_profiles"] == [dict(PROFILE)]
    assert (saved["segments"], saved["segment_choice_history"], saved["progress"]) == (
        [], [], {"current": None, "completed": []},
    )
    view.close()


def test_opening_v7_v6_and_bad_v7_files_restores_or_preserves_profiles(qapp, tmp_path: Path, monkeypatch) -> None:
    v7_path = tmp_path / "v7.wuwaterm"
    v7_path.write_text(json.dumps(_legacy_file(7, entity_profiles=[PROFILE])), encoding="utf-8")
    prot = {"target_index": 0, "target_hash": hashlib.sha256(b"Jinhsi").hexdigest(),
            "origin": "manual", "source_hash": None, "direction": None}
    v6_path = tmp_path / "v6.wuwaterm"
    v6_path.write_text(json.dumps(_legacy_file(6, paragraph_protection=[prot])), encoding="utf-8")

    view = ManuscriptView(ApiClient(None))
    assert view.open_path(v7_path) and not view.document_dirty
    assert _saved_copy(view, tmp_path / "check-v7.wuwaterm", monkeypatch)["entity_profiles"] == [dict(PROFILE)]

    # Opening a bad v7 file keeps the currently open manuscript and its profiles intact.
    bad = tmp_path / "bad.wuwaterm"
    bad_val = _legacy_file(7, entity_profiles=[{**PROFILE, "name": " 未裁剪"}])
    bad.write_text(json.dumps(bad_val, ensure_ascii=False), encoding="utf-8", newline="\n")
    assert not view.open_path(bad)
    assert _saved_copy(view, tmp_path / "after-bad.wuwaterm", monkeypatch)["entity_profiles"] == [dict(PROFILE)]

    # Opening v6 resets profiles while preserving paragraph protection.
    assert view.open_path(v6_path)
    saved_v6 = _saved_copy(view, tmp_path / "check-v6.wuwaterm", monkeypatch)
    assert saved_v6["entity_profiles"] == [] and saved_v6["paragraph_protection"]
    view.close()


def test_empty_and_cleared_v7_profiles_dirty_state_and_confirm_discard(qapp, tmp_path: Path, monkeypatch) -> None:
    empty_p = tmp_path / "empty-profiles.wuwaterm"
    empty_p.write_text(json.dumps(_legacy_file(7, entity_profiles=[]), ensure_ascii=False), encoding="utf-8")
    view = ManuscriptView(ApiClient(None))
    assert view.open_path(empty_p) and not view.document_dirty
    _accept_with(monkeypatch, PROFILE)
    view.edit_entity_profiles()
    assert view.document_dirty
    view.undo_button.click()
    assert not view.document_dirty

    one_p = tmp_path / "one-profile.wuwaterm"
    one_p.write_text(json.dumps(_legacy_file(7, entity_profiles=[PROFILE])), encoding="utf-8")
    assert view.open_path(one_p) and not view.document_dirty
    _accept_with(monkeypatch, clear=True)
    view.edit_entity_profiles()
    assert view.document_dirty
    monkeypatch.setattr(QMessageBox, "exec", lambda _box: QMessageBox.StandardButton.Cancel)
    assert not view.confirm_discard()
    assert _saved_copy(view, tmp_path / "cleared.wuwaterm", monkeypatch)["entity_profiles"] == []
    view.close()


def test_recovery_snapshot_and_structured_switch_preserve_profile_work(qapp, tmp_path: Path, monkeypatch) -> None:
    from PySide6.QtTest import QTest

    rec_path = tmp_path / "recovery" / "draft.json"
    view = ManuscriptView(ApiClient(None), recovery_path=rec_path)
    try:
        _open_clean(view, tmp_path)
        _accept_with(monkeypatch, PROFILE)
        view.edit_entity_profiles()
        for _ in range(40):
            if rec_path.exists():
                break
            QTest.qWait(100)
        state = load_recovery(rec_path)
        assert state.status == "valid" and state.payload is not None
        assert state.payload["entity_profiles"] == [dict(PROFILE)]

        # Structured CSV column switch treats profile-only edits as work requiring confirmation.
        csv_path = tmp_path / "table.csv"
        csv_path.write_text("id,zh,en\n1,今汐,Jinhsi\n", encoding="utf-8", newline="\n")
        csv_view = ManuscriptView(ApiClient(None))
        try:
            assert csv_view.import_files([str(csv_path)])
            initial_source = csv_view.source_edit.raw_text()
            initial_target = csv_view.target_edit.raw_text()
            _accept_with(monkeypatch, PROFILE)
            csv_view.edit_entity_profiles()

            def pick_other_columns(dialog: StructuredColumnsDialog) -> int:
                new_pair = (0, 2) if dialog.selection() != (0, 2) else (1, 0)
                dialog.source_combo.setCurrentIndex(dialog.source_combo.findData(new_pair[0]))
                dialog.target_combo.setCurrentIndex(dialog.target_combo.findData(new_pair[1]))
                dialog.accept()
                return dialog.result()

            prompts: list[str] = []

            def cancel_prompt(box: QMessageBox) -> int:
                prompts.append(box.windowTitle())
                return int(QMessageBox.StandardButton.Cancel)

            monkeypatch.setattr(StructuredColumnsDialog, "exec", pick_other_columns)
            monkeypatch.setattr(QMessageBox, "exec", cancel_prompt)
            assert not csv_view.choose_structured_columns()
            assert prompts == [strings.STRUCTURED_COLUMNS_CONFIRM_TITLE]
            assert (csv_view.source_edit.raw_text(), csv_view.target_edit.raw_text()) == (
                initial_source,
                initial_target,
            )
            assert _saved_copy(csv_view, tmp_path / "kept-csv.wuwaterm", monkeypatch)["entity_profiles"] == [
                dict(PROFILE)
            ]
        finally:
            csv_view.close()
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()
