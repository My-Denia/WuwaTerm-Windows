"""Paragraph protection derived from character-level ownership.

Shared semantics with Web ``workbench-protection.ts``:
- ``needs_protection``: true when the manuscript has a structured skeleton, any
  machine-written translation, or an approved/confirmed line.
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
    _paragraphs,
    paragraph_hash,
)
from .ownership import KEEP, Document, Line, stand, target_lines
from .state import decode

_MANUAL = {"origin": "manual", "source_hash": None, "direction": None}


def needs_protection(doc: Document, envelope: Any) -> bool:
    """Whether hand edits need protection: skeleton, machine translation, or approval."""
    return envelope is not None or any(
        any(k.baseline is not None for k in run.keys)
        or any(p.stood is not None and p.stood.kept is not None for p in run.items)
        for run in doc.tgt.runs
    )


def protected_lines(doc: Document, envelope: Any) -> list[Line]:
    """Target lines nothing automatic may change."""
    needed = needs_protection(doc, envelope)
    return [
        line for line in target_lines(doc)
        if (bool(line.stood.kept) if line.stood is not None else needed and line.by != "machine")
    ]


def standing(doc: Document, envelope: Any) -> Document:
    """Before the first machine translation or approval: mark existing lines as brought."""
    return doc if needs_protection(doc, envelope) else stand(doc, lambda *_: None)


def holding(spans: Sequence[Any], ranges: Sequence[Any]) -> list[Any]:
    """For each of ``ranges``, the first non-overlapping span in ``spans`` overlapping it."""
    ends = [s["end"] if isinstance(s, Mapping) else s.end for s in spans]
    out: list[Any] = []
    for r in ranges:
        start, end = (r["start"], r["end"]) if isinstance(r, Mapping) else (r.start, r.end)
        idx = bisect_right(ends, start)
        if idx < len(spans):
            s = spans[idx]
            s_start = s["start"] if isinstance(s, Mapping) else s.start
            out.append(s if s_start < end else None)
        else:
            out.append(None)
    return out


def protected_paragraphs(doc: Document, envelope: Any) -> set[int]:
    """0-based target paragraph indices holding at least one protected line."""
    lines = protected_lines(doc, envelope)
    if not lines:
        return set()
    return {p["index"] for p in holding(_paragraphs(doc.target), lines) if p is not None}


def paragraph_protection_of(doc: Document, envelope: Any) -> list[dict[str, Any]]:
    """Protection entries for save: each paragraph with a protected line."""
    lines = protected_lines(doc, envelope)
    if not lines:
        return []
    found: dict[int, dict[str, Any]] = {}
    for line, p in zip(lines, holding(_paragraphs(doc.target), lines)):
        if p is None or p["index"] in found:
            continue
        target_hash = paragraph_hash(p["text"])
        kept = line.stood.kept if line.stood is not None and isinstance(line.stood.kept, Mapping) else None
        base = kept if kept and kept.get("origin") == "confirmed" and kept.get("target_hash") == target_hash else _MANUAL
        found[p["index"]] = {**base, "target_index": p["index"], "target_hash": target_hash}
    return list(found.values())


def listed_protection(
    entries: Sequence[dict[str, Any]], state: Mapping[str, Any] | None, source: str, target: str,
) -> list[dict[str, Any]]:
    """When over 512 entries, omit manual ones ``state`` already recovers as edited."""
    over = len(entries) - MAX_PROTECTED_PARAGRAPHS
    if over <= 0 or state is None:
        return list(entries)
    reopened = decode(state, source, target)
    if reopened is None:
        return list(entries)
    edited = [line for line in target_lines(reopened[0]) if line.by == "edited"]
    told = {p["index"] for p in holding(_paragraphs(target), edited) if p is not None}
    out = []
    for entry in entries:
        if entry["origin"] == "manual" and entry["target_index"] in told and over > 0:
            over -= 1
            continue
        out.append(entry)
    return out


def open_protection(doc: Document, entries: Sequence[Mapping[str, Any]]) -> Document:
    """Stamp an opened/restored document with its file's protection entries."""
    lines = target_lines(doc)
    by_idx = {e["target_index"]: dict(e) for e in entries}
    named = [by_idx.get(p["index"]) if p is not None else None for p in holding(_paragraphs(doc.target), lines)]
    told = {id(e) for e, line in zip(named, lines) if e and e.get("origin") == "manual" and line.by != "machine"}
    full = len(entries) == MAX_PROTECTED_PARAGRAPHS

    def choose(line: Line, idx: int) -> Any:
        entry = named[idx]
        if entry is not None and not (line.by == "machine" and id(entry) in told):
            return entry
        return KEEP if line.by == "edited" and full else None

    return stand(doc, choose)


def same_protection(before: Document, after: Document, envelope: Any) -> Document:
    """Keep every line's protection unchanged across unify / find-replace / semantic accept."""
    held = {line: (line.stood.kept if line.stood is not None else _MANUAL)
            for line in protected_lines(before, envelope)}
    old_lines = target_lines(before)
    if len(old_lines) != len(target_lines(after)):
        return after
    return stand(after, lambda line, i: held.get(old_lines[i], KEEP if line.by == "machine" else False))
