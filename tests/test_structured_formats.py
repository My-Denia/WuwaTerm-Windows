"""Structured format adapters: byte-exact round trips and fail-closed exports.

Every fixture is a hand-written sample of the material the adapters exist for: a
PV subtitle with coordinates and CRLF, a Wiki table with metadata columns and
RFC 4180 quoting, and a game key-value JSON with a 64-bit id. These tests run
without Qt, HTTP or the text kernel, because the adapters are pure functions of
the text.
"""
from __future__ import annotations

import json
import sys

import pytest

from wuwaterm_client import structured_formats as sf
from wuwaterm_client.structured_formats import (
    MAX_STRUCTURED_FILE_BYTES,
    MAX_STRUCTURED_SEGMENTS,
    StructuredFormatError,
    export_structured_document,
    is_reserved_wuwaterm_json,
    parse_csv,
    parse_srt,
    parse_structured_json,
    parse_tsv,
    reconfigure_csv_columns,
)


def error_code(call) -> str:
    with pytest.raises(StructuredFormatError) as raised:
        call()
    return raised.value.code


# -- SRT --------------------------------------------------------------------


def test_srt_round_trip_keeps_bom_crlf_coordinates_and_multiline_cues() -> None:
    crlf = "\ufeff" + "\r\n".join([
        "1",
        "00:00:01,000 --> 00:00:03,500 X1:100 X2:600 Y1:400 Y2:480",
        "今汐站在今州城头，",
        "遥望远方的残象潮。",
        "",
        "2",
        "00:00:04,250 --> 00:00:06,000",
        "「天光已明。」",
        "",
    ])
    parsed = parse_srt(crlf, "pv-ep01.srt")
    envelope = parsed.envelope
    assert envelope.kind == "srt"
    assert envelope.segment_count == 2
    assert envelope.eol == "\r\n"
    assert envelope.has_bom is True
    assert parsed.source == "今汐站在今州城头，\n遥望远方的残象潮。\n\n「天光已明。」"

    # Untouched: byte-for-byte the file we read.
    assert export_structured_document(envelope, parsed.source).content == crlf

    translated = ('Jinhsi stands atop Jinzhou,\ngazing at the distant Tacet Discord outbreak.'
                  '\n\n"Dawn has broken."')
    mono = export_structured_document(envelope, translated)
    assert mono.filename == "pv-ep01-translated.srt"
    assert (mono.exported_count, mono.untranslated_count) == (2, 0)
    assert mono.content == "\ufeff" + "\r\n".join([
        "1",
        "00:00:01,000 --> 00:00:03,500 X1:100 X2:600 Y1:400 Y2:480",
        "Jinhsi stands atop Jinzhou,",
        "gazing at the distant Tacet Discord outbreak.",
        "",
        "2",
        "00:00:04,250 --> 00:00:06,000",
        '"Dawn has broken."',
        "",
    ])

    bilingual = export_structured_document(envelope, translated, bilingual=True)
    assert bilingual.filename == "pv-ep01-bilingual.srt"
    assert bilingual.content == "\ufeff" + "\r\n".join([
        "1",
        "00:00:01,000 --> 00:00:03,500 X1:100 X2:600 Y1:400 Y2:480",
        "Jinhsi stands atop Jinzhou,",
        "gazing at the distant Tacet Discord outbreak.",
        "今汐站在今州城头，",
        "遥望远方的残象潮。",
        "",
        "2",
        "00:00:04,250 --> 00:00:06,000",
        '"Dawn has broken."',
        "「天光已明。」",
        "",
    ])

    # BOM survives as real bytes, not as a character buried mid-file.
    assert mono.to_bytes().startswith(b"\xef\xbb\xbf")


def test_srt_lf_without_trailing_newline() -> None:
    lf = "10\n00:01:02,340 --> 00:01:05,120\nEcho Resonance\n\n20\n00:01:06,000 --> 00:01:08,000\n<i>Jinhsi</i>"
    parsed = parse_srt(lf, "clip.srt")
    assert export_structured_document(parsed.envelope, parsed.source).content == lf
    # Two cues keep their own numbers and timecodes; the last one has no EOL.
    assert export_structured_document(parsed.envelope, "共鸣\n\n今汐").content == (
        "10\n00:01:02,340 --> 00:01:05,120\n共鸣\n\n20\n00:01:06,000 --> 00:01:08,000\n今汐"
    )


def test_srt_with_mixed_line_endings_round_trips_byte_for_byte() -> None:
    mixed = (
        "1\r\n00:00:01,000 --> 00:00:02,000\n今汐\r\n"
        "\r\n"
        "2\n00:00:03,000 --> 00:00:04,000\r\n天光已明\n"
    )
    parsed = parse_srt(mixed, "mixed.srt")
    assert export_structured_document(parsed.envelope, parsed.source).content == mixed
    # Each cue's lines keep their own terminators, not the file's dominant one.
    assert export_structured_document(parsed.envelope, "Jinhsi\n\nDawn").content == (
        "1\r\n00:00:01,000 --> 00:00:02,000\nJinhsi\r\n"
        "\r\n"
        "2\n00:00:03,000 --> 00:00:04,000\r\nDawn\n"
    )


def test_a_cue_without_text_stays_verbatim_and_is_not_a_segment() -> None:
    srt = "1\n00:00:01,000 --> 00:00:02,000\n\n\n2\n00:00:03,000 --> 00:00:04,000\n有词\n"
    parsed = parse_srt(srt, "gap.srt")
    assert parsed.envelope.segment_count == 1
    assert export_structured_document(parsed.envelope, parsed.source).content == srt
    exported = export_structured_document(parsed.envelope, "word")
    assert exported.exported_count == 1
    assert exported.content == "1\n00:00:01,000 --> 00:00:02,000\n\n\n2\n00:00:03,000 --> 00:00:04,000\nword\n"


# -- CSV / TSV --------------------------------------------------------------


def test_csv_rfc4180_round_trip_keeps_bom_metadata_columns_and_quoting() -> None:
    csv_input = "\ufeff" + "\r\n".join([
        "id,speaker,source,target,note",
        '101,"今汐, 令尹","她说：""欢迎来到今州，\r\n请随我来。""","","开场, 带逗号"',
        '102,忌炎,"第一段\r\n\r\n第二段","","含空行"',
        '103,系统,"","","空原文行"',
        "",
    ])
    parsed = parse_csv(csv_input, "dialogue.csv")
    envelope = parsed.envelope
    assert (envelope.source_col_index, envelope.target_col_index) == (2, 3)
    assert (envelope.segment_count, envelope.slot_count) == (2, 3)
    assert parsed.target == ""

    # An untranslated export writes the file back unchanged.
    assert export_structured_document(envelope, "").content == csv_input

    translated = "\n\n".join([
        'She said: "Welcome to Jinzhou,\nplease follow me."',
        "Paragraph one, translated",
        "Paragraph two",
    ])
    exported = export_structured_document(envelope, translated)
    assert exported.filename == "dialogue-translated.csv"
    assert exported.exported_count == 2
    assert exported.content == "\ufeff" + "\r\n".join([
        "id,speaker,source,target,note",
        '101,"今汐, 令尹","她说：""欢迎来到今州，\r\n请随我来。""","She said: ""Welcome to Jinzhou,\r\nplease follow me.""","开场, 带逗号"',
        '102,忌炎,"第一段\r\n\r\n第二段","Paragraph one, translated\r\n\r\nParagraph two","含空行"',
        '103,系统,"","","空原文行"',
        "",
    ])


def test_csv_without_target_column_appends_one_and_columns_can_be_switched() -> None:
    source_only = "id,speaker,zh,timestamp\n1,今汐,\"你好, 漂泊者\",00:01\n2,长离,幸会,00:05\n"
    parsed = parse_csv(source_only, "lines.csv")
    assert (parsed.envelope.source_col_index, parsed.envelope.target_col_index) == (2, -1)
    assert parsed.envelope.appended_target_header == "target"
    assert export_structured_document(parsed.envelope, "Hello, Rover\n\nPleased to meet you").content == (
        'id,speaker,zh,timestamp,target\n1,今汐,"你好, 漂泊者",00:01,"Hello, Rover"\n'
        "2,长离,幸会,00:05,Pleased to meet you\n"
    )

    switched = reconfigure_csv_columns(parsed.envelope, 1, -1)
    assert switched.source == "今汐\n\n长离"
    assert switched.envelope.source_col_index == 1


def test_tsv_partial_translations_use_alignments_and_never_shift_rows() -> None:
    tsv_input = "id\toriginal\ttranslated\tnote\n1\t今汐\tJinhsi\t主角\n2\t声骸\t\t术语\n3\t忌炎\tJiyan\t将军\n"
    parsed = parse_tsv(tsv_input, "terms.tsv")
    assert parsed.envelope.kind == "tsv"
    assert (parsed.envelope.source_col_index, parsed.envelope.target_col_index) == (1, 2)
    alignments = parsed.alignments
    assert alignments is not None and len(alignments) == 3
    assert alignments[0]["target"]["text"] == "Jinhsi"
    assert alignments[1]["target"] is None
    assert alignments[2]["target"]["text"] == "Jiyan"

    unchanged = export_structured_document(
        parsed.envelope, parsed.target, source_text=parsed.source, alignments=alignments
    )
    assert unchanged.content == tsv_input

    # A complete target needs no alignments at all.
    full = export_structured_document(parsed.envelope, "Jinhsi\n\nEcho\n\nJiyan")
    assert full.filename == "terms-translated.tsv"
    assert full.content == (
        "id\toriginal\ttranslated\tnote\n1\t今汐\tJinhsi\t主角\n2\t声骸\tEcho\t术语\n3\t忌炎\tJiyan\t将军\n"
    )


def test_untouched_cells_keep_their_own_bytes_including_padding_and_missing_cells() -> None:
    samples = [
        'source,target\nA," B "\n',              # quoted padding around the translation
        "source,target\nA\nB,b\n\nC",          # rows with no target cell at all
        'source,target\r\n"a ""quoted"", cell",  \r\n',  # unquoted, whitespace-only cell
        "source\nA,metadata\n\nB",              # extra metadata cell, no target column
    ]
    for text in samples:
        parsed = parse_csv(text, "t.csv")
        exported = export_structured_document(
            parsed.envelope, parsed.target, source_text=parsed.source, alignments=parsed.alignments
        )
        assert exported.content == text, text


def test_a_translated_cell_keeps_its_padding_and_gains_no_delimiters() -> None:
    parsed = parse_csv('source,target\nA," B "\n', "pad.csv")
    assert export_structured_document(parsed.envelope, " See ").content == "source,target\nA, See \n"

    # A row that has no target cell at all gains one only when it is translated;
    # here only B is, so A and C keep exactly the cells they came with.
    sparse = parse_csv("source,target\nA\nB,b\n\nC", "ragged.csv")
    out = export_structured_document(
        sparse.envelope, sparse.target, source_text=sparse.source, alignments=sparse.alignments
    )
    assert out.content == "source,target\nA\nB,b\n\nC"


def test_ragged_csv_rows_and_blank_lines_survive_a_translated_export() -> None:
    # Header names one column, a data row carries extra metadata, a blank line
    # separates rows: the appended target column must not eat the metadata.
    ragged = "source\nA,metadata\n\nB"
    parsed = parse_csv(ragged, "ragged.csv")
    exported = export_structured_document(parsed.envelope, "AA\n\nBB")
    assert exported.content == "source,,target\nA,metadata,AA\n\nB,,BB"


# -- key-value JSON ---------------------------------------------------------


def test_nested_json_round_trip_keeps_64bit_ids_float_literals_and_indentation() -> None:
    nested = "\r\n".join([
        "{",
        '    "meta": {',
        '        "id": 9007199254740993,',
        '        "ratio": 1.00,',
        '        "active": true,',
        '        "empty": "",',
        '        "note": null',
        "    },",
        '    "ui": {',
        '        "title": "今州城",',
        '        "toString": "共鸣回路",',
        '        "lines": [',
        '            "第一句台词",',
        '            "第二句\\n换行台词"',
        "        ]",
        "    }",
        "}",
        "",
    ])
    parsed = parse_structured_json(nested, "dialog.json")
    assert parsed.envelope.segment_count == 4
    assert parsed.source == "今州城\n\n共鸣回路\n\n第一句台词\n\n第二句\n换行台词"
    assert export_structured_document(parsed.envelope, parsed.source).content == nested

    translated = "Jinzhou City\n\nForte Circuit\n\nFirst dialogue line\n\nSecond\nwrapped line"
    exported = export_structured_document(parsed.envelope, translated)
    assert exported.filename == "dialog-translated.json"
    assert exported.exported_count == 4
    assert '"id": 9007199254740993,' in exported.content
    assert '"ratio": 1.00,' in exported.content
    assert '\r\n    "ui": {\r\n' in exported.content
    reparsed = json.loads(exported.content)
    assert reparsed["ui"] == {
        "title": "Jinzhou City",
        "toString": "Forte Circuit",
        "lines": ["First dialogue line", "Second\nwrapped line"],
    }
    # The 64-bit id is still an exact integer, never a rounded float.
    assert reparsed["meta"]["id"] == 9007199254740993

    minified = '{"bigId":9007199254740993,"a":"今汐","b":42}'
    min_parsed = parse_structured_json(minified, "min.json")
    assert export_structured_document(min_parsed.envelope, "Jinhsi").content == (
        '{"bigId":9007199254740993,"a":"Jinhsi","b":42}'
    )


@pytest.mark.parametrize("declared", [
    "wuwaterm-manuscript-v1",
    "wuwaterm-termbase-v1",
    "wuwaterm-tm-v1",
    "wuwaterm-result-v2",
])
def test_wuwaterm_schemas_are_never_read_as_key_value_json(declared: str) -> None:
    document = json.dumps({"format": declared, "source": "今汐", "target": "Jinhsi"})
    assert is_reserved_wuwaterm_json(json.loads(document)) == declared
    assert error_code(lambda: parse_structured_json(document)) == "structured_reserved_wuwaterm_json"
    assert is_reserved_wuwaterm_json({"note": "hi"}) is None


# -- fail-safe reading ------------------------------------------------------


@pytest.mark.parametrize("body", [
    '{"k": "a\\u0000b"}',   # NUL: the editor cannot display it
    '{"k": "\\ud800"}',     # a lone surrogate: the manuscript schema refuses it
    '{"k": "\\u0001"}',     # a control character the raw-text check cannot see
])
def test_json_escapes_that_decode_to_binary_are_refused(body: str) -> None:
    assert error_code(lambda: parse_structured_json(body)) == "structured_binary_content"


def test_a_json_deeper_than_the_interpreter_can_parse_is_refused_as_too_deep() -> None:
    deep = "[" * 400 + '"a"' + "]" * 400
    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(160)
    try:
        assert error_code(lambda: parse_structured_json(deep)) == "structured_too_deep"
    finally:
        sys.setrecursionlimit(limit)


def test_corrupt_empty_binary_oversized_and_too_deep_inputs_are_refused() -> None:
    assert error_code(lambda: parse_srt("   \n\t  ")) == "structured_empty_file"
    assert error_code(
        lambda: parse_srt("1\n00:00:01,000 --> 00:00:02,000\nhello\x00world")
    ) == "structured_binary_content"
    assert error_code(lambda: parse_srt("not an srt file at all")) == "structured_invalid_srt"
    assert error_code(
        lambda: parse_srt("1\n00:00:01,000 --> 00:00:02,000\n   ")
    ) == "structured_no_segments"

    assert error_code(lambda: parse_csv("")) == "structured_empty_file"
    assert error_code(lambda: parse_csv('source,target\n"unclosed quote,foo')) == "structured_invalid_csv"
    assert error_code(lambda: parse_csv('source,target\n"abc"junk,foo')) == "structured_invalid_csv"
    assert error_code(lambda: parse_csv("source,target\n")) == "structured_no_segments"

    assert error_code(lambda: parse_structured_json("{bad json")) == "structured_invalid_json"
    assert error_code(lambda: parse_structured_json('"bare string"')) == "structured_invalid_json"
    assert error_code(
        lambda: parse_structured_json('{"count": 1, "empty": "  "}')
    ) == "structured_no_segments"
    assert error_code(
        lambda: parse_structured_json('{"__proto__": {"a": "b"}, "ok": "hi"}')
    ) == "structured_forbidden_key"

    huge = "1\n00:00:01,000 --> 00:00:02,000\n" + "a" * (MAX_STRUCTURED_FILE_BYTES + 16)
    assert error_code(lambda: parse_srt(huge)) == "structured_too_large"

    too_many = "\n".join(["source", *(f"row-{index}" for index in range(MAX_STRUCTURED_SEGMENTS + 1))])
    assert error_code(lambda: parse_csv(too_many)) == "structured_too_many_segments"

    deep = '{"a":' * 70 + '"hi"' + "}" * 70
    assert error_code(lambda: parse_structured_json(deep)) == "structured_too_deep"


def test_file_dispatch_uses_the_extension_and_refuses_the_rest() -> None:
    assert sf.kind_for_filename("D:/x/PV.SRT") == "srt"
    assert sf.kind_for_filename("table.tsv") == "tsv"
    assert sf.kind_for_filename("notes.txt") is None
    parsed = sf.parse_structured_file("/tmp/dir/strings.json", '{"a": "今汐"}')
    assert parsed.envelope.filename == "strings.json"
    assert parsed.source == "今汐"
    assert error_code(
        lambda: sf.parse_structured_file("notes.txt", "今汐")
    ) == "structured_unsupported_type"


# -- fail-closed export -----------------------------------------------------


def test_export_refuses_a_shifted_or_truncated_translation_instead_of_writing() -> None:
    json_text = '{"a": "A", "b": "B", "c": "C"}'
    parsed = parse_structured_json(json_text, "abc.json")

    # A dropped paragraph and an extra one both have the wrong slot count.
    assert error_code(
        lambda: export_structured_document(parsed.envelope, "AA\n\nCC")
    ) == "structured_export_alignment_mismatch"
    assert error_code(
        lambda: export_structured_document(parsed.envelope, "AA\n\nBB\n\nCC\n\nDD")
    ) == "structured_export_alignment_mismatch"

    # Explicit alignments place a partially translated target correctly.
    aligned = export_structured_document(parsed.envelope, "AA\n\nCC", alignments=[
        {"source": {"start": 0, "end": 1, "text": "A"},
         "target": {"start": 0, "end": 2, "text": "AA"}},
        {"source": {"start": 3, "end": 4, "text": "B"}, "target": None},
        {"source": {"start": 6, "end": 7, "text": "C"},
         "target": {"start": 4, "end": 6, "text": "CC"}},
    ])
    assert aligned.content == '{"a": "AA", "b": "B", "c": "CC"}'

    # The same alignments plus a hand-typed paragraph outside them is refused
    # rather than dropping the new text on the floor.
    assert error_code(lambda: export_structured_document(
        parsed.envelope, "AA\n\nCC\n\nDD", alignments=[
            {"source": {"start": 0, "end": 1, "text": "A"},
             "target": {"start": 0, "end": 2, "text": "AA"}},
            {"source": {"start": 3, "end": 4, "text": "B"}, "target": None},
            {"source": {"start": 6, "end": 7, "text": "C"},
             "target": {"start": 4, "end": 6, "text": "CC"}},
        ]
    )) == "structured_export_alignment_mismatch"


def test_a_half_filled_table_the_workfile_cannot_hold_is_refused_before_import() -> None:
    long_row = "x" * 2001
    assert error_code(lambda: parse_csv(f"source,target\n{long_row},A\ny,\n")) == (
        "structured_alignments_unrepresentable"
    )
    # 65 half-filled rows exceed the manuscript's 64-alignment cap as well.
    rows = "\n".join(f"r{index},t{index}" for index in range(64))
    assert error_code(lambda: parse_csv(f"source,target\n{rows}\ny,\n")) == (
        "structured_alignments_unrepresentable"
    )
    # A *complete* column needs no alignments, so a long row is fine there.
    complete = parse_csv(f"source,target\n{long_row},A\n")
    assert complete.target == "A" and complete.alignments is None


def test_export_refuses_a_source_that_no_longer_matches_the_imported_slots() -> None:
    srt = "1\n00:00:01,000 --> 00:00:02,000\nA\n\n2\n00:00:03,000 --> 00:00:04,000\nB\n\n3\n00:00:05,000 --> 00:00:06,000\nC\n"
    parsed = parse_srt(srt, "abc.srt")
    assert error_code(lambda: export_structured_document(
        parsed.envelope, "AA\n\nCC", source_text="A\n\nC"
    )) == "structured_export_alignment_mismatch"
    # Same paragraph count, different identities: still refused.
    assert error_code(lambda: export_structured_document(
        parsed.envelope, "AA\n\nCC\n\nDD", source_text="A\n\nC\n\nD"
    )) == "structured_export_alignment_mismatch"


def test_half_a_multi_paragraph_value_is_refused_not_mixed() -> None:
    csv_input = 'source,target\n"第一段\n\n第二段",\n'
    parsed = parse_csv(csv_input, "pair.csv")
    assert parsed.envelope.slot_count == 2
    # Only the second of the two paragraphs translated: the cell would mix
    # translated and untranslated text, so the export refuses.
    assert error_code(lambda: export_structured_document(parsed.envelope, "\n\n第二段译文")) == (
        "structured_export_alignment_mismatch"
    )
    assert export_structured_document(parsed.envelope, "第一段译文\n\n第二段译文").content == (
        'source,target\n"第一段\n\n第二段","第一段译文\n\n第二段译文"\n'
    )


def test_untranslated_export_copies_the_imported_file_byte_for_byte() -> None:
    samples = {
        "a.srt": ("\ufeff1\r\n00:00:01,000 --> 00:00:02,000\r\n今汐\r\n", "今汐"),
        "a.csv": ("\ufeffsource,target\r\n今汐,\r\n", ""),
        "a.json": ('\ufeff{\n  "id": 9007199254740993,\n  "hero": "今汐"\n}\n', "今汐"),
    }
    for name, (text, target) in samples.items():
        parsed = sf.parse_structured_file(name, text)
        assert parsed.source == "今汐", name
        assert export_structured_document(parsed.envelope, target).content == text, name
