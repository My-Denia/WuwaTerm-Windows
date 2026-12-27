"""Pure-Python manuscript edit store: payload, revision, history, and transactions.

Owns the editable manuscript draft, undo/redo history, typing coalescing,
input-method composition grouping, alignment invalidations, segment record
normalization, term choices, and document-mode choices. Holds no Qt and no HTTP
dependencies.
"""
from __future__ import annotations

import copy
import difflib
import re
import time
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from itertools import accumulate
from typing import Any
from weakref import WeakKeyDictionary

from .. import markdown_report as mdr
from .. import segment_records as sr
from .. import semantic_session as sessions
from ..document_edits import (
    PART_KEYS,
    REASON_FAILED,
    REASON_FULL,
    REASON_NOT_APPLICABLE,
    REVIEW_KEYS,
    TYPING_COALESCE_MS,
    AlignmentRemap,
    CommandOutcome,
    EditHistory,
    EditOutcome,
    HistoryEntry,
    HistoryOutcome,
    append_invalidations,
    compute_minimal_splice,
    draft_of,
    merge_draft,
    narrow_splice,
    paragraph_separator,
    remap_for_target_fill,
    remap_splice,
    remap_for_free_edit,
    restore_draft_into,
    valid_invalidation,
)
from ..manuscript import (
    MAX_V4_CHOICES,
    WorkfileError,
    empty_workfile,
    protected_paragraph_ranges,
    recover_span,
    restore_paragraph_protection,
    sanitize_duplicate_choices,
)
from ..segmentation import (
    SEGMENTATION_VERSION,
    STATUS_NEEDS_MANUAL_SPLIT,
    STATUS_READY,
    STATUS_UNPAIRED_TARGET,
    STATUS_UNTRANSLATED,
    WHITESPACE,
    Region,
    SegmentPair,
    _core,
)
from .alignment_state import AlignmentState
from .ownership import (
    Owner,
    KEEP,
    MANUAL,
    stand,
    Document,
    _alone,
    _cut,
    _keys,
    _paired,
    _paragraphs as ow_paragraphs,
    _whole,
    memory_groups,
    realign,
    release_alignments,
    replace_pair,
    translations_of,
    unpaired,
)
from .ownership import edit as edit_ownership
from .protection import confirm_protection, needs_protection, open_protection, same_protection


@dataclass(frozen=True)
class _MemoryEntry:
    pair: SegmentPair
    src_spans: tuple[tuple[int, int], ...]
    tgt_spans: tuple[tuple[int, int], ...]
    replaceable: bool = False
    cut: bool = False
    owner: Owner | None = None


def _entries_of(doc: Document, spans: Sequence[tuple[int, int]], index: int = 0) -> list[_MemoryEntry]:
    """Minimal live-ownership groups over ``spans``, numbered from ``index``."""
    cores = [_core(doc.source, a, b) for a, b in spans]
    # Text nobody has paired yet may be the translation of any that has none.
    loose = STATUS_NEEDS_MANUAL_SPLIT if unpaired(doc) else STATUS_UNTRANSLATED
    out: list[_MemoryEntry] = []
    last = 0
    for first_i, src_spans, tgt_spans, ready, clean, cut, owner in memory_groups(doc, cores):
        a, b = src_spans[0][0], src_spans[-1][1]
        if tgt_spans:
            x, last = tgt_spans[0][0], tgt_spans[-1][1]
            status = STATUS_READY if ready else STATUS_NEEDS_MANUAL_SPLIT
            replaceable = clean
        else:
            x = last  # untranslated: where its translation would go
            status = loose
            replaceable = status == STATUS_UNTRANSLATED
        pair = SegmentPair(index + first_i, status, False, Region(a, b, a, b), Region(x, last, x, last))
        out.append(_MemoryEntry(pair, src_spans, tgt_spans, replaceable, cut, owner))
    return out


def _memory_entries(doc: Document, alignments: Sequence[Mapping[str, Any]] | None) -> list[_MemoryEntry]:
    """Each source paragraph (or line in single-newline text), or explicit alignment, paired."""
    spans = (
        [(e["source"]["start"], e["source"]["end"]) for e in alignments if e.get("source")]
        if alignments
        else ow_paragraphs(doc.source)
    )
    entries = _entries_of(doc, spans)
    covered = sorted(span for entry in entries for span in entry.tgt_spans)
    at = 0  # translation of nothing here, after them: it is nobody's neighbour
    for x, y in [*covered, (len(doc.target),) * 2]:
        a, b = _core(doc.target, at, max(at, x))
        if doc.target[a:b].strip():
            pair = SegmentPair(-1, STATUS_UNPAIRED_TARGET, False, Region(0, 0, 0, 0), Region(a, b, a, b))
            entries.append(_MemoryEntry(pair, (), ((a, b),)))
        at = max(at, y)
    return entries


def _source_near(doc: Document, offset: int) -> tuple[int, int] | None:
    """A source range around what the translation at ``offset`` was made from."""
    at, keys = 0, None
    for run in doc.tgt.runs:
        if at + run.size > offset:
            keys = run.keys
            break
        if run.keys:
            keys = run.keys
        at += run.size
    if not keys:
        return None
    at, found = 0, []
    for run in doc.src.runs:
        if not keys.isdisjoint(run.keys):
            found += at, at + run.size
        at += run.size
    return (found[0], found[-1]) if found else None


def _ordered_spans(entries: Sequence[_MemoryEntry], attr: str) -> bool:
    """Single disjoint spans in reading order need no separate caret index."""
    end = 0
    for entry in entries:
        spans = getattr(entry, attr)
        if len(spans) != 1:
            return False
        start, stop = spans[0]
        if start < end or stop <= start:
            return False
        end = stop
    return True


def _locate(entries: Sequence[_MemoryEntry], side: str, offset: int) -> tuple[int | None, bool]:
    """The entry whose interval on ``side`` holds ``offset`` (exact interior),
    else the one ending at ``offset`` (``on_end=True``)."""
    ends = None
    attr = "src_spans" if side == "source" else "tgt_spans"
    for i, entry in enumerate(entries):
        for s, e in getattr(entry, attr):
            if s <= offset < e and (ends is None or entry.pair.source.end):
                return i, False
            if s < e == offset:
                ends = i
    return ends, ends is not None


def _approved_translation(value: Mapping[str, Any], entries: list[dict]) -> list[tuple[int, int]]:
    """Translation ranges the file marks as a person's: protected paragraphs,
    and segments marked finished whose text is still what was checked."""
    ranges = protected_paragraph_ranges(entries, value["target"])
    records = value.get("segments") or ()
    for index in (value.get("progress") or {}).get("completed", ()):
        if index < len(records) and sr.content_current(records[index], value):
            ranges.append((records[index]["target_start"], records[index]["target_end"]))
    return ranges


def ownership_of(value: Mapping[str, Any], entries: list[dict] | None = None) -> Document:
    """Which source each translated character belongs to, for a draft with no
    session history: the alignment field when it fits, else paragraph inference."""
    if entries is None:
        entries = restore_paragraph_protection(value.get("paragraph_protection"), value["target"])
    confirmed = _approved_translation(value, entries)
    try:
        doc = Document.reopen(value["source"], value["target"], value.get("alignments"), confirmed)
    except ValueError:
        doc = Document.reopen(value["source"], value["target"], None, confirmed)
    return open_protection(replace(doc, inferred=value.get("alignments") is None and bool(doc.target.strip())), entries)


_BREAK = re.compile(r"(\r\n|\r|\n)")


def _opcodes(junk: Callable[[str], bool] | None, x: list[str], y: list[str]):
    """SequenceMatcher's, each replaced run compared once more on its own.

    From 200 lines on it ignores any line said often, so an untouched "Yes."
    between two rewrites is swallowed with them. Turning that off altogether lets
    every blank line match every other: minutes for a long manuscript.
    """
    for tag, i, j, k, m in difflib.SequenceMatcher(junk, x, y).get_opcodes():
        if tag != "replace":
            yield tag, i, j, k, m
            continue
        for inner, a, b, c, d in difflib.SequenceMatcher(junk, x[i:j], y[k:m]).get_opcodes():
            yield inner, i + a, i + b, k + c, k + d


def _line_splices(old: str, new: str, *, translation: bool = False) -> list[tuple[Any, ...]]:
    """``(start, end, replacement)`` turning ``old`` into ``new`` a run of changed
    lines at a time, last first, so a line that stayed keeps its owners. Lines
    are compared without their breaks, which may be of either kind.

    ``translation``: the lines are translations, each to stay with its own
    paragraph. A blank line matches nothing, or a paragraph would be handed to
    whatever now stands in its place; and a run rewritten line for line is taken
    one line at a time, or none of them could be translated again on its own.
    Its rewritten lines carry a fourth item, ``_splice``'s ``rewrite``: a
    translation of several lines stays whole although written line by line."""
    a, b = _BREAK.split(old), _BREAK.split(new)  # line, break, line, ..., line
    x, y = a[::2], b[::2]
    at, bt = ([0, *accumulate(map(len, parts))] for parts in (a, b))
    splices = []
    line, run = (("line",), ("run",)) if translation else ((), ())

    def keep(n: int, m: int) -> None:
        """Line ``n`` stays as line ``m``: only its break may differ."""
        if n < len(x) - 1 and m < len(y) - 1 and a[2 * n + 1] != b[2 * m + 1]:
            # The smallest change, so the break stays one break while applied.
            start, end, length = compute_minimal_splice(a[2 * n + 1], b[2 * m + 1])
            splices.append((at[2 * n + 1] + start, at[2 * n + 1] + end, b[2 * m + 1][start:start + length]))

    blank = (lambda line: not line.strip()) if translation else None
    for tag, i, j, k, m in _opcodes(blank, x, y):
        if tag == "equal":
            for n, o in zip(range(i, j), range(k, m)):
                keep(n, o)
        elif (tag == "replace" and translation and j - i == m - k
                and all(bool(s.strip()) == bool(t.strip()) for s, t in zip(x[i:j], y[k:m]))):
            for n, o in zip(range(i, j), range(k, m)):
                if x[n] != y[o]:
                    splices.append((at[2 * n], at[2 * n + 1], y[o], *line))
                keep(n, o)
        elif tag == "replace":
            splices.append((at[2 * i], at[2 * j - 1], new[bt[2 * k]:bt[2 * m - 1]], *run))
            keep(j - 1, m - 1)
        elif tag == "delete":
            if j < len(x):
                splices.append((at[2 * i], at[2 * j], ""))
            else:  # the last lines, with the break before them
                splices.append((at[2 * i - 1] if i else 0, len(old), ""))
        elif i < len(x):  # lines inserted before one that stays
            splices.append((at[2 * i], at[2 * i], new[bt[2 * k]:bt[2 * m]]))
        else:  # lines added after the last one
            splices.append((len(old), len(old), new[bt[2 * k - 1] if k else 0:]))
    return splices[::-1]


def _splices(side: str, before: str, after: str, edits: list[tuple[Any, ...]] | None):
    """Read non-overlapping replacements from right to left, checking unchanged
    gaps against the final text. Never build a manuscript per replacement."""
    spans = [(a, b, n) for field, a, b, n, *_ in edits or () if field == side]
    right, tail = len(before), len(after)
    rows = []
    for a, b, n in spans:
        end = tail - (right - b)
        if not (0 <= a <= b <= right and 0 <= n <= end and before[b:right] == after[end:tail]):
            break
        rows.extend(_step(side, before, a, b, after, end - n, end))
        right, tail = a, end - n
    else:
        if spans and right == tail and before[:right] == after[:tail]:
            return len(spans) == 1 and _whole(before, right, spans[0][1]), rows

    # No trustworthy edit list. Infer changes from the two complete texts.
    if side == "source":
        return True, _line_splices(before, after)
    a, b, n = compute_minimal_splice(before, after)
    return True, _step(side, before, a, b, after, a, a + n)


def _edited(doc: Document, side: str, text: str, edits=None, *, hand=False) -> Document:
    whole, rows = _splices(side, getattr(doc, side), text, edits)
    return edit_ownership(doc, [
        dict(side=side, start=start, end=end, text=inserted, rewrite="".join(rewrite), hand=hand, whole=whole)
        for start, end, inserted, *rewrite in rows])


def _step(side, before, start, end, after, new_start, new_end):
    """For a multiline rewrite the left context is still original, but later
    edits on the same line have already been applied on the right. Preserve
    unchanged lines and their owners even inside a larger replacement."""
    removed, inserted = before[start:end], after[new_start:new_end]
    if not (removed and inserted and (_BREAK.search(removed) or side == "source" and _BREAK.search(inserted))):
        return [(start, end, inserted)]
    first = max(before.rfind("\n", 0, start), before.rfind("\r", 0, start)) + 1
    found = _BREAK.search(after, new_end)
    suffix = after[new_end:found.start()] if found else after[new_end:]
    old = before[first:end] + suffix
    new = before[first:start] + inserted + suffix
    return [(first + a, first + b, *rest)
            for a, b, *rest in _line_splices(old, new, translation=side == "target")]


def _compose(span: tuple[int, int, int] | None, start: int, old_end: int, new_length: int) -> tuple[int, int, int]:
    """One splice over a composition's base text covering ``span`` and this edit.

    ``span`` is ``(start, base_end, length)``: base[start:base_end] currently
    reads as ``length`` characters from ``start``.
    """
    if span is None:
        return start, old_end, new_length
    first, base_end, length = span
    low, high = min(first, start), max(first + length, old_end)
    return low, high - length + base_end - first, high - low + new_length - (old_end - start)


class DocumentEditStore:
    """Transactional editing, undo/redo history, and choice mutations for a manuscript."""

    def __init__(
        self,
        alignment: AlignmentState,
        session: sessions.Session,
        *,
        editor_state_provider: Callable[[], dict[str, Any]],
        on_direction_changed: Callable[[], bool],
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._alignment = alignment
        self._session = session
        self._editor_state_provider = editor_state_provider
        self._on_direction_changed = on_direction_changed
        self.clock: Callable[[], float] = clock or (lambda: time.monotonic() * 1000.0)

        self._payload: dict[str, Any] = empty_workfile()
        self._memory: tuple[
            Document, Any, list[SegmentPair], list[_MemoryEntry], dict[SegmentPair, _MemoryEntry]
        ] | None = None
        self.protecting: Callable[[], bool] = lambda: False
        self.ownership: Document = ownership_of(self._payload)
        self._corrections: WeakKeyDictionary[Owner, str] = WeakKeyDictionary()
        self.history = EditHistory()
        self.document_revision = 0
        self.alignment_invalidations: list[dict[str, Any]] = []
        self._typing: tuple[str, float, int] | None = None
        # side, draft and ownership before the composition, invalidations, net splice
        self._composition: tuple[str, dict[str, Any], list[dict[str, Any]], Document, tuple[int, int, int]] | None = None
        self.decision_cache: sessions.DecisionIndex | None = None
        self.records_seen: tuple[Any, ...] | None = None
        self.session_choices: list[dict[str, Any]] = []
        self.trusted_snapshots: list[dict[str, Any]] = []

    # -- payload & ownership ------------------------------------------------

    @property
    def payload(self) -> dict[str, Any]:
        return self._payload

    @payload.setter
    def payload(self, value: dict[str, Any]) -> None:
        if (self.ownership.source, self.ownership.target) != (value["source"], value["target"]):
            self.ownership = ownership_of(value)
        self._payload = value

    def open_document(self, value: dict[str, Any], read: Document | None = None) -> None:
        """Install text, ownership and protection together, even for identical manuscripts."""
        entries = restore_paragraph_protection(value.get("paragraph_protection"), value["target"])
        if entries:
            value["paragraph_protection"] = entries
        else:
            value.pop("paragraph_protection", None)
        if read is not None and (read.source, read.target) == (value["source"], value["target"]):
            self.ownership = open_protection(read, entries, stated=True)
        else:
            self.ownership = ownership_of(value, entries)
        self._payload = value
        self.document_revision += 1
        self._memory = None
        self._corrections.clear()

    def adoption(
        self, fills: Sequence[tuple[int, int, str, int, int]],
    ) -> tuple[Document, list[tuple[str, int, int, int]], AlignmentRemap]:
        """Use each chosen source range once for both ownership and alignment.
        At a shared insertion point source order decides, never target spelling.
        Return edits last first in the original coordinates for review records.
        """
        doc = self.ownership
        rows = self.payload["alignments"]
        separator = "" if rows else paragraph_separator(doc.source)
        invalidated, emptied, edits = [], [], []
        shift = 0
        for start, end, text, a, b in sorted(fills, key=lambda item: (item[0], item[1], item[3], item[4])):
            x, y = start + shift, end + shift
            left = separator if x == y and x and doc.target[x - 1] not in WHITESPACE else ""
            right = separator if x == y and x < len(doc.target) and doc.target[x] not in WHITESPACE else ""
            inserted = left + text + right
            doc = replace_pair(doc, *_core(doc.source, a, b), x, y, inserted, human=True)
            if x == y:
                first = x + len(left)
                remap = remap_for_target_fill(rows, doc.source, doc.target, a, b, x, first, first + len(text), len(inserted))
            else:
                remap = remap_splice(rows, "target", doc.source, doc.target, x, y, len(inserted))
            rows = remap.alignments
            invalidated.extend(remap.invalidated)
            emptied.extend(remap.emptied_targets)
            edits.append(("target", start, end, len(inserted)))
            shift += len(inserted) - (end - start)
        edits.reverse()
        return doc, edits, AlignmentRemap(rows, tuple(invalidated), tuple(emptied))

    def replace_side(self, side: str, text: str, *, pasted: bool = False) -> EditOutcome:
        """File and clipboard replacements use the same transaction as typing, never join it."""
        if text == self.payload[side]:
            return EditOutcome()
        self._typing = None
        landing = self._incoming_target(text, pasted=pasted) if side == "target" else None
        outcome = self.edit_text(side, text, landing=landing)
        self._typing = None
        return outcome

    def _incoming_target(self, text: str, *, pasted: bool) -> Document | None:
        """Only infer new pairs if there is no prior translation to follow."""
        held = self.ownership
        if held.target.strip():
            if pasted:
                return None  # ordinary edit, including moves and hand protection
            # Carry protection with surviving pieces, never by matching every
            # occurrence of the same text. New file contents are not hand edits.
            if needs_protection(held, self.protecting()):
                held = stand(held, lambda line, _: MANUAL if line.stood is None and line.by != "machine" else KEEP)
            changed = _edited(held, "target", text)
            return stand(changed, lambda line, _: KEEP if line.stood is not None else False)
        if not pasted:
            return open_protection(replace(Document.reopen(held.source, text), inferred=bool(text.strip())), [])
        src, tgt = _paired(held.source, text)
        if not src or len(src) != len(tgt):
            return None
        units = []
        for (a, b), (x, y) in zip(src, tgt):
            seg = text[x:y]
            left = x + len(seg) - len(seg.lstrip())
            right = x + len(seg.rstrip())
            units.append(dict(start=a, end=b, left=left, right=right, human=True))
        return replace(Document.seed(held.source, text, units), inferred=True)

    def proposed_pairs(self) -> list[tuple[tuple[int, int], tuple[int, int]]]:
        """Show only intact, ordered pairs. Equal counts alone do not establish a link."""
        doc = self.ownership
        if not doc.inferred or doc.uncertain or self.payload.get("alignments"):
            return []
        src, tgt = _paired(doc.source, doc.target)
        if len(src) < 2 or len(src) != len(tgt):
            return []
        source = [_core(doc.source, *span) for span in src]
        target = [_core(doc.target, *span) for span in tgt]
        return list(zip(source, target)) if translations_of(doc, source) == target else []

    def pair_selection(self, source: tuple[int, int], target: tuple[int, int]) -> Document | None:
        """A person's choice of whole, unlinked passages. Never steal a live link."""
        doc = self.ownership
        if self.payload["alignments"] is not None or doc.uncertain:
            return None
        a, b = _core(doc.source, *source)
        x, y = _core(doc.target, *target)
        for text, parts, other, start, end in (
            (doc.source, doc.src, doc.tgt, a, b), (doc.target, doc.tgt, doc.src, x, y),
        ):
            if start >= end or not _alone(text, start, end):
                return None
            selected = _cut(_cut(parts, start)[1], end - start)[0]
            if not _keys(selected).isdisjoint(_keys(other)):
                return None
        return realign(doc, [{"source": {"start": a, "end": b}, "target": {"start": x, "end": y}}])

    def confirm_order(self, shown: Document) -> bool:
        if shown is not self.ownership or not self.proposed_pairs():
            return False
        self.answer(replace(shown, inferred=False))
        return True

    def automatic(self) -> Document:
        """Ownership once the person drops a hand alignment for paragraph
        pairing: those pairs, each keeping where its words came from. The held
        one unless the paragraphs match one to one: pairing a prefix of them
        could leave translated text to be translated again."""
        held = self.ownership
        src, tgt = _paired(held.source, held.target)
        if not src or len(src) != len(tgt):
            return held
        source = [_core(held.source, a, b) for a, b in src]
        target = [_core(held.target, x, y) for x, y in tgt]
        if not held.uncertain:
            free = release_alignments(held, self.payload.get("alignments"))
            spans = translations_of(free, source)
            if any(span is None or (span and span != expected) for span, expected in zip(spans, target)):
                return held
        rows = [dict(source=dict(start=a, end=b), target=dict(start=x, end=y))
                for (a, b), (x, y) in zip(source, target)]
        result = realign(held, rows, automatic=True)
        if result is held:
            return held
        protecting = self.protecting()
        result = replace(result, inferred=True)
        return same_protection(held, result, protecting) if needs_protection(held, protecting) else result

    def _follow_edit(
        self, before: Mapping[str, Any], after: Mapping[str, Any], edits: list[tuple[Any, ...]] | None,
        *, preserve_origin: bool = False, hand: bool = False,
    ) -> None:
        held = self.ownership
        if (held.source, held.target) != (before["source"], before["target"]):
            held = ownership_of(before)
        prev = held
        for side in ("source", "target"):
            if before[side] != after[side]:
                held = _edited(held, side, after[side], edits, hand=hand)
        if preserve_origin and before["source"] == after["source"] and before["target"] != after["target"]:
            held = same_protection(prev, held, self.protecting())
        self.ownership = held

    # -- snapshots & normalization ------------------------------------------

    def decisions(self) -> list[dict[str, Any]]:
        return self.payload.get("semantic_decisions", [])

    def decision_index(self) -> sessions.DecisionIndex:
        decisions = self.decisions()
        if self.decision_cache is None or self.decision_cache.decisions is not decisions:
            self.decision_cache = sessions.DecisionIndex(decisions)
        return self.decision_cache

    def draft_snapshot(self) -> dict[str, Any]:
        return draft_of(self.payload)

    def restore_draft(self, value: dict[str, Any]) -> None:
        restore_draft_into(self.payload, value)

    def put_parts(self, parts: sr.Parts) -> None:
        """Hold ``parts`` in the payload, in place; not an undo step of its own."""
        value = sr.with_parts(self.payload, parts)
        for key in PART_KEYS:
            if key in value:
                self.payload[key] = value[key]
            else:
                self.payload.pop(key, None)

    def records(self, term_basis: dict[str, Any] | None) -> list[dict[str, Any]] | None:
        """Normalize and return long-mode segment records, or None in document mode."""
        payload = self.payload
        long = self._alignment.long_now(payload)
        if not long and not payload.get("segments"):
            return None
        pairs = self._alignment.current_pairs(payload) if long else []

        def now() -> tuple[Any, ...]:
            return (
                payload["source"],
                payload["target"],
                payload["alignments"],
                term_basis,
                pairs,
                *(payload.get(key) for key in PART_KEYS),
            )

        seen = self.records_seen
        if seen is None or seen[-1] != payload["direction"] or any(a is not b for a, b in zip(seen, now())):
            self.put_parts(
                sr.normalize(
                    payload,
                    pairs,
                    term_basis,
                    check_limits=False,
                    version=self._alignment.pairs_version if long else SEGMENTATION_VERSION,
                )
            )
            self.records_seen = (*now(), payload["direction"])
        return payload.get("segments") or [] if long else None

    def reset_session_tracking(self) -> None:
        self.records_seen = None
        self.session_choices = []
        self.trusted_snapshots = []

    # -- text edits & undo/redo transactions --------------------------------

    def _record_step(self, before: dict[str, Any], view_state: dict[str, Any] | None) -> int:
        return self.history.record(
            HistoryEntry(
                before,
                self._session.snapshot(),
                self._editor_state_provider() if view_state is None else view_state,
                tuple(self.alignment_invalidations),
                ownership=self.ownership,
            )
        )

    def answer(self, paired: Document) -> int:
        """Take ``paired``, what the person said goes with what, as a step of its own."""
        serial = self._record_step(self.draft_snapshot(), None)
        self.ownership, self._typing, self._composition = paired, None, None
        self.document_revision += 1
        return serial

    def _cached_memory_entries(self) -> list[_MemoryEntry]:
        doc, alignments = self.ownership, self.payload.get("alignments") or None
        if self._memory is None or self._memory[0] is not doc or self._memory[1] != alignments:
            entries = _memory_entries(doc, alignments)
            self._ordered_source = _ordered_spans(entries, "src_spans")
            self._ordered_target = _ordered_spans(entries, "tgt_spans")
            self._memory = doc, alignments, [e.pair for e in entries], entries, {e.pair: e for e in entries}
        return self._memory[3]

    def memory_pairs(self) -> list[SegmentPair]:
        """Each source paragraph (or line), or explicit alignment, with the text
        that translates it. ``ready`` only where the pair is exact."""
        self._cached_memory_entries()
        return self._memory[2]

    def remember_rendering(self, edits=None) -> None:
        """Keep only departures from the owner's initial wording. A program
        write uses pre-edit coordinates, so compare in final target space."""
        ends, starts, shift = [], [], 0
        if edits is not None:
            for side, a, b, n, *_ in sorted(edits):
                if side == "target":
                    starts.append(a + shift)
                    ends.append(a + shift + n)
                    shift += n - (b - a)
            if not starts:
                return
        for entry in self._cached_memory_entries():
            owner, span = entry.owner, entry.pair.target
            if owner is None:
                continue
            if starts:
                i = bisect_left(ends, span.core_start)
                if i == len(starts) or starts[i] > span.core_end:
                    continue
            text = self.ownership.target[span.core_start:span.core_end]
            if text != owner.target:
                self._corrections[owner] = text
            else:
                self._corrections.pop(owner, None)

    def confirmed_rendering(self, pair: SegmentPair) -> str | None:
        """Compare only the exact owner confirmed by the user, never a row number."""
        self._cached_memory_entries()
        entry = self._memory[4].get(pair)
        if entry is None or (owner := entry.owner) is None:
            return None
        source, target = pair.source, pair.target
        if self.ownership.source[source.core_start:source.core_end] != owner.source:
            return None
        before = self._corrections.get(owner, owner.target)
        self._corrections[owner] = self.ownership.target[target.core_start:target.core_end]
        return before

    def replaceable_target(self, pair: SegmentPair) -> tuple[int, int] | tuple[()] | None:
        """Exact target range replaceable for ``pair``; ``()`` if untranslated, else ``None``."""
        self._cached_memory_entries()
        entry = self._memory[4].get(pair)
        if entry is None or not entry.replaceable:
            return None
        return entry.tgt_spans[0] if entry.tgt_spans else ()

    def active_memory_context(self, side: str, offset: int) -> tuple[SegmentPair, str | None, str | None] | None:
        """The memory pair at ``(side, offset)`` and the source before and after it.

        Only the paragraphs around the caret are paired where they settle it."""
        doc, alignments = self.ownership, self.payload.get("alignments") or None
        source, text = doc.source, doc.source if side == "source" else doc.target
        entries: list[_MemoryEntry] = []
        at: int | None = None
        fresh = self._memory is not None and self._memory[0] is doc and self._memory[1] == alignments
        near = None
        if not (fresh or alignments):
            near = (offset, offset) if side == "source" else _source_near(doc, offset)
        if near:
            spans = ow_paragraphs(source)
            lo = max(0, bisect_right(spans, (near[0], len(source))) - 4)
            hi = bisect_right(spans, (near[1], len(source))) + 3
            entries = _entries_of(doc, spans[lo:hi], lo)
            at, on_end = _locate(entries, side, offset)
            if at is not None:
                # Reject if the window edge cut this group or a neighbour, an
                # outside group could start right at ``offset``, or an
                # untranslated group cannot settle its insertion point locally.
                if (
                    (on_end and offset < len(text) and not text[offset].isspace())
                    or (lo and at < 1)
                    or (hi < len(spans) and at + 1 >= len(entries))
                    or any(e.cut for e in entries[max(0, at - 1):at + 2])
                ):
                    at = None
                elif lo and not entries[at].tgt_spans:
                    settled = False
                    for k in range(at - 1, -1, -1):
                        if entries[k].cut:
                            break
                        if entries[k].tgt_spans:
                            settled = True
                            break
                    if not settled:
                        at = None
        if at is None:
            entries = self._cached_memory_entries()
            if not entries:
                return None
            # At a shared boundary prefer the next span. In whitespace use
            # the preceding one, or the first before any text, as below.
            ordered = self._ordered_source if side == "source" else self._ordered_target
            if ordered:
                at = max(0, bisect_right(entries, offset, key=lambda e: getattr(e.pair, side).start) - 1)
            else:
                at, _ = _locate(entries, side, offset)
        if at is None:
            attr = "src_spans" if side == "source" else "tgt_spans"
            before = [(e, i) for i, entry in enumerate(entries) for s, e in getattr(entry, attr) if s < e <= offset]
            if before:
                at = max(before)[1]
            else:
                after = [(s, i) for i, entry in enumerate(entries) for s, e in getattr(entry, attr) if s < e]
                at = min(after)[1] if after else 0
        pair = entries[at].pair
        if pair.status == STATUS_UNPAIRED_TARGET:
            return pair, None, None
        prev_s = (
            source[entries[at - 1].pair.source.core_start:entries[at - 1].pair.source.core_end] or None
            if at > 0 and entries[at - 1].pair.status != STATUS_UNPAIRED_TARGET else None
        )
        next_s = (
            source[entries[at + 1].pair.source.core_start:entries[at + 1].pair.source.core_end] or None
            if at + 1 < len(entries) and entries[at + 1].pair.status != STATUS_UNPAIRED_TARGET else None
        )
        return pair, prev_s, next_s

    def confirm(
        self,
        rows: Sequence[tuple[int, int, str]],
        direction: str,
        *,
        view_state: dict[str, Any] | None = None,
    ) -> bool:
        """Record confirmed paragraph protection as one undoable step."""
        updated = confirm_protection(self.ownership, self.protecting(), rows, direction)
        if updated is self.ownership:
            return False
        self._record_step(self.draft_snapshot(), view_state)
        self.ownership, self._typing, self._composition = updated, None, None
        return True

    def _apply_text_edits(
        self,
        before: dict[str, Any],
        after: dict[str, Any],
        edits: list[tuple[Any, ...]] | None,
        exempt: sessions.LiveIssue | None,
    ) -> None:
        if edits is None:
            edits = [
                (side, 0, len(before[side]), len(after[side]))
                for side in ("source", "target")
                if before[side] != after[side]
            ]
        parts = sr.parts_of(self.payload) if "segments" in self.payload else None
        for side, start, old_end, new_length in edits:
            self._session.apply_edit(side, start, old_end, new_length, exempt=exempt)
            if parts is not None:
                parts = sr.apply_edit(parts, before[side], side, start, old_end, new_length)
        if parts is not None:
            self.put_parts(parts)

    def _commit_edit(
        self,
        before: dict[str, Any],
        merged: dict[str, Any],
        edits: list[tuple[Any, ...]] | None,
        exempt: sessions.LiveIssue | None,
        remap: AlignmentRemap | None,
        reset: bool,
        base_invalidations: list[dict[str, Any]],
        *,
        preserve_origin: bool = False,
        hand: bool = False,
        landing: Document | None = None,
    ) -> EditOutcome:
        self.restore_draft(merged)
        self.document_revision += 1
        cleared = False
        if before["direction"] != merged["direction"]:
            cleared = bool(self._on_direction_changed())
        elif edits is not None or before["source"] != merged["source"] or before["target"] != merged["target"]:
            self._apply_text_edits(before, merged, edits, exempt)
        if landing is None:
            self._follow_edit(before, merged, edits, preserve_origin=preserve_origin, hand=hand)
        else:
            self.ownership = landing
        if reset:
            self.alignment_invalidations = []
        else:
            self.alignment_invalidations = append_invalidations(
                base_invalidations,
                remap.invalidated if remap is not None else (),
            )
        kept = len(merged["alignments"] or ())
        if remap is None:
            return EditOutcome(True, cleared, any(before[key] != merged[key] for key in REVIEW_KEYS), kept=kept)
        return EditOutcome(
            True,
            cleared,
            any(before[key] != merged[key] for key in REVIEW_KEYS),
            alignment_notice=remap.notice(before["alignments"]),
            invalidated=len(remap.invalidated),
            emptied_targets=len(remap.emptied_targets),
            kept=kept,
        )

    def apply_edit(
        self,
        value: dict[str, Any],
        *,
        view_state: dict[str, Any] | None = None,
        edits: list[tuple[Any, ...]] | None = None,
        exempt: sessions.LiveIssue | None = None,
        remap: AlignmentRemap | None = None,
        alignment_reset: bool = False,
        preserve_origin: bool = False,
        landing: Document | None = None,
        join: int | None = None,
    ) -> EditOutcome:
        before = self.draft_snapshot()
        merged = merge_draft(before, value)
        if landing is not None and (landing.source, landing.target) != (merged["source"], merged["target"]):
            return EditOutcome()
        same_text = merged == before
        if same_text and (landing is None or landing is self.ownership):
            return EditOutcome()
        self._typing = None
        self._composition = None
        # Consecutive checked segments form one undo step until a person edits.
        if join is None or join != self.history.top_serial():
            self._record_step(before, view_state)
        if same_text and landing is not None:
            self.ownership = landing
            self.document_revision += 1
            return EditOutcome(committed=True)
        return self._commit_edit(
            before,
            merged,
            edits,
            exempt,
            remap,
            alignment_reset or before["direction"] != merged["direction"],
            self.alignment_invalidations,
            preserve_origin=preserve_origin, landing=landing,
        )

    def edit_text(
        self,
        side: str,
        text: str,
        *,
        edit: tuple[int, int, int] | None = None,
        composing: bool = False,
        landing: Document | None = None,
        hand: bool = False,
        view_state: dict[str, Any] | None = None,
        exempt: sessions.LiveIssue | None = None,
    ) -> EditOutcome:
        if side not in ("source", "target"):
            return EditOutcome()
        if self._composition is not None and self._composition[0] != side:
            self._composition = None
        open_ = self._composition
        current = self.payload[side]
        if open_ is not None and not composing and text == current:
            self._composition = None
            self._typing = None
            return EditOutcome()
        if open_ is None and text == current:
            return EditOutcome()
        held = self.ownership
        before = self.draft_snapshot()
        base = open_[1] if open_ is not None else before
        base_invalidations = open_[2] if open_ is not None else self.alignment_invalidations
        next_source = text if side == "source" else before["source"]
        next_target = text if side == "target" else before["target"]
        splice = narrow_splice(current, text, *edit) if edit is not None else None
        if splice is None:
            splice = compute_minimal_splice(current, text) or (0, 0, 0)
        start, old_end, new_length = splice
        if open_ is not None:
            remap = remap_for_free_edit(
                base["alignments"], side, base["source"], base["target"], next_source, next_target
            )
        else:
            remap = remap_splice(base["alignments"], side, next_source, next_target, *splice)
        value = dict(before)
        value[side] = text
        value["alignments"] = remap.alignments
        delta = max(old_end - start, new_length)
        line_break = "\n" in current[start:old_end] or "\n" in text[start:start + new_length]
        now = self.clock()
        typing = self._typing
        can_join = (
            open_ is None
            and not composing
            and not remap.touched
            and not line_break
            and typing is not None
            and typing[0] == side
            and now - typing[1] <= TYPING_COALESCE_MS
            and delta <= 1
            and self.history.top_serial() == typing[2]
        )
        if open_ is None and not can_join:
            serial = self._record_step(before, view_state)
        else:
            serial = typing[2] if typing is not None else 0
            self.history.drop_redo()
        self._typing = (
            (side, now, serial)
            if not composing and open_ is None and not remap.touched and not line_break and delta <= 1
            else None
        )
        if open_ is not None or composing:
            # A whole composition is one replacement of its net change.
            _, origin, _, owned, span = open_ if open_ is not None else (side, before, None, held, None)
            span = _compose(span, *(edit if edit is not None else (start, old_end, new_length)))
            first, base_end, length = span
            added = text[first:first + length]
            landing = (owned if origin[side][first:base_end] == added
                            else edit_ownership(owned, side, first, base_end, added, hand=True))
            self._composition = (side, origin, list(base_invalidations), owned, span) if composing else None
        edits = [(side, *edit)] if edit is not None else [(side, start, old_end, new_length)]
        merged = merge_draft(before, value)
        return self._commit_edit(before, merged, edits, exempt, remap, False, base_invalidations, hand=hand, landing=landing)

    def end_composition(self) -> None:
        """The input method closed; what comes next is a new step."""
        if self._composition is not None:
            self._composition = None
            self._typing = None

    def set_direction(self, direction: str, *, view_state: dict[str, Any] | None = None) -> EditOutcome:
        value = self.draft_snapshot()
        value["direction"] = direction
        if value["alignments"] is not None:
            value["alignments"] = []
        return self.apply_edit(value, view_state=view_state)

    def note_edit(self, edit: tuple[Any, ...]) -> None:
        self._session.apply_edit(*edit)

    def apply_parts_edit(self, parts: sr.Parts, *, view_state: dict[str, Any] | None = None) -> CommandOutcome:
        return CommandOutcome(True, edit=self.apply_edit(sr.with_parts(self.draft_snapshot(), parts), view_state=view_state))

    def can_undo(self) -> bool:
        return self.history.can_undo()

    def can_redo(self) -> bool:
        return self.history.can_redo()

    def clear_history(self) -> None:
        self.history.clear()
        self.alignment_invalidations = []
        self._typing = None
        self._composition = None

    def restore_invalidations(self, items: Sequence[Mapping[str, Any]]) -> None:
        self.alignment_invalidations = [
            copy.deepcopy(dict(item)) for item in items if valid_invalidation(item)
        ][-64:]

    def step_history(self, *, undo: bool, view_state: dict[str, Any] | None = None) -> HistoryOutcome | None:
        before = self.draft_snapshot()
        entry = self.history.step(
            undo=undo,
            current=HistoryEntry(
                before,
                self._session.snapshot(),
                self._editor_state_provider() if view_state is None else view_state,
                tuple(self.alignment_invalidations),
                ownership=self.ownership,
            ),
        )
        if entry is None:
            return None
        self._typing = None
        self._composition = None
        later = sr.parts_of(self.payload)
        self.restore_draft(entry.value)
        self.document_revision += 1
        self.ownership = entry.ownership or ownership_of(entry.value)
        self.alignment_invalidations = [copy.deepcopy(item) for item in entry.invalidations]
        if "segments" in self.payload:
            # Only write the parts back when a result made after the snapshot
            # is carried into them. Writing them unconditionally would let
            # ``with_parts`` drop the three keys of a segmented-but-empty
            # draft, and the undo would look like an edit (a dirty document
            # against the baseline it was opened with).
            restored = sr.parts_of(self.payload)
            carried = sr.carry_results(restored, later)
            if carried != restored:
                self.put_parts(carried)
        self._session.restore(entry.session)
        cleared = False
        if before["direction"] != entry.value["direction"]:
            cleared = bool(self._on_direction_changed())
        return HistoryOutcome(
            entry,
            EditOutcome(True, cleared, any(before[key] != entry.value[key] for key in REVIEW_KEYS)),
        )

    # -- term choices & document choices ------------------------------------

    def reconfirmable(self, index: int, choice: dict[str, Any], term_basis: dict[str, Any] | None) -> bool:
        return sr.choice_reconfirmable(self.payload["segments"][index], choice, term_basis)

    def choose_term(
        self,
        index: int,
        start: int,
        end: int,
        choice: str,
        candidate_id: str | None = None,
    ) -> CommandOutcome:
        try:
            parts = sr.choose(self.payload, index, start, end, choice, candidate_id)
        except (ValueError, WorkfileError):
            return CommandOutcome(reason=REASON_FAILED)
        return self.apply_parts_edit(parts)

    def unchoose_term(self, index: int, start: int, end: int) -> CommandOutcome:
        return self.apply_parts_edit(sr.unchoose(self.payload, index, start, end))

    def restore_choice(self, position: int, index: int) -> CommandOutcome:
        try:
            parts = sr.restore(self.payload, position, index)
        except (ValueError, WorkfileError):
            return CommandOutcome(reason=REASON_FAILED)
        return self.apply_parts_edit(parts)

    def confirm_choice(
        self,
        index: int,
        choice: dict[str, Any],
        term_basis: dict[str, Any] | None,
    ) -> CommandOutcome:
        if not self.reconfirmable(index, choice, term_basis):
            return CommandOutcome(reason=REASON_NOT_APPLICABLE)
        span = choice["source_span"]
        candidate = choice["candidate"]["candidate_id"] if choice["choice"] == sr.OFFICIAL_PAIR else None
        return self.choose_term(index, span["start"], span["end"], choice["choice"], candidate)

    def set_finished(self, index: int, finished: bool) -> CommandOutcome:
        try:
            parts = sr.set_finished(sr.parts_of(self.payload), index, finished)
        except ValueError:
            return CommandOutcome(reason=REASON_NOT_APPLICABLE)
        return self.apply_parts_edit(parts)

    def remove_history_choice(self, position: int) -> CommandOutcome:
        parts = sr.parts_of(self.payload)
        history = [entry for number, entry in enumerate(parts.history) if number != position]
        return self.apply_parts_edit(parts._replace(history=history))

    def latest_trusted(self) -> dict[str, Any] | None:
        history = self.payload["history"]
        latest = history[-1] if history else None
        if (
            latest is None
            or latest not in self.trusted_snapshots
            or latest["source"] != self.payload["source"]
            or latest["direction"] != self.payload["direction"]
        ):
            return None
        return latest

    def document_choice_at(self, finding: Mapping[str, Any]) -> dict[str, Any] | None:
        span = finding["source_span"]
        for choice in self.payload["choices"]:
            recovered = recover_span(choice["source"], choice["source_span"], self.payload["source"])
            if recovered is not None and sr.mention_id(recovered) == sr.mention_id(span):
                return choice
        return None

    def is_session_choice(self, choice: Mapping[str, Any] | None) -> bool:
        return choice is not None and choice in self.session_choices

    def choose_document(
        self,
        finding: Mapping[str, Any],
        candidate: Mapping[str, Any] | None,
        *,
        view_state: dict[str, Any] | None = None,
    ) -> CommandOutcome:
        latest = self.latest_trusted()
        if latest is None or latest["report"]["truncated"]:
            return CommandOutcome(reason=REASON_NOT_APPLICABLE)
        span = recover_span(latest["source"], finding["source_span"], self.payload["source"])
        if span is None or (
            candidate is not None
            and not any(c["candidate_id"] == candidate["candidate_id"] for c in finding["candidates"])
        ):
            return CommandOutcome(reason=REASON_NOT_APPLICABLE)
        report = latest["report"]
        made = {
            "source": self.payload["source"],
            "direction": self.payload["direction"],
            "source_span": dict(span),
            "scope": mdr.scope_of(self.payload["alignments"], span),
            "choice": sr.OFFICIAL_PAIR if candidate is not None else sr.NOT_A_TERM,
            "candidate": None
            if candidate is None
            else {key: candidate[key] for key in ("candidate_id", "zh", "en", "category")},
            "basis": mdr.basis_of(report),
        }
        value = self.draft_snapshot()
        existing = self.document_choice_at({"source_span": span})
        choices = [c for c in value["choices"] if c != existing]
        if existing is None and len(choices) >= MAX_V4_CHOICES:
            return CommandOutcome(reason=REASON_FULL)
        value["choices"] = [*choices, made]
        self.session_choices = [c for c in self.session_choices if c != existing] + [copy.deepcopy(made)]
        return CommandOutcome(True, edit=self.apply_edit(value, view_state=view_state))

    def document_resolutions(self) -> tuple[list[dict[str, Any]], dict[str, str] | None]:
        latest = self.latest_trusted()
        own = [c for c in self.payload["choices"] if self.is_session_choice(c)]
        if latest is None or not own:
            return [], None
        report = latest["report"]
        reconciled = mdr.reconcile_choices(
            own,
            self.payload,
            {**latest, "trusted": True},
            imported=False,
            submits=True,
        )
        resolutions: list[dict[str, Any]] = []
        for choice, item in zip(own, reconciled, strict=True):
            if item["status"] != "applicable":
                continue
            resolution: dict[str, Any] = {"mention_id": sr.mention_id(item["span"]), "choice": choice["choice"]}
            if choice["choice"] == sr.OFFICIAL_PAIR:
                resolution["candidate_id"] = choice["candidate"]["candidate_id"]
            resolutions.append(resolution)
        if not resolutions or "matcher_revision" not in report or "revision" not in report["dictionary"]:
            return [], None
        return resolutions, {
            "source_revision": report["source_revision"],
            "rule_version": report["rule_version"],
            "dictionary_revision": report["dictionary"]["revision"],
            "matcher_revision": report["matcher_revision"],
        }

    def remove_choice(self, index: int) -> CommandOutcome:
        value = self.draft_snapshot()
        value["choices"].pop(index)
        return CommandOutcome(True, edit=self.apply_edit(value))

    def resolve_conflicting_choices_for_save(self) -> CommandOutcome:
        cleaned, dropped = sanitize_duplicate_choices(self.payload)
        if dropped <= 0:
            return CommandOutcome(reason=REASON_NOT_APPLICABLE)
        return CommandOutcome(True, edit=self.apply_edit(draft_of(cleaned)))
