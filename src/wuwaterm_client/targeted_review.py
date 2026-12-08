"""Client side of Core's ``targeted-review-v1`` and ``targeted-repair-v1`` contracts (ADR 0024).

Pure Python (standard library only: no Qt, no httpx, no keyring), matching
``semantic.py`` and ``structure.py`` so both the API client and the headless
review coordinator can share one source of truth for wire schemas, capability
names, batching, and formatting.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from . import semantic, strings, structure

CAPABILITY_TARGETED_REVIEW = "targeted-review-v1"
CAPABILITY_TARGETED_REPAIR = "targeted-repair-v1"

TARGETS_VERSION = "targeted-review-v1"
REPAIR_VERSION = "targeted-repair-v1"

TARGET_REASONS: tuple[str, ...] = (
    "structure",
    "numeric_attribution",
    "negation_polarity",
    "term_ambiguity",
    "extreme_length_ratio",
)
DIRECTIONS = semantic.DIRECTIONS
TERM_EFFECTS = semantic.TERM_EFFECTS
STRUCTURE_RULES = structure.STRUCTURE_RULES

MAX_SEGMENTS = structure.MAX_SEGMENTS
MAX_SIDE_SCALARS = structure.MAX_SIDE_SCALARS
MAX_TOTAL_SCALARS = structure.MAX_TOTAL_SCALARS
BATCH_BYTES = structure.BATCH_BYTES
MAX_SPAN_SCALARS = semantic.MAX_SUGGESTION_SPAN_SCALARS
MAX_REPLACEMENT_SCALARS = semantic.MAX_REPLACEMENT_SCALARS

WIRE_KEYS: dict[str, frozenset[str]] = {
    "TargetedReviewRequestBody": frozenset({"targets_version", "direction", "segments"}),
    "TargetedReviewSegmentBody": frozenset({"segment_id", "source", "target"}),
    "TargetedReviewResponseBody": frozenset(
        {"request_id", "targets_version", "reasons", "segments_checked", "targets"}
    ),
    "TargetedReviewTargetBody": frozenset({"index", "segment_id", "priority", "reasons"}),
    "TargetedRepairPreviewRequestBody": frozenset(
        {"repair_version", "source", "target", "direction", "segment_id", "edit"}
    ),
    "TargetedRepairEditBody": frozenset({"target_span", "replacement"}),
    "TargetedRepairSpanBody": frozenset({"start", "end", "text"}),
    "TargetedRepairPreviewResponseBody": frozenset(
        {
            "request_id",
            "repair_version",
            "segment_id",
            "repaired_target",
            "target_revision_before",
            "target_revision_after",
            "term_effect",
            "structure_delta",
            "attribution_cleared",
            "safe_to_apply",
        }
    ),
    "TargetedRepairStructureDeltaBody": frozenset({"resolved_rules", "introduced_rules"}),
}

_SEGMENT_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_LONE_SURROGATE = re.compile("[\ud800-\udfff]")
_CONTROL = re.compile("[\u0000-\u001f\u007f]")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def _is_int(value: Any) -> bool:
    return type(value) is int


def _valid_str(value: Any, maximum: int | None = None) -> bool:
    if not isinstance(value, str):
        return False
    if maximum is not None and len(value) > maximum:
        return False
    return _LONE_SURROGATE.search(value) is None


def _valid_request_id(value: Any) -> bool:
    return (
        isinstance(value, str)
        and bool(value.strip())
        and len(value) <= 256
        and _CONTROL.search(value) is None
    )


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def encode(body: Mapping[str, Any]) -> bytes:
    """Compact UTF-8 JSON bytes matching the byte cap calculation."""
    return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


# -- Immutable wire models ---------------------------------------------------


@dataclass(frozen=True)
class TargetedReviewSegment:
    """One paired segment submitted to ``POST /v1/reviews/targets``."""

    source: str
    target: str
    segment_id: str | None = None


@dataclass(frozen=True)
class TargetedReviewTarget:
    """One prioritized segment returned by ``POST /v1/reviews/targets``."""

    index: int
    segment_id: str | None
    priority: int
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class TargetedReviewResult:
    """Validated response from ``POST /v1/reviews/targets``."""

    request_id: str
    targets_version: str
    reasons: tuple[str, ...]
    segments_checked: int
    targets: tuple[TargetedReviewTarget, ...]

    @classmethod
    def from_json(cls, data: Any, *, request: Mapping[str, Any]) -> "TargetedReviewResult":
        if not isinstance(data, dict) or data.keys() != WIRE_KEYS["TargetedReviewResponseBody"]:
            raise ValueError("targeted review response has the wrong keys")
        request_id = data["request_id"]
        if not _valid_request_id(request_id):
            raise ValueError("invalid request_id")
        if data["targets_version"] != TARGETS_VERSION:
            raise ValueError("unexpected targets_version")
        raw_reasons = data["reasons"]
        if (
            not isinstance(raw_reasons, list)
            or not all(isinstance(r, str) and r in TARGET_REASONS for r in raw_reasons)
            or len(set(raw_reasons)) != len(raw_reasons)
        ):
            raise ValueError("invalid reasons vocabulary")
        sent = request["segments"]
        segments_checked = data["segments_checked"]
        if not _is_int(segments_checked) or segments_checked != len(sent):
            raise ValueError("segments_checked does not match request")
        raw_targets = data["targets"]
        if not isinstance(raw_targets, list):
            raise ValueError("targets is not a list")
        parsed_targets: list[TargetedReviewTarget] = []
        seen_indices: set[int] = set()
        for item in raw_targets:
            if not isinstance(item, dict) or item.keys() != WIRE_KEYS["TargetedReviewTargetBody"]:
                raise ValueError("targeted review item has the wrong keys")
            index = item["index"]
            if not _is_int(index) or not 0 <= index < len(sent) or index in seen_indices:
                raise ValueError("invalid or duplicate target index")
            seen_indices.add(index)
            expected_id = sent[index].get("segment_id")
            if item["segment_id"] != expected_id:
                raise ValueError("target segment_id does not match request")
            priority = item["priority"]
            if not _is_int(priority) or priority < 1:
                raise ValueError("invalid target priority")
            item_reasons = item["reasons"]
            if (
                not isinstance(item_reasons, list)
                or not item_reasons
                or not all(isinstance(r, str) and r in TARGET_REASONS for r in item_reasons)
                or len(set(item_reasons)) != len(item_reasons)
            ):
                raise ValueError("invalid target reasons")
            parsed_targets.append(
                TargetedReviewTarget(
                    index=index,
                    segment_id=expected_id,
                    priority=priority,
                    reasons=tuple(item_reasons),
                )
            )
        return cls(
            request_id=request_id,
            targets_version=TARGETS_VERSION,
            reasons=tuple(raw_reasons),
            segments_checked=segments_checked,
            targets=tuple(parsed_targets),
        )


@dataclass(frozen=True)
class TargetedRepairSpan:
    """Exact Unicode scalar span within the submitted segment target."""

    start: int
    end: int
    text: str


@dataclass(frozen=True)
class TargetedRepairEdit:
    """One bounded replacement edit submitted to ``POST /v1/reviews/repair-preview``."""

    target_span: TargetedRepairSpan
    replacement: str


@dataclass(frozen=True)
class TargetedRepairStructureDelta:
    """Layer 1 structure rules resolved and newly introduced by a candidate edit."""

    resolved_rules: tuple[str, ...]
    introduced_rules: tuple[str, ...]


@dataclass(frozen=True)
class TargetedRepairPreviewResult:
    """Validated response from ``POST /v1/reviews/repair-preview``."""

    request_id: str
    repair_version: str
    segment_id: str | None
    repaired_target: str
    target_revision_before: str
    target_revision_after: str
    term_effect: str
    structure_delta: TargetedRepairStructureDelta
    attribution_cleared: bool
    safe_to_apply: bool

    @property
    def new_layer1_issues(self) -> tuple[str, ...]:
        """Layer 1 rules newly introduced by applying this candidate repair."""
        return self.structure_delta.introduced_rules

    @property
    def resolved_layer1_issues(self) -> tuple[str, ...]:
        """Layer 1 rules resolved by applying this candidate repair."""
        return self.structure_delta.resolved_rules

    @classmethod
    def from_json(
        cls,
        data: Any,
        *,
        target: str,
        edit: TargetedRepairEdit,
        segment_id: str | None = None,
    ) -> "TargetedRepairPreviewResult":
        if not isinstance(data, dict) or data.keys() != WIRE_KEYS["TargetedRepairPreviewResponseBody"]:
            raise ValueError("repair preview response has the wrong keys")
        request_id = data["request_id"]
        if not _valid_request_id(request_id):
            raise ValueError("invalid request_id")
        if data["repair_version"] != REPAIR_VERSION:
            raise ValueError("unexpected repair_version")
        if data["segment_id"] != segment_id:
            raise ValueError("repair preview segment_id does not match request")
        repaired_target = data["repaired_target"]
        if not _valid_str(repaired_target):
            raise ValueError("invalid repaired_target")
        span = edit.target_span
        expected_repaired = target[: span.start] + edit.replacement + target[span.end :]
        if repaired_target != expected_repaired:
            raise ValueError("repaired_target does not match submitted edit")
        before_rev = data["target_revision_before"]
        after_rev = data["target_revision_after"]
        if (
            not isinstance(before_rev, str)
            or _HEX64.fullmatch(before_rev) is None
            or before_rev != _sha256(target)
        ):
            raise ValueError("target_revision_before does not match submitted target")
        if (
            not isinstance(after_rev, str)
            or _HEX64.fullmatch(after_rev) is None
            or after_rev != _sha256(repaired_target)
        ):
            raise ValueError("target_revision_after does not match repaired target")
        term_effect = data["term_effect"]
        if not isinstance(term_effect, str) or term_effect not in TERM_EFFECTS:
            raise ValueError("invalid term_effect")
        raw_delta = data["structure_delta"]
        if not isinstance(raw_delta, dict) or raw_delta.keys() != WIRE_KEYS["TargetedRepairStructureDeltaBody"]:
            raise ValueError("structure_delta has the wrong keys")
        resolved = raw_delta["resolved_rules"]
        introduced = raw_delta["introduced_rules"]
        for label, rules in (("resolved_rules", resolved), ("introduced_rules", introduced)):
            if not isinstance(rules, list) or not all(
                isinstance(rule, str) and rule in STRUCTURE_RULES for rule in rules
            ):
                raise ValueError(f"invalid {label}")
        attribution_cleared = data["attribution_cleared"]
        safe_to_apply = data["safe_to_apply"]
        if not isinstance(attribution_cleared, bool) or not isinstance(safe_to_apply, bool):
            raise ValueError("attribution_cleared and safe_to_apply must be booleans")
        return cls(
            request_id=request_id,
            repair_version=REPAIR_VERSION,
            segment_id=segment_id,
            repaired_target=repaired_target,
            target_revision_before=before_rev,
            target_revision_after=after_rev,
            term_effect=term_effect,
            structure_delta=TargetedRepairStructureDelta(
                resolved_rules=tuple(resolved),
                introduced_rules=tuple(introduced),
            ),
            attribution_cleared=attribution_cleared,
            safe_to_apply=safe_to_apply,
        )


# -- Request builders & batching ---------------------------------------------


def _normalize_segment(item: TargetedReviewSegment | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(item, TargetedReviewSegment):
        source, target, segment_id = item.source, item.target, item.segment_id
    elif isinstance(item, Mapping):
        allowed = WIRE_KEYS["TargetedReviewSegmentBody"] if "segment_id" in item else frozenset({"source", "target"})
        if set(item.keys()) != allowed:
            raise ValueError("targeted review segment has invalid keys")
        source, target, segment_id = item["source"], item["target"], item.get("segment_id")
    else:
        raise ValueError("targeted review segment must be a TargetedReviewSegment or mapping")
    if not _valid_str(source, MAX_SIDE_SCALARS) or not _valid_str(target, MAX_SIDE_SCALARS):
        raise ValueError("segment source/target must be strings of at most 2000 scalars without lone surrogates")
    out: dict[str, Any] = {"source": source, "target": target}
    if segment_id is not None:
        if not isinstance(segment_id, str) or _SEGMENT_ID.fullmatch(segment_id) is None:
            raise ValueError("invalid segment_id")
        out["segment_id"] = segment_id
    return out


def build_targets_request(
    direction: str,
    segments: Sequence[TargetedReviewSegment | Mapping[str, Any]],
) -> dict[str, Any]:
    """Validate and assemble a ``POST /v1/reviews/targets`` JSON request body."""
    if direction not in DIRECTIONS:
        raise ValueError("unsupported direction")
    if not isinstance(segments, Sequence) or isinstance(segments, (str, bytes)) or not 1 <= len(segments) <= MAX_SEGMENTS:
        raise ValueError("segments must contain 1 to 64 items")
    normalized: list[dict[str, Any]] = []
    ids: set[str] = set()
    total_scalars = 0
    for item in segments:
        seg = _normalize_segment(item)
        seg_id = seg.get("segment_id")
        if seg_id is not None:
            if seg_id in ids:
                raise ValueError("duplicate segment_id in targeted review request")
            ids.add(seg_id)
        total_scalars += len(seg["source"]) + len(seg["target"])
        normalized.append(seg)
    if total_scalars > MAX_TOTAL_SCALARS:
        raise ValueError("targeted review request exceeds 20,000 total scalars")
    return {
        "targets_version": TARGETS_VERSION,
        "direction": direction,
        "segments": normalized,
    }


def plan_target_batches(
    direction: str,
    items: Iterable[tuple[str, str, str]],
    max_bytes: int = BATCH_BYTES,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Split ``(segment_id, source, target)`` items into valid targeted-review batches."""
    if direction not in DIRECTIONS:
        raise ValueError("unsupported direction")
    empty_bytes = len(encode({"targets_version": TARGETS_VERSION, "direction": direction, "segments": []}))
    batches_out: list[dict[str, Any]] = []
    skipped: list[str] = []
    seen_ids: set[str] = set()
    current: list[dict[str, Any]] = []
    scalars = 0
    used = empty_bytes

    for segment_id, source, target in items:
        if (
            not isinstance(segment_id, str)
            or _SEGMENT_ID.fullmatch(segment_id) is None
            or segment_id in seen_ids
            or not _valid_str(source, MAX_SIDE_SCALARS)
            or not _valid_str(target, MAX_SIDE_SCALARS)
        ):
            skipped.append(str(segment_id))
            continue
        seg = {"segment_id": segment_id, "source": source, "target": target}
        seg_scalars = len(source) + len(target)
        seg_bytes = len(encode(seg))
        if empty_bytes + seg_bytes > max_bytes:
            skipped.append(segment_id)
            continue
        seen_ids.add(segment_id)
        if (
            len(current) >= MAX_SEGMENTS
            or scalars + seg_scalars > MAX_TOTAL_SCALARS
            or used + seg_bytes + (1 if current else 0) > max_bytes
        ):
            batches_out.append({"targets_version": TARGETS_VERSION, "direction": direction, "segments": current})
            current, scalars, used = [], 0, empty_bytes
        used += seg_bytes + (1 if current else 0)
        current.append(seg)
        scalars += seg_scalars

    if current:
        batches_out.append({"targets_version": TARGETS_VERSION, "direction": direction, "segments": current})
    return batches_out, skipped


def normalize_repair_edit(edit: TargetedRepairEdit | Mapping[str, Any]) -> TargetedRepairEdit:
    """Normalize a candidate repair edit from either dataclass or mapping form."""
    if isinstance(edit, TargetedRepairEdit):
        span = edit.target_span
        replacement = edit.replacement
    elif isinstance(edit, Mapping) and set(edit.keys()) == WIRE_KEYS["TargetedRepairEditBody"]:
        raw_span = edit["target_span"]
        if isinstance(raw_span, TargetedRepairSpan):
            span = raw_span
        elif isinstance(raw_span, Mapping) and set(raw_span.keys()) == WIRE_KEYS["TargetedRepairSpanBody"]:
            span = TargetedRepairSpan(
                start=raw_span["start"],
                end=raw_span["end"],
                text=raw_span["text"],
            )
        else:
            raise ValueError("invalid target_span")
        replacement = edit["replacement"]
    else:
        raise ValueError("invalid repair edit")
    if not (_is_int(span.start) and _is_int(span.end) and _valid_str(span.text)):
        raise ValueError("target_span fields have invalid types")
    if not _valid_str(replacement, MAX_REPLACEMENT_SCALARS):
        raise ValueError("replacement must be a string of at most 240 scalars")
    return TargetedRepairEdit(target_span=span, replacement=replacement)


def build_repair_preview_request(
    source: str,
    target: str,
    direction: str,
    edit: TargetedRepairEdit | Mapping[str, Any],
    *,
    segment_id: str | None = None,
) -> tuple[dict[str, Any], TargetedRepairEdit]:
    """Validate and build a ``POST /v1/reviews/repair-preview`` JSON body."""
    if direction not in DIRECTIONS:
        raise ValueError("unsupported direction")
    if not _valid_str(source, MAX_SIDE_SCALARS) or not _valid_str(target, MAX_SIDE_SCALARS):
        raise ValueError("source/target must be strings of at most 2000 scalars")
    normalized = normalize_repair_edit(edit)
    span = normalized.target_span
    if not (0 <= span.start <= span.end <= len(target)):
        raise ValueError("target_span is out of bounds")
    if span.end - span.start > MAX_SPAN_SCALARS:
        raise ValueError("target_span exceeds 200 scalars")
    if target[span.start : span.end] != span.text:
        raise ValueError("target_span text does not match target")
    repaired_len = len(target) - (span.end - span.start) + len(normalized.replacement)
    if repaired_len > MAX_SIDE_SCALARS:
        raise ValueError("repaired target exceeds 2000 scalars")
    body: dict[str, Any] = {
        "repair_version": REPAIR_VERSION,
        "source": source,
        "target": target,
        "direction": direction,
        "edit": {
            "target_span": {"start": span.start, "end": span.end, "text": span.text},
            "replacement": normalized.replacement,
        },
    }
    if segment_id is not None:
        if not isinstance(segment_id, str) or _SEGMENT_ID.fullmatch(segment_id) is None:
            raise ValueError("invalid segment_id")
        body["segment_id"] = segment_id
    return body, normalized


# -- Display formatting helpers ----------------------------------------------


def format_target_reasons(target: TargetedReviewTarget) -> str:
    """Format a targeted segment's priority and trigger reasons for tooltips."""
    labels = [strings.MANUSCRIPT_TARGET_REASONS.get(reason, reason) for reason in target.reasons]
    return strings.MANUSCRIPT_TARGET_TOOLTIP.format(
        priority=target.priority,
        reasons="、".join(labels),
    )


def format_repair_preview(preview: TargetedRepairPreviewResult) -> str:
    """Format a repair preview into a compact plain-text summary for the UI."""
    lines = [
        strings.MANUSCRIPT_REPAIR_PREVIEW_SAFE
        if preview.safe_to_apply
        else strings.MANUSCRIPT_REPAIR_PREVIEW_UNSAFE
    ]
    term_note = strings.MANUSCRIPT_TERM_EFFECT.get(preview.term_effect, "")
    if term_note:
        lines.append(term_note)
    if preview.new_layer1_issues:
        names = "、".join(strings.MANUSCRIPT_L1_RULES.get(rule, rule) for rule in preview.new_layer1_issues)
        lines.append(strings.MANUSCRIPT_REPAIR_PREVIEW_NEW_L1.format(rules=names))
    if preview.resolved_layer1_issues:
        names = "、".join(strings.MANUSCRIPT_L1_RULES.get(rule, rule) for rule in preview.resolved_layer1_issues)
        lines.append(strings.MANUSCRIPT_REPAIR_PREVIEW_RESOLVED_L1.format(rules=names))
    if preview.attribution_cleared:
        lines.append(strings.MANUSCRIPT_REPAIR_PREVIEW_ATTRIBUTION)
    return "\n".join(lines)
