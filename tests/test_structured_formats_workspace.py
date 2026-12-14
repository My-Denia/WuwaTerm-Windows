"""Workspace glue for the structured formats: import classification and export bytes.

The adapters themselves are covered in ``test_structured_formats.py``; this file
covers the boundary a dropped file goes through — which reader claims a ``.json``,
what a refused import says, and that the export refuses before a file dialog can
overwrite anything.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from wuwaterm_client import strings
from wuwaterm_client import structured_formats as sf
from wuwaterm_client.manuscript import empty_workfile, serialize_workfile
from wuwaterm_client.services.workspace_io import (
    MAX_IMPORT_BYTES,
    STRUCTURED_SUFFIXES,
    WorkspaceState,
    build_structured_export,
    read_json_import,
    read_structured_import,
    structured_error_text,
)

# A cue list with a coordinate suffix: the skeleton the export must write back.
SRT = "\ufeff1\r\n00:00:01,000 --> 00:00:03,500 X1:100 X2:600\r\n今汐站在今州城头\r\n\r\n2\r\n00:00:04,000 --> 00:00:06,000\r\n天光已明\r\n"


def _write(tmp_path: Path, name: str, text: str) -> Path:
    path = tmp_path / name
    path.write_bytes(text.encode("utf-8"))
    return path


def test_structured_suffixes_are_the_ones_the_view_accepts() -> None:
    assert STRUCTURED_SUFFIXES == (".srt", ".csv", ".tsv")


def test_read_structured_import_keeps_bom_and_reports_the_file_it_came_from(tmp_path: Path) -> None:
    path = _write(tmp_path, "pv-ep01.srt", SRT)
    parsed, error = read_structured_import(path)
    assert error is None and parsed is not None
    assert parsed.envelope.kind == "srt"
    assert parsed.envelope.filename == "pv-ep01.srt"
    assert parsed.envelope.has_bom is True
    assert parsed.source == "今汐站在今州城头\n\n天光已明"


def test_a_refused_structured_import_says_what_is_wrong_and_changes_nothing(tmp_path: Path) -> None:
    cases = {
        "bad.srt": ("not a subtitle at all", strings.STRUCTURED_ERRORS["structured_invalid_srt"]),
        "empty.csv": ("   \n", strings.STRUCTURED_ERRORS["structured_empty_file"]),
    }
    for name, (text, expected) in cases.items():
        parsed, error = read_structured_import(_write(tmp_path, name, text))
        assert parsed is None and error == expected, name

    binary = tmp_path / "latin1.srt"
    binary.write_bytes(b"\xff\xfe1\x00")
    assert read_structured_import(binary) == (None, strings.IMPORT_NOT_UTF8)

    huge = tmp_path / "huge.srt"
    huge.write_bytes(b"1" * (MAX_IMPORT_BYTES + 1))
    assert read_structured_import(huge) == (None, strings.IMPORT_TOO_LARGE)


def test_unknown_codes_fall_back_to_the_unsupported_type_message() -> None:
    assert structured_error_text("structured_unsupported_type") == strings.STRUCTURED_ERRORS[
        "structured_unsupported_type"
    ]
    assert structured_error_text("structured_something_new") == strings.IMPORT_UNSUPPORTED_TYPE


def test_a_json_file_is_classified_before_it_can_replace_the_draft(tmp_path: Path) -> None:
    key_value = _write(tmp_path, "strings.json", '{"id": 9007199254740993, "hero": "今汐"}')
    kind, parsed, error = read_json_import(key_value)
    assert (kind, error) == ("structured", None)
    assert parsed is not None and parsed.source == "今汐"

    manuscript = empty_workfile()
    manuscript.update(source="今汐", target="Jinhsi", direction="zh")
    saved = _write(tmp_path, "saved.json", serialize_workfile(manuscript))
    assert read_json_import(saved) == ("workfile", None, None)

    termbase = _write(tmp_path, "tb.json", json.dumps({
        "format": "wuwaterm-termbase-v1", "schema_version": 1,
        "updated_at": "2026-01-01T00:00:00Z", "entries": [],
    }))
    assert read_json_import(termbase) == ("workfile", None, None)

    # Not JSON at all: the workfile reader says that better than this one can.
    assert read_json_import(_write(tmp_path, "broken.json", "not json")) == ("workfile", None, None)

    empty = _write(tmp_path, "numbers.json", '{"count": 1, "empty": "  "}')
    kind, parsed, error = read_json_import(empty)
    assert (kind, parsed) == ("error", None)
    assert error == strings.STRUCTURED_ERRORS["structured_no_segments"]


def test_a_json_larger_than_the_structured_cap_is_left_to_the_manuscript_reader(
    tmp_path: Path,
) -> None:
    # The manuscript schema holds a v3-v5 file of up to 44 MiB; the 1 MiB cap is
    # the key-value adapter's, so a bigger .json must reach the manuscript reader.
    payload = empty_workfile()
    payload.update(source="a" * (MAX_IMPORT_BYTES + 10), target="b", direction="zh")
    text = serialize_workfile(payload)
    assert len(text.encode("utf-8")) > MAX_IMPORT_BYTES
    assert read_json_import(_write(tmp_path, "big.json", text)) == ("workfile", None, None)


def test_a_json_deeper_than_the_interpreter_can_parse_is_classified_as_too_deep(
    tmp_path: Path,
) -> None:
    path = _write(tmp_path, "deep.json", "[" * 400 + '"a"' + "]" * 400)
    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(160)
    try:
        kind, parsed, error = read_json_import(path)
    finally:
        sys.setrecursionlimit(limit)
    assert (kind, parsed) == ("error", None)
    assert error == strings.STRUCTURED_ERRORS["structured_too_deep"]


def test_export_writes_the_imported_bytes_with_the_translation_spliced_in(tmp_path: Path) -> None:
    parsed, error = read_structured_import(_write(tmp_path, "pv-ep01.srt", SRT))
    assert error is None and parsed is not None
    payload = empty_workfile()
    payload.update(source=parsed.source, target="Jinhsi stands atop Jinzhou\n\nDawn has broken",
                   direction="zh", alignments=None)
    content, suggested = build_structured_export(payload, parsed.envelope)
    assert suggested == "pv-ep01-translated.srt"
    assert content.startswith(b"\xef\xbb\xbf")
    assert content.decode("utf-8") == "\ufeff" + "\r\n".join([
        "1",
        "00:00:01,000 --> 00:00:03,500 X1:100 X2:600",
        "Jinhsi stands atop Jinzhou",
        "",
        "2",
        "00:00:04,000 --> 00:00:06,000",
        "Dawn has broken",
        "",
    ])


def test_export_refuses_a_draft_whose_paragraphs_no_longer_match(tmp_path: Path) -> None:
    parsed, error = read_structured_import(_write(tmp_path, "pv-ep01.srt", SRT))
    assert error is None and parsed is not None
    payload = empty_workfile()
    # One paragraph instead of two: a shifted timecode is worse than no export.
    payload.update(source=parsed.source, target="Only one paragraph", direction="zh", alignments=None)
    with pytest.raises(sf.StructuredFormatError) as raised:
        build_structured_export(payload, parsed.envelope)
    assert raised.value.code == "structured_export_alignment_mismatch"

    # An edited source is refused even when the target count happens to match.
    payload.update(source=parsed.source + "\n\n一段新加的原文", target="A\n\nB\n\nC")
    with pytest.raises(sf.StructuredFormatError):
        build_structured_export(payload, parsed.envelope)


def test_the_envelope_leaves_with_the_document_it_describes() -> None:
    envelope = sf.parse_structured_json('{"hero": "今汐"}').envelope
    state = WorkspaceState()
    state.mark_saved(Path("draft.json"), empty_workfile())
    state.mark_structured(envelope)
    assert state.structured is envelope
    assert state.path is None
    # Saving the manuscript keeps the skeleton: the owner may still export it.
    state.mark_saved(Path("draft.json"), empty_workfile())
    assert state.structured is envelope
    # Opening, New and recovery all describe another document.
    state.mark_opened(Path("other.json"), empty_workfile())
    assert state.structured is None
    state.mark_structured(envelope)
    state.mark_new(empty_workfile())
    assert state.structured is None
    state.mark_structured(envelope)
    state.mark_recovered(None)
    assert state.structured is None
