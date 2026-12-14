"""Entity profiles (v7): the undo draft, recovery and the card editor.

These import no native kernel and no view, so they run on any host; the
document lifecycle and the compatible copy are in
``test_entity_profiles_workspace.py``. The Qt tests run offscreen and use only
synthetic / public game terms and a ``tmp_path`` user state.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication, QDialog

from wuwaterm_client import manuscript, strings
from wuwaterm_client.document_edits import draft_of, merge_draft, restore_draft_into
from wuwaterm_client.manuscript import empty_workfile
from wuwaterm_client.recovery import load_recovery, save_recovery
from wuwaterm_client.ui.entity_profiles_dialog import EntityProfilesDialog

PROFILE = {"name": "今汐", "rendering": "Jinhsi", "pronoun": "she", "address": ""}
OTHER = {"name": "长离", "rendering": "Changli", "pronoun": "she", "address": "大人"}


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


# ---- drafts and copies (pure Python) ----------------------------------------

def test_a_draft_carries_profiles_and_restoring_clears_them() -> None:
    payload = {**empty_workfile(), "entity_profiles": [dict(PROFILE)]}
    draft = draft_of(payload)
    assert draft["entity_profiles"] == [dict(PROFILE)]
    undo = {**payload, "entity_profiles": []}
    restore_draft_into(undo, draft)
    assert undo["entity_profiles"] == [dict(PROFILE)]
    redo = {**payload}
    restore_draft_into(redo, {**draft, "entity_profiles": []})
    assert "entity_profiles" not in redo


def test_merge_draft_keeps_profiles_an_edit_does_not_touch() -> None:
    before = {**empty_workfile(), "entity_profiles": [dict(PROFILE)]}
    merged = merge_draft(before, {"target": "changed"})
    assert merged["entity_profiles"] == [dict(PROFILE)]
    replaced = merge_draft(before, {"entity_profiles": [dict(OTHER)]})
    assert replaced["entity_profiles"] == [dict(OTHER)]


# ---- recovery ----------------------------------------------------------------

def test_recovery_round_trips_entity_profiles(tmp_path: Path) -> None:
    path = tmp_path / "draft.json"
    payload = {**empty_workfile(), "source": "今汐", "target": "Jinhsi", "direction": "zh",
               "entity_profiles": [dict(PROFILE), dict(OTHER)]}
    save_recovery(path, payload)
    state = load_recovery(path)
    assert state.status == "valid"
    assert state.payload is not None
    assert state.payload["entity_profiles"] == [dict(PROFILE), dict(OTHER)]
    # The recovery envelope holds a v7 workfile.
    envelope = json.loads(path.read_text(encoding="utf-8"))
    assert json.loads(envelope["workfile_json"])["format"] == manuscript.WORKFILE_FORMAT_V7


# ---- the dialog ---------------------------------------------------------------

def test_the_dialog_trims_validates_and_reports_the_budget(qapp) -> None:
    dialog = EntityProfilesDialog([{**PROFILE, "name": " 今汐 "}], ledger_supported=False)
    assert dialog.backend_notice.text() == strings.ENTITY_PROFILES_BACKEND_LEGACY
    assert "1/6" in dialog.budget_label.text() and "13/180" in dialog.budget_label.text()
    dialog.accept()
    assert dialog.result() == QDialog.DialogCode.Accepted
    assert dialog.profiles() == [dict(PROFILE)]


def test_the_dialog_refuses_an_empty_name_a_duplicate_and_an_over_budget_list(qapp) -> None:
    blank = EntityProfilesDialog([{**PROFILE, "name": "   "}])
    blank.accept()
    assert blank.result() != QDialog.DialogCode.Accepted
    assert blank.error.is_showing()
    duplicate = EntityProfilesDialog([dict(PROFILE), {**OTHER, "name": " 今汐"}])
    duplicate.accept()
    assert duplicate.result() != QDialog.DialogCode.Accepted
    assert duplicate.error.is_showing()
    over = EntityProfilesDialog([{**PROFILE, "name": "A" * 60, "rendering": "B" * 60, "pronoun": "",
                                  "address": "C" * 24},
                                 {**OTHER, "name": "D" * 37, "rendering": "", "pronoun": "", "address": ""}])
    over.accept()
    assert over.result() != QDialog.DialogCode.Accepted
    assert "180" in over.error.text()


def test_the_dialog_adds_at_most_six_cards_and_can_clear_them(qapp) -> None:
    dialog = EntityProfilesDialog()
    for index in range(manuscript.MAX_ENTITY_PROFILES + 2):
        dialog.add_profile({"name": f"人物{index}", "rendering": "", "pronoun": "", "address": ""})
    assert len(dialog.cards()) == manuscript.MAX_ENTITY_PROFILES
    assert not dialog.add_button.isEnabled()
    dialog.clear_profiles()
    assert dialog.cards() == []
    assert dialog.add_button.isEnabled()
