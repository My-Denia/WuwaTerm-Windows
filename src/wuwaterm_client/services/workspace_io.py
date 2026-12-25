"""Pure-Python workspace I/O: open/save/import/export, recovery drafts, dirty baseline.

Holds no Qt and no HTTP dependencies so every persistence, import validation,
recovery snapshot, and Markdown report projection rule can be tested headlessly.
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .. import markdown_report as mdr
from .. import segment_records as sr
from .. import strings
from .. import structured_formats as sf
from ..document_edits import copy_payload, normalize_semantic
from ..manuscript import (
    empty_workfile,
    parse_workfile,
    save_workfile,
    serialize_workfile,
    valid_format_envelope,
)
from ..segmentation import STATUS_READY
from .review_coordinator import offset_span

MAX_IMPORT_BYTES = 1_048_576
TEXT_SUFFIXES = (".txt", ".md")
# Structured sources take the whole document, not one side, and keep their
# skeleton for the export; ``.json`` is here too, but only when the file is not
# one of WuwaTerm's own JSON documents (see ``read_json_import``).
STRUCTURED_SUFFIXES = sf.STRUCTURED_SUFFIXES


class WorkspaceState:
    """Tracks the open manuscript's disk path and saved baseline payload."""

    def __init__(self, initial_payload: Mapping[str, Any] | None = None) -> None:
        self.path: Path | None = None
        # The imported structured file's skeleton, if the open draft came from
        # one (imported now, or restored from a v6 ``format_envelope``). It is
        # saved back as that envelope, so reopening keeps the original-format
        # export; a plain manuscript has none.
        self.structured: sf.StructuredEnvelope | None = None
        self.saved_payload: dict[str, Any] = copy_payload(dict(initial_payload)) if initial_payload is not None else empty_workfile()

    def is_dirty(self, payload: Mapping[str, Any]) -> bool:
        return payload != self.saved_payload

    def title(self) -> str:
        return self.path.name if self.path is not None else strings.MANUSCRIPT_UNTITLED

    def mark_saved(self, path: Path, payload: Mapping[str, Any]) -> None:
        self.path = path
        self.saved_payload = copy_payload(dict(payload))

    def mark_opened(self, path: Path, payload: Mapping[str, Any],
                    structured: sf.StructuredEnvelope | None = None) -> None:
        self.path = path
        self.structured = structured
        self.saved_payload = copy_payload(dict(payload))

    def mark_new(self, payload: Mapping[str, Any]) -> None:
        self.path = None
        self.structured = None
        self.saved_payload = copy_payload(dict(payload))

    def mark_structured(self, envelope: sf.StructuredEnvelope) -> None:
        self.path = None
        self.structured = envelope

    def mark_recovered(self, source_path: str | None,
                       structured: sf.StructuredEnvelope | None = None) -> None:
        self.path = Path(source_path) if source_path else None
        self.structured = structured
        self.saved_payload = empty_workfile()


def atomic_write_bytes(destination: Path, content: bytes) -> None:
    """Write ``content`` to ``destination`` via a sibling temp file and atomic replace."""
    fd, temporary = tempfile.mkstemp(prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
        os.replace(temporary, destination)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def has_recovery_content(payload: Mapping[str, Any]) -> bool:
    return (payload.get("format_envelope") is not None
            or any(bool(payload.get(k)) for k in ("source", "target", "choices", "history", "semantic_decisions",
                                                 "paragraph_protection", "entity_profiles")))


def prepare_recovery_snapshot(
    payload: Mapping[str, Any],
    semantic_texts_fn: Callable[[dict[str, Any]], list[dict[str, Any]]],
    *,
    segment_cursor: int | None = None,
) -> dict[str, Any]:
    snapshot = copy_payload(dict(payload))
    snapshot, _ = sr.with_file_parts(snapshot, segment_cursor=segment_cursor)
    if snapshot.get("semantic_decisions") or snapshot.get("semantic_history"):
        snapshot.setdefault("semantic_history", [])
        snapshot["semantic_texts"] = semantic_texts_fn(snapshot)
        normalize_semantic(snapshot)
    return snapshot


def is_report_file(path: Path) -> bool:
    """Whether ``path`` starts with the Markdown report export header."""
    try:
        with path.open("rb") as handle:
            head = handle.read(4096)
    except OSError:
        return False
    return mdr.is_report_export(head.decode("utf-8", errors="replace"))


def read_import_text(path: Path) -> tuple[str | None, str | None]:
    """Read a dropped/imported plain text file. Returns ``(text, error_message)``."""
    try:
        with path.open("rb") as handle:
            data = handle.read(MAX_IMPORT_BYTES + 1)
    except OSError as exc:
        return None, strings.IMPORT_READ_FAILED.format(reason=exc.strerror or type(exc).__name__)
    if len(data) > MAX_IMPORT_BYTES:
        return None, strings.IMPORT_TOO_LARGE
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None, strings.IMPORT_NOT_UTF8
    if mdr.is_report_export(text):
        return None, strings.MANUSCRIPT_REPORT_NOT_MANUSCRIPT
    return text, None


def build_prose_export(payload: Mapping[str, Any]) -> bytes:
    source_text = payload["source"]
    target_text = payload["target"]
    sections = [source_text]
    if target_text:
        sections.append(f"---\n\n{target_text}")
    return ("\n\n".join(sections)).encode("utf-8")


def _read_import_bytes(path: Path) -> tuple[bytes, str | None]:
    """The file's bytes, or empty bytes and the reason it could not be read."""
    try:
        with path.open("rb") as handle:
            data = handle.read(MAX_IMPORT_BYTES + 1)
    except OSError as exc:
        return b"", strings.IMPORT_READ_FAILED.format(reason=exc.strerror or type(exc).__name__)
    if len(data) > MAX_IMPORT_BYTES:
        return b"", strings.IMPORT_TOO_LARGE
    return data, None


def structured_error_text(code: str) -> str:
    """What to tell the owner about one ``structured_*`` refusal."""
    return strings.STRUCTURED_ERRORS.get(code, strings.IMPORT_UNSUPPORTED_TYPE)


def read_structured_import(path: Path) -> tuple[sf.ParsedStructured | None, str | None]:
    """Read a ``.srt``/``.csv``/``.tsv`` file into its envelope.

    The BOM is kept: the envelope records it and writes it back, so a file that
    came from Windows Notepad or Excel is exported with the same leading bytes.
    """
    data, error = _read_import_bytes(path)
    if error is not None:
        return None, error
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None, strings.IMPORT_NOT_UTF8
    try:
        return sf.parse_structured_file(path.name, text), None
    except sf.StructuredFormatError as exc:
        return None, structured_error_text(exc.code)


def read_json_import(
    path: Path,
) -> tuple[str, sf.ParsedStructured | None, str | None]:
    """Classify a dropped ``.json`` before anything replaces the open draft.

    ``"workfile"``: WuwaTerm documents are handled by their own readers, which
    say what a file is and apply the manuscript's own size limit. ``"structured"``:
    key-value game text. ``"error"``: it had to be key-value JSON and it was not.
    """
    try:
        with path.open("rb") as handle:
            data = handle.read(MAX_IMPORT_BYTES + 1)
    except OSError as exc:
        return "error", None, strings.IMPORT_READ_FAILED.format(reason=exc.strerror or type(exc).__name__)
    if len(data) > MAX_IMPORT_BYTES:
        # Only key-value text has the 1 MiB cap; a v3-v5 manuscript may be 44 MiB,
        # so a larger .json is the workfile reader's to judge, never ours to refuse.
        return "workfile", None, None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return "error", None, strings.IMPORT_NOT_UTF8
    try:
        parsed_json = json.loads(text.removeprefix("\ufeff"))
    except RecursionError:
        return "error", None, structured_error_text("structured_too_deep")
    except ValueError:
        # Not JSON at all: the workfile reader explains that better than we can.
        return "workfile", None, None
    if sf.is_reserved_wuwaterm_json(parsed_json) is not None:
        return "workfile", None, None
    try:
        return "structured", sf.parse_structured_json(text, path.name), None
    except sf.StructuredFormatError as exc:
        return "error", None, structured_error_text(exc.code)


# The two compatible copies the Web offers: v6 keeps the skeleton and the
# protection while dropping v7 profiles; v5 drops the v6 fields as well.
COMPATIBLE_COPY_V6 = "v6"
COMPATIBLE_COPY_V5 = "v5"


def compatible_copy_payload(payload: Mapping[str, Any], target: str = COMPATIBLE_COPY_V6) -> dict[str, Any]:
    """A copy for older clients; the open manuscript and its save state are untouched.

    ``translation_state`` (only v8 holds it) and ``entity_profiles`` (v7 and up)
    are always dropped. The v5 target also
    drops the v6 ``format_envelope`` and ``paragraph_protection``; the v6 target
    keeps them, and the writer still picks the lowest format that holds what is
    left, so a payload without v6 fields becomes a v5 or lower file.
    """
    copy = copy_payload(dict(payload))
    copy.pop("translation_state", None)
    copy.pop("entity_profiles", None)
    if target == COMPATIBLE_COPY_V5:
        for key in ("format_envelope", "paragraph_protection"):
            copy.pop(key, None)
    return copy


def format_envelope_payload(envelope: sf.StructuredEnvelope) -> dict[str, Any]:
    """The v6 ``format_envelope`` of an imported structured skeleton.

    ``raw`` is the exact imported text (a leading BOM included), and the two
    digests and the slot count are the ones the kernel computed over it.
    """
    return {
        "kind": envelope.kind,
        "raw": envelope.raw,
        "columns": envelope.columns_payload,
        "raw_sha256": envelope.raw_sha256,
        "slot_count": envelope.slot_count,
        "source_slots_sha256": envelope.source_slots_sha256,
    }


def restore_structured_envelope(stored: Mapping[str, Any]) -> tuple[sf.ParsedStructured | None, str | None]:
    """Re-parse a stored v6 envelope and verify it reproduces exactly.

    Returns ``(parsed, None)`` when every digest, the slot count and the stored
    columns match the parse; otherwise ``(None, reason)``. The shape was already
    checked by the container reader. A refusal costs the skeleton, never the
    bilingual manuscript: the caller opens the text and disables the export.
    """
    if not valid_format_envelope(stored):
        return None, "shape"
    raw = stored["raw"]
    if hashlib.sha256(raw.encode("utf-8")).hexdigest() != stored["raw_sha256"]:
        return None, "raw_sha256"
    try:
        if stored["kind"] == "srt":
            parsed = sf.parse_srt(raw)
        elif stored["kind"] == "json":
            parsed = sf.parse_structured_json(raw)
        else:
            columns = stored["columns"]
            if columns is None:
                return None, "columns"
            target = -1 if columns["target"] is None else columns["target"]
            parse = sf.parse_csv if stored["kind"] == "csv" else sf.parse_tsv
            parsed = parse(raw, f"table.{stored['kind']}", source_col_index=columns["source"],
                           target_col_index=target)
    except sf.StructuredFormatError:
        return None, "parse"
    envelope = parsed.envelope
    if envelope.slot_count != stored["slot_count"]:
        return None, "slot_count"
    # The parser clamps a column outside the table; the envelope must name the ones really used.
    if envelope.columns_payload != stored["columns"]:
        return None, "columns"
    if envelope.source_slots_sha256 != stored["source_slots_sha256"]:
        return None, "source_slots_sha256"
    return parsed, None


def build_structured_export(payload: Mapping[str, Any], envelope: sf.StructuredEnvelope) -> tuple[bytes, str]:
    """The imported format written back with this draft's translation.

    Raises ``StructuredFormatError`` when the draft no longer maps onto the
    imported skeleton one paragraph per slot; nothing is written in that case.
    """
    exported = sf.export_structured_document(
        envelope,
        payload["target"],
        source_text=payload["source"],
        alignments=payload["alignments"],
    )
    return exported.to_bytes(), exported.filename


def proofsheet_destination_settings(destination: str | Path) -> tuple[str, bool]:
    """Delimiter and BOM for a proofsheet destination filename.

    ``.tsv`` gets tabs and no BOM; ``.csv`` (and an extension-less name from
    the CSV-first save dialog) gets commas and a UTF-8 BOM so Excel reads the
    Chinese text correctly.
    """
    suffix = Path(str(destination)).suffix.lower()
    if suffix == ".tsv":
        return "\t", False
    return ",", True


def _clean_segment_note(note: str) -> str:
    """One reviewer note within the kernel's text and UTF-8 byte limits.

    Notes come from local UI state and must never fail a proofsheet export:
    NUL/C0 controls other than TAB/CR/LF and lone surrogates are dropped, and
    an over-long note is cut at a UTF-8 scalar boundary at 1,024 bytes.
    """
    chars = "".join(
        ch
        for ch in note
        if ch in "\t\n\r" or (ord(ch) >= 0x20 and not 0xD800 <= ord(ch) <= 0xDFFF)
    )
    encoded = chars.encode("utf-8")
    if len(encoded) > sf.MAX_SEGMENT_NOTE_BYTES:
        chars = encoded[: sf.MAX_SEGMENT_NOTE_BYTES].decode("utf-8", "ignore")
    return chars


def _bounded_segment_notes(
    notes: Mapping[int, str] | None, slot_count: int
) -> dict[int, str] | None:
    if not notes:
        return None
    keys = sorted(
        key
        for key in notes
        if not isinstance(key, bool)
        and isinstance(key, int)
        and 0 <= key < slot_count
    )
    bounded: dict[int, str] = {}
    for key in keys:
        value = notes[key]
        if value is None:
            continue
        note = _clean_segment_note(str(value))
        if not note.strip():
            continue
        bounded[key] = note
        if len(bounded) >= sf.MAX_SEGMENT_NOTES:
            break
    return bounded or None


def build_proofsheet_export(
    payload: Mapping[str, Any],
    envelope: sf.StructuredEnvelope,
    *,
    destination: str | Path | None = None,
    segment_notes: Mapping[int, str] | None = None,
    header_locale: str = "en",
    qa_config: Mapping[str, Any] | None = None,
) -> tuple[bytes, str]:
    """Write the bilingual LQA proofsheet for this draft's structured skeleton.

    The destination extension selects delimiter and BOM (``.tsv`` tabs without
    BOM, otherwise commas with BOM). Optional per-segment notes (from the
    current consistency LQA and structure check) are bounded to at most 512
    entries of at most 1,024 UTF-8 bytes each before reaching the kernel.
    Raises ``StructuredFormatError`` when the draft cannot be mapped onto the
    imported skeleton; nothing is written in that case.
    """
    delimiter, include_bom = proofsheet_destination_settings(destination or "export.csv")
    notes = _bounded_segment_notes(segment_notes, envelope.slot_count)
    exported = sf.export_proofsheet(
        envelope,
        payload["target"],
        source_text=payload["source"],
        alignments=payload.get("alignments"),
        segment_notes=notes,
        delimiter=delimiter,
        include_bom=include_bom,
        header_locale=header_locale,
        qa_config=qa_config,
    )
    return exported.to_bytes(), exported.filename


def save_manuscript_file(
    path: Path,
    payload: dict[str, Any],
    *,
    segment_cursor: int | None,
    writer: Callable[[Path, dict[str, Any]], Any] = save_workfile,
) -> tuple[dict[str, Any], sr.Parts, tuple[str, ...], bool]:
    """Save ``payload`` to ``path`` and return normalized post-save metadata.

    Raises ``WorkfileError`` or ``OSError`` on failure without mutating ``payload``.
    """
    parts = sr.parts_of(payload)
    in_memory = payload
    if parts.segments and segment_cursor is not None and 0 <= segment_cursor < len(parts.segments):
        parts = sr.set_current(parts, segment_cursor)
        in_memory = sr.with_parts(payload, parts)
    file_parts, checks_left_out = sr.parts_for_file(parts)
    to_write = in_memory if file_parts is parts else sr.with_parts(payload, file_parts)
    writer(path, to_write)
    written = parse_workfile(serialize_workfile(to_write))
    adopted_parts, features = sr.adopt_file_features(in_memory, written.get("review_features") or ())
    return written, adopted_parts, features, checks_left_out


def build_report_input(
    *,
    payload: Mapping[str, Any],
    review_state: str,
    session_snapshots: Sequence[dict[str, Any]],
    long_mode: bool,
    records: Sequence[dict[str, Any]] | None,
    term_state_fn: Callable[[Mapping[str, Any]], str],
    issues: Sequence[Any],
    decisions: Sequence[Any],
    issue_state_fn: Callable[[Any], str],
    pairs: Sequence[Any],
    session_result_for: Callable[[Any, str, str], Any],
    is_session_choice: Callable[[Mapping[str, Any] | None], bool],
) -> dict[str, Any]:
    """Assemble the pure-Python Markdown report projection matching the Web contract."""
    source, target, direction = payload["source"], payload["target"], payload["direction"]

    def snapshot(entry: dict[str, Any] | None) -> dict[str, Any] | None:
        if entry is None:
            return None
        return {
            **entry,
            "resolutions": entry.get("resolutions"),
            "trusted": any(entry == own for own in session_snapshots),
        }

    history = [] if long_mode else payload["history"]
    latest = snapshot(history[-1] if history else None)
    previous = snapshot(history[-2] if len(history) > 1 else None)
    current = bool(
        latest
        and latest["trusted"]
        and review_state == "current"
        and latest["source"] == source
        and latest["target"] == target
        and latest["direction"] == direction
        and latest["alignments"] == payload["alignments"]
    )
    currency = "none" if latest is None else "current" if current else "stale" if latest["trusted"] else "imported"
    draft = {"source": source, "target": target, "direction": direction, "alignments": payload["alignments"]}

    segment_terms = None
    if records is not None:
        segment_terms = []
        for index, record in enumerate(records):
            state = term_state_fn(record)
            if record["result"] is None and not record["choices"]:
                continue
            findings = []
            if record["result"] is not None:
                for finding in sr.expand_result(record, source, target)["findings"]:
                    exported_finding: dict[str, Any] = {
                        "verdict": finding["verdict"],
                        "source_span": offset_span(finding["source_span"], record["source_start"]),
                        "target_span": offset_span(finding["target_span"], record["target_start"]),
                        "candidates": [{"zh": c["zh"], "en": c["en"]} for c in finding["candidates"]],
                        "candidates_truncated": finding["candidates_truncated"] is True,
                    }
                    if "reason" in finding:
                        exported_finding["reason"] = finding["reason"]
                    findings.append(exported_finding)
            choices = [
                {**choice, "source_span": offset_span(choice["source_span"], record["source_start"])}
                for choice in record["choices"]
            ]
            truncated = record["result"] is not None and record["result"]["truncated"] is True
            segment_terms.append({
                "index": index,
                "state": state,
                "stale": state != "current",
                "truncated": truncated,
                "findings": findings,
                "choices": choices,
            })

    semantic_part = None
    if issues or decisions:
        statuses = {"needs_reconfirm": "needs_reconfirmation", "ignored_carried": "ignored"}
        items = []
        for issue in issues:
            raw = issue.issue
            state = issue_state_fn(issue)
            items.append({
                "issue_id": raw["id"],
                "category": raw["category"],
                "confidence": raw["confidence"],
                "segment_index": raw.get("segment_index"),
                "source_excerpt": raw.get("source_excerpt"),
                "target_excerpt": raw.get("target_excerpt"),
                "rationale": raw["rationale"],
                "suggestion": raw["suggestion"]["replacement"] if raw.get("suggestion") else None,
                "suggestion_withheld": raw.get("suggestion_withheld"),
                "status": statuses.get(state, state),
            })
        ready = [pair for pair in pairs if pair.status == STATUS_READY]
        reviewed = sum(
            1
            for pair in ready
            if (result := session_result_for(pair, source, target)) is not None and result.report is not None
        )
        semantic_part = {
            "items": items,
            "resolved": sum(1 for item in items if item["status"] in ("accepted", "adjusted", "ignored")),
            "segments": {"total": len(ready), "reviewed": reviewed},
        }

    if long_mode:
        rec_list = records or []
        if not any(record["result"] is not None for record in rec_list):
            currency = "none"
        elif all(pair.status == STATUS_READY for pair in pairs) and all(term_state_fn(r) == "current" for r in rec_list):
            currency = "current"
        else:
            currency = "stale"

    return {
        "draft": draft,
        "latest": latest,
        "previous": previous,
        "currency": currency,
        "choices": payload["choices"],
        "reconciled": mdr.reconcile_choices(payload["choices"], draft, latest, own=is_session_choice),
        "comparison": mdr.compare_reports(previous, latest) if latest and previous else None,
        "semantic": semantic_part,
        "segment_terms": segment_terms,
        "segment_choice_history": len(payload.get("segment_choice_history") or []),
    }


def render_report_markdown(report_input: Mapping[str, Any]) -> str:
    return mdr.render(dict(report_input))
