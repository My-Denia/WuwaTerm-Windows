"""PyO3 boundary tests for the thin ``structured_formats`` shell.

Algorithmic edge cases for SRT, CSV/TSV, and key-value JSON live in Core's
shared golden corpus (``contracts/structured-formats-v1/cases.json``). This
file checks only the Python/PyO3 adapter boundary: representative round-trips,
column switching, slot validation, and error-code mapping.

Pure Python + native kernel: no Qt, no HTTP.
"""

from __future__ import annotations

import json

import pytest

from wuwaterm_client import structured_formats as sf


def _error_code(fn) -> str:
    with pytest.raises(sf.StructuredFormatError) as raised:
        fn()
    return raised.value.code


def test_srt_roundtrip_validation_and_blank_line_guard() -> None:
    srt = (
        "\ufeff1\r\n"
        "00:00:01,000 --> 00:00:03,500 X1:100 X2:600\r\n"
        "今汐站在今州城头。\r\n"
        "\r\n"
        "2\r\n"
        "00:00:04,000 --> 00:00:06,000\r\n"
        "天光已明。\r\n"
    )
    parsed = sf.parse_structured_file("pv-ep01.srt", srt)
    env = parsed.envelope
    assert env.kind == "srt" and env.filename == "pv-ep01.srt" and env.has_bom
    assert env.segment_count == 2 and env.slot_count == 2
    assert not env.is_table
    assert env.srt_metrics is not None and len(env.srt_metrics) == 2

    translated = "Jinhsi stands atop Jinzhou.\n\nDawn has broken."
    assert sf.validate_structured_target_slots(env, translated, source_text=parsed.source)
    exported = sf.export_structured_document(env, translated, source_text=parsed.source)
    assert exported.filename == "pv-ep01-translated.srt"
    assert exported.content.startswith("\ufeff")
    assert "X1:100 X2:600\r\nJinhsi stands atop Jinzhou.\r\n" in exported.content

    assert not sf.validate_structured_target_slots(env, "Only one paragraph", source_text=parsed.source)
    assert _error_code(
        lambda: sf.export_structured_document(env, "Only one paragraph", source_text=parsed.source)
    ) == "structured_export_alignment_mismatch"


def test_csv_tsv_column_switch_and_partial_alignment_roundtrip() -> None:
    csv_text = "id,speaker,zh,note\n1,今汐,\"你好, 漂泊者\",开场\n2,长离,幸会,过场\n"
    parsed = sf.parse_csv(csv_text, "lines.csv")
    assert parsed.envelope.is_table
    assert parsed.envelope.headers == ("id", "speaker", "zh", "note")
    assert parsed.envelope.source_col_index == 2
    assert parsed.envelope.target_col_index == -1

    switched = sf.reconfigure_csv_columns(parsed.envelope, 1, -1)
    assert switched.envelope.source_col_index == 1 and switched.envelope.target_col_index == -1
    assert switched.source == "今汐\n\n长离"
    exported = sf.export_structured_document(switched.envelope, "Jinhsi\n\nChangli", source_text=switched.source)
    assert exported.content == "id,speaker,zh,note,target\n1,今汐,\"你好, 漂泊者\",开场,Jinhsi\n2,长离,幸会,过场,Changli\n"

    tsv_text = "id\toriginal\ttranslated\n1\t今汐\tJinhsi\n2\t声骸\t\n"
    tsv = sf.parse_tsv(tsv_text, "terms.tsv")
    assert tsv.alignments is not None and len(tsv.alignments) == 2
    assert sf.export_structured_document(
        tsv.envelope, tsv.target, source_text=tsv.source, alignments=tsv.alignments
    ).content == tsv_text


def test_json_roundtrip_and_reserved_detection() -> None:
    raw = '{\n  "id": 9007199254740993,\n  "hero": "今汐"\n}\n'
    parsed = sf.parse_structured_json(raw, "dialog.json")
    assert parsed.source == "今汐"
    exported = sf.export_structured_document(parsed.envelope, "Jinhsi", source_text=parsed.source)
    assert exported.content == '{\n  "id": 9007199254740993,\n  "hero": "Jinhsi"\n}\n'

    workfile = '{"format": "wuwaterm-manuscript-v5", "source": "a"}'
    assert sf.is_reserved_wuwaterm_json(json.loads(workfile)) == "wuwaterm-manuscript-v5"
    assert sf.is_reserved_wuwaterm_json({"hero": "今汐"}) is None
    assert _error_code(lambda: sf.parse_structured_json(workfile)) == "structured_reserved_wuwaterm_json"


def test_error_code_mapping_and_lone_surrogate_guard() -> None:
    assert _error_code(lambda: sf.parse_structured_file("notes.txt", "hello")) == "structured_unsupported_type"
    assert _error_code(lambda: sf.parse_srt("not an srt")) == "structured_invalid_srt"
    assert _error_code(lambda: sf.parse_csv('a,b\n"unclosed')) == "structured_invalid_csv"
    assert _error_code(lambda: sf.parse_structured_json('{"__proto__": "x"}')) == "structured_forbidden_key"
    assert _error_code(lambda: sf.parse_structured_json('{"a": "\ud800"}')) == "structured_binary_content"
    assert _error_code(lambda: sf.parse_csv("a,b\n1,2\n", source_col_index=-1)) == "structured_invalid_csv"
    non_table = sf.parse_structured_json('{"a": "hi"}').envelope
    assert _error_code(lambda: sf.reconfigure_csv_columns(non_table, 0, -1)) == "structured_invalid_csv"
