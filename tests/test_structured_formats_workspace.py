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
    _bounded_segment_notes,
    atomic_write_bytes,
    build_proofsheet_export,
    build_structured_export,
    proofsheet_destination_settings,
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


def test_build_proofsheet_export_picks_csv_or_tsv_by_extension_and_bounds_notes(tmp_path: Path) -> None:
    srt = "1\n00:00:01,000 --> 00:00:03,000\n今汐\n"
    envelope = sf.parse_srt(srt, "ep01.srt").envelope
    payload = empty_workfile()
    payload.update(source="今汐", target="Jinhsi", direction="en")
    assert proofsheet_destination_settings("episode.csv") == (",", True)
    assert proofsheet_destination_settings("episode.TSV") == ("\t", False)
    assert proofsheet_destination_settings("episode") == (",", True)

    csv_bytes, csv_name = build_proofsheet_export(
        payload, envelope, destination=tmp_path / "out.csv",
        segment_notes={0: "确认术语", 5: "越界备注忽略"},
        header_locale="zh",
        qa_config={"preset": "cjk_standard"},
    )
    assert csv_name == "ep01-proofsheet.csv"
    assert csv_bytes.startswith(b"\xef\xbb\xbf")
    csv_text = csv_bytes.decode("utf-8-sig")
    assert csv_text.splitlines()[0].startswith("序号,开始,结束,时长(秒),原文,译文,状态,CPS")
    assert "确认术语" in csv_text and "越界备注忽略" not in csv_text
    assert ",2.000,今汐,Jinhsi,translated,3.000,6,1,," in csv_text

    tsv_bytes, tsv_name = build_proofsheet_export(
        payload, envelope, destination=tmp_path / "out.TSV"
    )
    assert tsv_name == "ep01-proofsheet.tsv"
    assert not tsv_bytes.startswith(b"\xef\xbb\xbf")
    tsv_text = tsv_bytes.decode("utf-8")
    assert tsv_text.splitlines()[0].startswith("index\tstart\tend\tduration_s\t")
    assert "\tJinhsi\ttranslated\t" in tsv_text

    # Local notes are bounded instead of failing the export. Controls before
    # the cut are really cleaned (TAB/LF/CR kept), and over-long notes are cut
    # at a UTF-8 scalar boundary at 1,024 bytes.
    cleaned = _bounded_segment_notes(
        {0: "a\x00b\x01c\x1fd\te\nf\r", 1: "ignored"}, envelope.slot_count
    )
    assert list(cleaned) == [0]
    assert cleaned[0] == "abcd\te\nf\r"
    long_ascii = _bounded_segment_notes({0: "a" * 1200}, envelope.slot_count)
    assert len(long_ascii[0].encode("utf-8")) == sf.MAX_SEGMENT_NOTE_BYTES == 1024
    wide = _bounded_segment_notes({0: "字" * 400}, envelope.slot_count)
    assert wide[0] == "字" * 341
    assert len(wide[0].encode("utf-8")) == 1023
    assert len(_bounded_segment_notes({i: "n" for i in range(600)}, 1000)) == 512

    # A draft that no longer maps onto the skeleton fails closed.
    payload["target"] = "A\n\nB"
    with pytest.raises(sf.StructuredFormatError) as raised:
        build_proofsheet_export(payload, envelope, destination="out.csv")
    assert raised.value.code == "structured_export_alignment_mismatch"
