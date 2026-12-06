"""Client port of segmentation-v1 (Core ``wuwaterm.segmentation`` at 7122ea7).

Cuts a long text into pieces that fit one model request and pairs a source
text with its translation for semantic review. This is a port of Core's
reference implementation at commit 7122ea7cb41e5987aac80b23fc27bd071fcfa22b
(including the sentence splitter from ``wuwaterm.review``). The shared
fixtures in Core's ``contracts/segmentation-v1.json`` decide any
disagreement between this module, the rule text and the reference.

``pair_segments_with_gaps`` is the gap-tolerant pairing of the public Web
``contracts/manuscript-v5/SPEC.md`` ("Gap-tolerant segment records", Web
``lib/segmentation.ts`` ``pairSegmentsWithGaps``): explicit alignments that
leave text outside every span keep their own regions, and only the uncovered
text becomes gap regions, instead of one whole-document manual pair.

All offsets are Unicode scalar indices (Python str indices). Qt uses UTF-16
offsets; convert with ``utf16_index`` / ``scalar_index``. Standard library only.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache

import re

SEGMENTATION_VERSION = "segmentation-v1"
# The pairing label of a draft whose explicit alignments leave text outside
# every span (manuscript-v5 SPEC "Gap-tolerant segment records").
GAP_SEGMENTATION_VERSION = "segmentation-v1-gaps"
SEGMENT_LIMIT = 1800
HARD_CUT_WINDOW = 200
BOUNDARY_PUNCTUATION = "，、；：,;:"

# Exactly the scalars of the spec; str.isspace() has a different set.
WHITESPACE: frozenset[str] = frozenset(
    "\t\n\x0b\x0c\r \u00a0\u1680"
    + "".join(chr(code) for code in range(0x2000, 0x200B))
    + "\u2028\u2029\u202f\u205f\u3000"
)
_NATURAL = WHITESPACE | frozenset(BOUNDARY_PUNCTUATION)

STATUS_READY = "ready"
STATUS_NEEDS_MANUAL_SPLIT = "needs_manual_split"
STATUS_UNTRANSLATED = "untranslated"
STATUS_UNPAIRED_TARGET = "unpaired_target"


@dataclass(frozen=True)
class Segment:
    start: int
    end: int
    core_start: int
    core_end: int
    hard_cut: bool

    def as_dict(self) -> dict[str, object]:
        return {
            "start": self.start,
            "end": self.end,
            "core_start": self.core_start,
            "core_end": self.core_end,
            "hard_cut": self.hard_cut,
        }


@dataclass(frozen=True)
class Region:
    start: int
    end: int
    core_start: int
    core_end: int

    def as_dict(self) -> dict[str, int]:
        return {
            "start": self.start,
            "end": self.end,
            "core_start": self.core_start,
            "core_end": self.core_end,
        }


@dataclass(frozen=True)
class SegmentPair:
    index: int
    status: str
    hard_cut: bool
    source: Region
    target: Region

    def as_dict(self) -> dict[str, object]:
        return {
            "index": self.index,
            "status": self.status,
            "hard_cut": self.hard_cut,
            "source": self.source.as_dict(),
            "target": self.target.as_dict(),
        }


# ---------------------------------------------------------------------------
# Sentence ranges (copied from Core wuwaterm.review, v2 semantics)
# ---------------------------------------------------------------------------

_SENTENCE_END = re.compile(r"[。．.！？!?\n]")

# Any scalar outside the spec's whitespace set: the negation is spelled out so the
# engine tests the same set ``WHITESPACE`` holds, not a nearby Unicode class.
_NON_WS = re.compile("[^%s]" % re.escape("".join(sorted(WHITESPACE))))


def _separator_only(text: str, start: int, end: int) -> bool:
    # str.isspace() on purpose (wider than WHITESPACE), as in the reference.
    return start < end and all(
        _SENTENCE_END.match(char) or char.isspace() for char in text[start:end]
    )


def _is_sentence_end_v2(text: str, index: int) -> bool:
    char = text[index]
    if not _SENTENCE_END.match(char):
        return False
    if (
        char in {".", "．"}
        and index > 0
        and index + 1 < len(text)
        and text[index - 1].isdigit()
        and text[index + 1].isdigit()
    ):
        return False
    return True


def _sentence_ranges_v2(text: str) -> list[tuple[int, int]]:
    """Sentence ranges, keeping decimal punctuation inside a sentence."""
    ranges: list[tuple[int, int]] = []
    start = 0
    index = 0
    length = len(text)
    while index < length:
        if _is_sentence_end_v2(text, index):
            end = index + 1
            while end < length and _is_sentence_end_v2(text, end):
                end += 1
            if start < end and not _separator_only(text, start, end):
                ranges.append((start, end))
            start = end
            index = end
            continue
        index += 1
    if start < length and not _separator_only(text, start, length):
        ranges.append((start, length))
    if not ranges and text and not _separator_only(text, 0, length):
        ranges.append((0, length))
    return ranges


# ---------------------------------------------------------------------------
# Building blocks
# ---------------------------------------------------------------------------


def _core(text: str, start: int, end: int) -> tuple[int, int]:
    """Core of [start, end): WS trimmed; an all-WS region has core (start, start)."""
    a = start
    while a < end and text[a] in WHITESPACE:
        a += 1
    if a == end:
        return start, start
    b = end
    while text[b - 1] in WHITESPACE:
        b -= 1
    return a, b


def _core_len(text: str, start: int, end: int) -> int:
    a, b = _core(text, start, end)
    return b - a


def _paragraph_ranges(text: str) -> list[tuple[int, int]]:
    """Paragraph regions; empty when the text has no non-WS scalar."""
    return list(_paragraph_ranges_cached(text))


# A manuscript's text is re-paired on every edit and on every status refresh, and
# one pairing splits both sides into paragraphs: 6.1M scalars per 2000-segment
# document, twice per pairing, several times per keystroke. A paragraph break is
# two newlines inside one whitespace run, so only the runs that hold a newline are
# examined: an English side has 328k whitespace runs but only 4k newlines.
@lru_cache(maxsize=4)
def _paragraph_ranges_cached(text: str) -> tuple[tuple[int, int], ...]:
    length = len(text)
    cuts: list[int] = []
    newlines: list[int] = []
    pos = text.find("\n")
    while pos >= 0:
        newlines.append(pos)
        pos = text.find("\n", pos + 1)
    seen = 0
    for index in newlines:
        if index < seen:
            continue
        start = index
        while start > 0 and text[start - 1] in WHITESPACE:
            start -= 1
        end = index + 1
        while end < length and text[end] in WHITESPACE:
            end += 1
        seen = end
        # A leading run belongs to the first region and a trailing run to the
        # last one, so neither produces a cut.
        if start > 0 and end < length and text.count("\n", start, end) >= 2:
            cuts.append(end)
    if _core(text, 0, length)[0] == _core(text, 0, length)[1]:
        return ()
    bounds = [0, *cuts, length]
    return tuple(zip(bounds, bounds[1:], strict=False))


def _sentence_pieces(text: str, start: int, end: int) -> list[tuple[int, int]]:
    """Split [start, end) at the first non-WS scalar of each later sentence."""
    cs, ce = _core(text, start, end)
    if cs == ce:
        return [(start, end)]
    cuts: list[int] = []
    for range_start, _range_end in _sentence_ranges_v2(text[cs:ce])[1:]:
        p = cs + range_start
        while p < ce and text[p] in WHITESPACE:
            p += 1
        if p < ce and p > (cuts[-1] if cuts else cs):
            cuts.append(p)
    bounds = [start, *cuts, end]
    return list(zip(bounds, bounds[1:], strict=False))


def _hard_cut_point(text: str, pos: int, limit: int) -> int:
    hi = pos + limit
    lo = max(pos + limit - HARD_CUT_WINDOW, pos + 1)
    for chars in (WHITESPACE, frozenset(BOUNDARY_PUNCTUATION)):
        for p in range(hi, lo - 1, -1):
            if text[p - 1] in chars:
                return p
    return hi


def _hard_cut(text: str, start: int, end: int, limit: int) -> list[tuple[int, int]]:
    """Hard-cut one oversized sentence region into pieces."""
    s, e = _core(text, start, end)
    cuts: list[int] = []
    pos = s
    while e - pos > limit:
        pos = _hard_cut_point(text, pos, limit)
        cuts.append(pos)
    bounds = [start, *cuts, end]
    pieces: list[tuple[int, int]] = []
    for a, b in zip(bounds, bounds[1:], strict=False):
        if pieces and _core_len(text, a, b) == 0:
            # A piece of pure WS is a separator of the piece before it.
            pieces[-1] = (pieces[-1][0], b)
        else:
            pieces.append((a, b))
    return pieces


def _check_partition(regions: Sequence[tuple[int, int]], length: int, name: str) -> None:
    pos = 0
    for start, end in regions:
        if start != pos or end < start:
            raise AssertionError(f"{name} regions do not partition the text")
        pos = end
    if pos != length:
        raise AssertionError(f"{name} regions do not cover the text")


# ---------------------------------------------------------------------------
# Single side
# ---------------------------------------------------------------------------


def segment_text(text: str, limit: int = SEGMENT_LIMIT) -> list[Segment]:
    """Cut `text` into segments of at most `limit` scalars of core."""
    length = len(text)
    if length == 0:
        return []
    paragraphs = _paragraph_ranges(text)
    if not paragraphs:
        return [Segment(0, length, 0, 0, False)]

    units: list[tuple[int, int, bool]] = []
    for p_start, p_end in paragraphs:
        if _core_len(text, p_start, p_end) <= limit:
            units.append((p_start, p_end, False))
            continue
        for s_start, s_end in _sentence_pieces(text, p_start, p_end):
            if _core_len(text, s_start, s_end) <= limit:
                units.append((s_start, s_end, False))
            else:
                for h_start, h_end in _hard_cut(text, s_start, s_end, limit):
                    units.append((h_start, h_end, True))

    segments: list[Segment] = []
    cur: Segment | None = None
    for start, end, hard in units:
        core_start, core_end = _core(text, start, end)
        nxt = Segment(start, end, core_start, core_end, hard)
        if cur is None:
            cur = nxt
        elif (
            not cur.hard_cut
            and not nxt.hard_cut
            and nxt.core_end - cur.core_start <= limit
        ):
            cur = Segment(cur.start, nxt.end, cur.core_start, nxt.core_end, False)
        else:
            segments.append(cur)
            cur = nxt
    if cur is not None:
        segments.append(cur)

    _check_partition([(s.start, s.end) for s in segments], length, "segment")
    return segments


# ---------------------------------------------------------------------------
# Bilingual pairing
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Pair:
    status: str
    hard_cut: bool
    s_start: int
    s_end: int
    t_start: int
    t_end: int


def _coerce_span(name: str, item: object, text: str) -> tuple[int, int]:
    if not isinstance(item, Mapping) or set(item) != {"start", "end", "text"}:
        raise ValueError(f"{name} span is not valid")
    start = item["start"]
    end = item["end"]
    if type(start) is not int or type(end) is not int:
        raise ValueError(f"{name} offsets must be integers")
    if start < 0 or start >= end or end > len(text):
        raise ValueError(f"{name} span is out of bounds")
    if not isinstance(item["text"], str) or text[start:end] != item["text"]:
        raise ValueError(f"{name} span text does not match the text")
    return start, end


def _has_non_ws(text: str, start: int, end: int) -> bool:
    # A scan bounded to the region: the membership test is the spec's whitespace set,
    # not the regex engine's, and searching for "any scalar that is not whitespace"
    # stays in C instead of walking a megabyte one character per Python step.
    return _NON_WS.search(text, start, end) is not None


def _alignment_spans(
    source: str, target: str, alignments: Sequence[Mapping]
) -> tuple[list[tuple[int, int]], list[tuple[int, int] | None]]:
    """The checked source and target spans of an alignment list, in order."""
    src_spans: list[tuple[int, int]] = []
    tgt_spans: list[tuple[int, int] | None] = []
    prev_s = 0
    prev_t = 0
    for item in alignments:
        if not isinstance(item, Mapping) or set(item) != {"source", "target"}:
            raise ValueError("alignment keys are not valid")
        s_span = _coerce_span("source", item["source"], source)
        t_span = (
            None if item["target"] is None else _coerce_span("target", item["target"], target)
        )
        if s_span[0] < prev_s:
            raise ValueError("source spans are out of order or overlap")
        prev_s = s_span[1]
        if t_span is not None:
            if t_span[0] < prev_t:
                raise ValueError("target spans are out of order or overlap")
            prev_t = t_span[1]
        src_spans.append(s_span)
        tgt_spans.append(t_span)
    return src_spans, tgt_spans


def _alignment_region_pairs(
    source: str, target: str, alignments: Sequence[Mapping]
) -> list[tuple[int, int, int, int]] | None:
    """Region pairs from alignments; None when non-WS text lies outside them."""
    src_spans, tgt_spans = _alignment_spans(source, target, alignments)

    # Non-WS scalars outside every span make the whole alignment untrustworthy.
    pos = 0
    for start, end in src_spans:
        if _has_non_ws(source, pos, start):
            return None
        pos = end
    if _has_non_ws(source, pos, len(source)):
        return None
    pos = 0
    for t_span in tgt_spans:
        if t_span is None:
            continue
        if _has_non_ws(target, pos, t_span[0]):
            return None
        pos = t_span[1]
    if _has_non_ws(target, pos, len(target)):
        return None

    n = len(alignments)
    s_bounds = [0] + [src_spans[i][0] for i in range(1, n)] + [len(source)]
    t_bounds = [0] * (n + 1)
    t_bounds[n] = len(target)
    for i in range(n - 1, 0, -1):
        t_span = tgt_spans[i]
        t_bounds[i] = t_span[0] if t_span is not None else t_bounds[i + 1]
    return [(s_bounds[i], s_bounds[i + 1], t_bounds[i], t_bounds[i + 1]) for i in range(n)]


def _drop_empty_pairs(
    source: str, target: str, regions: list[tuple[int, int, int, int]]
) -> list[tuple[int, int, int, int]]:
    """Fold region pairs with two empty cores into the neighbouring pair.

    The spec does not cover them; they can only come from WS-only alignment
    spans. They are separators, so the previous pair (or the next, for a
    leading one) absorbs them and the partitions stay intact.
    """
    kept = [
        r
        for r in regions
        if _core_len(source, r[0], r[1]) or _core_len(target, r[2], r[3])
    ]
    out: list[tuple[int, int, int, int]] = []
    for k, r in enumerate(kept):
        s_start = 0 if k == 0 else r[0]
        t_start = 0 if k == 0 else r[2]
        if k + 1 < len(kept):
            s_end, t_end = kept[k + 1][0], kept[k + 1][2]
        else:
            s_end, t_end = len(source), len(target)
        out.append((s_start, s_end, t_start, t_end))
    return out


def _fallback_cuts(text: str, a: int, b: int, k: int) -> list[int] | None:
    cuts: list[int] = []
    prev = a
    n = b - a
    for i in range(1, k):
        t_i = a + (i * n) // k
        found = None
        for d in range(HARD_CUT_WINDOW + 1):
            for p in (t_i - d, t_i + d):  # smaller offset first on a tie
                if a < p < b and p > prev and text[p - 1] in _NATURAL:
                    found = p
                    break
            if found is not None:
                break
        if found is None:
            return None
        cuts.append(found)
        prev = found
    return cuts


def _fallback_pairs(
    source: str, target: str, s_range: tuple[int, int], t_range: tuple[int, int], limit: int
) -> list[_Pair]:
    """Cut one oversized sentence pair proportionally, or flag it for manual split."""
    s_a, s_b = _core(source, *s_range)
    t_a, t_b = _core(target, *t_range)
    k = max(-(-(s_b - s_a) // limit), -(-(t_b - t_a) // limit))
    manual = [_Pair(STATUS_NEEDS_MANUAL_SPLIT, False, *s_range, *t_range)]
    s_cuts = _fallback_cuts(source, s_a, s_b, k)
    t_cuts = _fallback_cuts(target, t_a, t_b, k)
    if s_cuts is None or t_cuts is None:
        return manual
    s_bounds = [s_range[0], *s_cuts, s_range[1]]
    t_bounds = [t_range[0], *t_cuts, t_range[1]]
    pairs: list[_Pair] = []
    for i in range(k):
        s_piece = (s_bounds[i], s_bounds[i + 1])
        t_piece = (t_bounds[i], t_bounds[i + 1])
        s_len = _core_len(source, *s_piece)
        t_len = _core_len(target, *t_piece)
        if not (0 < s_len <= limit and 0 < t_len <= limit):
            return manual
        pairs.append(_Pair(STATUS_READY, True, *s_piece, *t_piece))
    return pairs


def _classify_region_pair(
    source: str,
    target: str,
    r: tuple[int, int, int, int],
    limit: int,
    aligned: bool,
) -> list[_Pair]:
    s_start, s_end, t_start, t_end = r
    s_len = _core_len(source, s_start, s_end)
    t_len = _core_len(target, t_start, t_end)
    if s_len and not t_len:
        return [_Pair(STATUS_UNTRANSLATED, False, *r)]
    if t_len and not s_len:
        return [_Pair(STATUS_UNPAIRED_TARGET, False, *r)]
    if s_len <= limit and t_len <= limit:
        return [_Pair(STATUS_READY, False, *r)]
    if not aligned:
        # Whole-document pair without matching paragraph counts: nothing to
        # align the sentences on.
        return [_Pair(STATUS_NEEDS_MANUAL_SPLIT, False, *r)]
    s_sents = _sentence_pieces(source, s_start, s_end)
    t_sents = _sentence_pieces(target, t_start, t_end)
    if len(s_sents) != len(t_sents):
        return [_Pair(STATUS_NEEDS_MANUAL_SPLIT, False, *r)]
    pairs: list[_Pair] = []
    for s_piece, t_piece in zip(s_sents, t_sents, strict=True):
        if (
            _core_len(source, *s_piece) <= limit
            and _core_len(target, *t_piece) <= limit
        ):
            pairs.append(_Pair(STATUS_READY, False, *s_piece, *t_piece))
        else:
            pairs.extend(_fallback_pairs(source, target, s_piece, t_piece, limit))
    return pairs


def _validate_pairs(
    source: str, target: str, pairs: Sequence[SegmentPair], limit: int
) -> None:
    for pair in pairs:
        if pair.status != STATUS_READY:
            continue
        for region in (pair.source, pair.target):
            if not 0 < region.core_end - region.core_start <= limit:
                raise AssertionError("ready pair core is empty or over the limit")
    _check_partition([(p.source.start, p.source.end) for p in pairs], len(source), "source")
    _check_partition([(p.target.start, p.target.end) for p in pairs], len(target), "target")


def pair_segments(
    source: str,
    target: str,
    limit: int = SEGMENT_LIMIT,
    alignments: Sequence[Mapping] | None = None,
) -> list[SegmentPair]:
    """Pair source and target text for semantic review."""
    if alignments is not None and (
        not isinstance(alignments, Sequence)
        or isinstance(alignments, (str, bytes, bytearray))
    ):
        raise ValueError("alignments must be an array")

    if not _has_non_ws(source, 0, len(source)) and not _has_non_ws(target, 0, len(target)):
        if alignments:
            # Still reject malformed input rather than ignore it silently.
            _alignment_region_pairs(source, target, alignments)
        return []

    pairs: list[_Pair] = []
    whole = (0, len(source), 0, len(target))
    aligned = True
    if alignments:
        regions = _alignment_region_pairs(source, target, alignments)
        if regions is None:
            pairs = [_Pair(STATUS_NEEDS_MANUAL_SPLIT, False, *whole)]
        else:
            for r in _drop_empty_pairs(source, target, regions):
                pairs.extend(_classify_region_pair(source, target, r, limit, True))
    else:
        s_paras = _paragraph_ranges(source)
        t_paras = _paragraph_ranges(target)
        if len(s_paras) == len(t_paras) and s_paras:
            for (a, b), (c, d) in zip(s_paras, t_paras, strict=True):
                pairs.extend(_classify_region_pair(source, target, (a, b, c, d), limit, True))
        else:
            aligned = False
            pairs = _classify_region_pair(source, target, whole, limit, aligned)

    return _finish_pairs(source, target, pairs, limit)


def _finish_pairs(source: str, target: str, pairs: Sequence[_Pair], limit: int) -> list[SegmentPair]:
    """The common tail of both pairings: adjacent small ready pairs merge,
    indexes are assigned, and the partition is checked."""
    # Greedy merge of adjacent ready, non-hard pairs.
    merged: list[_Pair] = []
    for pair in pairs:
        prev = merged[-1] if merged else None
        if (
            prev is not None
            and prev.status == STATUS_READY
            and pair.status == STATUS_READY
            and not prev.hard_cut
            and not pair.hard_cut
        ):
            s_a, _ = _core(source, prev.s_start, prev.s_end)
            _, s_b = _core(source, pair.s_start, pair.s_end)
            t_a, _ = _core(target, prev.t_start, prev.t_end)
            _, t_b = _core(target, pair.t_start, pair.t_end)
            if s_b - s_a <= limit and t_b - t_a <= limit:
                merged[-1] = _Pair(
                    STATUS_READY, False, prev.s_start, pair.s_end, prev.t_start, pair.t_end
                )
                continue
        merged.append(pair)

    result: list[SegmentPair] = []
    for index, p in enumerate(merged):
        s_core = _core(source, p.s_start, p.s_end)
        t_core = _core(target, p.t_start, p.t_end)
        result.append(
            SegmentPair(
                index=index,
                status=p.status,
                hard_cut=p.hard_cut,
                source=Region(p.s_start, p.s_end, *s_core),
                target=Region(p.t_start, p.t_end, *t_core),
            )
        )
    _validate_pairs(source, target, result, limit)
    return result


# ---------------------------------------------------------------------------
# Gap-tolerant pairing (manuscript-v5 SPEC "Gap-tolerant segment records")
# ---------------------------------------------------------------------------


def alignments_leave_gaps(source: str, target: str, alignments: Sequence[Mapping] | None) -> bool:
    """Explicit alignments that leave a non-WS scalar outside every span on
    either side: the case segmentation-v1 pairs as one whole-document pair."""
    if not alignments:
        return False
    if not _has_non_ws(source, 0, len(source)) and not _has_non_ws(target, 0, len(target)):
        return False
    return _alignment_region_pairs(source, target, alignments) is None


def _gap_extent(text: str, start: int, end: int) -> tuple[int, int] | None:
    return _core(text, start, end) if _has_non_ws(text, start, end) else None


_Item = tuple[str, "tuple[int, int] | None", "tuple[int, int] | None"]  # (kind, source extent, target extent)


def _gap_items(
    source: str,
    target: str,
    src: Sequence[tuple[int, int]],
    tgt: Sequence[tuple[int, int] | None],
) -> list[_Item]:
    """The items of a gapped alignment list, in text order. Between two
    alignments that have a target (anchors), the source gaps of the slots in
    between and the one target gap there become: with no target gap, one
    source-only gap item per source gap (untranslated), the null-target
    alignments unchanged; with a target gap, no null-target alignment and at
    most one source gap, one gap item holding both; otherwise one gap item over
    everything between the two anchors, null-target alignments included,
    because nothing says which part of the target belongs to which."""
    n = len(src)
    items: list[_Item] = []

    def source_gap(k: int) -> tuple[int, int] | None:
        return _gap_extent(source, src[k - 1][1] if k > 0 else 0, src[k][0] if k < n else len(source))

    anchors = [i for i, span in enumerate(tgt) if span is not None]
    prev = -1
    for b in [*anchors, n]:
        t_from = tgt[prev][1] if prev >= 0 else 0  # type: ignore[index]
        t_to = tgt[b][0] if b < n else len(target)  # type: ignore[index]
        t_gap = _gap_extent(target, t_from, t_to)
        slots = list(range(prev + 1, b + 1))
        source_gaps = [k for k in slots if source_gap(k) is not None]
        null_targets = b - prev - 1
        if t_gap is None:
            for k in slots:
                gap = source_gap(k)
                if gap is not None:
                    items.append(("gap", gap, None))
                if k < b:
                    items.append(("aligned", src[k], None))
        elif null_targets == 0 and len(source_gaps) <= 1:
            items.append(("gap", source_gap(source_gaps[0]) if source_gaps else None, t_gap))
        else:
            items.append(("gap", _gap_extent(source, src[prev][1] if prev >= 0 else 0,
                                             src[b][0] if b < n else len(source)), t_gap))
        if b < n:
            items.append(("aligned", src[b], tgt[b]))
        prev = b
    return items


def pair_segments_with_gaps(
    source: str,
    target: str,
    limit: int = SEGMENT_LIMIT,
    alignments: Sequence[Mapping] | None = None,
) -> tuple[list[SegmentPair], str]:
    """Pairs of a draft under its pairing label, and that label.

    Without explicit alignments, or when they cover the text, this is
    ``pair_segments`` (segmentation-v1). When they leave text outside every
    span, every alignment keeps its own region and only the uncovered text
    becomes gap regions (``GAP_SEGMENTATION_VERSION``): a gap with text on both
    sides needs a manual split, a source-only gap is untranslated and a
    target-only gap is an unpaired target. A gap is never ready: its pairing is
    a guess."""
    if alignments is not None and (
        not isinstance(alignments, Sequence)
        or isinstance(alignments, (str, bytes, bytearray))
    ):
        raise ValueError("alignments must be an array")
    if not alignments_leave_gaps(source, target, alignments):
        return pair_segments(source, target, limit, alignments), SEGMENTATION_VERSION
    src, tgt = _alignment_spans(source, target, alignments)  # type: ignore[arg-type]
    items = _gap_items(source, target, src, tgt)
    m = len(items)

    def bounds(side: int, length: int) -> list[int]:
        out = [0] * (m + 1)
        out[m] = length
        for i in range(m - 1, 0, -1):
            extent = items[i][side]
            out[i] = extent[0] if extent is not None else out[i + 1]  # type: ignore[index]
        return out

    s_b, t_b = bounds(1, len(source)), bounds(2, len(target))
    # As segmentation-v1: a region whose two cores are empty (an all-WS
    # alignment span) joins the region before it, or after it when first.
    kept = [(items[i][0], (s_b[i], s_b[i + 1], t_b[i], t_b[i + 1])) for i in range(m)]
    kept = [(kind, r) for kind, r in kept if _core_len(source, r[0], r[1]) or _core_len(target, r[2], r[3])]
    pairs: list[_Pair] = []
    for k, (kind, r) in enumerate(kept):
        last = k + 1 >= len(kept)
        region = (0 if k == 0 else r[0], len(source) if last else kept[k + 1][1][0],
                  0 if k == 0 else r[2], len(target) if last else kept[k + 1][1][2])
        if kind == "aligned":
            pairs.extend(_classify_region_pair(source, target, region, limit, True))
            continue
        s_len = _core_len(source, region[0], region[1])
        t_len = _core_len(target, region[2], region[3])
        status = (STATUS_NEEDS_MANUAL_SPLIT if s_len and t_len
                  else STATUS_UNTRANSLATED if s_len else STATUS_UNPAIRED_TARGET)
        pairs.append(_Pair(status, False, *region))
    return _finish_pairs(source, target, pairs, limit), GAP_SEGMENTATION_VERSION


# ---------------------------------------------------------------------------
# Client helpers
# ---------------------------------------------------------------------------


def _region_ok(text: str, region: Region, limit: int) -> bool:
    return (
        0 <= region.start <= region.core_start < region.core_end <= region.end <= len(text)
        and region.core_end - region.core_start <= limit
    )


def pair_is_sendable(
    pair: SegmentPair, source: str, target: str, limit: int = SEGMENT_LIMIT
) -> bool:
    """Pre-send check: ready, non-empty cores within the limit, regions in range."""
    return (
        pair.status == STATUS_READY
        and _region_ok(source, pair.source, limit)
        and _region_ok(target, pair.target, limit)
    )


def utf16_index(text: str, scalar_index: int) -> int:
    """UTF-16 code unit offset of a scalar offset (0..len(text))."""
    if not 0 <= scalar_index <= len(text):
        raise IndexError("scalar index out of range")
    return scalar_index + sum(1 for ch in text[:scalar_index] if ord(ch) > 0xFFFF)


def scalar_index(text: str, utf16_index: int) -> int | None:
    """Scalar offset of a UTF-16 offset; None inside a surrogate pair or out of range."""
    if utf16_index < 0:
        return None
    units = 0
    for i, ch in enumerate(text):
        if units == utf16_index:
            return i
        units += 2 if ord(ch) > 0xFFFF else 1
        if units > utf16_index:
            return None
    return len(text) if units == utf16_index else None
