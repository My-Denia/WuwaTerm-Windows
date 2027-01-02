"""Present the native manuscript's consistency findings and checked corrections.

Scans and proposals share the inspected links and rules. Offsets are Unicode scalars.
"""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from wuwaterm.native_kernel import require_native_module

from . import segmentation as seg
from .document.ownership import Document, edit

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


@dataclass(frozen=True)
class DocSpan:
    start: int
    end: int
    text: str


@dataclass(frozen=True)
class Occurrence:
    segment_index: int
    source_span: DocSpan | None
    target_span: DocSpan | None


@dataclass(frozen=True)
class RenderingVariant:
    key: str
    display: str
    count: int
    segment_indices: tuple[int, ...]
    occurrences: tuple[Occurrence, ...]


@dataclass(frozen=True)
class SourceInconsistencyIssue:
    kind: Literal["source_rendering_inconsistency"]
    id: str
    source: str
    source_key: str
    variants: tuple[RenderingVariant, ...]
    segment_indices: tuple[int, ...]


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
    segments: tuple[Occurrence, ...]


ConsistencyIssue = SourceInconsistencyIssue | PersonalDriftIssue


@dataclass(frozen=True)
class ConsistencyScanResult:
    issues: tuple[ConsistencyIssue, ...]
    inconsistencies: tuple[SourceInconsistencyIssue, ...]
    glossary_drifts: tuple[PersonalDriftIssue, ...]
    collisions: tuple[int, ...]
    scanned_segments: int
    truncated: bool = False
    snapshot: ConsistencyDraftSnapshot | None = field(default=None, repr=False, compare=False)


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
    """An immutable occurrence table, not a hash of the two editor strings."""

    document: Document = field(compare=False)
    direction: Direction
    revision: tuple[object, int]

    rules: tuple[str, tuple[_RuleMeta, ...]] | None = field(default=None, compare=False, repr=False)
    review: Any = field(default=None, compare=False, repr=False)
    positions: dict = field(default_factory=dict, compare=False, repr=False)

    def reviewed(self, rules: tuple[str, tuple[_RuleMeta, ...]]) -> ConsistencyDraftSnapshot:
        if rules == self.rules:
            return self
        if self.review is not None:
            return replace(self, rules=rules)
        try:
            links = self.document.review_links
        except ValueError as error:
            if str(error) != "obsolete manuscript revision":
                raise
            return replace(self, rules=rules, review=None, positions={})
        return replace(self, rules=rules, review=links, positions={row[0]: i for i, row in enumerate(links)})

    def inputs(self):
        # Native manuscript strings already contain only Unicode scalars.
        doc = self.document
        return {**json.loads(self.rules[0]), "segments": [
            {
                "source": doc.read_slice("source", a, b).replace("\0", ""),
                "target": doc.read_slice("target", x, y).replace("\0", ""),
                "protected": protected,
            }
            for _, (a, b), (x, y), protected in self.review
        ]}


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


@dataclass(frozen=True)
class ConsistencyPropagationPlan:
    request: ConsistencyPropagationRequest
    patches: tuple[ConsistencySegmentPatch, ...] = ()
    skipped_segments: tuple[ConsistencySkippedSegment, ...] = ()
    truncated: bool = False


@dataclass(frozen=True)
class ConsistencyPropagationPreview:
    """Immutable preview of deterministic cross-segment patches bound to one draft snapshot."""

    request: ConsistencyPropagationRequest
    source_label: str
    target_label: str
    snapshot: ConsistencyDraftSnapshot
    patches: tuple[ConsistencySegmentPatch, ...]
    skipped_segments: tuple[ConsistencySkippedSegment, ...]
    already_matching_count: int = 0
    truncated: bool = False
    official_collision: KnownOfficialTerm | None = None
    collision_state: Literal["checked", "checking", "failed", "unscheduled", "unready"] = "checked"
    stale: bool = False
    entry_id: str = ""
    plan: ConsistencyPropagationPlan | None = field(default=None, repr=False)

    def context(self, patch: ConsistencySegmentPatch) -> tuple[DocSpan | None, str, str]:
        """Resolve an excerpt only for a displayed row or an explicit jump."""
        draft = self.snapshot
        _, (s, e), (t, u), _ = draft.review[draft.positions[patch.segment_index]]
        source = draft.document.read_slice("source", s, e)
        span = _locate_doc_span(s, source, self.request.source)
        return (
            span,
            _context_excerpt(source, span.start - s, span.end - s) if span else "",
            _context_excerpt(draft.document.read_slice("target", t, u), patch.doc_span.start - t, patch.doc_span.end - t),
        )

    def checked_patches(
        self, selected: set[int], personal_terms: Sequence[PersonalTermRule | Mapping[str, Any]] | None,
        official_terms: OfficialTermIndex | Iterable[KnownOfficialTerm | Mapping[str, Any]] | None,
    ) -> tuple[ConsistencySegmentPatch, ...] | None:
        """Allow a subset of the original immutable plan, never a wider or modified selection."""
        if (not self.plan or self.plan.request is not self.request
                or self.request.expected_snapshot is not self.snapshot or self.plan.truncated):
            return None
        if self.snapshot.rules != _prepare_rules(
            self.snapshot.direction, personal_terms, official_terms,
            preferred_entry_id=self.entry_id if self.request.kind == "personal_glossary_drift" else "",
        ):
            return None
        if self.patches is not self.plan.patches:
            return None
        patches = tuple(p for p in self.patches if p.segment_index in selected)
        return patches if len(patches) == len(selected) else None


@dataclass(frozen=True)
class ConsistencyAppliedDraft:
    document: Document
    edits: list[tuple[str, int, int, int]]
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


_CONTROL_CHARS_RE = re.compile("[\u0000\ud800-\udfff]")


def clean_control_text(text: str) -> str:
    """Strip lone surrogates and NUL characters before crossing the PyO3 UTF-8 boundary."""
    if not text or not _CONTROL_CHARS_RE.search(text):
        return text
    return _CONTROL_CHARS_RE.sub("", text)


def _source_key(text: str) -> str:
    return " ".join(clean_control_text(text).split()).lower()


def _collision_key(surface: str) -> str:
    nfkc = unicodedata.normalize("NFKC", clean_control_text(surface))
    return "".join(nfkc.split()).casefold()


def _attr_or_key(obj: Any, name: str, default: Any = None) -> Any:
    return obj.get(name, default) if isinstance(obj, Mapping) else getattr(obj, name, default)


def _has_han(text: str) -> bool:
    return any("\u3400" <= ch <= "\u4dbf" or "\u4e00" <= ch <= "\u9fff" for ch in text)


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
    prompt_records: Iterable[Any] = (),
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

    for record in prompt_records:
        refs = _attr_or_key(record, "references")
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


def _prepare_rules(
    direction: Direction,
    personal_terms: Sequence[PersonalTermRule | Mapping[str, Any]] | None,
    official_terms: OfficialTermIndex | Iterable[KnownOfficialTerm | Mapping[str, Any]] | None,
    *,
    preferred_entry_id: str = "",
) -> tuple[str, tuple[_RuleMeta, ...]]:
    official_index = _coerce_official_index(official_terms)
    rules_meta: list[_RuleMeta] = []
    kernel_terms: list[dict[str, str]] = []
    seen_sources: dict[str, int] = {}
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

    for raw in personal_terms or ():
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
        if not source or not expected_target or not skey:
            continue
        index = seen_sources.get(skey)
        if index is not None and (not preferred_entry_id or e_id != preferred_entry_id):
            continue
        coll = find_official_term_collision(source, direction, official_index)
        if coll is not None:
            _add_official_pair(source, official_target_for_direction(coll, direction))
        kernel_kind: Literal["prefer", "avoid", "do_not_translate"] = (
            "do_not_translate" if e_kind == "do_not_translate" else "avoid" if e_kind == "avoid" else "prefer"
        )
        meta = _RuleMeta(e_id, source, raw_target, expected_target, e_kind, kernel_kind)
        term = {"direction": direction, "source": source, "target": raw_target, "kind": kernel_kind}
        if index is None:
            seen_sources[skey] = len(rules_meta)
            rules_meta.append(meta)
            kernel_terms.append(term)
        else:  # Disambiguate a duplicate without reordering unrelated terms.
            rules_meta[index] = meta
            kernel_terms[index] = term

    rules = {"direction": direction, "terms": kernel_terms, "official_pairs": official_pairs}
    return json.dumps(rules, ensure_ascii=False, separators=(",", ":")), tuple(rules_meta)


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


def _observed_span(base: int, raw: str, start: int, end: int) -> DocSpan:
    # If sanitizing a paste moved the offsets, highlight the original
    # passage rather than a different word at the cleaned position.
    if "\0" in raw:
        return DocSpan(base, base + len(raw), raw)
    return DocSpan(base + start, base + end, raw[start:end])


def scan_consistency_lqa(
    draft: ConsistencyDraftSnapshot,
    *,
    personal_terms: Sequence[PersonalTermRule | Mapping[str, Any]] | None = None,
    official_terms: OfficialTermIndex | Iterable[KnownOfficialTerm | Mapping[str, Any]] | None = None,
    previous: ConsistencyScanResult | None = None,
) -> ConsistencyScanResult:
    doc = draft.document
    rules = _prepare_rules(draft.direction, personal_terms, official_terms)
    if previous and previous.snapshot is not None and previous.snapshot.rules == rules:
        if previous.snapshot == draft:
            return previous
        if previous.snapshot.document.revision is draft.document.revision and previous.snapshot.direction == draft.direction:
            return replace(previous, snapshot=replace(previous.snapshot, document=draft.document, revision=draft.revision))
    if (draft.review is None and previous and previous.snapshot is not None
            and previous.snapshot.document.revision is draft.document.revision and previous.snapshot.review is not None):
        draft = replace(draft, rules=rules, review=previous.snapshot.review, positions=previous.snapshot.positions)
    else:
        draft = draft.reviewed(rules)
    review = draft.review
    if review is None:
        return replace(EMPTY_CONSISTENCY_SCAN, truncated=True, snapshot=draft)
    if not review:
        return EMPTY_CONSISTENCY_SCAN
    rules_meta = rules[1]
    request = json.dumps({**draft.inputs(), "include_positions": True}, ensure_ascii=False)
    response = json.loads(require_native_module().lqa_scan_v1_json(request))
    if not response["ok"]:
        return replace(EMPTY_CONSISTENCY_SCAN, truncated=True, snapshot=draft)
    data = response["data"]
    truncated = bool(data.get("truncated"))
    collisions = tuple(int(i) for i in (data.get("collisions") or ()))

    inconsistencies: list[SourceInconsistencyIssue] = []
    for skey, vmap in sorted(data["variants"].items()):
        if len(vmap) < 2:
            continue
        variants: list[RenderingVariant] = []
        issue_segs: set[int] = set()
        first = None
        for tkey, info in sorted(vmap.items(), key=lambda kv: (-kv[1]["count"], kv[1]["first_segment"], kv[0])):
            occs: list[Occurrence] = []
            seg_ids: set[int] = set()
            for pos, a, b, x, y in info["positions"]:
                index, (s, e), (t, u), _ = review[pos]
                source = doc.read_slice("source", s, e)
                seg_ids.add(index)
                if first is None or (pos, a) < first[:2]:
                    first = (pos, a, clean_control_text(source)[a:b])
                occs.append(Occurrence(
                    segment_index=index,
                    source_span=_observed_span(s, source, a, b),
                    target_span=_observed_span(t, doc.read_slice("target", t, u), x, y),
                ))
            issue_segs.update(seg_ids)
            variants.append(RenderingVariant(
                key=tkey, display=info["target"], count=info["count"],
                segment_indices=tuple(sorted(seg_ids)), occurrences=tuple(occs),
            ))
        inconsistencies.append(SourceInconsistencyIssue(
            kind="source_rendering_inconsistency",
            id=f"inconsistency:{skey}",
            source=first[2],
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
        drift_segs: list[Occurrence] = []
        seg_ids: list[int] = []
        for pos in pos_list:
            index, (s, e), (t, u), _ = review[pos]
            seg_ids.append(index)
            drift_segs.append(Occurrence(
                segment_index=index,
                source_span=_locate_doc_span(s, doc.read_slice("source", s, e), rule.source),
                target_span=DocSpan(t, u, doc.read_slice("target", t, u)),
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
        scanned_segments=len(review),
        truncated=truncated,
        snapshot=draft,
    )


def plan_consistency_propagation(
    draft: ConsistencyDraftSnapshot,
    request: ConsistencyPropagationRequest,
    *,
    personal_terms: Sequence[PersonalTermRule | Mapping[str, Any]] | None = None,
    official_terms: OfficialTermIndex | Iterable[KnownOfficialTerm | Mapping[str, Any]] | None = None,
) -> ConsistencyPropagationPlan:
    """Only a selection crosses the binding when the inspected rules still apply."""
    if request.expected_snapshot is not None and draft != request.expected_snapshot:
        return ConsistencyPropagationPlan(request, skipped_segments=(ConsistencySkippedSegment(0, "stale_selection"),))
    rules = _prepare_rules(
        draft.direction, personal_terms, official_terms,
        preferred_entry_id=request.entry_id if request.kind == "personal_glossary_drift" else "",
    )
    draft = draft.reviewed(rules)
    request = replace(request, expected_snapshot=draft)
    review = draft.review
    if not review:
        return ConsistencyPropagationPlan(request, truncated=review is None)
    rules_meta = rules[1]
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
        if live_rule is None:
            return ConsistencyPropagationPlan(request, skipped_segments=(
                ConsistencySkippedSegment(review[0][0], "stale_selection"),
            ))
        if live_rule.kernel_kind == "avoid":
            return ConsistencyPropagationPlan(request)
        replacement = live_rule.expected_target
    else:
        replacement = clean_control_text(request.chosen_target).strip()

    scope: str | list[int] = "matching"
    if request.segment_indices is not None:
        scope = sorted({draft.positions[i] for i in request.segment_indices if i in draft.positions})
        if not scope:
            return ConsistencyPropagationPlan(request)

    response = json.loads(require_native_module().lqa_plan_v1_json(json.dumps({
        "snapshot": draft.inputs(),
        "source": req_source, "replacement": replacement,
        "segment_indices": scope, "omit_expected_target": True,
    }, ensure_ascii=False)))
    if not response["ok"]:
        return ConsistencyPropagationPlan(request, truncated=True)
    data = response["data"]
    skipped = [
        ConsistencySkippedSegment(review[item["segment_index"]][0], item["reason"])
        for item in data["skipped"]
    ]
    doc = draft.document
    patches: list[ConsistencySegmentPatch] = []
    for item in data["patches"]:
        index, (s, e), (t, u), _ = review[item["segment_index"]]
        start, end = t + item["start"], t + item["end"]
        old = item["expected_slice"]
        # Native positions refer to this immutable snapshot. Never authorize
        # a cleaned-up paste at offsets in the original document.
        if ("\0" in doc.read_slice("source", s, e) or "\0" in doc.read_slice("target", t, u)
                or not t <= start < end <= u or doc.read_slice("target", start, end) != old):
            skipped.append(ConsistencySkippedSegment(index, "stale_selection"))
            continue
        patches.append(ConsistencySegmentPatch(index, DocSpan(start, end, old), item["replacement"]))
    return ConsistencyPropagationPlan(request, tuple(patches), tuple(skipped), data["truncated"])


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
    snapshot: ConsistencyDraftSnapshot,
    request: ConsistencyPropagationRequest,
    *,
    source_label: str = "",
    target_label: str = "",
    personal_terms: Sequence[PersonalTermRule | Mapping[str, Any]] | None = None,
    official_terms: OfficialTermIndex | Iterable[KnownOfficialTerm | Mapping[str, Any]] | None = None,
    collision_state: Literal["checked", "checking", "failed", "unscheduled", "unready"] = "checked",
) -> ConsistencyPropagationPreview:
    """Show the proposed patches and bind them to their originating document and rules."""
    direction = snapshot.direction
    resolved_source = source_label or request.source
    resolved_target = target_label or (
        request.expected_target if request.kind == "personal_glossary_drift" else request.chosen_target
    )
    official_index = _coerce_official_index(official_terms)
    official_collision = find_official_term_collision(request.source, direction, official_index)
    stale = request.expected_snapshot is not None and request.expected_snapshot != snapshot
    if stale or (collision_state != "checked" and official_collision is None):
        # A pending lookup cannot authorize any changes. Do not plan them until
        # it settles. A known collision still provides affected passage numbers.
        return ConsistencyPropagationPreview(
            request=request if stale else replace(request, expected_snapshot=snapshot),
            source_label=resolved_source,
            target_label=resolved_target,
            snapshot=snapshot,
            patches=(),
            skipped_segments=(ConsistencySkippedSegment(0, "stale_selection"),) if stale else (),
            official_collision=official_collision,
            collision_state=collision_state,
            stale=stale,
            entry_id=request.entry_id,
        )

    plan = plan_consistency_propagation(
        snapshot, request, personal_terms=personal_terms, official_terms=official_index,
    )
    snapshot = plan.request.expected_snapshot or snapshot
    already_matching = sum(1 for item in plan.skipped_segments if item.reason == "already_matches")
    actionable_skipped = tuple(
        item
        for item in plan.skipped_segments
        if item.reason not in ("already_matches", "not_applicable")
    )
    visible = official_collision is None and collision_state == "checked" and not plan.truncated
    return ConsistencyPropagationPreview(
        request=plan.request,
        plan=plan,
        source_label=resolved_source,
        target_label=resolved_target,
        snapshot=snapshot,
        patches=plan.patches if visible else (),
        skipped_segments=actionable_skipped,
        already_matching_count=already_matching,
        truncated=plan.truncated,
        official_collision=official_collision,
        collision_state=collision_state,
        stale=any(item.reason == "stale_selection" for item in actionable_skipped),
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
    pairs: Sequence[seg.SegmentPair], applied: Sequence[tuple[int, int, int]],
) -> tuple[int, ...]:
    """Review partitions may merge several units. Use the actual write spans."""
    matched: set[int] = set()
    for pair in pairs:
        if pair.status != seg.STATUS_READY:
            continue
        p_start, p_end = pair.target.core_start, pair.target.core_end
        for _, t_start, t_end in applied:
            if t_start < t_end:
                overlaps = t_start < p_end and p_start < t_end
            else:
                overlaps = p_start <= t_start <= p_end
            if overlaps:
                matched.add(int(pair.index))
                break
    return tuple(sorted(matched))


def apply_consistency_patches_to_draft(
    document: Document, patches: Sequence[ConsistencySegmentPatch],
) -> ConsistencyAppliedDraft:
    """One checked native transaction. A changed or overlapping range cancels it all."""
    ordered = sorted(patches, key=lambda p: p.doc_span.start, reverse=True)
    operations, edits = [], []
    prev = document.text_len("target")
    for patch in ordered:
        start, end = patch.doc_span.start, patch.doc_span.end
        if not 0 <= start <= end <= prev or document.read_slice("target", start, end) != patch.doc_span.text:
            return ConsistencyAppliedDraft(document, [], 0, ())
        operations.append({"side": "target", "start": start, "end": end, "text": patch.replacement})
        edits.append(("target", start, end, len(patch.replacement)))
        prev = start
    return ConsistencyAppliedDraft(
        document=edit(document, operations),
        edits=edits,
        applied_count=len(ordered),
        applied_segments=tuple(sorted(p.segment_index for p in ordered)),
        post_target_spans=post_apply_target_spans(ordered),
    )
