"""Workspace persistence of the v6 container: the envelope and protection.

These exercise ``workspace_io`` and ``recovery`` with the real structured
adapter (the native text kernel, as CI has it): a structured import is saved
as v6, reopened, and either restored exactly or refused without losing the
bilingual manuscript.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from wuwaterm_client import manuscript, recovery
from wuwaterm_client import structured_formats as sf
from wuwaterm_client.services.workspace_io import (
    format_envelope_payload,
    restore_structured_envelope,
    save_manuscript_file,
)

RAW = '{"hero": "今汐", "count": 9007199254740993}'


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _imported() -> sf.ParsedStructured:
    return sf.parse_structured_json(RAW)


def _payload() -> dict:
    parsed = _imported()
    payload = manuscript.empty_workfile()
    # One string slot: the JSON number is not a source slot, so the target is one paragraph.
    payload.update(source=parsed.source, target="Jinhsi", direction="zh")
    payload["format_envelope"] = format_envelope_payload(parsed.envelope)
    payload["paragraph_protection"] = [{
        "target_index": 0,
        "target_hash": hashlib.sha256(b"Jinhsi").hexdigest(),
        "origin": "confirmed",
        "source_hash": _sha(parsed.source.split("\n\n")[0]),
        "direction": "en-zh",
    }]
    return payload


def _saved(tmp_path: Path) -> dict:
    path = tmp_path / "draft.wuwaterm.json"
    save_manuscript_file(path, _payload(), segment_cursor=None)
    return manuscript.load_workfile(path)


def test_a_structured_import_is_saved_as_v6_and_restored_on_reopen(tmp_path: Path) -> None:
    payload = _payload()
    path = tmp_path / "draft.wuwaterm.json"
    save_manuscript_file(path, payload, segment_cursor=None)
    written = json.loads(path.read_text(encoding="utf-8"))
    assert written["format"] == manuscript.WORKFILE_FORMAT_V6
    assert written["format_envelope"] == payload["format_envelope"]
    assert written["paragraph_protection"] == payload["paragraph_protection"]

    loaded = manuscript.load_workfile(path)
    assert loaded["source"] == payload["source"] and loaded["target"] == payload["target"]
    restored, reason = restore_structured_envelope(loaded["format_envelope"])
    assert reason is None and restored is not None
    assert restored.envelope.raw == RAW
    assert restored.envelope.source_slots_sha256 == loaded["format_envelope"]["source_slots_sha256"]
    assert loaded["paragraph_protection"] == (
        payload["paragraph_protection"])


def test_the_reopened_skeleton_exports_the_original_format(tmp_path: Path) -> None:
    from wuwaterm_client.document.edit_store import ownership_of
    from wuwaterm_client.document.ownership import plan, realign
    from wuwaterm_client.services.workspace_io import build_structured_export

    loaded = _saved(tmp_path)
    restored, _ = restore_structured_envelope(loaded["format_envelope"])
    assert restored is not None
    doc = ownership_of(loaded)
    assert plan(doc).proposed  # A v6 target hash alone cannot bind it to a slot.
    doc = realign(doc, plan(doc).proposed, action="confirm")
    exported, _name = build_structured_export(doc, restored.envelope)
    # The exact splice semantics belong to the kernel's structured-format
    # contract tests; here the reopened skeleton must still export a document
    # that parses back to the same slots, and the 64-bit number is kept verbatim.
    text = exported.decode("utf-8")
    assert "9007199254740993" in text
    again = sf.parse_structured_json(text)
    assert again.envelope.slot_count == restored.envelope.slot_count


def test_recovery_keeps_the_envelope_and_the_protection(tmp_path: Path) -> None:
    loaded = _saved(tmp_path)
    draft = tmp_path / "recovery" / "draft.json"
    recovery.save_recovery(draft, loaded, source_path=tmp_path / "draft.wuwaterm.json")
    state = recovery.load_recovery(draft)
    assert state.status == "valid" and state.payload is not None
    assert state.payload["format_envelope"] == loaded["format_envelope"]
    assert state.payload["paragraph_protection"] == loaded["paragraph_protection"]


@pytest.mark.parametrize(("field", "value"), [
    ("raw_sha256", "0" * 64),
    ("source_slots_sha256", "0" * 64),
])
def test_a_tampered_digest_costs_only_the_skeleton(tmp_path: Path, field: str, value: str) -> None:
    loaded = _saved(tmp_path)
    tampered = {**loaded["format_envelope"], field: value}
    restored, reason = restore_structured_envelope(tampered)
    assert restored is None and reason == field
    # The manuscript itself still opens: source and target are untouched.
    reopened = manuscript.parse_workfile(manuscript.serialize_workfile({**loaded, "format_envelope": tampered}))
    assert reopened["source"] == loaded["source"] and reopened["target"] == loaded["target"]


def test_an_out_of_range_target_column_costs_only_the_skeleton() -> None:
    raw = "id,zh,en\n1,今汐,Jinhsi\n"
    stored = {"kind": "csv", "raw": raw, "columns": {"source": 1, "target": 4096},
              "raw_sha256": _sha(raw), "slot_count": 1, "source_slots_sha256": "0" * 64}
    assert manuscript.valid_format_envelope(stored)
    restored, reason = restore_structured_envelope(stored)
    assert restored is None and reason is not None


def test_a_manuscript_without_v6_fields_keeps_its_lower_format_and_bytes() -> None:
    payload = manuscript.empty_workfile()
    payload.update(source="今汐", target="Jinhsi", direction="zh")
    plain = manuscript.serialize_workfile(payload)
    with_empty = manuscript.serialize_workfile({**payload, "format_envelope": None, "paragraph_protection": []})
    assert plain == with_empty
    assert json.loads(plain)["format"] != manuscript.WORKFILE_FORMAT_V6
