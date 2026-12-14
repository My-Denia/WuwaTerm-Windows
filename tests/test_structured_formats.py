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


def _qa_cases(contract_source):
    path = contract_source("core") / "contracts" / "structured-formats-v1" / "qa_cases.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _finding_dict(finding: sf.SubtitleQaFinding) -> dict:
    item = {
        "cue_index": finding.cue_index,
        "slot_start": finding.slot_start,
        "start_ms": finding.start_ms,
        "end_ms": finding.end_ms,
        "code": finding.code,
        "severity": finding.severity,
    }
    for key in ("observed", "threshold", "detail"):
        value = getattr(finding, key)
        if value is not None:
            item[key] = value
    return item


def test_subtitle_qa_matches_core_golden_cases(contract_source) -> None:
    """Every golden ``subtitle-qa-v1`` vector passes through the PyO3 adapter."""
    cases = _qa_cases(contract_source)
    assert cases["version"] == "subtitle-qa-v1"
    checked = 0
    for case in cases["qa_cases"]:
        if case["name"] == "unknown_request_field_is_rejected":
            # The adapter has a closed signature and cannot send unknown fields.
            continue
        request = case["request"]
        if request.get("kind") == "csv":
            envelope = sf.parse_csv(request["raw"], "table.csv").envelope
        else:
            envelope = sf.parse_srt(
                request["raw"], request.get("filename", "ep01.srt")
            ).envelope
        expect = case.get("expect")
        expect_error = case.get("expect_error")
        try:
            report = sf.run_srt_qa(
                envelope,
                request["target"],
                preset=request.get("preset"),
                source_text=request.get("source"),
                alignments=request.get("alignments"),
                thresholds=request.get("thresholds"),
                report_untranslated=bool(request.get("report_untranslated", False)),
            )
        except sf.StructuredFormatError as exc:
            assert expect is None and expect_error == {"code": exc.code}, case["name"]
            checked += 1
            continue
        assert expect is not None, case["name"]
        actual = {
            "qa_version": report.qa_version,
            "preset": report.preset,
            "thresholds": report.thresholds,
            "summary": report.summary,
            "cue_metrics": list(report.cue_metrics),
            "findings": [_finding_dict(finding) for finding in report.findings],
        }
        for key, value in expect.items():
            assert actual[key] == value, f"{case['name']}: {key}"
        checked += 1
    assert checked >= len(cases["qa_cases"]) - 1


def test_subtitle_qa_refuses_non_finite_thresholds_before_json(tmp_path) -> None:
    envelope = sf.parse_srt("1\n00:00:01,000 --> 00:00:03,000\n今汐\n").envelope
    for bad in (float("nan"), float("inf"), float("-inf"), True, "15"):
        assert _error_code(
            lambda bad=bad: sf.run_srt_qa(
                envelope, "Jinhsi", preset="cjk_standard", thresholds={"max_cps": bad}
            )
        ) == "structured_invalid_request"
    assert _error_code(
        lambda: sf.run_srt_qa(envelope, "Jinhsi", preset="cjk_standard", thresholds=["bad"])
    ) == "structured_invalid_request"
    assert _error_code(
        lambda: sf.export_proofsheet(
            envelope, "Jinhsi", qa_config={"preset": "cjk_standard", "thresholds": {"max_cps": float("nan")}}
        )
    ) == "structured_invalid_request"
    assert _error_code(
        lambda: sf.export_proofsheet(envelope, "Jinhsi", delimiter=";")
    ) == "structured_invalid_request"


def test_proofsheet_matches_core_golden_cases(contract_source) -> None:
    """Every golden ``proofsheet-export-v1`` vector passes through the PyO3 adapter."""
    cases = _qa_cases(contract_source)
    assert cases["proofsheet_version"] == "proofsheet-export-v1"
    checked = 0
    for case in cases["proofsheet_cases"]:
        request = case["request"]
        filename = request.get("filename", "ep01.srt")
        columns = request.get("columns")
        if filename.lower().endswith(".csv"):
            if columns is not None:
                envelope = sf.parse_csv(
                    request["raw"], filename,
                    source_col_index=columns["source"],
                    target_col_index=columns.get("target"),
                ).envelope
            else:
                envelope = sf.parse_structured_file(filename, request["raw"]).envelope
        elif filename.lower().endswith(".tsv"):
            envelope = sf.parse_structured_file(filename, request["raw"]).envelope
        elif filename.lower().endswith(".json"):
            envelope = sf.parse_structured_json(request["raw"], filename).envelope
        else:
            envelope = sf.parse_srt(request["raw"], filename).envelope
        notes = request.get("segment_notes")
        mapped_notes = (
            {int(key): value for key, value in notes.items()} if notes is not None else None
        )
        expect = case.get("expect")
        expect_error = case.get("expect_error")
        try:
            export = sf.export_proofsheet(
                envelope,
                request["target"],
                source_text=request.get("source"),
                alignments=request.get("alignments"),
                segment_notes=mapped_notes,
                delimiter=request.get("delimiter", ","),
                include_bom=request.get("include_bom"),
                eol=request.get("eol"),
                header_locale=request.get("header_locale"),
                neutralize_formulas=request.get("neutralize_formulas", True),
                qa_config=request.get("qa_config"),
            )
        except sf.StructuredFormatError as exc:
            assert expect is None and expect_error == {"code": exc.code}, case["name"]
            checked += 1
            continue
        assert expect is not None, case["name"]
        actual = {
            "proofsheet_version": export.proofsheet_version,
            "filename": export.filename,
            "content": export.content,
            "mime_type": export.mime_type,
            "delimiter": export.delimiter,
            "header_locale": export.header_locale,
            "include_bom": export.include_bom,
            "eol": export.eol,
            "column_count": export.column_count,
            "row_count": export.row_count,
            "translated_count": export.translated_count,
            "untranslated_count": export.untranslated_count,
            "non_translatable_count": export.non_translatable_count,
        }
        for key, value in expect.items():
            assert actual[key] == value, f"{case['name']}: {key}"
        checked += 1
    assert checked == len(cases["proofsheet_cases"])


def test_proofsheet_csv_tsv_defaults_and_bom() -> None:
    srt = "1\n00:00:01,000 --> 00:00:03,000\n今汐\n"
    envelope = sf.parse_srt(srt, "ep01.srt").envelope
    csv_export = sf.export_proofsheet(envelope, "Jinhsi")
    assert csv_export.delimiter == "," and csv_export.include_bom is True
    assert csv_export.filename == "ep01-proofsheet.csv"
    assert csv_export.to_bytes().startswith(b"\xef\xbb\xbf")
    assert csv_export.mime_type == "text/csv;charset=utf-8"
    tsv_export = sf.export_proofsheet(envelope, "Jinhsi", delimiter="\t")
    assert tsv_export.delimiter == "\t" and tsv_export.include_bom is False
    assert tsv_export.filename == "ep01-proofsheet.tsv"
    assert not tsv_export.to_bytes().startswith(b"\xef\xbb\xbf")
    assert tsv_export.mime_type == "text/tab-separated-values;charset=utf-8"
    assert tsv_export.content.split("\r\n", 1)[0] == "index\tstart\tend\tduration_s\tsource\ttarget\tstatus\tcps\tmax_line_chars\tline_count\tqa_flags\tlqa_notes"
    assert "cps_exceeded" not in csv_export.content
    # The QA pass is opt-in for sheets and includes the rule code in qa_flags.
    flagged = sf.export_proofsheet(
        envelope, "Jinhsi", eol="\n", include_bom=False,
        qa_config={"preset": "cjk_standard"},
    )
    assert ",2.000,今汐,Jinhsi,translated,3.000,6,1,," in flagged.content
    assert flagged.column_count == 12
