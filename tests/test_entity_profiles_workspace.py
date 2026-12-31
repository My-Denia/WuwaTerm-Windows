"""Entity profiles (v7) in the workbench: the document
lifecycle (edit, undo, save, open, recovery).

Real widgets, offscreen, with synthetic / public game terms and a ``tmp_path``
user state; nothing touches the real ``%APPDATA%`` or a user file.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication, QFileDialog

from wuwaterm_client import manuscript, strings
from wuwaterm_client.api import ApiClient
from wuwaterm_client.manuscript import empty_workfile, load_workfile
from wuwaterm_client.recovery import load_recovery
from wuwaterm_client.services.workspace_io import (
    build_prose_export,
    has_recovery_content,
)
from wuwaterm_client.ui.entity_profiles_dialog import EntityProfilesDialog
from wuwaterm_client.ui.manuscript_view import ManuscriptView

PROFILE = {"name": "今汐", "rendering": "Jinhsi", "pronoun": "she", "address": ""}


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def install(view: ManuscriptView, source: str = "今汐", target: str = "Jinhsi", **extra) -> None:
    value = empty_workfile()
    value.update(source=source, target=target, direction="zh", **extra)
    view._replace_document(value)
    view._update_controls()


def protection_for(target: str) -> dict:
    return {"target_index": 0, "target_hash": hashlib.sha256(target.encode()).hexdigest(),
            "origin": "manual", "source_hash": None, "direction": None}


def test_profiles_alone_are_recovery_content() -> None:
    assert has_recovery_content({**empty_workfile(), "entity_profiles": [dict(PROFILE)]})
    assert not has_recovery_content(empty_workfile())


def test_the_plain_prose_export_never_carries_profiles() -> None:
    payload = {**empty_workfile(), "source": "今汐", "target": "Jinhsi", "direction": "zh",
               "entity_profiles": [dict(PROFILE)]}
    assert build_prose_export(payload) == "今汐\n\n---\n\nJinhsi".encode("utf-8")


def _legacy_file(version: int, **fields) -> dict:
    value = {"format": f"wuwaterm-manuscript-v{version}", "source": "今汐", "target": "Jinhsi",
             "direction": "zh", "alignments": None, "choices": [], "history": [],
             "semantic_decisions": [], "semantic_texts": [], "semantic_history": [],
             "segments": [], "segment_choice_history": [], "progress": {"current": None, "completed": []},
             "review_features": [], "format_envelope": None, "paragraph_protection": []}
    return {**value, **fields}


def _accept_with(monkeypatch, profile: dict) -> None:
    def fake_exec(dialog: EntityProfilesDialog) -> int:
        dialog.add_profile(profile)
        dialog.accept()
        return dialog.result()
    monkeypatch.setattr(EntityProfilesDialog, "exec", fake_exec)


def test_a_profile_edit_is_undoable_dirty_and_saved(qapp, tmp_path: Path, monkeypatch) -> None:
    view = ManuscriptView(ApiClient(None))
    install(view)
    _accept_with(monkeypatch, {**PROFILE, "name": " 今汐 "})
    view.edit_entity_profiles()
    assert view._payload["entity_profiles"] == [dict(PROFILE)]
    assert view.document_dirty
    assert view.status_label.text() == strings.ENTITY_PROFILES_SAVED.format(count=1)

    view._undo_replace()
    assert view._payload["entity_profiles"] == []
    view._redo_edit()
    assert view._payload["entity_profiles"] == [dict(PROFILE)]

    path = tmp_path / "v7.wuwaterm"
    monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *args: (str(path), ""))
    assert view.save_document()
    assert not view.document_dirty
    saved = load_workfile(path)
    assert saved["format"] == manuscript.WORKFILE_FORMAT_V8
    assert saved["entity_profiles"] == [dict(PROFILE)]


def test_opening_a_v7_file_restores_profiles_and_a_v6_file_resets_them(qapp, tmp_path: Path) -> None:
    v7_path = tmp_path / "v7.wuwaterm"
    v7_path.write_text(json.dumps(_legacy_file(7, entity_profiles=[PROFILE])), encoding="utf-8")
    v6_path = tmp_path / "v6.wuwaterm"
    v6_path.write_text(json.dumps(_legacy_file(6, paragraph_protection=[protection_for("Jinhsi")])), encoding="utf-8")
    view = ManuscriptView(ApiClient(None))
    assert view.open_path(v7_path)
    assert view._payload["entity_profiles"] == [dict(PROFILE)]
    assert not view.document_dirty
    assert view.open_path(v6_path)
    assert view._payload["entity_profiles"] == []
    assert view._controller.edits.ownership.query("protection", count=True)


def test_opening_a_bad_v7_file_keeps_the_open_manuscript_and_its_profiles(qapp, tmp_path: Path) -> None:
    bad = tmp_path / "bad.wuwaterm"
    value = _legacy_file(7, entity_profiles=[PROFILE])
    value["entity_profiles"] = [{**PROFILE, "name": " 未裁剪"}]
    bad.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8", newline="\n")
    view = ManuscriptView(ApiClient(None))
    install(view)
    view._payload["entity_profiles"] = [dict(PROFILE)]
    before = json.loads(json.dumps(view._payload))
    assert not view.open_path(bad)
    assert view._payload == before
    assert view._payload["entity_profiles"] == [dict(PROFILE)]


def test_the_recovery_snapshot_of_a_profile_only_edit_holds_them(qapp, tmp_path: Path, monkeypatch) -> None:
    recovery = tmp_path / "recovery" / "draft.json"
    view = ManuscriptView(ApiClient(None), recovery_path=recovery)
    install(view)
    view._payload["entity_profiles"] = [dict(PROFILE)]
    view._save_recovery_snapshot()
    view._drafts.wait()
    state = load_recovery(recovery)
    assert state.status == "valid" and state.payload is not None
    assert state.payload["entity_profiles"] == [dict(PROFILE)]


# ---- regressions the review found --------------------------------------------


def test_a_profile_edit_in_long_mode_keeps_the_parts_and_is_undoable(qapp, monkeypatch) -> None:
    """A profile-only edit must not drop segments, choice history or progress."""
    view = ManuscriptView(ApiClient(None))
    install(view, segments=[], segment_choice_history=[], progress={"current": None, "completed": []})
    parts = {key: view._payload[key] for key in ("segments", "segment_choice_history", "progress")}
    _accept_with(monkeypatch, PROFILE)
    view.edit_entity_profiles()
    assert view._payload["entity_profiles"] == [dict(PROFILE)]
    for key, value in parts.items():
        assert key in view._payload and view._payload[key] == value
    view._undo_replace()
    assert view._payload["entity_profiles"] == []
    for key, value in parts.items():
        assert key in view._payload and view._payload[key] == value
    view._redo_edit()
    assert view._payload["entity_profiles"] == [dict(PROFILE)]
    for key, value in parts.items():
        assert key in view._payload and view._payload[key] == value


def test_an_opened_v7_file_with_empty_profiles_is_not_dirty_after_edit_and_undo(
        qapp, tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "empty-profiles.wuwaterm"
    value = _legacy_file(7, entity_profiles=[])
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8", newline="\n")
    view = ManuscriptView(ApiClient(None))
    assert view.open_path(path)
    assert view._payload["entity_profiles"] == []
    assert not view.document_dirty
    _accept_with(monkeypatch, PROFILE)
    view.edit_entity_profiles()
    assert view.document_dirty
    view._undo_replace()
    assert not view.document_dirty


def test_clearing_the_last_profile_of_an_opened_v7_file_is_dirty_and_asked_about(
        qapp, tmp_path: Path, monkeypatch) -> None:
    from PySide6.QtWidgets import QMessageBox

    path = tmp_path / "one-profile.wuwaterm"
    path.write_text(json.dumps(_legacy_file(7, entity_profiles=[PROFILE])), encoding="utf-8")
    view = ManuscriptView(ApiClient(None))
    assert view.open_path(path)
    assert not view.document_dirty

    def clear_and_accept(dialog: EntityProfilesDialog) -> int:
        dialog.clear_profiles()
        dialog.accept()
        return dialog.result()
    monkeypatch.setattr(EntityProfilesDialog, "exec", clear_and_accept)
    view.edit_entity_profiles()
    assert view._payload["entity_profiles"] == []
    assert view.document_dirty
    # The unsaved question is asked, and Cancel keeps the document.
    monkeypatch.setattr(QMessageBox, "exec", lambda box: QMessageBox.StandardButton.Cancel)
    assert not view.confirm_discard()


def test_a_structured_switch_sees_entity_profiles_as_work(qapp) -> None:
    from types import SimpleNamespace

    view = ManuscriptView(ApiClient(None))
    install(view)
    envelope = SimpleNamespace(import_revision=view._controller.edits.ownership.revision)
    assert not view._structured_switch_loses_work(envelope)
    view._payload["entity_profiles"] = [dict(PROFILE)]
    assert view._structured_switch_loses_work(envelope)
