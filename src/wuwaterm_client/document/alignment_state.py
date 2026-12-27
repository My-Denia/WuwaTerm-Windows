"""Paragraph-alignment state (pure Python).

Owns how manuscript source/target text and explicit alignments turn into cached
``segmentation-v1`` / ``segmentation-v1-gaps`` segment pairs, segment keys,
per-segment alignment lists, and adjacent-segment context. Holds no Qt and no
HTTP dependencies.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .. import segment_records as sr
from .. import semantic
from ..segmentation import (
    SEGMENT_LIMIT,
    SEGMENTATION_VERSION,
    Region,
    SegmentPair,
    STATUS_NEEDS_MANUAL_SPLIT,
    _core,
    pair_segments_with_gaps,
)


class AlignmentState:
    """Keep the kernel result for the current source, target and explicit rows."""

    def __init__(self) -> None:
        self._key: tuple[str, str, Any] | None = None
        self._pairs: list[Any] = []
        self.pairs_version = SEGMENTATION_VERSION

    def invalidate(self) -> None:
        self._key = None
        self._pairs = []
        self.pairs_version = SEGMENTATION_VERSION

    def cached_pairs(self, payload: Mapping[str, Any]) -> list[Any] | None:
        # Editing replaces alignment rows together with the texts. Comparing
        # the current rows directly avoids formatting their full text per lookup.
        key = payload["source"], payload["target"], payload.get("alignments") or None
        return self._pairs if self._key == key else None

    def current_pairs(self, payload: Mapping[str, Any]) -> list[Any]:
        cached = self.cached_pairs(payload)
        if cached is not None:
            return cached
        source, target = payload["source"], payload["target"]
        alignments = payload.get("alignments") or None
        try:
            # Explicit alignments that leave text uncovered keep every
            # aligned region; only the gap needs a manual split (MY-496).
            pairs, version = pair_segments_with_gaps(source, target, SEGMENT_LIMIT, alignments)
        except (ValueError, TypeError):
            if not alignments:
                raise
            # Never replace rejected explicit links with positional guesses.
            src = Region(0, len(source), *_core(source, 0, len(source)))
            tgt = Region(0, len(target), *_core(target, 0, len(target)))
            pairs = [SegmentPair(0, STATUS_NEEDS_MANUAL_SPLIT, False, src, tgt)]
            version = SEGMENTATION_VERSION
        self._key = source, target, alignments
        self._pairs, self.pairs_version = pairs, version
        return pairs

    @staticmethod
    def segment_key(pair: Any, payload: Mapping[str, Any]) -> tuple[Any, ...]:
        """A pair's identity: where its cores are and what they say."""
        return sr.pair_key(pair, payload["source"], payload["target"])

    @staticmethod
    def long_now(payload: Mapping[str, Any]) -> bool:
        return sr.long_mode(payload["source"], payload["target"])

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
