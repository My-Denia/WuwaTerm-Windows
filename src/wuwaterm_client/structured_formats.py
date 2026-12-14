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
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from wuwaterm.native_kernel import require_native_module

MAX_STRUCTURED_FILE_BYTES = 1_048_576
MAX_STRUCTURED_SEGMENTS = 512
MAX_JSON_DEPTH = 64
MAX_AUTO_ALIGNMENTS = 64

STRUCTURED_SUFFIXES = (".srt", ".csv", ".tsv")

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
    initial_source: str = ""
    initial_target: str = ""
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


def _native_kernel() -> Any:
    return require_native_module()


def _assert_valid_utf8(text: str) -> None:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise StructuredFormatError("structured_binary_content") from exc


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
        initial_source=source_text,
        initial_target=target_text,
        srt_metrics=srt_metrics,
    )
    return ParsedStructured(
        envelope=envelope,
        source=source_text,
        target=target_text,
        alignments=alignments,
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
    alignments: Sequence[Mapping[str, Any]] | None = None,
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
        request["alignments"] = list(alignments)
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
    alignments: Sequence[Mapping[str, Any]] | None = None,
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
            request["alignments"] = list(alignments)
        data = _call_formats("formats_validate_slots_v1", request)
        return bool(data.get("valid"))
    except StructuredFormatError:
        return False
