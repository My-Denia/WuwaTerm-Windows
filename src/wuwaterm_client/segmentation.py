"""Client adapter for ``segmentation-v1`` / ``segmentation-v1-gaps`` backed by ``_wuwaterm_text_kernel``.

Delegates segmentation, bilingual pairing, gap-tolerant pairing, text span
primitives, and UTF-16 coordinate conversion to the shared Core Rust PyO3
extension built from pinned commit ``3e63811c7e331af7f57c6fb1511a60a743eca50c``.
The extension is loaded, and its frozen ``isdigit()`` table aligned with the
running Python, by :mod:`wuwaterm.native_kernel`; this module
only pins which build it must be. All offsets are Unicode scalar
indices; convert UTF-16 code-unit offsets with ``utf16_index`` /
``scalar_index``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from wuwaterm.native_kernel import require_native_module

KERNEL_SOURCE_COMMIT = "3e63811c7e331af7f57c6fb1511a60a743eca50c"
EXPECTED_KERNEL_VERSION = "0.4.0"

SEGMENTATION_VERSION = "segmentation-v1"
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

STATUS_READY = "ready"
STATUS_NEEDS_MANUAL_SPLIT = "needs_manual_split"
STATUS_UNTRANSLATED = "untranslated"
STATUS_UNPAIRED_TARGET = "unpaired_target"

_DIGIT_PARITY_PROBES = ("\U00011f50", "\U0001e4f0", "\u00b2", "\u00bd", "\u0660", "\uff10")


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


def verify_native_kernel(expected_commit: str = KERNEL_SOURCE_COMMIT) -> str:
    """Assert the loaded ``_wuwaterm_text_kernel`` matches ``expected_commit``, version, and runtime digits."""
    commit = getattr(_native_kernel, "SOURCE_COMMIT", None)
    if commit != expected_commit:
        raise RuntimeError(
            f"_wuwaterm_text_kernel SOURCE_COMMIT mismatch: expected {expected_commit!r}, got {commit!r}"
        )
    version = getattr(_native_kernel, "KERNEL_VERSION", None)
    if version != EXPECTED_KERNEL_VERSION:
        raise RuntimeError(
            f"_wuwaterm_text_kernel KERNEL_VERSION mismatch: expected {EXPECTED_KERNEL_VERSION!r}, got {version!r}"
        )
    for fn_name in (
        "formats_parse_v1",
        "formats_export_v1",
        "formats_validate_slots_v1",
        "formats_srt_qa_v1",
        "formats_export_proofsheet_v1",
        "anchor_extract_v1_json",
        "lqa_scan_v1_json",
        "lqa_plan_v1_json",
    ):
        if not callable(getattr(_native_kernel, fn_name, None)):
            raise RuntimeError(f"_wuwaterm_text_kernel missing required export {fn_name!r}")
    for ch in _DIGIT_PARITY_PROBES:
        if ch.isdigit() != bool(_native_kernel.is_py_isdigit(ch)):
            raise RuntimeError(f"_wuwaterm_text_kernel digit parity failed for {ch!r}")
    if not _native_kernel.segment_text("你好。", SEGMENT_LIMIT):
        raise RuntimeError("_wuwaterm_text_kernel segment_text self-check failed")
    return str(commit)


_native_kernel = require_native_module()
verify_native_kernel()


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


def _paragraph_ranges(text: str) -> list[tuple[int, int]]:
    """Paragraph regions; empty when the text has no non-WS scalar."""
    return [(int(start), int(end)) for start, end in _native_kernel.paragraph_ranges(text)]


def _sentence_pieces(text: str, start: int, end: int) -> list[tuple[int, int]]:
    """Split [start, end) at the first non-WS scalar of each later sentence."""
    cs, ce = _core(text, start, end)
    if cs == ce:
        return [(start, end)]
    cuts: list[int] = []
    for range_start, _range_end in _native_kernel.sentence_ranges_v2(text[cs:ce])[1:]:
        p = cs + int(range_start)
        while p < ce and text[p] in WHITESPACE:
            p += 1
        if p < ce and p > (cuts[-1] if cuts else cs):
            cuts.append(p)
    bounds = [start, *cuts, end]
    return list(zip(bounds, bounds[1:], strict=False))


def _check_limit(limit: int) -> None:
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        raise ValueError("limit must be positive")


def _materialize_pairs(
    rows: Sequence[tuple[int, str, bool, tuple[int, int, int, int], tuple[int, int, int, int]]],
) -> list[SegmentPair]:
    return [
        SegmentPair(
            index=idx,
            status=status,
            hard_cut=hard_cut,
            source=Region(*src),
            target=Region(*tgt),
        )
        for idx, status, hard_cut, src, tgt in rows
    ]


def pair_segments(
    source: str,
    target: str,
    limit: int = SEGMENT_LIMIT,
    alignments: Sequence[Mapping] | None = None,
) -> list[SegmentPair]:
    """Pair source and target text for semantic review."""
    _check_limit(limit)
    return _materialize_pairs(_native_kernel.pair_segments(source, target, limit, alignments))


def alignments_leave_gaps(
    source: str, target: str, alignments: Sequence[Mapping] | None
) -> bool:
    """Explicit alignments that leave a non-WS scalar outside every span on either side."""
    if not alignments:
        return False
    _, version = _native_kernel.pair_segments_with_gaps(
        source, target, SEGMENT_LIMIT, alignments
    )
    return version == GAP_SEGMENTATION_VERSION


def pair_segments_with_gaps(
    source: str,
    target: str,
    limit: int = SEGMENT_LIMIT,
    alignments: Sequence[Mapping] | None = None,
) -> tuple[list[SegmentPair], str]:
    """Pairs of a draft under its pairing label, and that label."""
    _check_limit(limit)
    rows, version = _native_kernel.pair_segments_with_gaps(
        source, target, limit, alignments
    )
    return _materialize_pairs(rows), str(version)


def _paragraph_pairs(
    source: str, target: str, s_base: int = 0, t_base: int = 0
) -> list[SegmentPair] | None:
    """1-to-1 paragraph pairs (or untranslated source paragraphs when target is blank).
    Returns None when both sides have text and their paragraph counts differ."""
    s_ranges = _paragraph_ranges(source)
    t_ranges = _paragraph_ranges(target)
    if not s_ranges:
        return None
    if len(s_ranges) == len(t_ranges):
        out: list[SegmentPair] = []
        for idx, ((s_s, s_e), (t_s, t_e)) in enumerate(zip(s_ranges, t_ranges, strict=True)):
            s_cs, s_ce = _core(source, s_s, s_e)
            t_cs, t_ce = _core(target, t_s, t_e)
            out.append(SegmentPair(
                index=idx,
                status=STATUS_READY,
                hard_cut=False,
                source=Region(s_base + s_s, s_base + s_e, s_base + s_cs, s_base + s_ce),
                target=Region(t_base + t_s, t_base + t_e, t_base + t_cs, t_base + t_ce),
            ))
        return out
    if not t_ranges:
        out = []
        for idx, (s_s, s_e) in enumerate(s_ranges):
            s_cs, s_ce = _core(source, s_s, s_e)
            out.append(SegmentPair(
                index=idx,
                status=STATUS_UNTRANSLATED,
                hard_cut=False,
                source=Region(s_base + s_s, s_base + s_e, s_base + s_cs, s_base + s_ce),
                target=Region(t_base, t_base, t_base, t_base),
            ))
        return out
    return None


def _aligned_entries_in(
    pair: SegmentPair, source: str, target: str, alignments: Sequence[Mapping]
) -> list[SegmentPair] | None:
    """When ``pair_segments_with_gaps`` packed several explicit alignment entries
    into one <=1,800-char ready chunk, unpack them back into one pair per entry."""
    inside = [
        e for e in alignments
        if isinstance(e.get("source"), Mapping) and isinstance(e.get("target"), Mapping)
        and pair.source.start <= int(e["source"]["start"])
        and int(e["source"]["end"]) <= pair.source.end
        and pair.target.start <= int(e["target"]["start"])
        and int(e["target"]["end"]) <= pair.target.end
    ]
    if len(inside) <= 1:
        return None
    inside.sort(key=lambda e: int(e["source"]["start"]))
    out: list[SegmentPair] = []
    for e in inside:
        s_s, s_e = int(e["source"]["start"]), int(e["source"]["end"])
        t_s, t_e = int(e["target"]["start"]), int(e["target"]["end"])
        s_cs, s_ce = _core(source, s_s, s_e)
        t_cs, t_ce = _core(target, t_s, t_e)
        out.append(SegmentPair(
            index=len(out),
            status=STATUS_READY,
            hard_cut=False,
            source=Region(s_s, s_e, s_cs, s_ce),
            target=Region(t_s, t_e, t_cs, t_ce),
        ))
    return out


def memory_pairs(
    source: str,
    target: str,
    alignments: Sequence[Mapping] | None = None,
    review_pairs: Sequence[SegmentPair] | None = None,
) -> list[SegmentPair]:
    """Paragraph-granularity pairs for translation memory lookup, reuse and confirmation.

    Explicit ``alignments`` (including 1-to-many / many-to-1 / untranslated slots)
    define the pairs directly without packing across entries up to 1,800 chars,
    with any equal-count unaligned gap expanded into 1-to-1 paragraphs. Without
    explicit alignments, 1-to-1 paragraphs (including structured formats) and
    empty-target source paragraphs are kept one per paragraph instead of being
    packed into 1,800-char review chunks.
    """
    if alignments:
        base = (
            list(review_pairs)
            if review_pairs is not None
            else pair_segments_with_gaps(source, target, SEGMENT_LIMIT, alignments)[0]
        )
        out: list[SegmentPair] = []
        for pair in base:
            expanded: list[SegmentPair] | None = None
            if pair.status == STATUS_READY:
                expanded = _aligned_entries_in(pair, source, target, alignments)
            elif pair.status == STATUS_NEEDS_MANUAL_SPLIT:
                expanded = _paragraph_pairs(
                    source[pair.source.start:pair.source.end],
                    target[pair.target.start:pair.target.end],
                    pair.source.start,
                    pair.target.start,
                )
            if expanded is not None and len(expanded) > 1:
                for sub in expanded:
                    out.append(SegmentPair(
                        index=len(out),
                        status=sub.status,
                        hard_cut=False,
                        source=sub.source,
                        target=sub.target,
                    ))
                continue
            out.append(SegmentPair(
                index=len(out),
                status=pair.status,
                hard_cut=pair.hard_cut,
                source=pair.source,
                target=pair.target,
            ))
        return out
    direct = _paragraph_pairs(source, target)
    if direct is not None:
        return direct
    return (
        list(review_pairs)
        if review_pairs is not None
        else pair_segments_with_gaps(source, target, SEGMENT_LIMIT, None)[0]
    )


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
    return int(_native_kernel.scalar_to_utf16(text, scalar_index))


def scalar_index(text: str, utf16_index: int) -> int | None:
    """Scalar offset of a UTF-16 offset; None inside a surrogate pair or out of range."""
    if utf16_index < 0 or utf16_index > 2 * len(text):
        return None
    idx = int(_native_kernel.utf16_to_scalar(text, utf16_index))
    return idx if _native_kernel.scalar_to_utf16(text, idx) == utf16_index else None
