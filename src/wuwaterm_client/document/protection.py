"""Paragraph protection derived from character-level ownership.

Shared semantics with Web ``workbench-protection.ts``:
- ``needs_protection``: true when the manuscript has a structured skeleton,
  saved protection, any machine-written translation, or an approved line.
- ``protected_lines``: lines automatic tools (consistency unify, find-replace,
  retranslate) must not silently overwrite.
- ``standing`` / ``open_protection`` / ``same_protection``: stamp ``Stood`` onto
  lines that existed before protection began, came from a saved file, or were
  rewritten by an automatic tool, so only subsequent human edits become
  protected.
"""
from __future__ import annotations

from bisect import bisect_right
from collections.abc import Mapping, Sequence
from typing import Any

from ..manuscript import (
    MAX_PROTECTED_PARAGRAPHS,
    _paragraph_at,
    _paragraph_cuts,
    _paragraphs,
    language_direction_of,
    paragraph_hash,
)
from .ownership import (
    KEEP,
    MANUAL,
    Document,
    Line,
    Stood,
    all_stood,
    apply_stood,
    guarded,
    lines_overlapping,
    stand,
    target_lines,
)
from .state import decode, written_by_hand

_PROT_CACHE: list[tuple[Document, bool, tuple[dict[str, Any], ...]]] = []


def needs_protection(doc: Document, protecting: bool) -> bool:
    """Whether hand edits need protection: skeleton, machine draft, or approval."""
    return bool(protecting) or guarded(doc)


def protected_lines(doc: Document, protecting: bool) -> list[Line]:
    """Target lines nothing automatic may change."""
    if not needs_protection(doc, protecting):
        return []
    return [
        line for line in target_lines(doc)
        if (bool(line.stood.kept) if line.stood is not None else line.by != "machine")
    ]


def standing(doc: Document, protecting: bool) -> Document:
    """Before the first machine translation or approval: mark existing lines as brought."""
    if needs_protection(doc, protecting) or all_stood(doc):
        return doc
    return stand(doc, lambda *_: None)


def holding(paragraphs: Sequence[Mapping[str, Any]], lines: Sequence[Line]) -> list[Mapping[str, Any] | None]:
    """For each of ``lines``, the first non-overlapping paragraph in ``paragraphs`` holding it."""
    ends = [p["end"] for p in paragraphs]
    out: list[Mapping[str, Any] | None] = []
    for line in lines:
        idx = bisect_right(ends, line.start)
        out.append(paragraphs[idx] if idx < len(paragraphs) and paragraphs[idx]["start"] < line.end else None)
    return out


def protected_paragraphs(doc: Document, protecting: bool) -> set[int]:
    """0-based target paragraph indices holding at least one protected line."""
    lines = protected_lines(doc, protecting)
    if not lines:
        return set()
    cuts = _paragraph_cuts(doc.target)
    return {bisect_right(cuts, line.start) for line in lines}


def paragraph_protection_of(doc: Document, protecting: bool) -> list[dict[str, Any]]:
    """Protection entries for save: each paragraph with a protected line."""
    flag = bool(protecting)
    for cached_doc, cached_flag, cached_entries in _PROT_CACHE:
        if cached_doc is doc and cached_flag is flag:
            return [dict(e) for e in cached_entries]
    lines = protected_lines(doc, flag)
    if not lines:
        result: list[dict[str, Any]] = []
    else:
        found: dict[int, dict[str, Any]] = {}
        para_cache: dict[int, dict[str, Any] | None] = {}
        cuts = _paragraph_cuts(doc.target)
        for line in lines:
            p_idx = bisect_right(cuts, line.start)
            if p_idx not in para_cache:
                para_cache[p_idx] = _paragraph_at(doc.target, line.start)
            p = para_cache[p_idx]
            kept = line.stood.kept if line.stood is not None and isinstance(line.stood.kept, Mapping) else MANUAL
            if p is None or (p["index"] in found and (found[p["index"]]["source_hash"] or not kept["source_hash"])):
                continue
            existing = found.get(p["index"])
            target_hash = existing["target_hash"] if existing is not None else paragraph_hash(p["text"])
            base = kept if kept["source_hash"] else MANUAL
            origin = "confirmed" if base["origin"] == "confirmed" and base["target_hash"] == target_hash else "manual"
            found[p["index"]] = {**base, "origin": origin, "target_index": p["index"], "target_hash": target_hash}
        result = list(found.values())
    _PROT_CACHE.append((doc, flag, tuple(dict(e) for e in result)))
    if len(_PROT_CACHE) > 4:
        _PROT_CACHE.pop(0)
    return result


def _held_by(
    entries: Sequence[Mapping[str, Any]], target: str, lines: Sequence[Line],
) -> list[dict[str, Any] | None]:
    by_idx = {e["target_index"]: dict(e) for e in entries}
    named = [by_idx.get(p["index"]) if p is not None else None for p in holding(_paragraphs(target), lines)]
    told = {
        id(e) for e, line in zip(named, lines)
        if e and not e["source_hash"] and line.by != "machine"
    }
    return [None if e is not None and line.by == "machine" and id(e) in told else e for e, line in zip(named, lines)]


def listed_protection(
    entries: Sequence[dict[str, Any]], state: dict | None, source: str, target: str,
) -> tuple[list[dict[str, Any]], dict | None]:
    """When over 512 entries, omit excess (manual first, then confirmed) and
    clear machine baselines in ``state`` for any omitted machine-exact lines."""
    over = len(entries) - MAX_PROTECTED_PARAGRAPHS
    if over <= 0 or state is None:
        return list(entries), state
    reopened = decode(state, source, target)
    if reopened is None:
        return list(entries), state
    ordered = sorted(entries, key=lambda e: e["origin"] == "confirmed")
    left_ids = {id(e) for e in ordered[:over]}
    left = [e for e in entries if id(e) in left_ids]
    lines = target_lines(reopened[0])
    held = _held_by(left, target, lines)
    machine_dropped = [line for line, entry in zip(lines, held) if entry is not None and line.by == "machine"]
    return [e for e in entries if id(e) not in left_ids], written_by_hand(state, machine_dropped)


def open_protection(
    doc: Document, entries: Sequence[Mapping[str, Any]], *, stated: bool = False,
) -> Document:
    """Stamp an opened/restored document with its file's protection entries.
    A full 512-entry list beside a translation_state protects every non-machine line."""
    held = _held_by(entries, doc.target, target_lines(doc))
    full = stated and len(entries) == MAX_PROTECTED_PARAGRAPHS
    return stand(
        doc,
        lambda line, idx: held[idx] if held[idx] is not None else (MANUAL if full and line.by != "machine" else None),
    )


def confirm_protection(
    doc: Document,
    protecting: bool,
    rows: Sequence[tuple[int, int, str]],
    direction: str,
) -> Document:
    """Stamp ``confirmed`` protection onto target lines overlapping ``rows``
    (each ``(target_start, target_end, source_text)``). Preserves earlier
    brought lines via ``standing`` and returns ``doc`` unchanged if already held."""
    if not rows or not doc.target.strip():
        return doc
    lang_dir = language_direction_of(direction)
    if needs_protection(doc, protecting) or all_stood(doc):
        marks: list[tuple[int, int, Stood]] = []
        para_cache: dict[int, dict[str, Any] | None] = {}
        cuts = _paragraph_cuts(doc.target)
        for a, b, src in sorted(rows):
            src_hash = paragraph_hash(src)
            for la, lb, prev_stood in lines_overlapping(doc, a, b):
                p_idx = bisect_right(cuts, la)
                if p_idx not in para_cache:
                    para_cache[p_idx] = _paragraph_at(doc.target, la)
                para = para_cache[p_idx]
                if para is None:
                    continue
                entry = {
                    "target_index": para["index"],
                    "target_hash": paragraph_hash(para["text"]),
                    "origin": "confirmed",
                    "source_hash": src_hash,
                    "direction": lang_dir,
                }
                want = Stood(doc.target[la:lb], entry)
                if prev_stood != want:
                    marks.append((la, lb, want))
        return apply_stood(doc, marks) if marks else doc

    # Cold path: first protection on a draft whose existing lines are not yet marked brought.
    lines = target_lines(doc)
    if not lines:
        return doc
    paragraphs = holding(_paragraphs(doc.target), lines)
    spans = [{"start": a, "end": b, "source": src} for a, b, src in sorted(rows)]
    confirmed = holding(spans, lines)
    entries: list[dict[str, Any] | None] = []
    for row, para in zip(confirmed, paragraphs):
        if row is None or para is None:
            entries.append(None)
            continue
        entries.append({
            "target_index": para["index"],
            "target_hash": paragraph_hash(para["text"]),
            "origin": "confirmed",
            "source_hash": paragraph_hash(row["source"]),
            "direction": lang_dir,
        })
    return stand(doc, lambda _line, idx: entries[idx] if entries[idx] is not None else None)


def same_protection(before: Document, after: Document, protecting: bool) -> Document:
    """Keep every line's protection unchanged across unify / find-replace / alignments."""
    held = {line: (line.stood.kept if line.stood is not None else MANUAL)
            for line in protected_lines(before, protecting)}
    old_lines = target_lines(before)
    if len(old_lines) != len(target_lines(after)):
        return after
    return stand(after, lambda line, i: held.get(old_lines[i], KEEP if line.by == "machine" else False))


def carried_protection(before: Document, after: Document, protecting: bool, new: object) -> Document:
    """A whole translation put over another: a line that reads as one there did
    is protected as that one was, and any other as ``new`` says."""
    if not needs_protection(before, protecting):
        return after
    held = {before.target[line.start:line.end]: False for line in target_lines(before)}
    held.update((before.target[line.start:line.end], line.stood.kept if line.stood is not None else MANUAL)
                for line in protected_lines(before, protecting))
    return stand(after, lambda line, _i: held.get(after.target[line.start:line.end], new))
