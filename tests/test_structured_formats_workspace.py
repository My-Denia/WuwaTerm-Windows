"""Windows workspace I/O tests for structured imports, classification, and atomic export."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from wuwaterm_client import strings
from wuwaterm_client import structured_formats as sf
from wuwaterm_client.manuscript import empty_workfile, serialize_workfile
from wuwaterm_client.services.workspace_io import (
    MAX_IMPORT_BYTES,
    STRUCTURED_SUFFIXES,
    WorkspaceState,
    atomic_write_bytes,
    build_structured_export,
    read_json_import,
    read_structured_import,
    structured_error_text,
)


def _write(tmp_path: Path, name: str, text: str) -> Path:
    path = tmp_path / name
    path.write_bytes(text.encode("utf-8"))
    return path


def test_read_structured_import_handles_io_limits_and_error_mapping(tmp_path: Path) -> None:
    assert STRUCTURED_SUFFIXES == (".srt", ".csv", ".tsv")

    binary = tmp_path / "latin1.srt"
    binary.write_bytes(b"\xff\xfe1\x00")
    assert read_structured_import(binary) == (None, strings.IMPORT_NOT_UTF8)

    huge = tmp_path / "huge.srt"
    huge.write_bytes(b"1" * (MAX_IMPORT_BYTES + 1))
    assert read_structured_import(huge) == (None, strings.IMPORT_TOO_LARGE)

    parsed, error = read_structured_import(_write(tmp_path, "bad.srt", "not a subtitle"))
    assert parsed is None and error == strings.STRUCTURED_ERRORS["structured_invalid_srt"]
    assert structured_error_text("structured_srt_blank_line") == strings.STRUCTURED_ERRORS["structured_srt_blank_line"]
    assert structured_error_text("structured_unknown_future_code") == strings.IMPORT_UNSUPPORTED_TYPE


def test_read_json_import_classifies_key_value_workfile_oversized_and_errors(tmp_path: Path) -> None:
    key_value = _write(tmp_path, "strings.json", '{"hero": "今汐"}')
    kind, parsed, error = read_json_import(key_value)
    assert (kind, error) == ("structured", None) and parsed is not None and parsed.source == "今汐"

    manuscript = empty_workfile()
    manuscript.update(source="今汐", target="Jinhsi", direction="zh")
    assert read_json_import(_write(tmp_path, "saved.json", serialize_workfile(manuscript))) == ("workfile", None, None)

    termbase = _write(tmp_path, "tb.json", json.dumps({
        "format": "wuwaterm-termbase-v1", "schema_version": 1,
        "updated_at": "2026-01-01T00:00:00Z", "entries": [],
    }))
    assert read_json_import(termbase) == ("workfile", None, None)
    assert read_json_import(_write(tmp_path, "broken.json", "not json")) == ("workfile", None, None)

    # Oversized JSON (> 1 MiB) is delegated to the manuscript reader (44 MiB cap).
    big_payload = empty_workfile()
    big_payload.update(source="a" * (MAX_IMPORT_BYTES + 10), target="b", direction="zh")
    assert read_json_import(_write(tmp_path, "big.json", serialize_workfile(big_payload))) == ("workfile", None, None)

    kind, parsed, error = read_json_import(_write(tmp_path, "empty.json", '{"count": 1}'))
    assert (kind, parsed) == ("error", None)
    assert error == strings.STRUCTURED_ERRORS["structured_no_segments"]


def test_workspace_state_structured_lifecycle_and_atomic_write_failure_preserves_old_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    envelope = sf.parse_structured_json('{"hero": "今汐"}').envelope
    state = WorkspaceState()
    state.mark_saved(Path("draft.json"), empty_workfile())
    state.mark_structured(envelope)
    assert state.structured is envelope and state.path is None

    state.mark_saved(Path("draft.json"), empty_workfile())
    assert state.structured is envelope

    for reset in (
        lambda: state.mark_opened(Path("other.json"), empty_workfile()),
        lambda: state.mark_new(empty_workfile()),
        lambda: state.mark_recovered(None),
    ):
        state.mark_structured(envelope)
        reset()
        assert state.structured is None

    dest = tmp_path / "exported.json"
    dest.write_bytes(b"original-bytes")

    def fail_replace(_src, _dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError):
        atomic_write_bytes(dest, b"new-bytes")
    assert dest.read_bytes() == b"original-bytes"
    assert [p.name for p in tmp_path.iterdir()] == ["exported.json"]

    # Export still fails closed when paragraphs drift.
    payload = empty_workfile()
    payload.update(source="今汐", target="A\n\nB", direction="zh", alignments=None)
    with pytest.raises(sf.StructuredFormatError) as raised:
        build_structured_export(payload, envelope)
    assert raised.value.code == "structured_export_alignment_mismatch"
