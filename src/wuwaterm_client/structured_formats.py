"""Thin PyO3 adapter for lossless structured localization formats (``structured-formats-v1``).

Delegates SRT, RFC 4180 CSV/TSV, and key-value JSON parsing, column switching,
slot validation, and single-pass splice export to the shared Core Rust text
kernel (``_wuwaterm_text_kernel``).

Stateless raw-text-driven design: no cross-language AST is stored in Python.
``StructuredFormatEnvelope`` retains only the original UTF-8 ``raw`` text,
format kind, filename, column selection, integrity hashes, and display
summaries; reconfiguring columns, validating slots, and exporting deterministically
re-scan ``raw`` inside the Rust kernel.

Pure Python + native kernel: no Qt, no HTTP.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from wuwaterm.native_kernel import require_native_module

MAX_STRUCTURED_FILE_BYTES = 1_048_576
MAX_STRUCTURED_SEGMENTS = 512
MAX_JSON_DEPTH = 64

STRUCTURED_SUFFIXES = (".srt", ".csv", ".tsv")
SUBTITLE_QA_PRESETS = ("cjk_standard", "latin_standard", "cjk_strict", "latin_strict", "custom")
PROOFSHEET_DELIMITERS = (",", "\t")
MAX_SEGMENT_NOTES = 512
MAX_SEGMENT_NOTE_BYTES = 1024

_RESERVED_FORMAT = re.compile(r"wuwaterm-", re.IGNORECASE)


class StructuredFormatError(ValueError):
    """Structured file refused by ``structured-formats-v1`` (raw text is never echoed)."""

    def __init__(
        self,
        code: str,
        *,
        line: int | None = None,
        slot_index: int | None = None,
        cue_index: int | None = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.line = line
        self.slot_index = slot_index
        self.cue_index = cue_index


@dataclass(frozen=True)
class StructuredFormatEnvelope:
    """Stateless raw-text envelope for an imported SRT, CSV/TSV, or key-value JSON file."""

    kind: str
    filename: str
    raw: str
    has_bom: bool
    eol: str
    segment_count: int
    slot_count: int
    raw_sha256: str
    source_slots_sha256: str
    headers: tuple[str, ...] = ()
    source_col_index: int | None = None
    target_col_index: int | None = None
    appended_target_header: str = ""
    import_revision: object | None = None
    srt_metrics: tuple[dict[str, Any], ...] | None = None

    @property
    def is_table(self) -> bool:
        return self.kind in ("csv", "tsv")

    @property
    def columns_payload(self) -> dict[str, int | None] | None:
        if not self.is_table or self.source_col_index is None:
            return None
        target = None if self.target_col_index is None or self.target_col_index < 0 else self.target_col_index
        return {"source": self.source_col_index, "target": target}


StructuredEnvelope = StructuredFormatEnvelope


@dataclass(frozen=True)
class ParsedStructured:
    """One imported structured file: its stateless envelope, draft texts, and explicit alignments."""

    envelope: StructuredFormatEnvelope
    source: str
    target: str
    alignments: list[dict[str, Any]] | None
    cell_pairs: list[dict[str, int]] | None = None


@dataclass(frozen=True)
class StructuredExport:
    """One lossless structured export ready to be written as UTF-8 bytes."""

    filename: str
    content: str
    mime_type: str
    exported_count: int
    total_count: int
    untranslated_count: int
    srt_metrics: tuple[dict[str, Any], ...] | None = None

    def to_bytes(self) -> bytes:
        return self.content.encode("utf-8")


@dataclass(frozen=True)
class SubtitleQaFinding:
    """One ``subtitle-qa-v1`` finding, in the kernel's report order."""

    cue_index: int
    slot_start: int | None
    start_ms: int
    end_ms: int
    code: str
    severity: str
    observed: float | None = None
    threshold: float | None = None
    detail: str | None = None


@dataclass(frozen=True)
class SubtitleQaReport:
    """One deterministic ``subtitle-qa-v1`` report for an SRT draft."""

    qa_version: str
    preset: str
    thresholds: dict[str, Any]
    summary: dict[str, Any]
    cue_metrics: tuple[dict[str, Any], ...]
    findings: tuple[SubtitleQaFinding, ...]

    @property
    def peak_cps(self) -> float | None:
        """Highest measured CPS across cue metrics; untranslated cues stay None."""
        values = [
            float(metric["cps"])
            for metric in self.cue_metrics
            if metric.get("cps") is not None
        ]
        return max(values) if values else None


@dataclass(frozen=True)
class ProofsheetExport:
    """One bilingual LQA proofsheet ready to be written as UTF-8 bytes."""

    proofsheet_version: str
    filename: str
    content: str
    mime_type: str
    delimiter: str
    header_locale: str
    include_bom: bool
    eol: str
    column_count: int
    row_count: int
    translated_count: int
    untranslated_count: int
    non_translatable_count: int

    def to_bytes(self) -> bytes:
        return self.content.encode("utf-8")


def _native_kernel() -> Any:
    return require_native_module()


def _assert_valid_utf8(text: str) -> None:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise StructuredFormatError("structured_binary_content") from exc


def _validate_thresholds(thresholds: Any) -> dict[str, Any] | None:
    """Copy QA threshold overrides after refusing non-finite numbers.

    Python's ``json.dumps`` would otherwise write ``NaN``/``Infinity`` (which
    the Rust parser rejects at best, and which JavaScript would read as
    ``null`` and silently turn into a disabled check).
    """
    if thresholds is None:
        return None
    if not isinstance(thresholds, Mapping):
        raise StructuredFormatError("structured_invalid_request")
    cleaned: dict[str, Any] = {}
    for key, value in thresholds.items():
        if not isinstance(key, str):
            raise StructuredFormatError("structured_invalid_request")
        if value is not None:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise StructuredFormatError("structured_invalid_request")
            if isinstance(value, float) and not math.isfinite(value):
                raise StructuredFormatError("structured_invalid_request")
        cleaned[key] = value
    return cleaned


def _validate_qa_config(qa_config: Any) -> dict[str, Any] | None:
    if qa_config is None:
        return None
    if not isinstance(qa_config, Mapping):
        raise StructuredFormatError("structured_invalid_request")
    config = dict(qa_config)
    if "thresholds" in config:
        config["thresholds"] = _validate_thresholds(config["thresholds"])
    return config


def _call_formats(fn_name: str, request: dict[str, Any]) -> dict[str, Any]:
    kernel = _native_kernel()
    fn = getattr(kernel, fn_name)
    raw_response = fn(json.dumps(request, ensure_ascii=False))
    response = json.loads(raw_response)
    if not response.get("ok"):
        err = response.get("error") or {}
        raise StructuredFormatError(
            str(err.get("code") or "structured_invalid_request"),
            line=err.get("line"),
            slot_index=err.get("slot_index"),
            cue_index=err.get("cue_index"),
        )
    return response["data"]


def _build_columns_selection(
    source_col_index: int | None, target_col_index: int | None
) -> dict[str, int | None] | None:
    if source_col_index is None:
        if target_col_index is not None:
            raise StructuredFormatError("structured_invalid_csv")
        return None
    if isinstance(source_col_index, bool) or not isinstance(source_col_index, int) or source_col_index < 0:
        raise StructuredFormatError("structured_invalid_csv")
    if target_col_index is None or target_col_index == -1:
        target: int | None = None
    elif isinstance(target_col_index, bool) or not isinstance(target_col_index, int) or target_col_index < -1:
        raise StructuredFormatError("structured_invalid_csv")
    else:
        target = target_col_index
    return {"source": source_col_index, "target": target}


def is_reserved_wuwaterm_json(value: Any) -> str | None:
    """The WuwaTerm ``format`` a parsed JSON object declares, when it declares one."""
    if not isinstance(value, Mapping):
        return None
    declared = value.get("format")
    if isinstance(declared, str) and _RESERVED_FORMAT.match(declared):
        return declared
    return None


def kind_for_filename(filename: str) -> str | None:
    """``'srt'``/``'csv'``/``'tsv'``/``'json'`` for a name this module can read."""
    lower = filename.strip().lower()
    for suffix, kind in ((".srt", "srt"), (".csv", "csv"), (".tsv", "tsv"), (".json", "json")):
        if lower.endswith(suffix):
            return kind
    return None


def _parse_via_kernel(
    text: str,
    *,
    filename: str | None = None,
    kind: str | None = None,
    columns: dict[str, int | None] | None = None,
    include_srt_metrics: bool = True,
) -> ParsedStructured:
    _assert_valid_utf8(text)
    request: dict[str, Any] = {
        "raw": text,
        "include_srt_metrics": include_srt_metrics,
    }
    if kind is not None:
        request["kind"] = kind
    if filename is not None:
        request["filename"] = filename
    if columns is not None:
        request["columns"] = columns
    data = _call_formats("formats_parse_v1", request)

    cols = data.get("columns")
    source_col: int | None = None
    target_col: int | None = None
    if isinstance(cols, Mapping):
        source_col = int(cols["source"])
        raw_target = cols.get("target")
        target_col = -1 if raw_target is None else int(raw_target)
    headers = tuple(str(h) for h in (data.get("headers") or ()))
    raw_metrics = data.get("srt_metrics")
    srt_metrics = tuple(dict(item) for item in raw_metrics) if isinstance(raw_metrics, list) else None

    source_text = str(data["source"])
    target_text = str(data["target"])
    alignments = data.get("alignments")

    envelope = StructuredFormatEnvelope(
        kind=str(data["kind"]),
        filename=str(data["filename"]),
        raw=text,
        has_bom=bool(data["has_bom"]),
        eol=str(data["eol"]),
        segment_count=int(data["segment_count"]),
        slot_count=int(data["slot_count"]),
        raw_sha256=str(data["raw_sha256"]),
        source_slots_sha256=str(data["source_slots_sha256"]),
        headers=headers,
        source_col_index=source_col,
        target_col_index=target_col,
        appended_target_header=str(data.get("appended_target_header") or ""),
        srt_metrics=srt_metrics,
    )
    return ParsedStructured(
        envelope=envelope,
        source=source_text,
        target=target_text,
        alignments=alignments,
        cell_pairs=data.get("cell_pairs"),
    )


def parse_srt(text: str, filename: str = "subtitles.srt") -> ParsedStructured:
    """Parse an SRT subtitle file via the shared Rust text kernel."""
    return _parse_via_kernel(text, filename=filename, kind="srt")


def parse_csv(
    text: str,
    filename: str = "table.csv",
    *,
    source_col_index: int | None = None,
    target_col_index: int | None = None,
) -> ParsedStructured:
    """Parse a CSV table via the shared Rust text kernel."""
    columns = _build_columns_selection(source_col_index, target_col_index)
    return _parse_via_kernel(text, filename=filename, kind="csv", columns=columns)


def parse_tsv(
    text: str,
    filename: str = "table.tsv",
    *,
    source_col_index: int | None = None,
    target_col_index: int | None = None,
) -> ParsedStructured:
    """Parse a TSV table via the shared Rust text kernel."""
    columns = _build_columns_selection(source_col_index, target_col_index)
    return _parse_via_kernel(text, filename=filename, kind="tsv", columns=columns)


def parse_structured_json(text: str, filename: str = "strings.json") -> ParsedStructured:
    """Parse a key-value JSON document via the shared Rust text kernel."""
    return _parse_via_kernel(text, filename=filename, kind="json")


def parse_structured_file(filename: str, text: str) -> ParsedStructured:
    """Parse any supported structured file by its filename extension."""
    kind = kind_for_filename(filename)
    if kind is None:
        raise StructuredFormatError("structured_unsupported_type")
    return _parse_via_kernel(text, filename=filename, kind=kind)


def reconfigure_csv_columns(
    envelope: StructuredFormatEnvelope,
    source_col_index: int,
    target_col_index: int,
) -> ParsedStructured:
    """Re-parse a table's raw text under another source/target column pair."""
    if not envelope.is_table:
        raise StructuredFormatError("structured_invalid_csv")
    columns = _build_columns_selection(source_col_index, target_col_index)
    return _parse_via_kernel(envelope.raw, filename=envelope.filename, kind=envelope.kind, columns=columns)


def export_structured_document(
    envelope: StructuredFormatEnvelope,
    target_text: str,
    *,
    source_text: str | None = None,
    alignments: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None = None,
    bilingual: bool = False,
    bilingual_order: str = "target-first",
    include_srt_metrics: bool = False,
) -> StructuredExport:
    """Splice ``target_text`` back into ``envelope.raw`` fail-closed via the Rust kernel."""
    _assert_valid_utf8(envelope.raw)
    _assert_valid_utf8(target_text)
    if source_text is not None:
        _assert_valid_utf8(source_text)
    request: dict[str, Any] = {
        "raw": envelope.raw,
        "kind": envelope.kind,
        "filename": envelope.filename,
        "target": target_text,
        "bilingual": bool(bilingual),
        "bilingual_order": bilingual_order,
        "include_srt_metrics": bool(include_srt_metrics),
    }
    if envelope.columns_payload is not None:
        request["columns"] = envelope.columns_payload
    if source_text is not None:
        request["source"] = source_text
    if alignments is not None:
        request["alignments"] = alignments
    data = _call_formats("formats_export_v1", request)
    raw_metrics = data.get("srt_metrics")
    srt_metrics = tuple(dict(item) for item in raw_metrics) if isinstance(raw_metrics, list) else None
    return StructuredExport(
        filename=str(data["filename"]),
        content=str(data["content"]),
        mime_type=str(data["mime_type"]),
        exported_count=int(data["exported_count"]),
        total_count=int(data["total_count"]),
        untranslated_count=int(data["untranslated_count"]),
        srt_metrics=srt_metrics,
    )


def validate_structured_target_slots(
    envelope: StructuredFormatEnvelope,
    target_text: str,
    *,
    source_text: str | None = None,
    alignments: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None = None,
) -> bool:
    """Return True when ``target_text`` preserves ``envelope`` slots, hashes, and SRT boundaries."""
    try:
        _assert_valid_utf8(envelope.raw)
        _assert_valid_utf8(target_text)
        if source_text is not None:
            _assert_valid_utf8(source_text)
        request: dict[str, Any] = {
            "raw": envelope.raw,
            "kind": envelope.kind,
            "filename": envelope.filename,
            "target": target_text,
            "expected_raw_sha256": envelope.raw_sha256,
            "expected_source_slots_sha256": envelope.source_slots_sha256,
        }
        if envelope.columns_payload is not None:
            request["columns"] = envelope.columns_payload
        if source_text is not None:
            request["source"] = source_text
        if alignments is not None:
            request["alignments"] = alignments
        data = _call_formats("formats_validate_slots_v1", request)
        return bool(data.get("valid"))
    except StructuredFormatError:
        return False


def run_srt_qa(
    envelope: StructuredFormatEnvelope,
    target_text: str,
    *,
    preset: str,
    source_text: str | None = None,
    alignments: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None = None,
    thresholds: Mapping[str, Any] | None = None,
    report_untranslated: bool = False,
) -> SubtitleQaReport:
    """Run ``subtitle-qa-v1`` against an SRT envelope and the current target.

    The preset is explicit; per-field threshold overrides may disable a check
    with ``None``. Non-finite numeric thresholds are refused before they reach
    JSON serialization. Findings never echo raw user text.
    """
    if envelope.kind != "srt":
        raise StructuredFormatError("structured_unsupported_type")
    if not isinstance(preset, str) or not preset:
        raise StructuredFormatError("structured_invalid_request")
    _assert_valid_utf8(envelope.raw)
    _assert_valid_utf8(target_text)
    if source_text is not None:
        _assert_valid_utf8(source_text)
    request: dict[str, Any] = {
        "raw": envelope.raw,
        "kind": envelope.kind,
        "filename": envelope.filename,
        "target": target_text,
        "preset": preset,
        "report_untranslated": bool(report_untranslated),
    }
    if source_text is not None:
        request["source"] = source_text
    if alignments is not None:
        request["alignments"] = alignments
    if thresholds is not None:
        request["thresholds"] = _validate_thresholds(thresholds)
    data = _call_formats("formats_srt_qa_v1", request)
    findings = tuple(
        SubtitleQaFinding(
            cue_index=int(item["cue_index"]),
            slot_start=None if item.get("slot_start") is None else int(item["slot_start"]),
            start_ms=int(item["start_ms"]),
            end_ms=int(item["end_ms"]),
            code=str(item["code"]),
            severity=str(item["severity"]),
            observed=None if item.get("observed") is None else float(item["observed"]),
            threshold=None if item.get("threshold") is None else float(item["threshold"]),
            detail=None if item.get("detail") is None else str(item["detail"]),
        )
        for item in (data.get("findings") or ())
    )
    return SubtitleQaReport(
        qa_version=str(data["qa_version"]),
        preset=str(data["preset"]),
        thresholds=dict(data.get("thresholds") or {}),
        summary=dict(data.get("summary") or {}),
        cue_metrics=tuple(dict(metric) for metric in (data.get("cue_metrics") or ())),
        findings=findings,
    )


def export_proofsheet(
    envelope: StructuredFormatEnvelope,
    target_text: str,
    *,
    source_text: str | None = None,
    alignments: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None = None,
    segment_notes: Mapping[int, str] | None = None,
    delimiter: str = ",",
    include_bom: bool | None = None,
    eol: str | None = None,
    header_locale: str | None = None,
    neutralize_formulas: bool = True,
    qa_config: Mapping[str, Any] | None = None,
) -> ProofsheetExport:
    """Build the bilingual LQA proofsheet (``proofsheet-export-v1``).

    SRT documents produce the 12-column cue sheet (with inline ``qa_flags``
    when ``qa_config`` is given); CSV/TSV/JSON documents produce the 5-column
    slot sheet, which rejects ``qa_config``. Reviewer notes are keyed by the
    0-based slot index.
    """
    _assert_valid_utf8(envelope.raw)
    _assert_valid_utf8(target_text)
    if source_text is not None:
        _assert_valid_utf8(source_text)
    if delimiter not in PROOFSHEET_DELIMITERS:
        raise StructuredFormatError("structured_invalid_request")
    if include_bom is not None and not isinstance(include_bom, bool):
        raise StructuredFormatError("structured_invalid_request")
    request: dict[str, Any] = {
        "raw": envelope.raw,
        "kind": envelope.kind,
        "filename": envelope.filename,
        "target": target_text,
        "delimiter": delimiter,
        "neutralize_formulas": bool(neutralize_formulas),
    }
    if envelope.columns_payload is not None:
        request["columns"] = envelope.columns_payload
    if source_text is not None:
        request["source"] = source_text
    if alignments is not None:
        request["alignments"] = alignments
    if segment_notes is not None:
        if not isinstance(segment_notes, Mapping):
            raise StructuredFormatError("structured_invalid_request")
        notes: dict[str, str] = {}
        for key, note in segment_notes.items():
            if isinstance(key, bool) or not isinstance(key, int):
                raise StructuredFormatError("structured_invalid_request")
            if not isinstance(note, str):
                raise StructuredFormatError("structured_invalid_request")
            _assert_valid_utf8(note)
            notes[str(key)] = note
        request["segment_notes"] = notes
    if include_bom is not None:
        request["include_bom"] = include_bom
    if eol is not None:
        request["eol"] = eol
    if header_locale is not None:
        request["header_locale"] = header_locale
    if qa_config is not None:
        request["qa_config"] = _validate_qa_config(qa_config)
    data = _call_formats("formats_export_proofsheet_v1", request)
    return ProofsheetExport(
        proofsheet_version=str(data["proofsheet_version"]),
        filename=str(data["filename"]),
        content=str(data["content"]),
        mime_type=str(data["mime_type"]),
        delimiter=str(data["delimiter"]),
        header_locale=str(data["header_locale"]),
        include_bom=bool(data["include_bom"]),
        eol=str(data["eol"]),
        column_count=int(data["column_count"]),
        row_count=int(data["row_count"]),
        translated_count=int(data["translated_count"]),
        untranslated_count=int(data["untranslated_count"]),
        non_translatable_count=int(data["non_translatable_count"]),
    )
