"""Lossless round-trip adapters for SRT subtitles, CSV/TSV tables and key-value JSON.

Importing one of these files into the workbench keeps its non-translatable
skeleton (cue numbers, timecodes, table columns, JSON keys, indentation, BOM and
line endings) in an in-memory *envelope*, shows only the translatable text as
ordinary paragraphs, and writes the skeleton back with the translation spliced
in. Nothing here imports Qt, HTTP or the text kernel: every rule is a pure
function of the text, so it can be tested headlessly.

This is the Windows port of the public Web's ``lib/structured-formats.ts``
(My-Denia/WuwaTerm-Web #129): same formats, same paragraph-slot model, same
error codes and the same fail-closed export. The workbench hands a slot's
translation back only when the paragraph count and the paragraph identities
still match what was imported; anything else is refused instead of producing a
subtly shifted file.

Slot model: one *slot* is one workbench paragraph (the same blank-line
separation ``segmentation-v1`` uses). A cue, a table cell or a JSON string may
hold several paragraphs; its internal separators are kept in ``SlotMeta`` so
reassembly is byte-exact.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from itertools import pairwise
from typing import Any

from .manuscript import valid_alignments

# The same ceilings the Web uses, and the workbench's own limits: 1 MiB matches
# ``services/workspace_io.MAX_IMPORT_BYTES`` and 512 the manuscript's segment cap.
MAX_STRUCTURED_FILE_BYTES = 1_048_576
MAX_STRUCTURED_SEGMENTS = 512
MAX_JSON_DEPTH = 64
# Explicit alignments longer than this are not built automatically on import;
# ``manuscript`` caps an alignment list at 64 entries as well.
MAX_AUTO_ALIGNMENTS = 64

STRUCTURED_SUFFIXES = (".srt", ".csv", ".tsv")

# Keys a Web-imported JSON must not carry: the Web refuses them so a crafted
# file cannot reach ``Object.prototype``, and refusing the same keys here keeps
# both ends accepting exactly the same documents.
_FORBIDDEN_JSON_KEYS = frozenset({"__proto__", "constructor", "prototype"})

_RESERVED_FORMAT = re.compile(r"wuwaterm-", re.IGNORECASE)

# The spec's whitespace set, not ``str.isspace()``: it is what
# ``segmentation.WHITESPACE`` and the Web's ``segmentation.ts`` use, so a slot
# boundary means the same thing in all three places.
WHITESPACE: frozenset[str] = frozenset(
    "\t\n\x0b\x0c\r \u00a0\u1680"
    + "".join(chr(code) for code in range(0x2000, 0x200B))
    + "\u2028\u2029\u202f\u205f\u3000"
)

# Strict timing line: hours may be more than two digits, the fraction is always
# three digits, and whatever follows the second timecode (X1:/Y2:/style
# coordinates) is kept verbatim.
_SRT_TIMING = re.compile(
    r"[ \t]*(\d+:\d{2}:\d{2}[,.]\d{3})[ \t]*-->[ \t]*(\d+:\d{2}:\d{2}[,.]\d{3})(.*)\Z"
)
_SRT_INDEX = re.compile(r"[ \t]*\d+[ \t]*\Z")


class StructuredFormatError(ValueError):
    """A structured file cannot be read into, or written from, its envelope.

    ``code`` is the Web's error code (``structured_invalid_srt`` and friends),
    so both clients can say the same thing about the same problem.
    """

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class SlotMeta:
    """How one translatable value splits into workbench paragraphs.

    ``leading``/``trailing`` are the whitespace around the first and last
    paragraph core, ``separators`` the text between consecutive cores, and
    ``internal_eol`` the newline style the value's own line breaks must be
    written back with.
    """

    leading: str
    trailing: str
    separators: tuple[str, ...]
    slot_count: int
    internal_eol: str


@dataclass(frozen=True)
class SrtCue:
    """One cue: its skeleton lines with their own terminators, and its text.

    ``original_body`` is the body exactly as read (inner terminators included,
    the cue's final terminator lives in the next block's ``leading_gap``), so an
    untouched cue is written back byte for byte even in a file that mixes CRLF
    and LF lines.
    """

    index_line: str | None
    index_term: str
    timing_line: str
    timing_term: str
    original_text: str
    original_body: str
    body_terms: tuple[str, ...]
    translatable: bool
    slot_meta: SlotMeta | None
    leading_gap: str


@dataclass(frozen=True)
class SrtEnvelope:
    kind: str
    filename: str
    has_bom: bool
    eol: str
    trailing_gap: str
    cues: tuple[SrtCue, ...]
    source_slots: tuple[str, ...]
    segment_count: int
    slot_count: int


@dataclass(frozen=True)
class CsvRow:
    raw_cells: tuple[str, ...]
    values: tuple[str, ...]
    row_eol: str


@dataclass(frozen=True)
class CsvEntry:
    """One translatable cell, and the original target cell it maps to.

    ``original_target_slots``/``original_target_meta`` describe the target cell
    as it was read (empty for a missing or blank cell), so the export can keep
    that cell's own bytes when its text did not change and reassemble a changed
    one with the cell's own padding and separators.
    """

    row_index: int
    original_source: str
    existing_target: str
    original_target_slots: tuple[str, ...]
    original_target_meta: SlotMeta | None
    slot_meta: SlotMeta


@dataclass(frozen=True)
class CsvEnvelope:
    kind: str
    filename: str
    delimiter: str
    has_bom: bool
    eol: str
    has_trailing_newline: bool
    headers: tuple[str, ...]
    rows: tuple[CsvRow, ...]
    source_col_index: int
    target_col_index: int
    appended_target_header: str
    entries: tuple[CsvEntry, ...]
    source_slots: tuple[str, ...]
    initial_source: str
    initial_target: str
    segment_count: int
    slot_count: int


@dataclass(frozen=True)
class JsonLeaf:
    start: int
    end: int
    original_text: str
    slot_meta: SlotMeta


@dataclass(frozen=True)
class JsonEnvelope:
    kind: str
    filename: str
    has_bom: bool
    raw_body: str
    entries: tuple[JsonLeaf, ...]
    source_slots: tuple[str, ...]
    segment_count: int
    slot_count: int


StructuredEnvelope = SrtEnvelope | CsvEnvelope | JsonEnvelope


@dataclass(frozen=True)
class ParsedStructured:
    """One imported file: its skeleton, the draft texts and explicit alignments."""

    envelope: StructuredEnvelope
    source: str
    target: str
    alignments: list[dict[str, Any]] | None


@dataclass(frozen=True)
class StructuredExport:
    """One export, ready to be written as UTF-8 bytes."""

    filename: str
    content: str
    mime_type: str
    exported_count: int
    total_count: int
    untranslated_count: int

    def to_bytes(self) -> bytes:
        return self.content.encode("utf-8")


# -- shared text rules ------------------------------------------------------


def _stripped_bom(text: str) -> tuple[bool, str]:
    if text.startswith("\ufeff"):
        return True, text[1:]
    return False, text


def _detect_eol(text: str) -> str:
    crlf = text.find("\r\n")
    lf = text.find("\n")
    if crlf >= 0 and (lf < 0 or crlf < lf):
        return "\r\n"
    return "\n"


def _normalize_newlines(text: str) -> tuple[str, str]:
    internal_eol = "\r\n" if "\r\n" in text else "\n"
    return text.replace("\r\n", "\n").replace("\r", "\n"), internal_eol


def _restore_newlines(text: str, eol: str) -> str:
    lf_only = text.replace("\r\n", "\n").replace("\r", "\n")
    return lf_only.replace("\n", "\r\n") if eol == "\r\n" else lf_only


def _join_lines(text: str, terms: tuple[str, ...], eol: str) -> str:
    """Join ``text``'s lines with the terminators the file's own lines had.

    A cue whose inner lines mix CRLF and LF keeps them: line ``i`` gets
    ``terms[i]`` when the original had that many lines, else the file's ``eol``.
    """
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    for index, line in enumerate(lines):
        if index:
            out.append(terms[index - 1] if index - 1 < len(terms) else eol)
        out.append(line)
    return "".join(out)


def _core(text: str, start: int, end: int) -> tuple[int, int]:
    """Core of ``[start, end)``: surrounding whitespace trimmed, all-WS is empty."""
    first = start
    while first < end and text[first] in WHITESPACE:
        first += 1
    if first == end:
        return start, start
    last = end
    while text[last - 1] in WHITESPACE:
        last -= 1
    return first, last


def _paragraph_ranges(text: str) -> list[tuple[int, int]]:
    """Paragraph regions: cut after a whitespace run holding two or more newlines.

    The rule ``segmentation-v1`` states and the Web's ``paragraphRanges``
    applies: empty when the text holds no non-whitespace scalar.
    """
    length = len(text)
    cuts: list[int] = []
    index = 0
    while index < length:
        if text[index] not in WHITESPACE:
            index += 1
            continue
        end = index
        newlines = 0
        while end < length and text[end] in WHITESPACE:
            if text[end] == "\n":
                newlines += 1
            end += 1
        if newlines >= 2 and index > 0 and end < length:
            cuts.append(end)
        index = end
    first, last = _core(text, 0, length)
    if first == last:
        return []
    bounds = [0, *cuts, length]
    return list(pairwise(bounds))


def _paragraph_texts(text: str) -> list[str]:
    """Cores of ``text``'s paragraphs; the one paragraph projection the workbench uses."""
    return [text[start:end] for start, end in
            ((_core(text, s, e)) for s, e in _paragraph_ranges(text))]


def _split_slots(raw_value: str) -> tuple[list[str], SlotMeta]:
    """Split one translatable value into paragraph slots and their reassembly meta."""
    normalized, internal_eol = _normalize_newlines(raw_value)
    ranges = _paragraph_ranges(normalized)
    if not ranges:
        return [], SlotMeta("", "", (), 0, internal_eol)
    slots: list[str] = []
    separators: list[str] = []
    first_core_start = 0
    last_core_end = len(normalized)
    for index, (start, end) in enumerate(ranges):
        core_start, core_end = _core(normalized, start, end)
        if index == 0:
            first_core_start = core_start
        if index > 0:
            separators.append(normalized[last_core_end:core_start])
        slots.append(normalized[core_start:core_end])
        last_core_end = core_end
    meta = SlotMeta(
        leading=normalized[:first_core_start],
        trailing=normalized[last_core_end:],
        separators=tuple(separators),
        slot_count=len(slots),
        internal_eol=internal_eol,
    )
    return slots, meta


def _reassemble_slots(slot_values: tuple[str, ...], meta: SlotMeta) -> str:
    out = meta.leading
    for index, value in enumerate(slot_values):
        if index > 0:
            out += meta.separators[index - 1] if index - 1 < len(meta.separators) else "\n\n"
        out += value
    out += meta.trailing
    return _restore_newlines(out, meta.internal_eol)


def _assert_translatable_text(text: str) -> None:
    """Refuse a decoded value the workbench could not hold or write back.

    The raw-text check sees ``\\u0000`` as six ordinary characters, so a JSON
    escape can smuggle in a NUL or a lone surrogate (``"\\ud800"``) that the
    editor cannot display and the manuscript schema refuses to save.
    """
    for character in text:
        code = ord(character)
        if (code == 0 or 0x01 <= code <= 0x08 or 0x0E <= code <= 0x1F
                or 0xD800 <= code <= 0xDFFF):
            raise StructuredFormatError("structured_binary_content")


def _assert_valid_raw_text(text: str) -> None:
    """Refuse binary, empty and oversized input before anything is parsed."""
    if len(text.encode("utf-8")) > MAX_STRUCTURED_FILE_BYTES:
        raise StructuredFormatError("structured_too_large")
    for character in text:
        code = ord(character)
        if code == 0 or 0x01 <= code <= 0x08 or 0x0E <= code <= 0x1F:
            raise StructuredFormatError("structured_binary_content")
        if 0xD800 <= code <= 0xDFFF:
            raise StructuredFormatError("structured_binary_content")
    _, body = _stripped_bom(text)
    if not body.strip():
        raise StructuredFormatError("structured_empty_file")


def is_reserved_wuwaterm_json(value: Any) -> str | None:
    """The WuwaTerm ``format`` a parsed JSON object declares, when it declares one."""
    if not isinstance(value, dict):
        return None
    declared = value.get("format")
    if isinstance(declared, str) and _RESERVED_FORMAT.match(declared):
        return declared
    return None


def _output_name(input_name: str, extension: str, suffix: str) -> str:
    base = re.sub(r"\.[^.]+$", "", input_name.replace("\\", "/").rsplit("/", 1)[-1]).strip()
    return f"{base or 'wuwaterm-export'}{suffix}{extension}"


# -- 1. SRT subtitles -------------------------------------------------------


def _srt_lines(body: str) -> list[tuple[str, str]]:
    """Lines with their exact terminators, so no byte is lost on the way back."""
    lines: list[tuple[str, str]] = []
    cursor = 0
    length = len(body)
    while cursor < length:
        newline = body.find("\n", cursor)
        if newline < 0:
            tail = body[cursor:]
            if tail.endswith("\r"):
                lines.append((tail[:-1], "\r"))
            else:
                lines.append((tail, ""))
            cursor = length
        elif newline > cursor and body[newline - 1] == "\r":
            lines.append((body[cursor:newline - 1], "\r\n"))
            cursor = newline + 1
        else:
            lines.append((body[cursor:newline], "\n"))
            cursor = newline + 1
    return lines


def parse_srt(text: str, filename: str = "subtitles.srt") -> ParsedStructured:
    """Read an SRT file: one translatable value per cue, skeleton kept verbatim."""
    _assert_valid_raw_text(text)
    has_bom, body = _stripped_bom(text)
    eol = _detect_eol(body)
    lines = _srt_lines(body)
    cues: list[SrtCue] = []
    source_slots: list[str] = []
    segment_count = 0
    index = 0
    pending_gap = ""
    while index < len(lines):
        if not lines[index][0].strip():
            pending_gap += lines[index][0] + lines[index][1]
            index += 1
            continue
        block_start = index
        while index < len(lines) and lines[index][0].strip():
            index += 1
        block = lines[block_start:index]
        index_line: str | None = None
        index_term = ""
        if _SRT_TIMING.match(block[0][0]):
            timing_index = 0
        elif len(block) >= 2 and _SRT_TIMING.match(block[1][0]):
            if not _SRT_INDEX.match(block[0][0]):
                raise StructuredFormatError("structured_invalid_srt")
            index_line, index_term = block[0]
            timing_index = 1
        else:
            raise StructuredFormatError("structured_invalid_srt")
        timing_line, timing_term = block[timing_index]
        body_lines = block[timing_index + 1:]
        raw_cue_text = "\n".join(line for line, _term in body_lines)
        # The body as written, minus the final terminator: that one belongs to
        # the gap that follows this block and is restored from it.
        original_body = "".join(line + term for line, term in body_lines[:-1])
        if body_lines:
            original_body += body_lines[-1][0]
        body_terms = tuple(term for _line, term in body_lines[:-1])
        translatable = bool(raw_cue_text.strip())
        slot_meta: SlotMeta | None = None
        if translatable:
            slots, meta = _split_slots(raw_cue_text)
            # A cue's own line breaks follow the file's style, not their own.
            slot_meta = SlotMeta(meta.leading, meta.trailing, meta.separators, meta.slot_count, eol)
            segment_count += 1
            if len(source_slots) + len(slots) > MAX_STRUCTURED_SEGMENTS:
                raise StructuredFormatError("structured_too_many_segments")
            source_slots.extend(slots)
        cues.append(SrtCue(
            index_line=index_line,
            index_term=index_term,
            timing_line=timing_line,
            timing_term=timing_term,
            original_text=raw_cue_text,
            original_body=original_body,
            body_terms=body_terms,
            translatable=translatable,
            slot_meta=slot_meta,
            leading_gap=pending_gap,
        ))
        pending_gap = block[-1][1]
    if not cues:
        raise StructuredFormatError("structured_invalid_srt")
    if segment_count == 0:
        raise StructuredFormatError("structured_no_segments")
    envelope = SrtEnvelope(
        kind="srt",
        filename=filename,
        has_bom=has_bom,
        eol=eol,
        trailing_gap=pending_gap,
        cues=tuple(cues),
        source_slots=tuple(source_slots),
        segment_count=segment_count,
        slot_count=len(source_slots),
    )
    return ParsedStructured(envelope, "\n\n".join(source_slots), "", None)


def _export_srt(
    envelope: SrtEnvelope,
    resolved: list[str | None],
    *,
    bilingual: bool,
    bilingual_order: str,
) -> StructuredExport:
    chunks: list[str] = []
    cursor = 0
    exported = 0
    untranslated = 0
    for cue in envelope.cues:
        block = cue.leading_gap
        if cue.index_line is not None:
            block += cue.index_line + cue.index_term
        block += cue.timing_line
        if not cue.translatable or cue.slot_meta is None:
            chunks.append(block)
            continue
        translated = _consume_slots(resolved, cursor, cue.slot_meta)
        if translated is None:
            untranslated += 1
        else:
            exported += 1
        cursor += cue.slot_meta.slot_count
        if translated is None:
            # Untouched: the body is the bytes we read, not a rebuilt copy.
            body = cue.original_body
        elif bilingual and translated.strip() != cue.original_text.strip():
            body = (f"{cue.original_body}{envelope.eol}{translated}" if bilingual_order == "source-first"
                    else f"{translated}{envelope.eol}{cue.original_body}")
            body = _join_lines(body, cue.body_terms, envelope.eol)
        else:
            body = _join_lines(translated, cue.body_terms, envelope.eol)
        chunks.append(block + cue.timing_term + body)
    content = ("\ufeff" if envelope.has_bom else "") + "".join(chunks) + envelope.trailing_gap
    return StructuredExport(
        filename=_output_name(envelope.filename, ".srt", "-bilingual" if bilingual else "-translated"),
        content=content,
        mime_type="application/x-subrip;charset=utf-8",
        exported_count=exported,
        total_count=envelope.segment_count,
        untranslated_count=untranslated,
    )


# -- 2. RFC 4180 CSV / TSV --------------------------------------------------

_SOURCE_HEADERS = (
    "source", "source_text", "sourcetext", "src", "original", "orig", "original_text",
    "text", "content", "string", "message", "dialogue", "line",
    "原文", "源文", "台词", "文本", "内容",
)
_TARGET_HEADERS = (
    "target", "target_text", "targettext", "tgt", "translation", "translated", "translated_text",
    "trans", "localized", "localization",
    "译文", "翻译", "目标", "目标译文",
)
_ZH_HEADERS = ("zh", "zh-cn", "zh_cn", "zh-hans", "zh_hans", "cn", "chs", "chinese", "中文", "简体中文")
_EN_HEADERS = ("en", "en-us", "en_us", "en-gb", "en_gb", "eng", "english", "英文", "英语")
# Columns whose text is table furniture rather than dialogue: never guessed as the source.
_METADATA_HEADERS = frozenset((
    "id", "key", "index", "idx", "#", "no", "num", "number", "row",
    "time", "timestamp", "start", "end", "duration",
    "speaker", "character", "char", "actor", "role", "voice",
    "note", "notes", "comment", "comments", "remark", "remarks", "context", "status", "category", "type",
    "编号", "序号", "说话人", "角色", "备注", "说明", "注释", "时间戳", "分类", "状态",
))


def _normalized_header(name: str) -> str:
    return re.sub(r"\s+", "_", name.strip().lower())


def _header_index(headers: tuple[str, ...], candidates: tuple[str, ...], exclude: int = -1) -> int:
    normalized = [_normalized_header(name) for name in headers]
    for candidate in candidates:
        if candidate in normalized:
            index = normalized.index(candidate)
            if index != exclude:
                return index
    return -1


def _detect_columns(headers: tuple[str, ...], rows: tuple[CsvRow, ...]) -> tuple[int, int]:
    """Guess the source and target columns the way the Web's importer does."""
    source_col = _header_index(headers, _SOURCE_HEADERS)
    target_col = _header_index(headers, _TARGET_HEADERS, source_col)
    zh_col = _header_index(headers, _ZH_HEADERS)
    en_col = _header_index(headers, _EN_HEADERS)
    if source_col < 0:
        if zh_col >= 0 and en_col >= 0:
            source_col = min(zh_col, en_col)
            if target_col < 0:
                target_col = max(zh_col, en_col)
        elif zh_col >= 0:
            source_col = zh_col
        elif en_col >= 0:
            source_col = en_col
    elif target_col < 0:
        if source_col == zh_col and en_col >= 0:
            target_col = en_col
        elif source_col == en_col and zh_col >= 0:
            target_col = zh_col
    if source_col < 0:
        for col in range(len(headers)):
            if col == target_col or _normalized_header(headers[col]) in _METADATA_HEADERS:
                continue
            if any(cell.strip() for cell in (row.values[col] if col < len(row.values) else "" for row in rows)):
                source_col = col
                break
    if source_col < 0:
        source_col = 1 if target_col == 0 and len(headers) > 1 else 0
    if target_col == source_col:
        target_col = -1
    return source_col, target_col


def _appended_target_header(headers: tuple[str, ...]) -> str:
    normalized = {_normalized_header(name) for name in headers}
    if "target" not in normalized:
        return "target"
    if "translation" not in normalized:
        return "translation"
    number = 2
    while f"translation_{number}" in normalized:
        number += 1
    return f"translation_{number}"


def _parse_rfc4180(body: str, delimiter: str) -> tuple[tuple[CsvRow, ...], bool]:
    """Rows of raw and decoded cells, plus whether the file ends with a newline."""
    rows: list[CsvRow] = []
    raw: list[str] = []
    values: list[str] = []
    pos = 0
    length = len(body)
    while pos < length:
        cell_start = pos
        quoted = body[pos] == '"'
        if quoted:
            pos += 1
            buffer: list[str] = []
            closed = False
            while pos < length:
                character = body[pos]
                if character == '"':
                    if pos + 1 < length and body[pos + 1] == '"':
                        buffer.append('"')
                        pos += 2
                    else:
                        pos += 1
                        closed = True
                        break
                else:
                    buffer.append(character)
                    pos += 1
            if not closed:
                raise StructuredFormatError("structured_invalid_csv")
            raw.append(body[cell_start:pos])
            values.append("".join(buffer))
        else:
            while pos < length:
                character = body[pos]
                if character == delimiter or character == "\n" or character == "\r":
                    break
                if character == '"':
                    raise StructuredFormatError("structured_invalid_csv")
                pos += 1
            cell = body[cell_start:pos]
            raw.append(cell)
            values.append(cell)
        if pos >= length:
            rows.append(CsvRow(tuple(raw), tuple(values), ""))
            raw, values = [], []
            break
        following = body[pos]
        if following == delimiter:
            pos += 1
            if pos == length:
                raw.append("")
                values.append("")
                rows.append(CsvRow(tuple(raw), tuple(values), ""))
                raw, values = [], []
        elif following == "\r" and pos + 1 < length and body[pos + 1] == "\n":
            pos += 2
            rows.append(CsvRow(tuple(raw), tuple(values), "\r\n"))
            raw, values = [], []
        elif following == "\n" or (not quoted and following == "\r"):
            pos += 1
            rows.append(CsvRow(tuple(raw), tuple(values), "\n"))
            raw, values = [], []
        else:
            raise StructuredFormatError("structured_invalid_csv")
    has_trailing_newline = bool(rows) and rows[-1].row_eol != ""
    return tuple(rows), has_trailing_newline


def _span(text: str, start: int, end: int) -> dict[str, Any]:
    return {"start": start, "end": end, "text": text[start:end]}


def _partial_target_alignments(
    entries: list[CsvEntry], source_slots: list[str]
) -> tuple[str, list[dict[str, Any]]]:
    """The draft target and its explicit alignments for a half-filled column.

    Raises ``structured_alignments_unrepresentable`` when one alignment would be
    outside the workfile's shape (> 64 entries, a span over 2,000 scalars) or a
    translated cell holds more than one paragraph: dropping those translations
    silently would be worse than saying the table cannot be imported.
    """
    if len(entries) > MAX_AUTO_ALIGNMENTS or any(
        entry.slot_meta.slot_count != 1 or len(entry.original_target_slots) > 1
        for entry in entries
    ):
        raise StructuredFormatError("structured_alignments_unrepresentable")
    initial_source = "\n\n".join(source_slots)
    target_chunks: list[str] = []
    built: list[dict[str, Any]] = []
    source_cursor = 0
    target_cursor = 0
    for position, entry in enumerate(entries):
        slot = source_slots[position]
        length = len(slot)
        source_span = _span(initial_source, source_cursor, source_cursor + length)
        source_cursor += length + 2
        target_slot = entry.original_target_slots[0] if entry.original_target_slots else ""
        if not target_slot:
            built.append({"source": source_span, "target": None})
            continue
        slot_length = len(target_slot)
        if target_chunks:
            target_cursor += 2
        built.append({
            "source": source_span,
            "target": {"start": target_cursor, "end": target_cursor + slot_length, "text": target_slot},
        })
        target_cursor += slot_length
        target_chunks.append(target_slot)
    initial_target = "\n\n".join(target_chunks)
    if not valid_alignments(built, initial_source, initial_target):
        raise StructuredFormatError("structured_alignments_unrepresentable")
    return initial_target, built


def _build_csv_result(
    *,
    kind: str,
    filename: str,
    delimiter: str,
    has_bom: bool,
    eol: str,
    has_trailing_newline: bool,
    rows: tuple[CsvRow, ...],
    source_col_index: int,
    target_col_index: int,
) -> ParsedStructured:
    """One CSV/TSV draft from parsed rows and a column mapping, without re-reading the file."""
    if len(rows) < 2:
        raise StructuredFormatError("structured_no_segments")
    headers = tuple(cell.strip() for cell in rows[0].values)
    if not headers or not 0 <= source_col_index < len(headers):
        raise StructuredFormatError("structured_invalid_csv")
    target_col = (target_col_index
                  if 0 <= target_col_index < len(headers) and target_col_index != source_col_index else -1)
    entries: list[CsvEntry] = []
    source_slots: list[str] = []
    for row_index in range(1, len(rows)):
        row = rows[row_index]
        source_value = row.values[source_col_index] if source_col_index < len(row.values) else ""
        if not source_value.strip():
            continue
        slots, meta = _split_slots(source_value)
        if not slots:
            continue
        if len(source_slots) + len(slots) > MAX_STRUCTURED_SEGMENTS:
            raise StructuredFormatError("structured_too_many_segments")
        source_slots.extend(slots)
        existing_target = row.values[target_col] if 0 <= target_col < len(row.values) else ""
        target_slots: tuple[str, ...] = ()
        target_meta: SlotMeta | None = None
        if existing_target.strip():
            split_slots, split_meta = _split_slots(existing_target)
            target_slots, target_meta = tuple(split_slots), split_meta
        entries.append(CsvEntry(row_index, source_value, existing_target, target_slots, target_meta, meta))
    if not entries:
        raise StructuredFormatError("structured_no_segments")
    initial_source = "\n\n".join(source_slots)
    initial_target = ""
    alignments: list[dict[str, Any]] | None = None
    if target_col >= 0:
        filled = sum(1 for entry in entries if entry.existing_target.strip())
        if filled == len(entries):
            joined: list[str] = []
            aligned_by_slots = True
            for entry in entries:
                if len(entry.original_target_slots) != entry.slot_meta.slot_count:
                    aligned_by_slots = False
                    break
                joined.extend(entry.original_target_slots)
            if aligned_by_slots:
                initial_target = "\n\n".join(joined)
        elif filled:
            # A half-filled target column: keep every existing translation on
            # its own row through explicit alignments instead of shifting the
            # rest up. The workfile holds at most 64 alignments of at most 2,000
            # scalars per span, so a column it cannot describe is refused here,
            # before the open draft is replaced, rather than failing at save.
            initial_target, alignments = _partial_target_alignments(entries, source_slots)
    envelope = CsvEnvelope(
        kind=kind,
        filename=filename,
        delimiter=delimiter,
        has_bom=has_bom,
        eol=eol,
        has_trailing_newline=has_trailing_newline,
        headers=headers,
        rows=rows,
        source_col_index=source_col_index,
        target_col_index=target_col,
        appended_target_header=_appended_target_header(headers),
        entries=tuple(entries),
        source_slots=tuple(source_slots),
        initial_source=initial_source,
        initial_target=initial_target,
        segment_count=len(entries),
        slot_count=len(source_slots),
    )
    return ParsedStructured(envelope, initial_source, initial_target, alignments)


def parse_delimited(
    text: str,
    delimiter: str,
    filename: str,
    *,
    source_col_index: int | None = None,
    target_col_index: int | None = None,
) -> ParsedStructured:
    """Read a CSV (``,``) or TSV (``\\t``) table, guessing the translatable columns."""
    _assert_valid_raw_text(text)
    has_bom, body = _stripped_bom(text)
    eol = _detect_eol(body)
    rows, has_trailing_newline = _parse_rfc4180(body, delimiter)
    if len(rows) < 2:
        raise StructuredFormatError("structured_no_segments")
    headers = tuple(cell.strip() for cell in rows[0].values)
    detected_source, detected_target = _detect_columns(headers, rows[1:])
    return _build_csv_result(
        kind="tsv" if delimiter == "\t" else "csv",
        filename=filename,
        delimiter=delimiter,
        has_bom=has_bom,
        eol=eol,
        has_trailing_newline=has_trailing_newline,
        rows=rows,
        source_col_index=detected_source if source_col_index is None else source_col_index,
        target_col_index=detected_target if target_col_index is None else target_col_index,
    )


def parse_csv(
    text: str,
    filename: str = "table.csv",
    *,
    source_col_index: int | None = None,
    target_col_index: int | None = None,
) -> ParsedStructured:
    return parse_delimited(text, ",", filename,
                           source_col_index=source_col_index, target_col_index=target_col_index)


def parse_tsv(
    text: str,
    filename: str = "table.tsv",
    *,
    source_col_index: int | None = None,
    target_col_index: int | None = None,
) -> ParsedStructured:
    return parse_delimited(text, "\t", filename,
                           source_col_index=source_col_index, target_col_index=target_col_index)


def reconfigure_csv_columns(
    envelope: CsvEnvelope, source_col_index: int, target_col_index: int
) -> ParsedStructured:
    """The same table under another column mapping (the workbench's column switch)."""
    return _build_csv_result(
        kind=envelope.kind,
        filename=envelope.filename,
        delimiter=envelope.delimiter,
        has_bom=envelope.has_bom,
        eol=envelope.eol,
        has_trailing_newline=envelope.has_trailing_newline,
        rows=envelope.rows,
        source_col_index=source_col_index,
        target_col_index=target_col_index,
    )


def _format_csv_cell(value: str, delimiter: str) -> str:
    if delimiter in value or '"' in value or "\n" in value or "\r" in value:
        return '"' + value.replace('"', '""') + '"'
    return value


def _is_blank_row(row: CsvRow) -> bool:
    return len(row.raw_cells) == 1 and row.raw_cells[0] == ""


def _export_csv(envelope: CsvEnvelope, resolved: list[str | None]) -> StructuredExport:
    append_mode = envelope.target_col_index < 0
    # When a target column has to be added, use the widest row: ragged metadata
    # cells already on data rows must not be overwritten by the new column.
    widest = len(envelope.headers)
    for row in envelope.rows:
        widest = max(widest, len(row.raw_cells))
    write_col = widest if append_mode else envelope.target_col_index
    updated: dict[int, str] = {}
    cursor = 0
    exported = 0
    untranslated = 0
    for entry in envelope.entries:
        taken, missing = _take_slots(resolved, cursor, entry.slot_meta.slot_count)
        cursor += entry.slot_meta.slot_count
        if missing == entry.slot_meta.slot_count:
            # No translation for this cell: leave the row exactly as it was
            # read, including a cell that the table simply does not have.
            untranslated += 1
            continue
        if missing:
            raise StructuredFormatError("structured_export_alignment_mismatch")
        exported += 1
        if tuple(taken) == entry.original_target_slots:
            # Same text as the imported cell: keep its own quoting and padding.
            continue
        meta = entry.original_target_meta or entry.slot_meta
        updated[entry.row_index] = _reassemble_slots(tuple(taken), meta)
    should_append = append_mode and bool(updated)
    lines: list[str] = []
    for row_index, row in enumerate(envelope.rows):
        row_eol = row.row_eol or (
            envelope.eol if row_index < len(envelope.rows) - 1 or envelope.has_trailing_newline else ""
        )
        if row_index > 0 and _is_blank_row(row):
            lines.append(row_eol)
            continue
        cells = list(row.raw_cells)
        if row_index == 0:
            if should_append:
                while len(cells) < write_col:
                    cells.append("")
                cells.append(_format_csv_cell(envelope.appended_target_header, envelope.delimiter))
        elif row_index in updated:
            # Only a row that actually has a new translation gains a cell.
            while len(cells) <= write_col:
                cells.append("")
            cells[write_col] = _format_csv_cell(updated[row_index], envelope.delimiter)
        lines.append(envelope.delimiter.join(cells) + row_eol)
    content = ("\ufeff" if envelope.has_bom else "") + "".join(lines)
    extension = ".tsv" if envelope.kind == "tsv" else ".csv"
    mime_type = ("text/tab-separated-values;charset=utf-8" if envelope.kind == "tsv"
                 else "text/csv;charset=utf-8")
    return StructuredExport(
        filename=_output_name(envelope.filename, extension, "-translated"),
        content=content,
        mime_type=mime_type,
        exported_count=exported,
        total_count=envelope.segment_count,
        untranslated_count=untranslated,
    )


# -- 3. Key-value JSON ------------------------------------------------------


@dataclass
class _JsonScan:
    """Position, translatable string spans and slots of one JSON body scan."""

    body: str
    pos: int = 0
    entries: list[JsonLeaf] = field(default_factory=list)
    slots: list[str] = field(default_factory=list)

    def skip_whitespace(self) -> None:
        body = self.body
        while self.pos < len(body) and body[self.pos] in " \t\n\r":
            self.pos += 1

    def scan_string(self) -> tuple[int, int, str]:
        body = self.body
        start = self.pos
        if start >= len(body) or body[start] != '"':
            raise StructuredFormatError("structured_invalid_json")
        self.pos += 1
        while self.pos < len(body):
            character = body[self.pos]
            if character == "\\":
                # An escape: skip the backslash and the escaped scalar. In
                # ``\uXXXX`` the four hex digits are ordinary characters.
                self.pos += 2
                continue
            if character == '"':
                self.pos += 1
                try:
                    decoded = json.loads(body[start:self.pos])
                except ValueError as exc:
                    raise StructuredFormatError("structured_invalid_json") from exc
                if not isinstance(decoded, str):
                    raise StructuredFormatError("structured_invalid_json")
                return start, self.pos, decoded
            self.pos += 1
        raise StructuredFormatError("structured_invalid_json")

    def scan_primitive(self) -> None:
        body = self.body
        for literal in ("true", "false", "null"):
            if body.startswith(literal, self.pos):
                self.pos += len(literal)
                return
        # A number literal stays untouched, so 64-bit ids and float formatting
        # never suffer a round trip through a numeric type.
        start = self.pos
        if self.pos < len(body) and body[self.pos] == "-":
            self.pos += 1
        while self.pos < len(body) and body[self.pos] in "0123456789.eE+-":
            self.pos += 1
        if self.pos == start:
            raise StructuredFormatError("structured_invalid_json")

    def scan_value(self, depth: int) -> None:
        if depth > MAX_JSON_DEPTH:
            raise StructuredFormatError("structured_too_deep")
        self.skip_whitespace()
        body = self.body
        if self.pos >= len(body):
            raise StructuredFormatError("structured_invalid_json")
        character = body[self.pos]
        if character == '"':
            start, end, value = self.scan_string()
            _assert_translatable_text(value)
            if not value.strip():
                return
            slots, meta = _split_slots(value)
            if not slots:
                return
            if len(self.slots) + len(slots) > MAX_STRUCTURED_SEGMENTS:
                raise StructuredFormatError("structured_too_many_segments")
            self.slots.extend(slots)
            self.entries.append(JsonLeaf(start, end, value, meta))
            return
        if character == "{":
            self.pos += 1
            self.skip_whitespace()
            if self.pos < len(body) and body[self.pos] == "}":
                self.pos += 1
                return
            while True:
                self.skip_whitespace()
                _start, _end, key = self.scan_string()
                if key in _FORBIDDEN_JSON_KEYS:
                    raise StructuredFormatError("structured_forbidden_key")
                self.skip_whitespace()
                if self.pos >= len(body) or body[self.pos] != ":":
                    raise StructuredFormatError("structured_invalid_json")
                self.pos += 1
                self.scan_value(depth + 1)
                self.skip_whitespace()
                if self.pos >= len(body):
                    raise StructuredFormatError("structured_invalid_json")
                separator = body[self.pos]
                if separator == ",":
                    self.pos += 1
                    continue
                if separator == "}":
                    self.pos += 1
                    return
                raise StructuredFormatError("structured_invalid_json")
        if character == "[":
            self.pos += 1
            self.skip_whitespace()
            if self.pos < len(body) and body[self.pos] == "]":
                self.pos += 1
                return
            while True:
                self.scan_value(depth + 1)
                self.skip_whitespace()
                if self.pos >= len(body):
                    raise StructuredFormatError("structured_invalid_json")
                separator = body[self.pos]
                if separator == ",":
                    self.pos += 1
                    continue
                if separator == "]":
                    self.pos += 1
                    return
                raise StructuredFormatError("structured_invalid_json")
        self.scan_primitive()


def parse_structured_json(text: str, filename: str = "strings.json") -> ParsedStructured:
    """Read a flat/nested key-value JSON: every string value becomes translatable."""
    _assert_valid_raw_text(text)
    has_bom, body = _stripped_bom(text)
    try:
        parsed = json.loads(body)
    except RecursionError as exc:
        # Deeper than the interpreter can parse: too deep for this adapter too.
        raise StructuredFormatError("structured_too_deep") from exc
    except ValueError as exc:
        raise StructuredFormatError("structured_invalid_json") from exc
    if not isinstance(parsed, (dict, list)):
        raise StructuredFormatError("structured_invalid_json")
    if is_reserved_wuwaterm_json(parsed) is not None:
        # WuwaTerm documents are handled by their own readers.
        raise StructuredFormatError("structured_reserved_wuwaterm_json")
    scan = _JsonScan(body)
    scan.scan_value(0)
    scan.skip_whitespace()
    if scan.pos != len(body):
        raise StructuredFormatError("structured_invalid_json")
    previous_end = 0
    for entry in scan.entries:
        if entry.start < previous_end or entry.end <= entry.start or entry.end > len(body):
            raise StructuredFormatError("structured_invalid_json")
        previous_end = entry.end
    if not scan.entries:
        raise StructuredFormatError("structured_no_segments")
    envelope = JsonEnvelope(
        kind="json",
        filename=filename,
        has_bom=has_bom,
        raw_body=body,
        entries=tuple(scan.entries),
        source_slots=tuple(scan.slots),
        segment_count=len(scan.entries),
        slot_count=len(scan.slots),
    )
    return ParsedStructured(envelope, "\n\n".join(scan.slots), "", None)


def _json_string_literal(value: str) -> str:
    # ``ensure_ascii=False`` matches ``JSON.stringify``: non-ASCII text stays as
    # it is instead of becoming escape soup in the exported file.
    return json.dumps(value, ensure_ascii=False)


def _export_json(envelope: JsonEnvelope, resolved: list[str | None]) -> StructuredExport:
    replacements: list[tuple[int, int, str]] = []
    cursor = 0
    exported = 0
    untranslated = 0
    for entry in envelope.entries:
        translated = _consume_slots(resolved, cursor, entry.slot_meta)
        if translated is None:
            untranslated += 1
        else:
            exported += 1
            if translated != entry.original_text:
                replacements.append((entry.start, entry.end, _json_string_literal(translated)))
        cursor += entry.slot_meta.slot_count
    # Only the changed string literals are spliced in: key order, indentation,
    # EOL and every non-string value (including 64-bit ids and ``1.00``) stay
    # byte-for-byte as they were read.
    pieces: list[str] = []
    position = 0
    for start, end, literal in replacements:
        pieces.append(envelope.raw_body[position:start])
        pieces.append(literal)
        position = end
    pieces.append(envelope.raw_body[position:])
    content = ("\ufeff" if envelope.has_bom else "") + "".join(pieces)
    return StructuredExport(
        filename=_output_name(envelope.filename, ".json", "-translated"),
        content=content,
        mime_type="application/json;charset=utf-8",
        exported_count=exported,
        total_count=envelope.segment_count,
        untranslated_count=untranslated,
    )


# -- export: mapping the draft's translation back onto the skeleton ---------


def _resolve_slots(
    envelope: StructuredEnvelope,
    target_text: str,
    *,
    source_text: str | None,
    alignments: list[Any] | None,
) -> list[str | None]:
    """The translation of every slot, or a refused export.

    Fails closed with ``structured_export_alignment_mismatch`` whenever the
    draft cannot be mapped onto the imported skeleton one slot at a time: a
    shifted timecode, a target column off by one row or a dropped paragraph is
    worse than no export at all.
    """
    expected = envelope.slot_count
    if source_text is not None:
        live = _paragraph_texts(source_text)
        if len(live) != expected or any(a != b for a, b in zip(live, envelope.source_slots, strict=False)):
            raise StructuredFormatError("structured_export_alignment_mismatch")
    if alignments is not None:
        if not alignments:
            if not target_text.strip():
                return [None] * expected
            raise StructuredFormatError("structured_export_alignment_mismatch")
        if len(alignments) != expected:
            raise StructuredFormatError("structured_export_alignment_mismatch")
        check_source = source_text if source_text is not None else "\n\n".join(envelope.source_slots)
        if not valid_alignments(alignments, check_source, target_text):
            raise StructuredFormatError("structured_export_alignment_mismatch")
        ranges = _paragraph_ranges(check_source)
        if len(ranges) != expected:
            raise StructuredFormatError("structured_export_alignment_mismatch")
        resolved: list[str | None] = []
        target_spans: list[tuple[int, int]] = []
        for index, item in enumerate(alignments):
            core_start, core_end = _core(check_source, *ranges[index])
            span = item["source"]
            if (span["start"] != core_start or span["end"] != core_end
                    or span["text"] != envelope.source_slots[index]):
                raise StructuredFormatError("structured_export_alignment_mismatch")
            target_span = item["target"]
            if target_span is not None and target_span["text"].strip():
                target_spans.append((target_span["start"], target_span["end"]))
                resolved.append(target_span["text"])
            else:
                resolved.append(None)
        # Any non-whitespace target text outside the aligned spans was added or
        # moved by hand and cannot be placed: refuse instead of dropping it.
        covered = 0
        for start, end in sorted(target_spans):
            if start < covered or target_text[covered:start].strip():
                raise StructuredFormatError("structured_export_alignment_mismatch")
            covered = end
        if target_text[covered:].strip():
            raise StructuredFormatError("structured_export_alignment_mismatch")
        return resolved
    if not target_text.strip():
        return [None] * expected
    slots = _paragraph_texts(target_text)
    if len(slots) != expected:
        raise StructuredFormatError("structured_export_alignment_mismatch")
    return slots


def validate_structured_target_slots(
    envelope: StructuredEnvelope,
    target_text: str,
    *,
    source_text: str | None = None,
    alignments: list[Any] | None = None,
) -> bool:
    """Return True when ``target_text`` preserves ``envelope`` slots and SRT block boundaries."""
    try:
        resolved = _resolve_slots(
            envelope,
            target_text,
            source_text=source_text,
            alignments=alignments,
        )
    except StructuredFormatError:
        return False
    if isinstance(envelope, SrtEnvelope):
        for slot in resolved:
            if slot is None:
                continue
            normalized, _ = _normalize_newlines(slot)
            if any(not line.strip() for line in normalized.split("\n")):
                return False
    return True


def _take_slots(resolved: list[str | None], cursor: int, needed: int) -> tuple[list[str], int]:
    """``needed`` resolved slots from ``cursor``, and how many were untranslated."""
    taken: list[str] = []
    missing = 0
    for offset in range(needed):
        index = cursor + offset
        value = resolved[index] if index < len(resolved) else None
        if value is None:
            missing += 1
        else:
            taken.append(value)
    return taken, missing


def _consume_slots(
    resolved: list[str | None], cursor: int, meta: SlotMeta
) -> str | None:
    """One structured value's translation from ``meta.slot_count`` resolved slots."""
    taken, missing = _take_slots(resolved, cursor, meta.slot_count)
    if missing == meta.slot_count:
        return None
    if missing:
        # Half a multi-paragraph value is not a translation of it.
        raise StructuredFormatError("structured_export_alignment_mismatch")
    return _reassemble_slots(tuple(taken), meta)


def export_structured_document(
    envelope: StructuredEnvelope,
    target_text: str,
    *,
    source_text: str | None = None,
    alignments: list[Any] | None = None,
    bilingual: bool = False,
    bilingual_order: str = "target-first",
) -> StructuredExport:
    """Write the translation back into the imported skeleton.

    ``source_text`` and ``alignments`` are the draft's own source and explicit
    alignments, passed so a source edit or a hand-moved target is caught here
    rather than silently shifting the exported file.
    """
    resolved = _resolve_slots(envelope, target_text, source_text=source_text, alignments=alignments)
    if isinstance(envelope, SrtEnvelope):
        return _export_srt(envelope, resolved, bilingual=bilingual, bilingual_order=bilingual_order)
    if isinstance(envelope, JsonEnvelope):
        return _export_json(envelope, resolved)
    return _export_csv(envelope, resolved)


# -- unified dispatchers ----------------------------------------------------


def kind_for_filename(filename: str) -> str | None:
    """``'srt'``/``'csv'``/``'tsv'``/``'json'`` for a name this module can read."""
    lower = filename.strip().lower()
    for suffix, kind in ((".srt", "srt"), (".csv", "csv"), (".tsv", "tsv"), (".json", "json")):
        if lower.endswith(suffix):
            return kind
    return None


def parse_structured_file(filename: str, text: str) -> ParsedStructured:
    """Read any supported structured file by its name's extension."""
    kind = kind_for_filename(filename)
    name = filename.replace("\\", "/").rsplit("/", 1)[-1]
    if kind == "srt":
        return parse_srt(text, name)
    if kind == "csv":
        return parse_csv(text, name)
    if kind == "tsv":
        return parse_tsv(text, name)
    if kind == "json":
        return parse_structured_json(text, name)
    raise StructuredFormatError("structured_unsupported_type")
