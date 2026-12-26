"""Thin PyO3 adapter for 0-LLM cross-segment consistency LQA (``consistency-lqa-v1``).

Delegates cross-segment variant scanning, personal-glossary drift detection,
official-collision blocking, and deterministic patch planning to the shared
Core Rust text kernel (``_wuwaterm_text_kernel``: ``lqa_scan_v1_json``,
``lqa_plan_v1_json``, ``anchor_extract_v1_json``).

Pure Python + native kernel: no Qt, no HTTP. All offsets are Unicode scalars.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, NamedTuple

from . import gc_pause
from . import manuscript as ms
from . import segmentation as seg
from .document_edits import AlignmentRemap, remap_splice
from wuwaterm.native_kernel import require_native_module

Direction = Literal["en", "zh"]
PersonalRuleKind = Literal["community_term", "preferred_term", "do_not_translate", "prefer", "avoid"]


@dataclass(frozen=True)
class KnownOfficialTerm:
    zh: str
    en: str
    source: str = ""
    direction: str | None = None


@dataclass(frozen=True)
class OfficialTermIndex:
    by_direction: dict[str, dict[str, KnownOfficialTerm]]
    terms: tuple[KnownOfficialTerm, ...]


_EMPTY_OFFICIAL_INDEX = OfficialTermIndex(by_direction={"en": {}, "zh": {}}, terms=())


@dataclass(frozen=True)
class PersonalTermRule:
    id: str
    source: str
    target: str
    direction: Direction
    kind: PersonalRuleKind


class ConsistencySegment(NamedTuple):
    index: int
    source: str
    target: str
    source_start: int
    source_end: int
    target_start: int
    target_end: int
    protected: bool = False
    ignored: bool = False


@dataclass(frozen=True)
class DocSpan:
    start: int
    end: int
    text: str


@dataclass(frozen=True)
class RenderingVariantOccurrence:
    segment_index: int
    source_span: DocSpan | None
    target_span: DocSpan | None


@dataclass(frozen=True)
class RenderingVariant:
    key: str
    display: str
    count: int
    segment_indices: tuple[int, ...]
    occurrences: tuple[RenderingVariantOccurrence, ...]


@dataclass(frozen=True)
class SourceInconsistencyIssue:
    kind: Literal["source_rendering_inconsistency"]
    id: str
    source: str
    source_key: str
    variants: tuple[RenderingVariant, ...]
    segment_indices: tuple[int, ...]


@dataclass(frozen=True)
class PersonalDriftSegment:
    segment_index: int
    source_span: DocSpan | None
    target_span: DocSpan | None


@dataclass(frozen=True)
class PersonalDriftIssue:
    kind: Literal["personal_glossary_drift"]
    id: str
    entry_id: str
    source: str
    raw_target: str
    expected_target: str
    entry_kind: PersonalRuleKind
    segment_indices: tuple[int, ...]
    segments: tuple[PersonalDriftSegment, ...]


ConsistencyIssue = SourceInconsistencyIssue | PersonalDriftIssue


@dataclass(frozen=True)
class ConsistencyScanResult:
    issues: tuple[ConsistencyIssue, ...]
    inconsistencies: tuple[SourceInconsistencyIssue, ...]
    glossary_drifts: tuple[PersonalDriftIssue, ...]
    collisions: tuple[int, ...]
    scanned_segments: int
    truncated: bool = False


EMPTY_CONSISTENCY_SCAN = ConsistencyScanResult(
    issues=(),
    inconsistencies=(),
    glossary_drifts=(),
    collisions=(),
    scanned_segments=0,
    truncated=False,
)


@dataclass(frozen=True)
class ConsistencyDraftSnapshot:
    """Exact draft identity bound to a rendered consistency scan and its unify actions."""

    document_revision: int | None
    direction: str
    source_sha256: str
    target_sha256: str
    alignments_sha256: str
    document_token: int | None = None
    protected_segments: tuple[int, ...] | None = None


def make_draft_snapshot(
    source: str,
    target: str,
    direction: str,
    alignments: Sequence[Mapping[str, Any]] | None = None,
    *,
    document_revision: int | None = None,
    document_token: int | None = None,
    protected_segments: Collection[int] | None = None,
) -> ConsistencyDraftSnapshot:
    """Build an immutable fingerprint of the draft state shown to the user."""
    src_hash = hashlib.sha256(source.encode("utf-8", errors="surrogatepass")).hexdigest()
    tgt_hash = hashlib.sha256(target.encode("utf-8", errors="surrogatepass")).hexdigest()
    align_raw = json.dumps(alignments, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    align_hash = hashlib.sha256(align_raw.encode("utf-8", errors="surrogatepass")).hexdigest()
    normalized_protected = (
        tuple(sorted({int(i) for i in protected_segments if not isinstance(i, bool)}))
        if protected_segments is not None
        else None
    )
    return ConsistencyDraftSnapshot(
        document_revision=document_revision,
        direction=direction,
        source_sha256=src_hash,
        target_sha256=tgt_hash,
        alignments_sha256=align_hash,
        document_token=document_token,
        protected_segments=normalized_protected,
    )


@dataclass(frozen=True)
class ConsistencyPropagationRequest:
    kind: Literal["source_rendering_inconsistency", "personal_glossary_drift"]
    source: str
    chosen_target: str = ""
    entry_id: str = ""
    raw_target: str = ""
    expected_target: str = ""
    entry_kind: PersonalRuleKind = "community_term"
    segment_indices: tuple[int, ...] | None = None
    expected_snapshot: ConsistencyDraftSnapshot | None = None


@dataclass(frozen=True)
class ConsistencySkippedSegment:
    segment_index: int
    reason: str


@dataclass(frozen=True)
class ConsistencySegmentPatch:
    segment_index: int
    doc_span: DocSpan
    replacement: str
    old_surface: str


@dataclass(frozen=True)
class ConsistencyPropagationPlan:
    patches: tuple[ConsistencySegmentPatch, ...]
    applied_segments: tuple[int, ...]
    skipped_segments: tuple[ConsistencySkippedSegment, ...]
    truncated: bool = False


@dataclass(frozen=True)
class ConsistencyPreviewItem:
    patch: ConsistencySegmentPatch
    source_span: DocSpan | None
    target_context: str
    source_context: str


@dataclass(frozen=True)
class ConsistencyPropagationPreview:
    """Immutable preview of deterministic cross-segment patches bound to one draft snapshot."""

    request: ConsistencyPropagationRequest
    source_label: str
    target_label: str
    snapshot: ConsistencyDraftSnapshot
    items: tuple[ConsistencyPreviewItem, ...]
    skipped_segments: tuple[ConsistencySkippedSegment, ...]
    already_matching_count: int = 0
    truncated: bool = False
    official_collision: KnownOfficialTerm | None = None
    collision_state: Literal["checked", "checking", "failed", "unscheduled", "unready"] = "checked"
    stale: bool = False
    entry_id: str = ""


@dataclass(frozen=True)
class ConsistencyAppliedDraft:
    target: str
    alignments: list[dict[str, Any]] | None
    edits: list[tuple[str, int, int, int]]
    remap: AlignmentRemap
    applied_count: int
    applied_segments: tuple[int, ...]
    post_target_spans: tuple[tuple[int, int, int], ...] = ()


@dataclass(frozen=True)
class ConsistencyPropagationResult:
    applied: int
    skipped: int
    applied_segments: tuple[int, ...]
    skipped_segments: tuple[ConsistencySkippedSegment, ...]
    rejected: bool = False
    truncated: bool = False
    edits: tuple[tuple[str, int, int, int], ...] = ()
    post_target_spans: tuple[tuple[int, int, int], ...] = ()


@dataclass(frozen=True)
class _RuleMeta:
    entry_id: str
    source: str
    raw_target: str
    expected_target: str
    entry_kind: PersonalRuleKind
    kernel_kind: Literal["prefer", "avoid", "do_not_translate"]


def _native_kernel() -> Any:
    return require_native_module()


_CONTROL_CHARS_RE = re.compile("[\u0000\ud800-\udfff]")
_WHITESPACE_STR = "".join(sorted(seg.WHITESPACE))


def clean_control_text(text: str) -> str:
    """Strip lone surrogates and NUL characters before crossing the PyO3 UTF-8 boundary."""
    if not text or not _CONTROL_CHARS_RE.search(text):
        return text
    return _CONTROL_CHARS_RE.sub("", text)


def _source_key(text: str) -> str:
    return " ".join(clean_control_text(text).split()).lower()


def _target_key(text: str) -> str:
    cleaned = clean_control_text(text)
    stripped = "".join(" " if unicodedata.category(ch)[0] in ("P", "S") else ch for ch in cleaned)
    return _source_key(stripped) or _source_key(cleaned)


def _collision_key(surface: str) -> str:
    nfkc = unicodedata.normalize("NFKC", clean_control_text(surface))
    return "".join(nfkc.split()).casefold()


def _attr_or_key(obj: Any, name: str, default: Any = None) -> Any:
    return obj.get(name, default) if isinstance(obj, Mapping) else getattr(obj, name, default)


def _has_han(text: str) -> bool:
    return any("\u3400" <= ch <= "\u4dbf" or "\u4e00" <= ch <= "\u9fff" for ch in text)


def _term_word_char(ch: str) -> bool:
    """Mirror the kernel's word class so a term hit keeps the same boundaries."""
    if ch.isascii():
        return ch.isalnum() or ch in "-'_"
    return (
        "\u00c0" <= ch <= "\u00d6"
        or "\u00d8" <= ch <= "\u00f6"
        or "\u00f8" <= ch <= "\u024f"
        or "\u1e00" <= ch <= "\u1eff"
        or ch == "\u2019"
    )


def _term_boundary(text: str, start: int, end: int) -> bool:
    hit = text[start:end]
    if not hit:
        return False
    if _term_word_char(hit[0]) and start > 0 and _term_word_char(text[start - 1]):
        return False
    return not (_term_word_char(hit[-1]) and end < len(text) and _term_word_char(text[end]))


def _ascii_fold(text: str) -> str:
    """ASCII-only case folding, mirroring the kernel's ``ascii_case_insensitive`` automaton."""
    return "".join(ch.lower() if "A" <= ch <= "Z" else ch for ch in text)


def _source_contains_term(text: str, term: str) -> bool:
    """Whether the kernel's term automaton would hit ``term`` in ``text``.

    The kernel builds its term automaton with ``ascii_case_insensitive`` over the raw
    term surfaces and keeps raw character boundaries (``scan.rs``), so there is no
    NFKC, full Unicode lowercasing or whitespace folding here. CJK terms match as
    plain substrings; ASCII terms keep word boundaries so ``cat`` does not match
    ``category``.

    The kernel reports ``ignored``/``protected``/``official_collision`` for a selected
    segment before it looks for the term, so selecting every segment would count
    unrelated paragraphs.
    """
    needle = _ascii_fold(clean_control_text(term).strip())
    if not needle:
        return False
    haystack = clean_control_text(text)
    folded = _ascii_fold(haystack)
    start = folded.find(needle)
    while start >= 0:
        if _term_boundary(haystack, start, start + len(needle)):
            return True
        start = folded.find(needle, start + 1)
    return False


def build_official_term_index(
    terms: Iterable[KnownOfficialTerm | Mapping[str, Any]] | None,
) -> OfficialTermIndex:
    """Build an O(1) lookup index of known official terms keyed by direction and collision key."""
    if not terms:
        return _EMPTY_OFFICIAL_INDEX
    en_map: dict[str, KnownOfficialTerm] = {}
    zh_map: dict[str, KnownOfficialTerm] = {}
    deduped: list[KnownOfficialTerm] = []
    seen_pairs: set[tuple[str, str, str]] = set()
    for raw in terms:
        if isinstance(raw, KnownOfficialTerm):
            zh_raw, en_raw, src_raw, direction = raw.zh, raw.en, raw.source, raw.direction
        else:
            zh_raw, en_raw = str(raw.get("zh") or ""), str(raw.get("en") or "")
            src_raw, direction = str(raw.get("source") or ""), raw.get("direction")
        zh, en, src = clean_control_text(zh_raw).strip(), clean_control_text(en_raw).strip(), clean_control_text(src_raw).strip()
        if not zh and not en and not src:
            continue
        term = KnownOfficialTerm(zh=zh, en=en, source=src, direction=direction if direction in ("en", "zh") else None)
        pair_key = (_collision_key(zh), _collision_key(en), _collision_key(src))
        if pair_key not in seen_pairs:
            seen_pairs.add(pair_key)
            deduped.append(term)
        if zh:
            k = _collision_key(zh)
            prev = en_map.get(k)
            if prev is None or (not prev.en and en):
                en_map[k] = term
        if en:
            k = _collision_key(en)
            prev = zh_map.get(k)
            if prev is None or (not prev.zh and zh):
                zh_map[k] = term
        if src and term.direction in ("en", "zh"):
            target_map = en_map if term.direction == "en" else zh_map
            target_map.setdefault(_collision_key(src), term)
    return OfficialTermIndex(by_direction={"en": en_map, "zh": zh_map}, terms=tuple(deduped))


def _coerce_official_index(
    official_terms: OfficialTermIndex | Iterable[KnownOfficialTerm | Mapping[str, Any]] | None,
) -> OfficialTermIndex:
    if official_terms is None:
        return _EMPTY_OFFICIAL_INDEX
    return official_terms if isinstance(official_terms, OfficialTermIndex) else build_official_term_index(official_terms)


def collect_session_official_terms(
    *,
    reports: Sequence[Mapping[str, Any]] | None = None,
    segments: Sequence[Mapping[str, Any]] | None = None,
    document_prompt_ref: Any = None,
    segment_prompt_refs: Mapping[int, Any] | None = None,
    lookup_matches: Iterable[Any] | None = None,
    extra_terms: Iterable[KnownOfficialTerm | Mapping[str, Any]] | None = None,
) -> OfficialTermIndex:
    """Collect known official dictionary pairs already present in the current session."""
    collected: list[KnownOfficialTerm] = []
    for snap in reversed(reports or ()):
        if not isinstance(snap, Mapping):
            continue
        direction = snap.get("direction")
        report = snap.get("report")
        if not isinstance(report, Mapping):
            continue
        for finding in report.get("findings") or ():
            cands = finding.get("candidates") or () if isinstance(finding, Mapping) else ()
            for cand in cands:
                if isinstance(cand, Mapping):
                    collected.append(KnownOfficialTerm(zh=str(cand.get("zh") or ""), en=str(cand.get("en") or "")))
            span = finding.get("source_span") if isinstance(finding, Mapping) else None
            span_text = str(span.get("text") or "").strip() if isinstance(span, Mapping) else ""
            if span_text and cands and isinstance(cands[0], Mapping):
                collected.append(KnownOfficialTerm(
                    zh=str(cands[0].get("zh") or ""),
                    en=str(cands[0].get("en") or ""),
                    source=span_text,
                    direction=direction if direction in ("en", "zh") else None,
                ))
    for rec in segments or ():
        result = rec.get("result") if isinstance(rec, Mapping) else None
        if not isinstance(result, Mapping):
            continue
        for finding in result.get("findings") or ():
            for cand in (finding.get("candidates") or () if isinstance(finding, Mapping) else ()):
                if isinstance(cand, Mapping):
                    collected.append(KnownOfficialTerm(zh=str(cand.get("zh") or ""), en=str(cand.get("en") or "")))

    def _push_ref(record: Any) -> None:
        refs = _attr_or_key(record, "references") if record is not None else None
        for item in (_attr_or_key(refs, "items") or () if refs is not None else ()):
            if str(_attr_or_key(item, "kind", "") or "") not in ("locked_term", "dictionary_reference"):
                continue
            src = str(_attr_or_key(item, "source", "") or "").strip()
            zh, en = str(_attr_or_key(item, "zh", "") or ""), str(_attr_or_key(item, "en", "") or "")
            d: str | None = None
            if src:
                k = _collision_key(src)
                d = "en" if (zh and k == _collision_key(zh)) else "zh" if (en and k == _collision_key(en)) else ("en" if _has_han(src) else "zh")
            collected.append(KnownOfficialTerm(zh=zh, en=en, source=src, direction=d))

    _push_ref(document_prompt_ref)
    for key in sorted(segment_prompt_refs or ()):
        _push_ref(segment_prompt_refs[key])  # type: ignore[index]
    for match in lookup_matches or ():
        zh, en = str(_attr_or_key(match, "zh", "") or ""), str(_attr_or_key(match, "en", "") or "")
        if zh or en:
            collected.append(KnownOfficialTerm(zh=zh, en=en))
    for term in extra_terms or ():
        if isinstance(term, KnownOfficialTerm):
            collected.append(term)
        elif isinstance(term, Mapping):
            collected.append(KnownOfficialTerm(
                zh=str(term.get("zh") or ""), en=str(term.get("en") or ""),
                source=str(term.get("source") or ""), direction=term.get("direction"),
            ))
    return build_official_term_index(collected)


def find_official_term_collision(
    source: str,
    direction: str,
    official_terms: OfficialTermIndex | Iterable[KnownOfficialTerm | Mapping[str, Any]] | None,
) -> KnownOfficialTerm | None:
    if not official_terms or direction not in ("en", "zh"):
        return None
    key = _collision_key(source)
    return _coerce_official_index(official_terms).by_direction[direction].get(key) if key else None


def official_target_for_direction(term: KnownOfficialTerm, direction: str) -> str:
    return (term.en if direction == "en" else term.zh).strip()


def _protected_target_spans(target: str, protected_paragraphs: Collection[int]) -> list[tuple[int, int]]:
    """Resolve 0-based target paragraph indices to exact Unicode scalar core spans."""
    if not protected_paragraphs or not target:
        return []
    t_ranges = seg._paragraph_ranges(target)
    spans: list[tuple[int, int]] = []
    for p_idx in protected_paragraphs:
        if isinstance(p_idx, int) and not isinstance(p_idx, bool) and 0 <= p_idx < len(t_ranges):
            cs, ce = seg._core(target, t_ranges[p_idx][0], t_ranges[p_idx][1])
            if cs < ce:
                spans.append((cs, ce))
    return spans


def _overlaps_any(start: int, end: int, spans: Sequence[tuple[int, int]]) -> bool:
    return any(start < span_end and span_start < end for span_start, span_end in spans)


def extract_consistency_segments(
    source: str,
    target: str,
    *,
    alignments: Sequence[Mapping[str, Any]] | None = None,
    protected_segments: Collection[int] = (),
) -> list[ConsistencySegment]:
    """Extract translated (source, target) segments with exact Unicode scalar coordinates.

    Preserves 1-to-1 paragraph granularity via the shared Rust kernel's
    ``paragraph_ranges`` when paragraphs align (even under the 1,800-char
    segmentation limit), honors valid explicit alignments, and falls back to
    ``pair_segments_with_gaps`` otherwise. ``protected_segments`` holds 0-based
    target paragraph indices and is mapped by target scalar overlap so explicit
    cross-paragraph or reordered alignments protect every overlapping segment.
    """
    if not source.strip() or not target.strip():
        return []
    protected_spans = _protected_target_spans(target, protected_segments)

    if not alignments:
        s_ranges = seg._paragraph_ranges(source)
        t_ranges = seg._paragraph_ranges(target)
        if s_ranges and len(s_ranges) == len(t_ranges):
            ws = _WHITESPACE_STR
            has_protected = bool(protected_spans)
            out: list[ConsistencySegment] = []
            for idx, ((s_start, s_end), (t_start, t_end)) in enumerate(zip(s_ranges, t_ranges, strict=True)):
                s_raw = source[s_start:s_end]
                s_left = s_raw.lstrip(ws)
                if not s_left:
                    continue
                s_text = s_left.rstrip(ws)
                if not s_text.strip():
                    continue
                t_raw = target[t_start:t_end]
                t_left = t_raw.lstrip(ws)
                if not t_left:
                    continue
                t_text = t_left.rstrip(ws)
                if not t_text.strip():
                    continue
                cs = s_start + len(s_raw) - len(s_left)
                ce = cs + len(s_text)
                ts = t_start + len(t_raw) - len(t_left)
                te = ts + len(t_text)
                out.append(ConsistencySegment(
                    index=idx, source=s_text, target=t_text,
                    source_start=cs, source_end=ce,
                    target_start=ts, target_end=te,
                    protected=_overlaps_any(ts, te, protected_spans) if has_protected else False,
                ))
            return out
    elif ms.valid_alignments(alignments, source, target):
        pairs, _ = seg.pair_segments_with_gaps(source, target, alignments=alignments)
        if all(p.status == seg.STATUS_READY for p in pairs):
            out = []
            for idx, entry in enumerate(alignments):
                s_span, t_span = entry.get("source"), entry.get("target")
                if not isinstance(s_span, Mapping) or not isinstance(t_span, Mapping):
                    continue
                s_text, t_text = str(s_span.get("text") or ""), str(t_span.get("text") or "")
                if not s_text.strip() or not t_text.strip():
                    continue
                ts, te = int(t_span["start"]), int(t_span["end"])
                out.append(ConsistencySegment(
                    index=idx, source=s_text, target=t_text,
                    source_start=int(s_span["start"]), source_end=int(s_span["end"]),
                    target_start=ts, target_end=te,
                    protected=_overlaps_any(ts, te, protected_spans),
                ))
            return out

    pairs, _ = seg.pair_segments_with_gaps(source, target, alignments=alignments)
    out = []
    for pair in pairs:
        if pair.status != seg.STATUS_READY:
            continue
        s_start, s_end = pair.source.core_start, pair.source.core_end
        t_start, t_end = pair.target.core_start, pair.target.core_end
        s_text, t_text = source[s_start:s_end], target[t_start:t_end]
        if not s_text.strip() or not t_text.strip():
            continue
        out.append(ConsistencySegment(
            index=pair.index, source=s_text, target=t_text,
            source_start=s_start, source_end=s_end,
            target_start=t_start, target_end=t_end,
            protected=_overlaps_any(t_start, t_end, protected_spans),
        ))
    return out


def _prepare_snapshot(
    segments: Sequence[ConsistencySegment],
    direction: Direction,
    personal_terms: Sequence[PersonalTermRule | Mapping[str, Any]] | None,
    official_terms: OfficialTermIndex | Iterable[KnownOfficialTerm | Mapping[str, Any]] | None,
    *,
    preferred_entry_id: str = "",
    texts_clean: bool = False,
) -> tuple[dict[str, Any], list[_RuleMeta], OfficialTermIndex]:
    official_index = _coerce_official_index(official_terms)
    rules_meta: list[_RuleMeta] = []
    kernel_terms: list[dict[str, str]] = []
    seen_sources: set[str] = set()
    official_pairs: list[list[str]] = []
    seen_official: set[tuple[str, str]] = set()

    def _add_official_pair(src: str, tgt: str) -> None:
        s_clean, t_clean = clean_control_text(src).strip(), clean_control_text(tgt).strip()
        if s_clean and (s_clean, t_clean) not in seen_official:
            seen_official.add((s_clean, t_clean))
            official_pairs.append([s_clean, t_clean])

    for term in official_index.terms:
        if direction == "en":
            if term.zh:
                _add_official_pair(term.zh, term.en)
            if term.source and term.direction == "en":
                _add_official_pair(term.source, term.en)
        else:
            if term.en:
                _add_official_pair(term.en, term.zh)
            if term.source and term.direction == "zh":
                _add_official_pair(term.source, term.zh)

    ordered_terms = list(personal_terms or ())
    if preferred_entry_id:
        ordered_terms.sort(
            key=lambda raw: 0
            if (raw.id if isinstance(raw, PersonalTermRule) else str(raw.get("id") or "")) == preferred_entry_id
            else 1
        )
    for raw in ordered_terms:
        if isinstance(raw, PersonalTermRule):
            e_dir, e_id, e_src, e_tgt, e_kind = raw.direction, raw.id, raw.source, raw.target, raw.kind
        else:
            e_dir, e_id = raw.get("direction"), str(raw.get("id") or "")
            e_src, e_tgt, e_kind = str(raw.get("source") or ""), str(raw.get("target") or ""), raw.get("kind")
        if e_dir != direction or e_kind not in ("community_term", "preferred_term", "do_not_translate", "prefer", "avoid"):
            continue
        source = clean_control_text(e_src).strip()
        raw_target = clean_control_text(e_tgt).strip()
        expected_target = source if e_kind == "do_not_translate" else raw_target
        skey = _source_key(source)
        if not source or not expected_target or not skey or skey in seen_sources:
            continue
        seen_sources.add(skey)
        coll = find_official_term_collision(source, direction, official_index)
        if coll is not None:
            _add_official_pair(source, official_target_for_direction(coll, direction))
        kernel_kind: Literal["prefer", "avoid", "do_not_translate"] = (
            "do_not_translate" if e_kind == "do_not_translate" else "avoid" if e_kind == "avoid" else "prefer"
        )
        rules_meta.append(_RuleMeta(e_id, source, raw_target, expected_target, e_kind, kernel_kind))
        kernel_terms.append({"direction": direction, "source": source, "target": raw_target, "kind": kernel_kind})

    snapshot = {
        "direction": direction,
        "segments": (
            [
                {"source": s.source, "target": s.target, "protected": s.protected, "ignored": s.ignored}
                for s in segments
            ]
            if texts_clean
            else [
                {
                    "source": clean_control_text(s.source),
                    "target": clean_control_text(s.target),
                    "protected": s.protected,
                    "ignored": s.ignored,
                }
                for s in segments
            ]
        ),
        "terms": kernel_terms,
        "official_pairs": official_pairs,
    }
    return snapshot, rules_meta, official_index


def _locate_doc_span(seg_start: int, text: str, needle: str) -> DocSpan | None:
    if not text:
        return None
    if needle:
        pos = text.find(needle)
        if pos < 0:
            pos = text.lower().find(needle.lower())
        if pos >= 0:
            return DocSpan(seg_start + pos, seg_start + pos + len(needle), text[pos : pos + len(needle)])
    return DocSpan(seg_start, seg_start + len(text), text)


def _extract_segment_pairs(segments: Sequence[ConsistencySegment]) -> list[list[tuple[str, str]]]:
    req = {"segments": [{"source_text": clean_control_text(s.source), "target_text": clean_control_text(s.target)} for s in segments]}
    resp = json.loads(_native_kernel().anchor_extract_v1_json(json.dumps(req, ensure_ascii=False)))
    if not resp.get("ok"):
        return [[] for _ in segments]
    return [[(str(p[0]), str(p[1])) for p in item.get("renderings") or ()] for item in resp["data"]]


def _fast_aligned_snapshot_segments(
    source: str,
    target: str,
    *,
    texts_clean: bool,
) -> list[dict[str, Any]] | None:
    """Direct segment dicts for the common 1-to-1 paragraph case with no alignments
    or protection, avoiding ``ConsistencySegment`` allocation unless issues exist."""
    s_ranges = seg._paragraph_ranges(source)
    t_ranges = seg._paragraph_ranges(target)
    if not s_ranges or len(s_ranges) != len(t_ranges):
        return None
    ws = _WHITESPACE_STR
    out: list[dict[str, Any]] = []
    for (s_start, s_end), (t_start, t_end) in zip(s_ranges, t_ranges, strict=True):
        s_text = source[s_start:s_end].strip(ws)
        if not s_text or not s_text.strip():
            continue
        t_text = target[t_start:t_end].strip(ws)
        if not t_text or not t_text.strip():
            continue
        if not texts_clean:
            s_text = clean_control_text(s_text)
            t_text = clean_control_text(t_text)
        out.append({"source": s_text, "target": t_text, "protected": False, "ignored": False})
    return out


def scan_consistency_lqa(
    source: str,
    target: str,
    direction: Direction,
    *,
    alignments: Sequence[Mapping[str, Any]] | None = None,
    personal_terms: Sequence[PersonalTermRule | Mapping[str, Any]] | None = None,
    official_terms: OfficialTermIndex | Iterable[KnownOfficialTerm | Mapping[str, Any]] | None = None,
    protected_segments: Collection[int] = (),
) -> ConsistencyScanResult:
    """Run the 0-LLM consistency scan via the shared Rust kernel ``lqa_scan_v1_json``."""
    with gc_pause.paused():
        texts_clean = not _CONTROL_CHARS_RE.search(source) and not _CONTROL_CHARS_RE.search(target)
        segments: list[ConsistencySegment] | None = None
        fast_segs: list[dict[str, Any]] | None = None
        if not alignments and not protected_segments and source.strip() and target.strip():
            fast_segs = _fast_aligned_snapshot_segments(source, target, texts_clean=texts_clean)
        if fast_segs is not None:
            if not fast_segs:
                return EMPTY_CONSISTENCY_SCAN
            snapshot, rules_meta, _ = _prepare_snapshot(
                (), direction, personal_terms, official_terms, texts_clean=texts_clean
            )
            snapshot["segments"] = fast_segs
            scanned_count = len(fast_segs)
        else:
            segments = extract_consistency_segments(
                source, target, alignments=alignments, protected_segments=protected_segments
            )
            if not segments:
                return EMPTY_CONSISTENCY_SCAN
            snapshot, rules_meta, _ = _prepare_snapshot(
                segments, direction, personal_terms, official_terms, texts_clean=texts_clean
            )
            scanned_count = len(segments)
        resp = json.loads(
            _native_kernel().lqa_scan_v1_json(
                json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))
            )
        )
    if not resp.get("ok"):
        return ConsistencyScanResult((), (), (), (), scanned_count, truncated=True)
    data = resp["data"]
    truncated = bool(data.get("truncated"))
    collisions = tuple(int(i) for i in (data.get("collisions") or ()))

    raw_variants: Mapping[str, Mapping[str, Mapping[str, Any]]] = data.get("variants") or {}
    conflicting_keys = {sk: vm for sk, vm in raw_variants.items() if isinstance(vm, Mapping) and len(vm) >= 2}
    raw_drifts = data.get("drifts") or {}
    if segments is None and (conflicting_keys or any(raw_drifts.values())):
        segments = extract_consistency_segments(
            source, target, alignments=alignments, protected_segments=protected_segments
        )
    per_seg_pairs = _extract_segment_pairs(segments) if conflicting_keys and segments is not None else []

    inconsistencies: list[SourceInconsistencyIssue] = []
    for skey, vmap in sorted(conflicting_keys.items()):
        display_source = skey
        occ_by_target: dict[str, list[tuple[int, str, str]]] = {}
        for pos, pairs in enumerate(per_seg_pairs):
            for s_surf, t_surf in pairs:
                if _source_key(s_surf) == skey:
                    if display_source == skey:
                        display_source = s_surf
                    occ_by_target.setdefault(_target_key(t_surf), []).append((pos, s_surf, t_surf))
        variants: list[RenderingVariant] = []
        issue_segs: set[int] = set()
        for tkey, info in sorted(vmap.items(), key=lambda kv: (-int(kv[1]["count"]), int(kv[1]["first_segment"]), kv[0])):
            disp = str(info["target"])
            first_pos = int(info["first_segment"])
            matched = occ_by_target.get(tkey) or []
            if not any(p == first_pos for p, _, _ in matched) and 0 <= first_pos < len(segments):
                matched = [(first_pos, display_source, disp), *matched]
            occs: list[RenderingVariantOccurrence] = []
            seg_ids: list[int] = []
            seen_pos: set[int] = set()
            for pos, s_surf, t_surf in matched:
                if pos in seen_pos or not (0 <= pos < len(segments)):
                    continue
                seen_pos.add(pos)
                seg_item = segments[pos]
                seg_ids.append(seg_item.index)
                issue_segs.add(seg_item.index)
                occs.append(RenderingVariantOccurrence(
                    segment_index=seg_item.index,
                    source_span=_locate_doc_span(seg_item.source_start, seg_item.source, s_surf),
                    target_span=_locate_doc_span(seg_item.target_start, seg_item.target, t_surf),
                ))
            variants.append(RenderingVariant(
                key=tkey, display=disp, count=int(info["count"]),
                segment_indices=tuple(sorted(seg_ids)), occurrences=tuple(occs),
            ))
        inconsistencies.append(SourceInconsistencyIssue(
            kind="source_rendering_inconsistency",
            id=f"inconsistency:{skey}",
            source=display_source,
            source_key=skey,
            variants=tuple(variants),
            segment_indices=tuple(sorted(issue_segs)),
        ))

    glossary_drifts: list[PersonalDriftIssue] = []
    for idx_str, pos_list in sorted((data.get("drifts") or {}).items(), key=lambda kv: int(kv[0])):
        idx = int(idx_str)
        if not (0 <= idx < len(rules_meta)) or not pos_list:
            continue
        rule = rules_meta[idx]
        drift_segs: list[PersonalDriftSegment] = []
        seg_ids: list[int] = []
        for pos in pos_list:
            if 0 <= int(pos) < len(segments):
                seg_item = segments[int(pos)]
                seg_ids.append(seg_item.index)
                drift_segs.append(PersonalDriftSegment(
                    segment_index=seg_item.index,
                    source_span=_locate_doc_span(seg_item.source_start, seg_item.source, rule.source),
                    target_span=_locate_doc_span(seg_item.target_start, seg_item.target, ""),
                ))
        if drift_segs:
            glossary_drifts.append(PersonalDriftIssue(
                kind="personal_glossary_drift",
                id=f"glossary:{rule.entry_id or idx}:{_source_key(rule.source)}",
                entry_id=rule.entry_id,
                source=rule.source,
                raw_target=rule.raw_target,
                expected_target=rule.expected_target,
                entry_kind=rule.entry_kind,
                segment_indices=tuple(sorted(seg_ids)),
                segments=tuple(drift_segs),
            ))

    issues: tuple[ConsistencyIssue, ...] = (*inconsistencies, *glossary_drifts)
    return ConsistencyScanResult(
        issues=issues,
        inconsistencies=tuple(inconsistencies),
        glossary_drifts=tuple(glossary_drifts),
        collisions=collisions,
        scanned_segments=scanned_count,
        truncated=truncated,
    )


def plan_consistency_propagation(
    source: str,
    target: str,
    direction: Direction,
    request: ConsistencyPropagationRequest,
    *,
    alignments: Sequence[Mapping[str, Any]] | None = None,
    personal_terms: Sequence[PersonalTermRule | Mapping[str, Any]] | None = None,
    official_terms: OfficialTermIndex | Iterable[KnownOfficialTerm | Mapping[str, Any]] | None = None,
    protected_segments: Collection[int] = (),
    document_revision: int | None = None,
    document_token: int | None = None,
) -> ConsistencyPropagationPlan:
    """Revalidate snapshot and plan deterministic patches via ``lqa_plan_v1_json``."""
    if request.expected_snapshot is not None:
        current = make_draft_snapshot(
            source,
            target,
            direction,
            alignments,
            document_revision=document_revision if request.expected_snapshot.document_revision is not None else None,
            document_token=document_token if request.expected_snapshot.document_token is not None else None,
            protected_segments=protected_segments if request.expected_snapshot.protected_segments is not None else None,
        )
        if current != request.expected_snapshot:
            return ConsistencyPropagationPlan((), (), (ConsistencySkippedSegment(0, "stale_selection"),))
    segments = extract_consistency_segments(source, target, alignments=alignments, protected_segments=protected_segments)
    if not segments:
        return ConsistencyPropagationPlan((), (), ())
    snapshot, rules_meta, _ = _prepare_snapshot(
        segments,
        direction,
        personal_terms,
        official_terms,
        preferred_entry_id=request.entry_id if request.kind == "personal_glossary_drift" else "",
    )
    req_source = clean_control_text(request.source).strip()
    if request.kind == "personal_glossary_drift":
        req_skey = _source_key(req_source)
        live_rule = next(
            (
                r for r in rules_meta
                if _source_key(r.source) == req_skey
                and (not request.entry_id or r.entry_id == request.entry_id)
                and r.expected_target == clean_control_text(request.expected_target).strip()
                and r.entry_kind == request.entry_kind
            ),
            None,
        )
        if live_rule is None or live_rule.kernel_kind == "avoid":
            return ConsistencyPropagationPlan((), (), (ConsistencySkippedSegment(segments[0].index, "stale_selection"),))
        replacement = live_rule.expected_target
    else:
        replacement = clean_control_text(request.chosen_target).strip()

    if request.segment_indices is not None:
        wanted = set(request.segment_indices)
        positions = [pos for pos, seg_item in enumerate(segments) if seg_item.index in wanted]
    elif req_source:
        # Only segments that actually mention the term: the kernel short-circuits
        # ignored/protected/official_collision before checking the source text.
        positions = [
            pos for pos, seg_item in enumerate(segments) if _source_contains_term(seg_item.source, req_source)
        ]
    else:
        positions = list(range(len(segments)))
    if not positions:
        return ConsistencyPropagationPlan((), (), ())

    payload = {
        "snapshot": snapshot,
        "source": req_source,
        "replacement": replacement,
        "segment_indices": positions,
    }
    resp = json.loads(_native_kernel().lqa_plan_v1_json(json.dumps(payload, ensure_ascii=False)))
    if not resp.get("ok"):
        code = str((resp.get("error") or {}).get("code") or "invalid_request")
        return ConsistencyPropagationPlan(
            (), (), tuple(ConsistencySkippedSegment(segments[p].index, code) for p in positions),
            truncated=(code == "request_limit"),
        )
    data = resp["data"]
    truncated = bool(data.get("truncated"))
    patches: list[ConsistencySegmentPatch] = []
    skipped = [
        ConsistencySkippedSegment(segments[int(item["segment_index"])].index, str(item["reason"]))
        for item in data.get("skipped") or ()
        if 0 <= int(item["segment_index"]) < len(segments)
    ]
    for item in data.get("patches") or ():
        pos = int(item["segment_index"])
        if not (0 <= pos < len(segments)):
            continue
        seg_item = segments[pos]
        local_start, local_end = int(item["start"]), int(item["end"])
        expected_slice = str(item["expected_slice"])
        expected_target = str(item["expected_target"])
        doc_start, doc_end = seg_item.target_start + local_start, seg_item.target_start + local_end
        if (
            seg_item.target != expected_target
            or seg_item.target[local_start:local_end] != expected_slice
            or target[doc_start:doc_end] != expected_slice
        ):
            skipped.append(ConsistencySkippedSegment(seg_item.index, "stale_selection"))
            continue
        patches.append(ConsistencySegmentPatch(
            segment_index=seg_item.index,
            doc_span=DocSpan(doc_start, doc_end, expected_slice),
            replacement=str(item["replacement"]),
            old_surface=expected_slice,
        ))
    return ConsistencyPropagationPlan(
        patches=tuple(patches),
        applied_segments=tuple(sorted(p.segment_index for p in patches)),
        skipped_segments=tuple(skipped),
        truncated=truncated,
    )


def _context_excerpt(text: str, start: int, end: int, radius: int = 24) -> str:
    if not text:
        return ""
    s = max(0, min(start, len(text)))
    e = max(s, min(end, len(text)))
    left = max(0, s - radius)
    right = min(len(text), e + radius)
    excerpt = text[left:right].replace("\r\n", " ↵ ").replace("\n", " ↵ ").replace("\r", " ↵ ")
    prefix = "…" if left > 0 else ""
    suffix = "…" if right < len(text) else ""
    return f"{prefix}{excerpt}{suffix}"


def build_consistency_preview(
    source: str,
    target: str,
    direction: Direction,
    request: ConsistencyPropagationRequest,
    *,
    source_label: str = "",
    target_label: str = "",
    alignments: Sequence[Mapping[str, Any]] | None = None,
    personal_terms: Sequence[PersonalTermRule | Mapping[str, Any]] | None = None,
    official_terms: OfficialTermIndex | Iterable[KnownOfficialTerm | Mapping[str, Any]] | None = None,
    protected_segments: Collection[int] = (),
    document_revision: int | None = None,
    document_token: int | None = None,
    collision_state: Literal["checked", "checking", "failed", "unscheduled", "unready"] = "checked",
) -> ConsistencyPropagationPreview:
    """Build an immutable preview over the exact same deterministic planner used at apply time."""
    snapshot = make_draft_snapshot(
        source,
        target,
        direction,
        alignments,
        document_revision=document_revision,
        document_token=document_token,
        protected_segments=protected_segments,
    )
    resolved_source = source_label or request.source
    resolved_target = target_label or (
        request.expected_target if request.kind == "personal_glossary_drift" else request.chosen_target
    )
    official_index = _coerce_official_index(official_terms)
    official_collision = find_official_term_collision(request.source, direction, official_index)
    stale = False
    if request.expected_snapshot is not None:
        comparable_snapshot = make_draft_snapshot(
            source,
            target,
            direction,
            alignments,
            document_revision=(
                document_revision if request.expected_snapshot.document_revision is not None else None
            ),
            document_token=document_token if request.expected_snapshot.document_token is not None else None,
            protected_segments=(
                protected_segments if request.expected_snapshot.protected_segments is not None else None
            ),
        )
        stale = request.expected_snapshot != comparable_snapshot
    if stale:
        return ConsistencyPropagationPreview(
            request=request,
            source_label=resolved_source,
            target_label=resolved_target,
            snapshot=snapshot,
            items=(),
            skipped_segments=(ConsistencySkippedSegment(0, "stale_selection"),),
            official_collision=official_collision,
            collision_state=collision_state,
            stale=True,
            entry_id=request.entry_id,
        )

    bound_request = ConsistencyPropagationRequest(
        kind=request.kind,
        source=request.source,
        chosen_target=request.chosen_target,
        entry_id=request.entry_id,
        raw_target=request.raw_target,
        expected_target=request.expected_target,
        entry_kind=request.entry_kind,
        segment_indices=request.segment_indices,
        expected_snapshot=snapshot,
    )
    segments = extract_consistency_segments(
        source, target, alignments=alignments, protected_segments=protected_segments
    )
    seg_by_index = {seg_item.index: seg_item for seg_item in segments}
    plan = plan_consistency_propagation(
        source,
        target,
        direction,
        bound_request,
        alignments=alignments,
        personal_terms=personal_terms,
        official_terms=official_index,
        protected_segments=protected_segments,
        document_revision=document_revision,
        document_token=document_token,
    )
    already_matching = sum(1 for item in plan.skipped_segments if item.reason == "already_matches")
    actionable_skipped = tuple(
        item
        for item in plan.skipped_segments
        if item.reason not in ("already_matches", "not_applicable")
    )
    preview_items: list[ConsistencyPreviewItem] = []
    if official_collision is None and collision_state == "checked" and not plan.truncated:
        for patch in plan.patches:
            seg_item = seg_by_index.get(patch.segment_index)
            if seg_item is not None:
                local_start = patch.doc_span.start - seg_item.target_start
                local_end = patch.doc_span.end - seg_item.target_start
                target_ctx = _context_excerpt(seg_item.target, local_start, local_end)
                source_span = _locate_doc_span(seg_item.source_start, seg_item.source, request.source)
                source_ctx = (
                    _context_excerpt(
                        seg_item.source,
                        source_span.start - seg_item.source_start,
                        source_span.end - seg_item.source_start,
                    )
                    if source_span is not None
                    else _context_excerpt(seg_item.source, 0, len(seg_item.source))
                )
            else:
                target_ctx = _context_excerpt(target, patch.doc_span.start, patch.doc_span.end)
                source_span = None
                source_ctx = ""
            preview_items.append(ConsistencyPreviewItem(
                patch=patch,
                source_span=source_span,
                target_context=target_ctx,
                source_context=source_ctx,
            ))
    return ConsistencyPropagationPreview(
        request=bound_request,
        source_label=resolved_source,
        target_label=resolved_target,
        snapshot=snapshot,
        items=tuple(preview_items),
        skipped_segments=actionable_skipped,
        already_matching_count=already_matching,
        truncated=plan.truncated,
        official_collision=official_collision,
        collision_state=collision_state,
        stale=False,
        entry_id=request.entry_id,
    )


def post_apply_target_spans(
    patches: Sequence[ConsistencySegmentPatch],
) -> tuple[tuple[int, int, int], ...]:
    """Return ``(segment_index, post_start, post_end)`` in the post-apply target."""
    ordered = sorted(patches, key=lambda p: p.doc_span.start)
    delta = 0
    out: list[tuple[int, int, int]] = []
    for patch in ordered:
        post_start = patch.doc_span.start + delta
        post_end = post_start + len(patch.replacement)
        out.append((patch.segment_index, post_start, post_end))
        delta += len(patch.replacement) - (patch.doc_span.end - patch.doc_span.start)
    return tuple(out)


def map_lqa_segments_to_review_pairs(
    source: str,
    target: str,
    *,
    applied_lqa_segments: Collection[int] = (),
    applied_target_spans: Sequence[tuple[int, int]] = (),
    alignments: Sequence[Mapping[str, Any]] | None = None,
    pairs: Sequence[Any] | None = None,
) -> tuple[int, ...]:
    """Map changed LQA segment indices or post-apply target spans onto review pair indices."""
    resolved_pairs = (
        list(pairs)
        if pairs is not None
        else seg.pair_segments_with_gaps(source, target, alignments=alignments)[0]
    )
    if not resolved_pairs:
        return ()
    target_spans: list[tuple[int, int]] = [
        (int(start), int(end)) for start, end in applied_target_spans
    ]
    if not target_spans and applied_lqa_segments:
        wanted = set(applied_lqa_segments)
        for seg_item in extract_consistency_segments(source, target, alignments=alignments):
            if seg_item.index in wanted:
                target_spans.append((seg_item.target_start, seg_item.target_end))
    if not target_spans:
        return ()
    matched: set[int] = set()
    for pair in resolved_pairs:
        if pair.status != seg.STATUS_READY:
            continue
        p_start, p_end = pair.target.core_start, pair.target.core_end
        for t_start, t_end in target_spans:
            if t_start < t_end:
                overlaps = t_start < p_end and p_start < t_end
            else:
                overlaps = p_start <= t_start <= p_end
            if overlaps:
                matched.add(int(pair.index))
                break
    return tuple(sorted(matched))


def apply_consistency_patches_to_draft(
    source: str,
    target: str,
    alignments: list[dict[str, Any]] | None,
    patches: Sequence[ConsistencySegmentPatch],
) -> ConsistencyAppliedDraft:
    """Apply non-overlapping target patches right-to-left while remapping explicit alignments."""
    if not patches:
        return ConsistencyAppliedDraft(target, alignments, [], AlignmentRemap(alignments), 0, (), ())
    ordered = sorted(patches, key=lambda p: p.doc_span.start, reverse=True)
    current_target, current_alignments = target, alignments
    invalidated: list[dict[str, Any]] = []
    emptied: list[dict[str, Any]] = []
    applied_patches: list[ConsistencySegmentPatch] = []
    edits: list[tuple[str, int, int, int]] = []
    prev_start = len(target) + 1
    if not current_alignments:
        for patch in ordered:
            start, end = patch.doc_span.start, patch.doc_span.end
            if end > prev_start or start < 0 or end > len(target) or start > end:
                continue
            if target[start:end] != patch.doc_span.text:
                continue
            edits.append(("target", start, end, len(patch.replacement)))
            applied_patches.append(patch)
            prev_start = start
        if not applied_patches:
            return ConsistencyAppliedDraft(target, alignments, [], AlignmentRemap(alignments), 0, (), ())
        pieces: list[str] = []
        cursor = 0
        for patch in reversed(applied_patches):
            pieces.append(target[cursor:patch.doc_span.start])
            pieces.append(patch.replacement)
            cursor = patch.doc_span.end
        pieces.append(target[cursor:])
        current_target = "".join(pieces)
    else:
        for patch in ordered:
            start, end = patch.doc_span.start, patch.doc_span.end
            if end > prev_start or start < 0 or end > len(current_target) or start > end:
                continue
            if current_target[start:end] != patch.doc_span.text:
                continue
            next_target = current_target[:start] + patch.replacement + current_target[end:]
            step_remap = remap_splice(
                current_alignments, "target", source, next_target, start, end, len(patch.replacement)
            )
            current_target, current_alignments = next_target, step_remap.alignments
            invalidated.extend(step_remap.invalidated)
            emptied.extend(step_remap.emptied_targets)
            edits.append(("target", start, end, len(patch.replacement)))
            applied_patches.append(patch)
            prev_start = start
        if not applied_patches:
            return ConsistencyAppliedDraft(target, alignments, [], AlignmentRemap(alignments), 0, (), ())
    applied_segments = sorted(p.segment_index for p in applied_patches)
    return ConsistencyAppliedDraft(
        target=current_target,
        alignments=current_alignments,
        edits=edits,
        remap=AlignmentRemap(current_alignments, tuple(invalidated), tuple(emptied)),
        applied_count=len(applied_segments),
        applied_segments=tuple(applied_segments),
        post_target_spans=post_apply_target_spans(applied_patches),
    )
