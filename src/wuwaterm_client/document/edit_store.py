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
from bisect import bisect_right
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from itertools import accumulate
from typing import Any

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
    remap_for_edit,
    remap_for_free_edit,
    restore_draft_into,
    valid_invalidation,
)
from ..manuscript import (
    MAX_V4_CHOICES,
    WorkfileError,
    _paragraph_cuts,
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
    Region,
    SegmentPair,
    _core,
    pair_segments_with_gaps,
)
from .alignment_state import AlignmentState
from .ownership import (
    _BLANK,
    MANUAL,
    Document,
    _paired,
    _paragraphs as ow_paragraphs,
    plan,
    realign,
    replace_pair,
    translations_of,
    unpaired,
    untranslated_spans,
)
from .ownership import edit as edit_ownership
from .protection import carried_protection, confirm_protection, needs_protection, open_protection, same_protection


_MEMORY_DIRECT_SCALAR_LIMIT = 30_000


def _memory_pairs(doc: Document, alignments: Sequence[Mapping[str, Any]] | None) -> list[SegmentPair]:
    """Each source paragraph (or line in single-newline text), or explicit alignment,
    paired with the exact target text owned by it."""
    source, target = doc.source, doc.target
    if unpaired(doc):
        cut = pair_segments_with_gaps(source, target, alignments=alignments)[0]
        return [replace(p, status=STATUS_NEEDS_MANUAL_SPLIT) for p in cut]
    spans = (
        [(e["source"]["start"], e["source"]["end"]) for e in alignments if e.get("source")]
        if alignments
        else ow_paragraphs(source)
    )
    units = [_core(source, a, b) for a, b in spans]
    held = translations_of(doc, units)
    if None in held:  # paragraphs whose translation is one: together
        joined: list[tuple[int, int]] = []
        for i, unit in enumerate(units):
            if i and held[i] is None and held[i - 1] is None:
                joined[-1] = (joined[-1][0], unit[1])
            else:
                joined.append(unit)
        units, held = joined, translations_of(doc, joined)
    out: list[SegmentPair] = []
    last = 0

    def extra(at: int, end: int) -> None:  # translation of nothing here
        x, y = _core(target, last, end)
        if target[x:y].strip():
            out.append(SegmentPair(len(out), STATUS_UNPAIRED_TARGET, False, Region(at, at, at, at), Region(x, y, x, y)))

    for (a, b), found in zip(units, held):
        if found:
            extra(a, found[0])
        x, y = found or (last, last)
        status = STATUS_READY if found else STATUS_NEEDS_MANUAL_SPLIT if found is None else STATUS_UNTRANSLATED
        out.append(SegmentPair(len(out), status, False, Region(a, b, a, b), Region(x, y, x, y)))
        last = y
    extra(len(source), len(target))
    return out


def _line_bounds(text: str, pos: int) -> tuple[int, int]:
    """``[start, end)`` of the single line containing ``pos`` (without line breaks)."""
    pos = max(0, min(pos, len(text)))
    lo = max(text.rfind("\n", 0, pos), text.rfind("\r", 0, pos)) + 1
    n = text.find("\n", pos)
    r = text.find("\r", pos)
    hi = min(i for i in (n, r, len(text)) if i >= 0)
    return lo, hi


def _local_unit_at(text: str, offset: int, has_blank: bool) -> tuple[int, int] | None:
    """The non-blank paragraph (when ``has_blank``) or single line containing ``offset``
    (or nearest non-blank neighbor if ``offset`` stands in blank space), in O(1)."""
    length = len(text)
    if not length:
        return None
    pos = max(0, min(offset, length))
    if has_blank:
        cuts = _paragraph_cuts(text)
        idx = bisect_right(cuts, pos)
        # If offset landed in trailing whitespace after the last paragraph, step back.
        for candidate in (idx, idx - 1, idx + 1):
            if 0 <= candidate <= len(cuts):
                start = cuts[candidate - 1] if candidate > 0 else 0
                end = cuts[candidate] if candidate < len(cuts) else length
                cs, ce = _core(text, start, end)
                if cs < ce:
                    return cs, ce
        return None
    lo, hi = _line_bounds(text, pos)
    cs, ce = _core(text, lo, hi)
    if cs < ce:
        return cs, ce
    # Step backward then forward for nearest non-blank line.
    scan = lo - 1
    while scan >= 0:
        a, b = _line_bounds(text, scan)
        cs, ce = _core(text, a, b)
        if cs < ce:
            return cs, ce
        scan = a - 1
    scan = hi + 1
    while scan < length:
        a, b = _line_bounds(text, scan)
        cs, ce = _core(text, a, b)
        if cs < ce:
            return cs, ce
        scan = b + 1
    return None


def _neighbor_unit(text: str, edge: int, step: int, has_blank: bool) -> tuple[int, int] | None:
    """Immediately preceding (``step=-1``) or following (``step=+1``) non-blank unit."""
    length = len(text)
    if has_blank:
        cuts = _paragraph_cuts(text)
        idx = bisect_right(cuts, edge) + step
        if step < 0 and edge > 0 and idx == bisect_right(cuts, edge - 1):
            idx -= 1
        while 0 <= idx <= len(cuts):
            start = cuts[idx - 1] if idx > 0 else 0
            end = cuts[idx] if idx < len(cuts) else length
            cs, ce = _core(text, start, end)
            if cs < ce and (ce <= edge if step < 0 else cs >= edge):
                return cs, ce
            idx += step
        return None
    if step < 0:
        scan = _line_bounds(text, edge)[0] - 1
        while scan >= 0:
            a, b = _line_bounds(text, scan)
            cs, ce = _core(text, a, b)
            if cs < ce:
                return cs, ce
            scan = a - 1
        return None
    scan = _line_bounds(text, edge)[1] + 1
    while scan < length:
        a, b = _line_bounds(text, scan)
        cs, ce = _core(text, a, b)
        if cs < ce:
            return cs, ce
        scan = b + 1
    return None


def _owners_at_target(doc: Document, offset: int) -> tuple | None:
    """Owners of the non-blank target piece at (or adjacent to) ``offset``."""
    pos = max(0, min(offset, len(doc.target)))
    at = 0
    best: tuple | None = None
    for run in doc.tgt.runs:
        end = at + run.size
        if end < pos:
            if run.keys:
                for p in reversed(run.items):
                    if p.text.strip():
                        best = p.owners
                        break
            at = end
            continue
        p_pos = at
        for p in run.items:
            p_end = p_pos + len(p.text)
            if p_pos <= pos <= p_end and p.text.strip():
                return p.owners
            if p_pos < pos and p.text.strip():
                best = p.owners
            elif p_pos >= pos and p.text.strip():
                return best if best is not None else p.owners
            p_pos = p_end
        at = end
    return best


def _source_span_for_owners(doc: Document, owners: tuple) -> tuple[int, int] | None:
    """Min..max source offsets holding any owner in ``owners``."""
    wanted = frozenset(owners)
    lo: int | None = None
    hi = 0
    at = 0
    for run in doc.src.runs:
        end = at + run.size
        if not run.keys.isdisjoint(wanted):
            p_pos = at
            for p in run.items:
                p_end = p_pos + len(p.text)
                if p.owners and not wanted.isdisjoint(p.owners) and p.text.strip():
                    if lo is None:
                        lo = p_pos
                    hi = p_end
                p_pos = p_end
        at = end
    return None if lo is None else (lo, hi)


def _pair_at_offset(pairs: Sequence[SegmentPair], side: str, offset: int) -> int:
    """Index of the pair containing ``offset`` on ``side``, or nearest neighbor."""
    pos = max(0, offset)
    for i, pair in enumerate(pairs):
        region = getattr(pair, side)
        if region.start <= pos <= region.end:
            return i
    for i, pair in enumerate(pairs):
        if getattr(pair, side).end >= pos:
            return i
    return len(pairs) - 1


def _approved_translation(value: Mapping[str, Any]) -> list[tuple[int, int]]:
    """Translation ranges the file marks as a person's: protected paragraphs,
    and segments marked finished whose text is still what was checked."""
    ranges = protected_paragraph_ranges(value.get("paragraph_protection"), value["target"])
    records = value.get("segments") or ()
    for index in (value.get("progress") or {}).get("completed", ()):
        if index < len(records) and sr.content_current(records[index], value):
            ranges.append((records[index]["target_start"], records[index]["target_end"]))
    return ranges


def ownership_of(value: Mapping[str, Any]) -> Document:
    """Which source each translated character belongs to, for a draft with no
    session history: the alignment field when it fits, else paragraph inference."""
    confirmed = _approved_translation(value)
    try:
        doc = Document.reopen(value["source"], value["target"], value.get("alignments"), confirmed)
    except ValueError:
        doc = Document.reopen(value["source"], value["target"], None, confirmed)
    entries = restore_paragraph_protection(value.get("paragraph_protection"), value["target"])
    return open_protection(doc, entries)


def _waiting(document: Document) -> set[int]:
    """The source characters that have no translation."""
    return {i for a, b in untranslated_spans(document) for i in range(a, b) if not document.source[i].isspace()}


def _paragraph_pairs(paired: Document) -> list[tuple[int, int, int, int]] | None:
    """(source, target) spans of a document just paired by paragraphs."""
    rows = [(row["start"], row["end"]) for row in plan(paired).done]
    spans = translations_of(paired, rows)
    if not all(spans):
        return None
    return [(a, b, *span) for (a, b), span in zip(rows, spans)]


def _text_steps(
    side: str, before: str, after: str, edits: list[tuple[Any, ...]] | None,
) -> list[tuple[str, str, dict[str, int]]] | None:
    """Each edit of one side with the text before and after it, in applied order.

    The edits are non-overlapping and in the order the editor applied them, so
    each one's offsets are in the text the previous ones left. The inserted text
    is read from the final text, shifted by the edits still to come (the ones
    earlier in the document). ``None`` when there is no edit list, or when it
    does not reproduce the final text exactly; the caller then falls back to one
    minimal splice.
    """
    spans = [(item[1], item[2], item[3]) for item in edits or () if item[0] == side]
    if not spans:
        return None
    remaining = sum(new - (old_end - start) for start, old_end, new in spans)
    steps: list[tuple[str, str, dict[str, int]]] = []
    current = before
    for start, old_end, new_length in spans:
        remaining -= new_length - (old_end - start)
        inserted = after[start + remaining:start + remaining + new_length]
        following = current[:start] + inserted + current[old_end:]
        steps.append((current, following, {"start": start, "old_end": old_end, "new_end": start + new_length}))
        current = following
    return steps if current == after else None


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


def _splices(
    side: str, before: str, after: str, splice: Mapping[str, int] | None,
) -> list[tuple[Any, ...]]:
    """One step of one side as ownership edits, last first; ``splice`` is None
    when the whole side was written. Source written over a line break, or
    bringing one, is compared line by line over the lines it touches: a shared
    "。" must not pass a new sentence off as the old one, nor an untouched line
    count as rewritten, and new sentences pasted across two lines are not
    passed over in silence. Translation written over a line break is compared
    the same way, so the paragraphs that stayed can still be translated one at a
    time. A replacement inside one line stays as typed."""
    if splice is None:
        if side == "source":
            return _line_splices(before, after)
        start, end, length = compute_minimal_splice(before, after)
        splice = dict(start=start, old_end=end, new_end=start + length)
    start, end, new_end = splice["start"], splice["old_end"], splice["new_end"]
    removed, inserted = before[start:end], after[start:new_end]
    # A break typed into a line of the translation replaces no line of it.
    spanned = removed + inserted if side == "source" else removed
    if not (removed and inserted and _BREAK.search(spanned)):
        return [(start, end, inserted)]
    first = max(before.rfind("\n", 0, start), before.rfind("\r", 0, start)) + 1
    found = _BREAK.search(before, end)
    last = found.start() if found else len(before)
    lines = before[first:start] + inserted + before[end:last]
    return [(first + a, first + b, *rest)
            for a, b, *rest in _line_splices(before[first:last], lines, translation=side == "target")]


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
        self.join_translation: int | None = None
        # The ownership a program write brings with it, taken by the next commit.
        self.landing: Document | None = None
        self._session = session
        self._editor_state_provider = editor_state_provider
        self._on_direction_changed = on_direction_changed
        self.clock: Callable[[], float] = clock or (lambda: time.monotonic() * 1000.0)

        self._payload: dict[str, Any] = empty_workfile()
        self._memory: tuple[Document, Any, list[SegmentPair]] | None = None
        self.protecting: Callable[[], bool] = lambda: False
        self._preloaded: tuple[Document, bool] | None = None
        self.ownership: Document = ownership_of(self._payload)
        self._foreign = False
        # The pairing was inferred from paragraphs and no press has said so yet.
        self.inferred = False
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
        self._payload = value
        preloaded, self._preloaded = self._preloaded, None
        if preloaded is not None and (preloaded[0].source, preloaded[0].target) == (value["source"], value["target"]):
            self.ownership, self.inferred, self._foreign = preloaded[0], preloaded[1], False
            return
        held = self.ownership
        if self._foreign or (held.source, held.target) != (value["source"], value["target"]):
            self.ownership, self._foreign = ownership_of(value), False
            self.inferred = value["alignments"] is None and not value["target"].isspace() and bool(value["target"])

    def preload_ownership(self, document: Document, inferred: bool) -> None:
        """Supply decoded ownership for the next payload install, skipping ``ownership_of``."""
        self._preloaded = (document, inferred)

    def forget_ownership(self) -> None:
        """The next payload is another document, even if its texts look the same."""
        self._foreign, self._preloaded = True, None

    def adoption(
        self, raw_target: str, current: str, edits: Sequence[tuple[Any, ...]],
        fills: Sequence[tuple[int, int, str, int, int]],
    ) -> Document:
        """Ownership once translations a person chose from memory are written.

        ``fills`` are ``(start, end, text, source_start, source_end)`` over
        ``raw_target`` and ``edits`` the writes made for them, last first;
        ``current`` is the text they produce.
        """
        landing = self.ownership
        if landing.target != raw_target:
            landing = Document.reopen(landing.source, raw_target)
        ordered = sorted(fills, key=lambda item: (item[0], item[1], item[3], item[4]))
        pieces, shift = [], 0
        for fill, (_, start, end, length) in zip(ordered, reversed(list(edits))):
            pieces.append((fill[3], fill[4], start, end, current[start + shift:start + shift + length]))
            shift += length - (end - start)
        for a, b, start, end, inserted in reversed(pieces):
            landing = replace_pair(landing, a, b, start, end, inserted, human=True)
        return landing

    def imported(self, text: str) -> Document:
        """Ownership for a whole translation read from a file: paired by
        paragraphs as on reopening."""
        opened = open_protection(Document.reopen(self.ownership.source, text), [])
        return carried_protection(self.ownership, opened, self.protecting(), False)

    def pasted(self, text: str) -> Document | None:
        """Ownership for a whole translation the person pasted: paired by
        paragraphs as on reopening, and theirs. None when it does not pair
        that way: then it is an ordinary edit."""
        held = self.ownership
        src, tgt = _paired(held.source, text)
        if not src or len(src) != len(tgt):
            return None
        units = []
        for (a, b), (x, y) in zip(src, tgt):
            seg = text[x:y]
            left = x + len(seg) - len(seg.lstrip())
            right = x + len(seg.rstrip())
            units.append(dict(start=a, end=b, left=left, right=right, human=True))
        return carried_protection(held, Document.seed(held.source, text, units), self.protecting(), MANUAL)

    def automatic(self) -> Document:
        """Ownership once the person drops a hand alignment for paragraph
        pairing: those pairs, each keeping where its words came from. The held
        one unless the paragraphs match one to one: pairing a prefix of them
        could leave translated text to be translated again."""
        held = self.ownership
        paired = Document.reopen(held.source, held.target)
        pairs = None if paired.uncertain else _paragraph_pairs(paired)
        if pairs is None or any(block.strip() for block in (held.source[pairs[-1][1]:] if pairs else held.source,)):
            return held
        result = realign(held, [dict(source=dict(start=a, end=b), target=dict(start=x, end=y))
                                for a, b, x, y in pairs])
        # Pairing paragraphs must not call a line translated that was waiting.
        if not held.uncertain and _waiting(held) - _waiting(result):
            return held
        protecting = self.protecting()
        return same_protection(held, result, protecting) if needs_protection(held, protecting) else result

    def _land(self, draft: Mapping[str, Any]) -> bool:
        """Take the pending ownership when it is over exactly these texts."""
        landing, self.landing = self.landing, None
        if landing is None or (landing.source, landing.target) != (draft["source"], draft["target"]):
            return False
        self.ownership = landing
        return True

    def _follow_edit(
        self, before: Mapping[str, Any], after: Mapping[str, Any], edits: list[tuple[Any, ...]] | None,
        *, preserve_origin: bool = False, hand: bool = False,
    ) -> None:
        if self._land(after):
            return
        held = self.ownership
        if (held.source, held.target) != (before["source"], before["target"]):
            held = ownership_of(before)
        prev = held
        for side in ("source", "target"):
            old, new = before[side], after[side]
            if old == new:
                continue
            held = edit_ownership(held, [
                dict(side=side, start=start, end=end, text=text, rewrite="".join(rewrite), hand=hand)
                for current, following, splice in _text_steps(side, old, new, edits) or [(old, new, None)]
                for start, end, text, *rewrite in _splices(side, current, following, splice)])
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
        return serial

    def memory_pairs(self) -> list[SegmentPair]:
        """Each source paragraph (or line), or explicit alignment, with the text
        that translates it. ``ready`` only where the pair is exact."""
        doc, alignments = self.ownership, self.payload.get("alignments") or None
        if self._memory is None or self._memory[0] is not doc or self._memory[1] != alignments:
            self._memory = doc, alignments, _memory_pairs(doc, alignments)
        return self._memory[2]

    def active_memory_context(
        self, side: str, offset: int,
    ) -> tuple[SegmentPair, str | None, str | None] | None:
        """The active memory pair at ``(side, offset)`` and its source neighbours
        ``(prev_source, next_source)``. On large unaligned manuscripts, resolves
        only the unit at the caret via ``translations_of`` instead of scanning
        every paragraph."""
        doc, alignments = self.ownership, self.payload.get("alignments") or None
        source, target = doc.source, doc.target
        if not source.strip() and not target.strip():
            return None
        cached = self._memory is not None and self._memory[0] is doc and self._memory[1] == alignments
        if cached or alignments or unpaired(doc) or len(source) <= _MEMORY_DIRECT_SCALAR_LIMIT:
            pairs = self.memory_pairs()
            if not pairs:
                return None
            idx = _pair_at_offset(pairs, side, offset)
            pair = pairs[idx]
            prev_s = source[pairs[idx - 1].source.core_start:pairs[idx - 1].source.core_end] if idx > 0 else None
            next_s = (source[pairs[idx + 1].source.core_start:pairs[idx + 1].source.core_end]
                      if idx + 1 < len(pairs) else None)
            return pair, prev_s, next_s

        has_blank = bool(_BLANK.search(source))
        if side == "source":
            unit = _local_unit_at(source, offset, has_blank)
            if unit is None:
                return None
            a, b = unit
        else:
            owners = _owners_at_target(doc, offset)
            if not owners:
                t_unit = _local_unit_at(target, offset, bool(_BLANK.search(target)))
                if t_unit is None:
                    return None
                tx, ty = t_unit
                pair = SegmentPair(0, STATUS_UNPAIRED_TARGET, False, Region(0, 0, 0, 0), Region(tx, ty, tx, ty))
                return pair, None, None
            src_span = _source_span_for_owners(doc, owners)
            if src_span is None:
                t_unit = _local_unit_at(target, offset, bool(_BLANK.search(target)))
                if t_unit is None:
                    return None
                tx, ty = t_unit
                pair = SegmentPair(0, STATUS_UNPAIRED_TARGET, False, Region(0, 0, 0, 0), Region(tx, ty, tx, ty))
                return pair, None, None
            first = _local_unit_at(source, src_span[0], has_blank)
            last = _local_unit_at(source, max(src_span[0], src_span[1] - 1), has_blank)
            if first is None or last is None:
                return None
            a, b = first[0], last[1]

        found = translations_of(doc, [(a, b)])[0]
        if found is None:
            # Join contiguous paragraphs sharing one translation, matching _memory_pairs.
            while True:
                prev_u = _neighbor_unit(source, a, -1, has_blank)
                if prev_u is None or translations_of(doc, [prev_u])[0] is not None:
                    break
                a = prev_u[0]
            while True:
                next_u = _neighbor_unit(source, b, 1, has_blank)
                if next_u is None or translations_of(doc, [next_u])[0] is not None:
                    break
                b = next_u[1]
            found = translations_of(doc, [(a, b)])[0]

        idx = bisect_right(_paragraph_cuts(source), a) if has_blank else source.count("\n", 0, a)
        if found:
            x, y = found
            status = STATUS_READY
        elif found is None:
            x, y = 0, 0
            status = STATUS_NEEDS_MANUAL_SPLIT
        else:
            x, y = 0, 0
            status = STATUS_UNTRANSLATED
        pair = SegmentPair(idx, status, False, Region(a, b, a, b), Region(x, y, x, y))
        prev_u = _neighbor_unit(source, a, -1, has_blank)
        next_u = _neighbor_unit(source, b, 1, has_blank)
        prev_s = source[prev_u[0]:prev_u[1]] if prev_u is not None else None
        next_s = source[next_u[0]:next_u[1]] if next_u is not None else None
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
    ) -> EditOutcome:
        self.restore_draft(merged)
        self.document_revision += 1
        cleared = False
        if before["direction"] != merged["direction"]:
            cleared = bool(self._on_direction_changed())
        elif edits is not None or before["source"] != merged["source"] or before["target"] != merged["target"]:
            self._apply_text_edits(before, merged, edits, exempt)
        self._follow_edit(before, merged, edits, preserve_origin=preserve_origin, hand=hand)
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
    ) -> EditOutcome:
        before = self.draft_snapshot()
        merged = merge_draft(before, value)
        if merged == before:
            self._land(before)  # the same text written again can still change who owns it
            return EditOutcome()
        self._typing = None
        self._composition = None
        # Consecutive checked segments form one undo step until a person edits.
        serial = self.join_translation
        if serial is None or serial != self.history.top_serial():
            self._record_step(before, view_state)
        return self._commit_edit(
            before,
            merged,
            edits,
            exempt,
            remap,
            alignment_reset or before["direction"] != merged["direction"],
            self.alignment_invalidations,
            preserve_origin=preserve_origin,
        )

    def edit_text(
        self,
        side: str,
        text: str,
        *,
        edit: tuple[int, int, int] | None = None,
        composing: bool = False,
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
        if open_ is not None:
            remap = remap_for_free_edit(
                base["alignments"], side, base["source"], base["target"], next_source, next_target
            )
        else:
            remap = remap_for_edit(
                base["alignments"], side, base["source"], base["target"], next_source, next_target, edit
            )
        value = dict(before)
        value[side] = text
        value["alignments"] = remap.alignments
        splice = narrow_splice(current, text, *edit) if edit is not None else compute_minimal_splice(current, text)
        if splice is None:
            splice = compute_minimal_splice(current, text) or (0, 0, 0)
        start, old_end, new_length = splice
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
            self.landing = (owned if origin[side][first:base_end] == added
                            else edit_ownership(owned, side, first, base_end, added, hand=True))
            self._composition = (side, origin, list(base_invalidations), owned, span) if composing else None
        edits = [(side, *edit)] if edit is not None else [(side, start, old_end, new_length)]
        merged = merge_draft(before, value)
        return self._commit_edit(before, merged, edits, exempt, remap, False, base_invalidations, hand=hand)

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
