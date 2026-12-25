"""Immutable pairing snapshots and paragraph-alignment state (pure Python).

Owns how manuscript source/target text and explicit alignments turn into cached
``segmentation-v1`` / ``segmentation-v1-gaps`` segment pairs, segment keys,
per-segment alignment lists, and adjacent-segment context. Holds no Qt and no
HTTP dependencies.
"""
from __future__ import annotations

from bisect import bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .. import segment_records as sr
from .. import semantic
from ..document_edits import (
    AlignmentRemap,
    build_target_fill_transaction,
    remap_for_edit,
    remap_for_free_edit,
    remap_for_target_fill,
    remap_splice,
)
from ..segmentation import (
    SEGMENT_LIMIT,
    SEGMENTATION_VERSION,
    STATUS_READY,
    WHITESPACE,
    Region,
    SegmentPair,
    _core,
    pair_segments,
    pair_segments_with_gaps,
)

__all__ = [
    "AlignmentRemap",
    "AlignmentState",
    "PairingSnapshot",
    "build_target_fill_transaction",
    "remap_for_edit",
    "remap_for_free_edit",
    "remap_for_target_fill",
    "remap_splice",
]


def _has_non_ws(text: str, start: int, end: int) -> bool:
    return any(ch not in WHITESPACE for ch in text[start:end])


def _shift_pair(pair: SegmentPair, side: str, delta: int) -> SegmentPair:
    if side == "source":
        r = pair.source
        return SegmentPair(
            index=pair.index,
            status=pair.status,
            hard_cut=pair.hard_cut,
            source=Region(r.start + delta, r.end + delta, r.core_start + delta, r.core_end + delta),
            target=pair.target,
        )
    r = pair.target
    return SegmentPair(
        index=pair.index,
        status=pair.status,
        hard_cut=pair.hard_cut,
        source=pair.source,
        target=Region(r.start + delta, r.end + delta, r.core_start + delta, r.core_end + delta),
    )


def _replace_region(pair: SegmentPair, side: str, region: Region) -> SegmentPair:
    if side == "source":
        return SegmentPair(pair.index, pair.status, pair.hard_cut, region, pair.target)
    return SegmentPair(pair.index, pair.status, pair.hard_cut, pair.source, region)


@dataclass(frozen=True)
class PairingSnapshot:
    """Immutable snapshot of a manuscript's computed segment pairing."""

    key: tuple[str, str, str]
    pairs: tuple[Any, ...]
    version: str
    long_mode: bool

    def as_list(self) -> list[Any]:
        return list(self.pairs)


class AlignmentState:
    """Cached paragraph pairing and alignment queries over the active payload."""

    def __init__(self) -> None:
        self._snapshot: PairingSnapshot | None = None
        self._pairs_list: list[Any] = []
        # Deferred single-segment edit delta over an existing unaligned
        # ``segmentation-v1`` snapshot: (source, target, base_pairs, seg_idx,
        # updated_pair_k, side, total_delta). Keeps ``cached_pairs()`` returning
        # None during active typing while letting ``snapshot()`` update the
        # cached pairs in O(segments) instead of re-scanning the whole text.
        self._pending: tuple[str, str, tuple[SegmentPair, ...], int, SegmentPair, str, int] | None = None

    @staticmethod
    def key_for(payload: Mapping[str, Any]) -> tuple[str, str, str]:
        return (
            payload["source"],
            payload["target"],
            repr(payload.get("alignments") or None),
        )

    @property
    def pairs_key(self) -> tuple[str, str, str] | None:
        return None if self._snapshot is None else self._snapshot.key

    @pairs_key.setter
    def pairs_key(self, value: tuple[str, str, str] | None) -> None:
        self._pending = None
        if value is None:
            self._snapshot = None
            self._pairs_list = []
        elif self._snapshot is not None:
            self._snapshot = PairingSnapshot(
                key=value,
                pairs=self._snapshot.pairs,
                version=self._snapshot.version,
                long_mode=self._snapshot.long_mode,
            )

    @property
    def pairs(self) -> list[Any]:
        return self._pairs_list

    @pairs.setter
    def pairs(self, value: Sequence[Any]) -> None:
        self._pending = None
        items = list(value)
        self._pairs_list = items
        if self._snapshot is not None:
            self._snapshot = PairingSnapshot(
                key=self._snapshot.key,
                pairs=tuple(items),
                version=self._snapshot.version,
                long_mode=self._snapshot.long_mode,
            )

    @property
    def pairs_version(self) -> str:
        return SEGMENTATION_VERSION if self._snapshot is None else self._snapshot.version

    @pairs_version.setter
    def pairs_version(self, value: str) -> None:
        self._pending = None
        if self._snapshot is not None:
            self._snapshot = PairingSnapshot(
                key=self._snapshot.key,
                pairs=self._snapshot.pairs,
                version=value,
                long_mode=self._snapshot.long_mode,
            )

    def invalidate(self) -> None:
        self._snapshot = None
        self._pairs_list = []
        self._pending = None

    def note_edit(
        self,
        before: Mapping[str, Any],
        after: Mapping[str, Any],
        edits: Sequence[tuple[Any, ...]] | None,
    ) -> None:
        """Record an in-segment splice for O(segments) deferred pairing update.

        Only handles ordinary single-side splices inside one whole-paragraph
        ``ready`` segment with no explicit alignments, no line-break change, no
        line turning blank/non-blank, and no ``SEGMENT_LIMIT`` overflow or
        neighbor merge. Any other edit clears ``_pending`` so the next
        ``snapshot()`` falls back to the native kernel.
        """
        if before.get("alignments") or after.get("alignments") or not edits or len(edits) != 1:
            self._pending = None
            return
        side, start, old_end, new_length = edits[0]
        if side not in ("source", "target"):
            self._pending = None
            return
        other = "target" if side == "source" else "source"
        if before[other] != after[other]:
            self._pending = None
            return
        old_text, new_text = before[side], after[side]
        if old_text == new_text:
            return
        pending = self._pending
        if pending is not None and pending[0] == before["source"] and pending[1] == before["target"]:
            if pending[5] != side:
                self._pending = None
                return
            _, _, base_pairs, seg_idx, pair_k, _, total_delta = pending
        elif (
            self._snapshot is not None
            and self._snapshot.version == SEGMENTATION_VERSION
            and self._snapshot.key == (before["source"], before["target"], "None")
            and self._snapshot.pairs
        ):
            base_pairs = self._snapshot.pairs
            ends = [getattr(p, side).end for p in base_pairs]
            seg_idx = bisect_right(ends, start)
            if seg_idx >= len(base_pairs):
                seg_idx = len(base_pairs) - 1
            pair_k = base_pairs[seg_idx]
            total_delta = 0
        else:
            self._pending = None
            return

        r = getattr(pair_k, side)
        if (
            pair_k.status != STATUS_READY
            or pair_k.hard_cut
            or not (r.core_start <= start <= old_end <= r.core_end)
            or (seg_idx > 0 and start == r.start)
        ):
            self._pending = None
            return
        # Ensure pair_k is bounded by genuine paragraph breaks (not an
        # intra-paragraph sentence split of a >SEGMENT_LIMIT paragraph).
        if seg_idx + 1 < len(base_pairs) and old_text.count("\n", r.core_end, r.end) < 2:
            self._pending = None
            return
        if seg_idx > 0:
            prev_r = getattr(base_pairs[seg_idx - 1], side)
            if old_text.count("\n", prev_r.core_end, prev_r.end) < 2:
                self._pending = None
                return
        deleted = old_text[start:old_end]
        inserted = new_text[start:start + new_length]
        if "\n" in deleted or "\n" in inserted:
            self._pending = None
            return
        delta = new_length - (old_end - start)
        line_start = old_text.rfind("\n", r.start, start)
        line_start = r.start if line_start < 0 else line_start + 1
        old_line_end = old_text.find("\n", old_end, r.end)
        if old_line_end < 0:
            old_line_end = r.end
        new_line_end = old_line_end + delta
        if _has_non_ws(old_text, line_start, old_line_end) != _has_non_ws(new_text, line_start, new_line_end):
            self._pending = None
            return
        new_end = r.end + delta
        new_cs, new_ce = _core(new_text, r.start, new_end)
        new_core_len = new_ce - new_cs
        old_core_len = r.core_end - r.core_start
        if not (0 < new_core_len <= SEGMENT_LIMIT) or (seg_idx > 0 and new_cs != r.core_start):
            self._pending = None
            return
        next_total_delta = total_delta + delta
        if new_core_len < old_core_len:
            # Conservative check: if shrinking could let a neighbor paragraph
            # merge across the greedy SEGMENT_LIMIT boundary, fall back to Rust.
            if seg_idx > 0:
                prev = base_pairs[seg_idx - 1]
                if prev.status == STATUS_READY and not prev.hard_cut:
                    first_nl = new_text.find("\n", new_cs, new_ce)
                    _, first_end = _core(new_text, new_cs, new_ce if first_nl < 0 else first_nl)
                    if first_end - getattr(prev, side).core_start <= SEGMENT_LIMIT:
                        self._pending = None
                        return
            if seg_idx + 1 < len(base_pairs):
                nxt = base_pairs[seg_idx + 1]
                if nxt.status == STATUS_READY and not nxt.hard_cut:
                    nr = getattr(nxt, side)
                    ncs = nr.core_start + next_total_delta
                    nce = nr.core_end + next_total_delta
                    first_nl = new_text.find("\n", ncs, nce)
                    _, next_first_end = _core(new_text, ncs, nce if first_nl < 0 else first_nl)
                    if next_first_end - new_cs <= SEGMENT_LIMIT:
                        self._pending = None
                        return
        updated_k = _replace_region(pair_k, side, Region(r.start, new_end, new_cs, new_ce))
        self._pending = (after["source"], after["target"], base_pairs, seg_idx, updated_k, side, next_total_delta)

    def snapshot(self, payload: Mapping[str, Any]) -> PairingSnapshot:
        """Compute (or return cached) immutable ``PairingSnapshot`` for ``payload``."""
        key = self.key_for(payload)
        if self._snapshot is not None and self._snapshot.key == key:
            return self._snapshot
        source, target = payload["source"], payload["target"]
        alignments = payload.get("alignments") or None
        pending = self._pending
        self._pending = None
        if pending is not None and not alignments and pending[0] == source and pending[1] == target:
            _, _, base_pairs, seg_idx, updated_k, side, total_delta = pending
            updated: list[Any] = list(base_pairs[:seg_idx])
            updated.append(updated_k)
            if total_delta:
                updated.extend(_shift_pair(p, side, total_delta) for p in base_pairs[seg_idx + 1:])
            else:
                updated.extend(base_pairs[seg_idx + 1:])
            self._pairs_list = updated
            self._snapshot = PairingSnapshot(
                key=key,
                pairs=tuple(updated),
                version=SEGMENTATION_VERSION,
                long_mode=sr.long_mode(source, target),
            )
            return self._snapshot
        try:
            # Explicit alignments that leave text uncovered keep every
            # aligned region; only the gap needs a manual split (MY-496).
            pairs, version = pair_segments_with_gaps(source, target, SEGMENT_LIMIT, alignments)
        except (ValueError, TypeError, AssertionError):
            # Alignments the rule cannot use fall back to automatic pairing.
            pairs, version = pair_segments(source, target, SEGMENT_LIMIT, None), SEGMENTATION_VERSION
        self._pairs_list = list(pairs)
        self._snapshot = PairingSnapshot(
            key=key,
            pairs=tuple(self._pairs_list),
            version=version,
            long_mode=sr.long_mode(source, target),
        )
        return self._snapshot

    def cached_snapshot(self, payload: Mapping[str, Any]) -> PairingSnapshot | None:
        """Return cached snapshot if it matches ``payload``; never computes."""
        if self._snapshot is not None and self._snapshot.key == self.key_for(payload):
            return self._snapshot
        return None

    def current_pairs(self, payload: Mapping[str, Any]) -> list[Any]:
        self.snapshot(payload)
        return self._pairs_list

    def cached_pairs(self, payload: Mapping[str, Any]) -> list[Any] | None:
        return self._pairs_list if self.cached_snapshot(payload) is not None else None

    @staticmethod
    def segment_key(pair: Any, payload: Mapping[str, Any]) -> tuple[Any, ...]:
        """A pair's identity: where its cores are and what they say."""
        return sr.pair_key(pair, payload["source"], payload["target"])

    @staticmethod
    def long_now(payload: Mapping[str, Any]) -> bool:
        return sr.long_mode(payload["source"], payload["target"])

    @staticmethod
    def alignments_for(
        payload: Mapping[str, Any],
        source_core: tuple[int, int],
        target_core: tuple[int, int],
    ) -> list[dict[str, Any]] | None:
        """The owner's correspondence for one segment's term request."""
        return sr.alignment_list(
            payload.get("alignments"),
            payload["source"],
            payload["target"],
            source_core,
            target_core,
        )

    def context_for(self, payload: Mapping[str, Any], pair: Any) -> dict[str, str] | None:
        if pair.index == 0:
            return None
        previous = self.current_pairs(payload)[pair.index - 1]
        source, target = payload["source"], payload["target"]
        return semantic.context_before(
            source[previous.source.core_start:previous.source.core_end],
            target[previous.target.core_start:previous.target.core_end],
        )

    @staticmethod
    def records_with_input_change(payload: Mapping[str, Any], alignments: list[dict[str, Any]] | None) -> int:
        """How many segment term results a change to ``alignments`` sends back for re-check."""
        source, target = payload["source"], payload["target"]
        return sum(
            1
            for record in payload.get("segments") or ()
            if record["result"] is not None
            and sr.alignment_input(
                alignments,
                source,
                target,
                (record["source_start"], record["source_end"]),
                (record["target_start"], record["target_end"]),
            )
            != record["alignment_input"]
        )
