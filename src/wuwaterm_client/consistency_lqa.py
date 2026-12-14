"""Pure, zero-LLM client-side cross-segment consistency LQA scanner, safe
deterministic one-click propagator, and official-term collision helper.

Pure Python: no Qt, no HTTP, no third-party dependencies.
All text offsets are Unicode scalar indices (Python ``str`` indices).
"""
from __future__ import annotations

import re
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from . import manuscript as ms
from . import segmentation as seg
from .document_edits import AlignmentRemap, remap_splice

Direction = Literal["en", "zh"]
PersonalRuleKind = Literal["community_term", "preferred_term", "do_not_translate"]
ExtractedOrigin = Literal[
    "prompt_ref",
    "speaker",
    "quoted",
    "heading",
    "bracket",
    "proper_noun",
]
SkippedReason = Literal[
    "missing_segment",
    "already_matches",
    "not_found",
    "ambiguous",
    "overlap",
]

MAX_RENDERING_SIDE_SCALARS = 60

_CJK_RANGES: tuple[tuple[int, int], ...] = (
    (0x1100, 0x11FF),
    (0x2E80, 0x2FDF),
    (0x3005, 0x3007),
    (0x3021, 0x3029),
    (0x3038, 0x303B),
    (0x3041, 0x3096),
    (0x309D, 0x309F),
    (0x30A1, 0x30FA),
    (0x30FD, 0x30FF),
    (0x3105, 0x312F),
    (0x3131, 0x318E),
    (0x31A0, 0x31BF),
    (0x31F0, 0x31FF),
    (0x3200, 0x321E),
    (0x3220, 0x3247),
    (0x3260, 0x327E),
    (0x32D0, 0x32FE),
    (0x3300, 0x3357),
    (0x3400, 0x4DBF),
    (0x4E00, 0x9FFF),
    (0xA960, 0xA97C),
    (0xAC00, 0xD7A3),
    (0xD7B0, 0xD7C6),
    (0xD7CB, 0xD7FB),
    (0xF900, 0xFAFF),
    (0xFF66, 0xFF9D),
    (0xFFA0, 0xFFDC),
    (0x1B000, 0x1B16F),
    (0x1F200, 0x1F200),
    (0x20000, 0x2FA1F),
    (0x30000, 0x323AF),
)

_HAN_RANGES: tuple[tuple[int, int], ...] = (
    (0x3400, 0x4DBF),
    (0x4E00, 0x9FFF),
    (0xF900, 0xFAFF),
    (0x20000, 0x2FA1F),
    (0x30000, 0x323AF),
)

_WHITESPACE_RUN_RE = re.compile(r"\s+")
_HEADING_RE = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*?)[ \t]*#*[ \t]*$")
_LIST_MARKER_RE = re.compile(r"^[ \t]*(?:[-*+>]|[0-9]+[.)])[ \t]+")
_SENTENCE_PUNCT = frozenset("。！？!?；;\n\r")
_SPEAKER_BAD_PUNCT = frozenset("。！？.!?,，;；\n\r")
_SPEAKER_COLON_RE = re.compile(r"[:：]")
_SPEAKER_WRAPPERS: tuple[tuple[str, str], ...] = (
    ("【", "】"),
    ("[", "]"),
    ("「", "」"),
    ("『", "』"),
    ("《", "》"),
)
_QUOTED_SPAN_RE = re.compile(
    r'《([^《》\n]{1,40})》|「([^「」\n]{1,40})」|『([^『』\n]{1,40})』|“([^“”\n]{1,50})”|"([^"\n]{1,50})"'
)
_CAP_MULTIWORD_RE = re.compile(
    r"\b[A-Z][A-Za-z0-9'’.-]*(?:\s+(?:(?:of|the|and|in|on|at|to|for|de|la|du)\s+){0,2}[A-Z][A-Za-z0-9'’.-]*){1,4}\b"
)
_WHOLE_LINE_BRACKET_RE = re.compile(
    r"""^([^（(，。；：、,.!?！？「『“”"']{1,30}?)[ \t]*[（(]([^（）()，。；：、,.!?！？「『“”"']{1,30})[）)]$"""
)
_STRICT_TITLE_CONNECTORS: frozenset[str] = frozenset({"of", "the", "in", "on", "to", "for", "and"})
_STRICT_TITLE_CONNECTOR_SRC = "|".join(sorted(_STRICT_TITLE_CONNECTORS))
_ANNOTATED_LATIN_BRACKET_RE = re.compile(
    rf"(?:^|[^A-Za-z0-9])([A-Z][A-Za-z0-9'’\-]*(?:[ \t]+(?:[A-Z][A-Za-z0-9'’\-]*|{_STRICT_TITLE_CONNECTOR_SRC})){{0,5}})[ \t]*[（(]([\u4e00-\u9fff]{{1,12}})[）)]"
)
_LATIN_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9'’\-]*")
_PAREN_CONTENT_RE = re.compile(r"[（(][^()（）\n]*[)）]")

_ENGLISH_FUNCTION_WORDS: frozenset[str] = frozenset(
    """a about across after again against all along also although among an and another any are
    around as at be because before behind being below beside between beyond both but by can
    could despite did do does during each either else even every except far few for from
    further had has have he her here hers herself him himself his how however i if in inside
    into is it its itself just may me might more most much must my myself neither no nor not
    now of off on once only or other our ours ourselves out over own same she should since so
    some still such than that the their theirs them themselves then there these they this those
    though through thus to today too toward towards under unless until up upon us very was we
    were what when where whether which while who whom why will with within without would yet
    you your yours yourself yourselves""".split()
)

_NON_SPEAKER_LABELS: frozenset[str] = frozenset(
    {
        "note", "notes", "tip", "tips", "warning", "caution", "summary", "example", "examples",
        "effect", "effects", "description", "details", "title", "time", "date", "location",
        "condition", "target", "step", "steps", "reason", "result", "conclusion", "source",
        "translation", "context", "reference", "references", "status", "type", "kind", "mode",
        "注意", "提示", "警告", "说明", "效果", "简介", "备注", "总结", "示例", "例子",
        "标题", "时间", "日期", "地点", "条件", "目标", "步骤", "原因", "结果", "结论",
        "原文", "译文", "参考", "状态", "类型", "模式", "来源",
    }
)

_PROMPT_REF_PRIORITY: dict[str, int] = {
    "locked_term": 0,
    "user_glossary": 1,
    "dictionary_reference": 2,
    "domain_knowledge": 3,
}


# ---- Basic character & scalar helpers ----


def clean_control_text(text: str) -> str:
    """Strip lone surrogates and NUL characters."""
    if not text:
        return ""
    if "\u0000" not in text and not any(0xD800 <= ord(ch) <= 0xDFFF for ch in text):
        return text
    return "".join(ch for ch in text if ch != "\u0000" and not (0xD800 <= ord(ch) <= 0xDFFF))


def _is_cjk(ch: str) -> bool:
    code = ord(ch)
    return any(low <= code <= high for low, high in _CJK_RANGES)


def _has_han(text: str) -> bool:
    for ch in text:
        code = ord(ch)
        if any(low <= code <= high for low, high in _HAN_RANGES):
            return True
    return False


def _is_non_cjk_word(ch: str) -> bool:
    return (ch.isalnum() or ch == "_") and not _is_cjk(ch)


def _is_pure_number_or_punct(text: str) -> bool:
    return bool(text) and all(
        ch.isspace() or unicodedata.category(ch) == "Nd" or unicodedata.category(ch)[0] in ("P", "S")
        for ch in text
    )


def _is_preserved_numeral_or_marker(ch: str) -> bool:
    """Preserve Roman numerals/number forms, enclosed alphanumerics, and dingbat digits."""
    code = ord(ch)
    return (
        0x2150 <= code <= 0x218F
        or 0x2460 <= code <= 0x24FF
        or 0x2776 <= code <= 0x2793
    )


def normalize_source_key(text: str) -> str:
    """Normalize a source surface for cross-segment grouping."""
    cleaned = clean_control_text(text).strip()
    if not cleaned:
        return ""
    return _WHITESPACE_RUN_RE.sub(" ", cleaned).lower()


def normalize_target_key(text: str) -> str:
    """Normalize a target rendering for substantive inequality checks.

    Ignores case, punctuation/symbol-only differences, and outer/repeated spaces,
    while preserving Roman numerals, enclosed alphanumerics, and circled digits
    so Guard I/II/III or Stage 1/2 never fold together.
    """
    cleaned = clean_control_text(text).strip()
    if not cleaned:
        return ""
    out: list[str] = []
    for ch in cleaned:
        cat = unicodedata.category(ch)
        if cat[0] in ("P", "S") and not _is_preserved_numeral_or_marker(ch):
            out.append(" ")
        else:
            out.append(ch)
    stripped = _WHITESPACE_RUN_RE.sub(" ", "".join(out)).strip().lower()
    if stripped:
        return stripped
    return _WHITESPACE_RUN_RE.sub(" ", cleaned).lower()


# ---- Official-term collision helpers ----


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


def _collision_key(surface: str) -> str:
    return clean_control_text(surface).strip().lower()


def build_official_term_index(
    terms: Iterable[KnownOfficialTerm | Mapping[str, Any]] | None,
) -> OfficialTermIndex:
    """Build an O(1) lookup index of known official terms keyed by direction and casefolded surface."""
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
            zh_raw = str(raw.get("zh") or "")
            en_raw = str(raw.get("en") or "")
            src_raw = str(raw.get("source") or "")
            direction = raw.get("direction")
        zh = clean_control_text(zh_raw).strip()
        en = clean_control_text(en_raw).strip()
        source = clean_control_text(src_raw).strip()
        if not zh and not en and not source:
            continue
        term = KnownOfficialTerm(
            zh=zh,
            en=en,
            source=source,
            direction=direction if direction in ("en", "zh") else None,
        )
        pair_key = (zh.lower(), en.lower(), source.lower())
        if pair_key not in seen_pairs:
            seen_pairs.add(pair_key)
            deduped.append(term)
        if zh:
            k = zh.lower()
            prev = en_map.get(k)
            if prev is None or (not prev.en and en):
                en_map[k] = term
        if en:
            k = en.lower()
            prev = zh_map.get(k)
            if prev is None or (not prev.zh and zh):
                zh_map[k] = term
        if source and term.direction in ("en", "zh"):
            target_map = en_map if term.direction == "en" else zh_map
            k = source.lower()
            if k not in target_map:
                target_map[k] = term

    return OfficialTermIndex(by_direction={"en": en_map, "zh": zh_map}, terms=tuple(deduped))


def _coerce_official_index(
    official_terms: OfficialTermIndex | Iterable[KnownOfficialTerm | Mapping[str, Any]] | None,
) -> OfficialTermIndex:
    if official_terms is None:
        return _EMPTY_OFFICIAL_INDEX
    if isinstance(official_terms, OfficialTermIndex):
        return official_terms
    return build_official_term_index(official_terms)


def _attr_or_key(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def collect_session_official_terms(
    *,
    reports: Sequence[Mapping[str, Any]] | None = None,
    segments: Sequence[Mapping[str, Any]] | None = None,
    document_prompt_ref: Any = None,
    segment_prompt_refs: Mapping[int, Any] | None = None,
    lookup_matches: Iterable[Any] | None = None,
    extra_terms: Iterable[KnownOfficialTerm | Mapping[str, Any]] | None = None,
) -> OfficialTermIndex:
    """Extract known official dictionary terms already present in the current session."""
    collected: list[KnownOfficialTerm] = []

    if reports:
        for snap in reversed(reports):
            if not isinstance(snap, Mapping):
                continue
            direction = snap.get("direction")
            report = snap.get("report")
            if not isinstance(report, Mapping):
                continue
            for finding in report.get("findings") or ():
                if not isinstance(finding, Mapping):
                    continue
                candidates = finding.get("candidates") or ()
                if not candidates:
                    continue
                for cand in candidates:
                    if isinstance(cand, Mapping):
                        collected.append(
                            KnownOfficialTerm(zh=str(cand.get("zh") or ""), en=str(cand.get("en") or ""))
                        )
                span = finding.get("source_span")
                span_text = str(span.get("text") or "").strip() if isinstance(span, Mapping) else ""
                if span_text and isinstance(candidates[0], Mapping):
                    first = candidates[0]
                    collected.append(
                        KnownOfficialTerm(
                            zh=str(first.get("zh") or ""),
                            en=str(first.get("en") or ""),
                            source=span_text,
                            direction=direction if direction in ("en", "zh") else None,
                        )
                    )

    if segments:
        for rec in segments:
            if not isinstance(rec, Mapping):
                continue
            result = rec.get("result")
            if not isinstance(result, Mapping):
                continue
            for finding in result.get("findings") or ():
                if not isinstance(finding, Mapping):
                    continue
                for cand in finding.get("candidates") or ():
                    if isinstance(cand, Mapping):
                        collected.append(
                            KnownOfficialTerm(zh=str(cand.get("zh") or ""), en=str(cand.get("en") or ""))
                        )

    def push_prompt_ref_record(record: Any) -> None:
        if record is None:
            return
        refs = _attr_or_key(record, "references")
        if refs is None:
            return
        items = _attr_or_key(refs, "items") or ()
        for item in items:
            kind = str(_attr_or_key(item, "kind", "") or "")
            if kind not in ("locked_term", "dictionary_reference"):
                continue
            src = str(_attr_or_key(item, "source", "") or "").strip()
            zh = str(_attr_or_key(item, "zh", "") or "")
            en = str(_attr_or_key(item, "en", "") or "")
            direction: str | None = None
            if src:
                lower = src.lower()
                if zh and lower == zh.strip().lower():
                    direction = "en"
                elif en and lower == en.strip().lower():
                    direction = "zh"
                else:
                    direction = "en" if _has_han(src) else "zh"
            collected.append(KnownOfficialTerm(zh=zh, en=en, source=src, direction=direction))

    push_prompt_ref_record(document_prompt_ref)
    if segment_prompt_refs:
        for key in sorted(segment_prompt_refs):
            push_prompt_ref_record(segment_prompt_refs[key])

    if lookup_matches:
        for match in lookup_matches:
            zh = str(_attr_or_key(match, "zh", "") or "")
            en = str(_attr_or_key(match, "en", "") or "")
            if zh or en:
                collected.append(KnownOfficialTerm(zh=zh, en=en))

    if extra_terms:
        for term in extra_terms:
            if isinstance(term, KnownOfficialTerm):
                collected.append(term)
            elif isinstance(term, Mapping):
                collected.append(
                    KnownOfficialTerm(
                        zh=str(term.get("zh") or ""),
                        en=str(term.get("en") or ""),
                        source=str(term.get("source") or ""),
                        direction=term.get("direction"),
                    )
                )

    return build_official_term_index(collected)


def find_official_term_collision(
    source: str,
    direction: str,
    official_terms: OfficialTermIndex | Iterable[KnownOfficialTerm | Mapping[str, Any]] | None,
) -> KnownOfficialTerm | None:
    """Return colliding official term for ``source`` in ``direction`` (casefolded, trimmed), or None."""
    if not official_terms or direction not in ("en", "zh"):
        return None
    key = _collision_key(source)
    if not key:
        return None
    index = _coerce_official_index(official_terms)
    return index.by_direction[direction].get(key)


def official_target_for_direction(term: KnownOfficialTerm, direction: str) -> str:
    return (term.en if direction == "en" else term.zh).strip()


# ---- Surface span matching ----


@dataclass(frozen=True)
class TextSpan:
    start: int
    end: int
    text: str


def find_overlapping_scalar_spans(text: str, needle: str) -> list[TextSpan]:
    """Find all boundary-aware matches of ``needle`` in ``text``, including overlaps."""
    if not text or not needle:
        return []
    check_before = _is_non_cjk_word(needle[0])
    check_after = _is_non_cjk_word(needle[-1])
    pattern = re.compile(re.escape(needle), re.IGNORECASE)
    out: list[TextSpan] = []
    pos = 0
    limit = len(text)
    while pos <= limit:
        hit = pattern.search(text, pos)
        if hit is None:
            break
        start, end = hit.start(), hit.end()
        if end == start:
            break
        if not (
            (check_before and start > 0 and _is_non_cjk_word(text[start - 1]))
            or (check_after and end < limit and _is_non_cjk_word(text[end]))
        ):
            out.append(TextSpan(start=start, end=end, text=hit.group(0)))
        pos = start + 1
    return out


def find_scalar_spans(text: str, needle: str) -> list[TextSpan]:
    """Find non-overlapping boundary-aware matches of ``needle`` in ``text``."""
    if not text or not needle:
        return []
    check_before = _is_non_cjk_word(needle[0])
    check_after = _is_non_cjk_word(needle[-1])
    pattern = re.compile(re.escape(needle), re.IGNORECASE)
    out: list[TextSpan] = []
    pos = 0
    limit = len(text)
    while pos <= limit:
        hit = pattern.search(text, pos)
        if hit is None:
            break
        start, end = hit.start(), hit.end()
        if end == start:
            break
        if (check_before and start > 0 and _is_non_cjk_word(text[start - 1])) or (
            check_after and end < limit and _is_non_cjk_word(text[end])
        ):
            pos = start + 1
            continue
        out.append(TextSpan(start=start, end=end, text=hit.group(0)))
        pos = end
    return out


def surface_match_in_text(haystack: str, needle: str) -> str | None:
    """Return the first boundary-aware match of ``needle`` in ``haystack``, or None."""
    if not haystack or not needle:
        return None
    check_before = _is_non_cjk_word(needle[0])
    check_after = _is_non_cjk_word(needle[-1])
    pattern = re.compile(re.escape(needle), re.IGNORECASE)
    pos = 0
    limit = len(haystack)
    while pos <= limit:
        hit = pattern.search(haystack, pos)
        if hit is None:
            return None
        start, end = hit.start(), hit.end()
        if (check_before and start > 0 and _is_non_cjk_word(haystack[start - 1])) or (
            check_after and end < limit and _is_non_cjk_word(haystack[end])
        ):
            pos = start + 1
            continue
        return hit.group(0)
    return None


def has_surface_match(haystack: str, needle: str) -> bool:
    return surface_match_in_text(haystack, needle) is not None


# ---- Structural per-segment rendering candidate extractor (mirrors Web document-anchor) ----


@dataclass(frozen=True)
class ExtractedRenderingCandidate:
    source: str
    target: str
    origin: ExtractedOrigin


@dataclass(frozen=True)
class _QuoteSpan:
    text: str
    kind: Literal["book", "other"]
    standalone: bool


def _split_non_empty_lines(text: str) -> list[str]:
    return [line[:-1] if line.endswith("\r") else line for line in text.split("\n") if line.strip()]


def _extract_speaker_label(line: str, *, strip_list_marker: bool, is_latin_side: bool) -> str | None:
    if not line or "://" in line:
        return None
    prefix_end = 0
    if strip_list_marker:
        marker = _LIST_MARKER_RE.match(line)
        if marker:
            prefix_end = marker.end()
    colon = _SPEAKER_COLON_RE.search(line, prefix_end)
    if colon is None or colon.start() <= prefix_end:
        return None
    colon_idx = colon.start()
    if not line[colon_idx + 1:].strip():
        return None
    start = prefix_end
    while start < colon_idx and line[start].isspace():
        start += 1
    end = colon_idx
    while end > start and line[end - 1].isspace():
        end -= 1
    for opening, closing in _SPEAKER_WRAPPERS:
        if (
            end - start > len(opening) + len(closing)
            and line[start:start + len(opening)] == opening
            and line[end - len(closing):end] == closing
        ):
            start += len(opening)
            end -= len(closing)
            while start < end and line[start].isspace():
                start += 1
            while end > start and line[end - 1].isspace():
                end -= 1
            break
    label = line[start:end].strip()
    if not label or _is_pure_number_or_punct(label) or any(ch in _SPEAKER_BAD_PUNCT for ch in label):
        return None
    if label.lower() in _NON_SPEAKER_LABELS:
        return None
    if is_latin_side:
        if len(label) < 2 or len(label) > 40 or not any("A" <= ch <= "Z" for ch in label):
            return None
        words = label.split()
        if len(words) > 4:
            return None
        if len(words) == 1 and words[0].lower() in _ENGLISH_FUNCTION_WORDS:
            return None
    else:
        if len(label) < 1 or len(label) > 16:
            return None
    return label


def _is_proper_quoted_span(span: str, is_latin_side: bool) -> bool:
    trimmed = span.strip()
    if not trimmed or _is_pure_number_or_punct(trimmed) or any(ch in _SENTENCE_PUNCT for ch in trimmed):
        return False
    if trimmed.endswith(".") or ", " in trimmed or "，" in trimmed:
        return False
    length = len(trimmed)
    if length > MAX_RENDERING_SIDE_SCALARS:
        return False
    if is_latin_side:
        if length < 2 or length > 50:
            return False
        words = trimmed.split()
        if len(words) > 6:
            return False
        if len(words) == 1 and words[0].lower() in _ENGLISH_FUNCTION_WORDS:
            return False
    elif length < 1 or length > 24:
        return False
    return True


def _is_strict_latin_name(span: str, min_tokens: int = 1) -> bool:
    if _has_han(span):
        return False
    tokens = _LATIN_TOKEN_RE.findall(span)
    if len(tokens) < min_tokens or len(tokens) > 6:
        return False
    for idx, token in enumerate(tokens):
        if "'" in token or "’" in token:
            return False
        folded = token.lower()
        if idx == 0 or idx == len(tokens) - 1:
            if not ("A" <= token[0] <= "Z") or folded in _ENGLISH_FUNCTION_WORDS:
                return False
        elif folded in _STRICT_TITLE_CONNECTORS:
            continue
        elif not ("A" <= token[0] <= "Z") or folded in _ENGLISH_FUNCTION_WORDS:
            return False
    return True


def _extract_quoted_proper_spans(text: str, is_latin_side: bool) -> list[_QuoteSpan]:
    out: list[_QuoteSpan] = []
    for match in _QUOTED_SPAN_RE.finditer(text):
        inner = next((g for g in match.groups() if g is not None), "").strip()
        if not inner or not _is_proper_quoted_span(inner, is_latin_side):
            continue
        inner_offset = match.group(0).find(inner)
        if inner_offset < 0:
            continue
        span_start = match.start() + inner_offset
        span_end = span_start + len(inner)
        open_idx = span_start - 1
        while open_idx >= 0 and text[open_idx] in (" ", "\t"):
            open_idx -= 1
        close_idx = span_end
        while close_idx < len(text) and text[close_idx] in (" ", "\t"):
            close_idx += 1
        kind: Literal["book", "other"] = (
            "book" if (open_idx >= 0 and close_idx < len(text) and text[open_idx] == "《" and text[close_idx] == "》")
            else "other"
        )
        prefix = text[: open_idx if open_idx >= 0 else span_start]
        suffix = text[close_idx + 1:]
        remainder = (prefix + suffix).strip(" \t\r\n，。；！？.!?;：:")
        out.append(_QuoteSpan(text=inner, kind=kind, standalone=(remainder == "")))
    return out


def _has_quote_evidence(src: _QuoteSpan, tgt: _QuoteSpan) -> bool:
    if src.kind == "other" and tgt.kind == "other" and (src.standalone or tgt.standalone):
        return False
    return (
        src.kind == "book"
        or tgt.kind == "book"
        or _is_strict_latin_name(src.text, 2)
        or _is_strict_latin_name(tgt.text, 2)
    )


def _unique_quote_spans(items: Sequence[_QuoteSpan]) -> list[_QuoteSpan]:
    seen: set[str] = set()
    out: list[_QuoteSpan] = []
    for item in items:
        key = item.text.lower()
        if key not in seen:
            seen.add(key)
            out.append(item)
    return out


def _normalize_cap_multi_word(raw: str) -> str | None:
    words = raw.strip().split()
    while words and words[0].lower() in _ENGLISH_FUNCTION_WORDS:
        words.pop(0)
    while words and words[-1].lower() in _ENGLISH_FUNCTION_WORDS:
        words.pop()
    if len(words) < 2 or len(words) > 5:
        return None
    content_caps = 0
    for word in words:
        if word.lower() in _ENGLISH_FUNCTION_WORDS:
            continue
        if not ("A" <= word[0] <= "Z"):
            return None
        content_caps += 1
    if content_caps < 2:
        return None
    joined = " ".join(words)
    if len(joined) < 4 or len(joined) > MAX_RENDERING_SIDE_SCALARS:
        return None
    return joined


def _extract_cap_multi_word_nouns(text: str) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for match in _CAP_MULTIWORD_RE.finditer(text):
        normalized = _normalize_cap_multi_word(match.group(0))
        if not normalized:
            continue
        key = normalized.lower()
        if key not in seen:
            seen.add(key)
            out.append(normalized)
    return out


def _is_concise_non_sentence_phrase(text: str, max_scalars: int) -> bool:
    trimmed = text.strip()
    if not trimmed or _is_pure_number_or_punct(trimmed) or any(ch in _SENTENCE_PUNCT for ch in trimmed):
        return False
    if trimmed.endswith(".") or "，" in trimmed or ", " in trimmed:
        return False
    return len(trimmed) <= max_scalars


def _extract_heading_text(line: str) -> str | None:
    match = _HEADING_RE.match(line)
    if not match:
        return None
    text = match.group(2).strip()
    return text or None


def _whole_line_side_ok(token: str) -> bool:
    if not token:
        return False
    latin_tokens = _LATIN_TOKEN_RE.findall(token)
    if latin_tokens:
        return _is_strict_latin_name(" ".join(latin_tokens))
    return 1 <= len(token) <= 6


def _whole_line_bracket(line: str) -> tuple[str, str] | None:
    candidate = _LIST_MARKER_RE.sub("", line.strip())
    match = _WHOLE_LINE_BRACKET_RE.match(candidate)
    if not match:
        return None
    left, right = match.group(1).strip(), match.group(2).strip()
    if not _whole_line_side_ok(left) or not _whole_line_side_ok(right):
        return None
    return (left, right) if (left and right) else None


def _annotated_brackets(line: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for match in _ANNOTATED_LATIN_BRACKET_RE.finditer(line):
        latin = match.group(1)
        start = 0
        for tok in _LATIN_TOKEN_RE.finditer(latin):
            tok_text = tok.group(0)
            if "'" in tok_text or "’" in tok_text:
                break
            if tok_text.lower() not in _ENGLISH_FUNCTION_WORDS:
                break
            start = tok.end()
        candidate = latin[start:].strip(" \t")
        if _is_strict_latin_name(candidate):
            out.append((candidate, match.group(2)))
    return out


def extract_segment_rendering_candidates(
    source: str,
    target: str,
    direction: Direction,
    *,
    prompt_references: Sequence[Any] | None = None,
    known_by_source: Mapping[str, str] | None = None,
    include_known_hits: bool = True,
) -> list[ExtractedRenderingCandidate]:
    """Extract high-SNR structural rendering pairs from one translated segment."""
    source_text = clean_control_text(source)
    target_text = clean_control_text(target)
    if not source_text.strip() or not target_text.strip():
        return []

    out: list[ExtractedRenderingCandidate] = []
    local_known: dict[str, str] = {}
    known_map = known_by_source or {}

    def lookup_known(key: str) -> str | None:
        return local_known.get(key) or known_map.get(key)

    def record(src: str, tgt: str, origin: ExtractedOrigin) -> None:
        out.append(ExtractedRenderingCandidate(source=src, target=tgt, origin=origin))
        k = src.lower()
        if k not in local_known and k not in known_map:
            local_known[k] = tgt

    # 1. Verified prompt references
    if prompt_references:
        ranked: list[tuple[int, int, Any]] = []
        for idx, ref in enumerate(prompt_references):
            kind = str(_attr_or_key(ref, "kind", "") or "")
            prio = _PROMPT_REF_PRIORITY.get(kind)
            if prio is not None:
                ranked.append((prio, idx, ref))
        ranked.sort(key=lambda item: (item[0], item[1]))
        for _prio, _idx, ref in ranked:
            zh = str(_attr_or_key(ref, "zh", "") or "")
            en = str(_attr_or_key(ref, "en", "") or "")
            src_val = str(_attr_or_key(ref, "source", "") or "") or (zh if direction == "en" else en)
            tgt_val = en if direction == "en" else zh
            raw_src = clean_control_text(src_val).strip()
            raw_tgt = clean_control_text(tgt_val).strip()
            if not raw_src or not raw_tgt:
                continue
            if len(raw_src) > MAX_RENDERING_SIDE_SCALARS or len(raw_tgt) > MAX_RENDERING_SIDE_SCALARS:
                continue
            if has_surface_match(source_text, raw_src) and has_surface_match(target_text, raw_tgt):
                record(raw_src, raw_tgt, "prompt_ref")

    src_is_latin = direction == "zh"
    tgt_is_latin = direction == "en"
    src_lines = _split_non_empty_lines(source_text)
    tgt_lines = _split_non_empty_lines(target_text)
    same_line_count = bool(src_lines) and len(src_lines) == len(tgt_lines)

    # 2. Line-aligned speaker tags
    if same_line_count:
        for src_line, tgt_line in zip(src_lines, tgt_lines, strict=True):
            if (":" not in src_line and "：" not in src_line) or (":" not in tgt_line and "：" not in tgt_line):
                continue
            src_sp = _extract_speaker_label(src_line, strip_list_marker=True, is_latin_side=src_is_latin)
            tgt_sp = _extract_speaker_label(tgt_line, strip_list_marker=True, is_latin_side=tgt_is_latin)
            if src_sp and tgt_sp and len(src_sp) <= MAX_RENDERING_SIDE_SCALARS and len(tgt_sp) <= MAX_RENDERING_SIDE_SCALARS:
                record(src_sp, tgt_sp, "speaker")

    # 3. Line-aligned quoted and book-title proper nouns
    def pair_quoted_lists(raw_src: Sequence[_QuoteSpan], raw_tgt: Sequence[_QuoteSpan]) -> None:
        src_unique = _unique_quote_spans(raw_src)
        tgt_unique = _unique_quote_spans(raw_tgt)
        if not src_unique or not tgt_unique:
            return
        remaining_src: list[_QuoteSpan] = []
        consumed_targets: set[str] = set()
        for s in src_unique:
            known_tgt = lookup_known(s.text.lower())
            if known_tgt:
                hit = next((t for t in tgt_unique if t.text.lower() == known_tgt.lower()), None)
                if hit is not None:
                    if include_known_hits and _has_quote_evidence(s, hit):
                        record(s.text, hit.text, "quoted")
                    consumed_targets.add(hit.text.lower())
                    continue
            verbatim = next(
                (t for t in tgt_unique if t.text.lower() == s.text.lower() and t.text.lower() not in consumed_targets),
                None,
            )
            if verbatim is not None:
                if _has_quote_evidence(s, verbatim):
                    record(s.text, verbatim.text, "quoted")
                consumed_targets.add(verbatim.text.lower())
                continue
            remaining_src.append(s)
        remaining_tgt = [t for t in tgt_unique if t.text.lower() not in consumed_targets]
        if len(remaining_src) == 1 and len(remaining_tgt) == 1 and _has_quote_evidence(remaining_src[0], remaining_tgt[0]):
            record(remaining_src[0].text, remaining_tgt[0].text, "quoted")

    if same_line_count:
        for src_line, tgt_line in zip(src_lines, tgt_lines, strict=True):
            pair_quoted_lists(
                _extract_quoted_proper_spans(src_line, src_is_latin),
                _extract_quoted_proper_spans(tgt_line, tgt_is_latin),
            )

    # 4a. Heading-aligned short proper nouns
    if same_line_count:
        for src_line, tgt_line in zip(src_lines, tgt_lines, strict=True):
            if not src_line.lstrip().startswith("#") or not tgt_line.lstrip().startswith("#"):
                continue
            src_h = _extract_heading_text(src_line)
            tgt_h = _extract_heading_text(tgt_line)
            if not src_h or not tgt_h:
                continue
            if direction == "en":
                cap = _normalize_cap_multi_word(tgt_h)
                if cap and cap == tgt_h and _is_concise_non_sentence_phrase(src_h, 16) and _has_han(src_h):
                    record(src_h, tgt_h, "heading")
            else:
                cap = _normalize_cap_multi_word(src_h)
                if cap and cap == src_h and _is_concise_non_sentence_phrase(tgt_h, 16) and _has_han(tgt_h):
                    record(src_h, tgt_h, "heading")

    # 4b. Bracketed bilingual names
    if same_line_count:
        for src_line, tgt_line in zip(src_lines, tgt_lines, strict=True):
            if ("(" not in src_line and "（" not in src_line) and ("(" not in tgt_line and "（" not in tgt_line):
                continue
            src_whole = _whole_line_bracket(src_line)
            tgt_whole = _whole_line_bracket(tgt_line)
            if src_whole and tgt_whole:
                sl, sr_val = src_whole
                tl, tr_val = tgt_whole
                if sl == tl and sr_val != tr_val:
                    record(sr_val, tr_val, "bracket")
                elif sr_val == tr_val and sl != tl:
                    record(sl, tl, "bracket")
                elif sl == tr_val and sr_val == tl:
                    record(sl, tl, "bracket")
                continue
            src_ann = _annotated_brackets(src_line)
            tgt_ann = _annotated_brackets(tgt_line)
            matched_latin = {lat for lat, _ in src_ann if any(tl == lat for tl, _ in tgt_ann)}
            for src_lat, src_cjk in src_ann:
                if src_lat not in matched_latin:
                    continue
                for tgt_lat, tgt_cjk in tgt_ann:
                    if tgt_lat == src_lat and tgt_cjk != src_cjk:
                        record(src_cjk, tgt_cjk, "bracket")
            if src_ann and not tgt_ann:
                for lat, cjk in src_ann:
                    if has_surface_match(tgt_line, cjk):
                        record(lat, cjk, "bracket")
                    elif has_surface_match(tgt_line, lat):
                        record(cjk, lat, "bracket")
            elif tgt_ann and not src_ann:
                for lat, cjk in tgt_ann:
                    if has_surface_match(src_line, cjk):
                        record(cjk, lat, "bracket")
                    elif has_surface_match(src_line, lat):
                        record(lat, cjk, "bracket")

    # 4c. Capitalized multi-word proper nouns preserved verbatim
    if any("A" <= ch <= "Z" for ch in source_text):
        annotated_latins = {
            lat for line in src_lines for lat, _ in _annotated_brackets(line)
        } | {
            lat for line in tgt_lines for lat, _ in _annotated_brackets(line)
        }
        target_wo_parens = _PAREN_CONTENT_RE.sub(" ", target_text)
        for noun in _extract_cap_multi_word_nouns(source_text):
            if noun in annotated_latins:
                continue
            tgt_hit = surface_match_in_text(target_wo_parens, noun)
            if tgt_hit and len(tgt_hit) <= MAX_RENDERING_SIDE_SCALARS:
                record(noun, tgt_hit, "proper_noun")

    return out


# ---- Consistency LQA types ----


@dataclass(frozen=True)
class ConsistencySegment:
    index: int
    source: str
    target: str
    source_start: int
    source_end: int
    target_start: int
    target_end: int
    prompt_references: tuple[Any, ...] = ()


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
class RenderingVariantOccurrence:
    segment_index: int
    surfaces: tuple[str, ...]
    count: int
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
    kind: Literal["source_rendering_inconsistency", "repeat_segment_inconsistency"]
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
    observed_renderings: tuple[str, ...]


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
    repeat_inconsistencies: tuple[SourceInconsistencyIssue, ...]
    glossary_drifts: tuple[PersonalDriftIssue, ...]
    scanned_segments: int


EMPTY_CONSISTENCY_SCAN = ConsistencyScanResult(
    issues=(),
    inconsistencies=(),
    repeat_inconsistencies=(),
    glossary_drifts=(),
    scanned_segments=0,
)


@dataclass(frozen=True)
class ConsistencyPropagationRequest:
    kind: Literal["source_rendering_inconsistency", "repeat_segment_inconsistency", "personal_glossary_drift"]
    source: str
    chosen_target: str = ""
    entry_id: str = ""
    raw_target: str = ""
    expected_target: str = ""
    entry_kind: PersonalRuleKind = "community_term"
    segment_indices: tuple[int, ...] | None = None


@dataclass(frozen=True)
class ConsistencySkippedSegment:
    segment_index: int
    reason: SkippedReason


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


@dataclass(frozen=True)
class ConsistencyAppliedDraft:
    target: str
    alignments: list[dict[str, Any]] | None
    edits: list[tuple[str, int, int, int]]
    remap: AlignmentRemap
    applied_count: int
    applied_segments: tuple[int, ...]


@dataclass(frozen=True)
class ConsistencyPropagationResult:
    applied: int
    skipped: int
    applied_segments: tuple[int, ...]
    skipped_segments: tuple[ConsistencySkippedSegment, ...]
    rejected: bool = False
    edits: tuple[tuple[str, int, int, int], ...] = ()


# ---- Segment extraction ----


def _build_prompt_ref_lookup(
    records: Mapping[int, Any] | None,
) -> tuple[Mapping[int, Any], dict[str, tuple[Any, ...]]] | None:
    if not records:
        return None
    by_source_text: dict[str, tuple[Any, ...]] = {}
    for key in sorted(records):
        rec = records[key]
        if rec is None:
            continue
        refs = _attr_or_key(rec, "references")
        items = tuple(_attr_or_key(refs, "items") or ()) if refs is not None else ()
        src_text = str(_attr_or_key(rec, "source_text", "") or "")
        if items and src_text and src_text not in by_source_text:
            by_source_text[src_text] = items
    return records, by_source_text


def _resolve_prompt_refs_for_segment(
    source_text: str,
    index: int,
    lookup: tuple[Mapping[int, Any], dict[str, tuple[Any, ...]]] | None,
) -> tuple[Any, ...]:
    if lookup is None:
        return ()
    by_index, by_source_text = lookup
    direct = by_index.get(index)
    if direct is not None:
        direct_src = str(_attr_or_key(direct, "source_text", "") or "")
        refs = _attr_or_key(direct, "references")
        items = tuple(_attr_or_key(refs, "items") or ()) if refs is not None else ()
        if direct_src == source_text and items:
            return items
    return by_source_text.get(source_text, ())


def extract_consistency_segments(
    source: str,
    target: str,
    *,
    alignments: Sequence[Mapping[str, Any]] | None = None,
    segment_prompt_refs: Mapping[int, Any] | None = None,
) -> list[ConsistencySegment]:
    """Extract translated (source, target) segments with exact scalar coordinates.

    Preserves 1-to-1 paragraph granularity when paragraphs align (even under
    the 1,800-char segmentation ceiling) and honors explicit alignments when valid.
    """
    if not source.strip() or not target.strip():
        return []
    ref_lookup = _build_prompt_ref_lookup(segment_prompt_refs)

    if not alignments:
        s_ranges = seg._paragraph_ranges(source)
        t_ranges = seg._paragraph_ranges(target)
        if s_ranges and len(s_ranges) == len(t_ranges):
            out: list[ConsistencySegment] = []
            for idx, ((s_start, s_end), (t_start, t_end)) in enumerate(zip(s_ranges, t_ranges, strict=True)):
                cs, ce = seg._core(source, s_start, s_end)
                ts, te = seg._core(target, t_start, t_end)
                s_text = source[cs:ce]
                t_text = target[ts:te]
                if not s_text.strip() or not t_text.strip():
                    continue
                out.append(
                    ConsistencySegment(
                        index=idx,
                        source=s_text,
                        target=t_text,
                        source_start=cs,
                        source_end=ce,
                        target_start=ts,
                        target_end=te,
                        prompt_references=_resolve_prompt_refs_for_segment(s_text, idx, ref_lookup),
                    )
                )
            return out
    elif ms.valid_alignments(alignments, source, target):
        pairs = seg.pair_segments(source, target, alignments=alignments)
        has_gaps = any(p.status != seg.STATUS_READY for p in pairs)
        if not has_gaps:
            out = []
            for idx, entry in enumerate(alignments):
                t_span = entry.get("target")
                s_span = entry.get("source")
                if not isinstance(t_span, Mapping) or not isinstance(s_span, Mapping):
                    continue
                s_text = str(s_span.get("text") or "")
                t_text = str(t_span.get("text") or "")
                if not s_text.strip() or not t_text.strip():
                    continue
                out.append(
                    ConsistencySegment(
                        index=idx,
                        source=s_text,
                        target=t_text,
                        source_start=int(s_span["start"]),
                        source_end=int(s_span["end"]),
                        target_start=int(t_span["start"]),
                        target_end=int(t_span["end"]),
                        prompt_references=_resolve_prompt_refs_for_segment(s_text, idx, ref_lookup),
                    )
                )
            return out

    pairs = seg.pair_segments(source, target, alignments=alignments)
    out = []
    for pair in pairs:
        if pair.status != seg.STATUS_READY:
            continue
        s_text = source[pair.source.core_start:pair.source.core_end]
        t_text = target[pair.target.core_start:pair.target.core_end]
        if not s_text.strip() or not t_text.strip():
            continue
        out.append(
            ConsistencySegment(
                index=pair.index,
                source=s_text,
                target=t_text,
                source_start=pair.source.core_start,
                source_end=pair.source.core_end,
                target_start=pair.target.core_start,
                target_end=pair.target.core_end,
                prompt_references=_resolve_prompt_refs_for_segment(s_text, pair.index, ref_lookup),
            )
        )
    return out


# ---- Core 0-LLM consistency scanner ----


def _make_doc_span(seg_start: int, local_text: str, needle: str) -> DocSpan | None:
    hits = find_scalar_spans(local_text, needle)
    if hits:
        first = hits[0]
        return DocSpan(start=seg_start + first.start, end=seg_start + first.end, text=first.text)
    return _segment_fallback_span(seg_start, local_text)


def _segment_fallback_span(seg_start: int, local_text: str) -> DocSpan | None:
    if not local_text:
        return None
    return DocSpan(start=seg_start, end=seg_start + len(local_text), text=local_text)


@dataclass
class _SegmentSurfaceRecord:
    surfaces: list[str] = field(default_factory=list)
    surface_set: set[str] = field(default_factory=set)
    count: int = 0


@dataclass
class _VariantBucket:
    key: str
    surface_counts: dict[str, tuple[int, int]] = field(default_factory=dict)  # surface -> (count, first_seq)
    total_count: int = 0
    earliest_seg: int = 0
    by_segment: dict[int, _SegmentSurfaceRecord] = field(default_factory=dict)


@dataclass
class _SourceBucket:
    source_key: str
    source_counts: dict[str, tuple[int, int]] = field(default_factory=dict)
    variants: dict[str, _VariantBucket] = field(default_factory=dict)
    earliest_seg: int = 0


def _best_display_form(counts: Mapping[str, tuple[int, int]]) -> str:
    best = ""
    best_count = -1
    best_seq = 1 << 62
    for surface, (cnt, seq) in counts.items():
        if cnt > best_count or (cnt == best_count and seq < best_seq):
            best = surface
            best_count = cnt
            best_seq = seq
    return best


@dataclass
class _ExtractedCorpus:
    source_buckets: dict[str, _SourceBucket]
    segment_observed_renderings: dict[tuple[int, str], list[str]]
    doc_observed_renderings: dict[str, list[str]]
    pure_heading_segments: set[int]


def _collect_extracted_corpus(
    segments: Sequence[ConsistencySegment],
    direction: Direction,
) -> _ExtractedCorpus:
    source_buckets: dict[str, _SourceBucket] = {}
    segment_observed_renderings: dict[tuple[int, str], list[str]] = {}
    doc_observed_renderings: dict[str, list[str]] = {}
    pure_heading_segments: set[int] = set()
    seen_sources: dict[str, str] = {}
    seq = 0

    for seg_item in segments:
        candidates = extract_segment_rendering_candidates(
            seg_item.source,
            seg_item.target,
            direction,
            prompt_references=seg_item.prompt_references,
            known_by_source=seen_sources,
            include_known_hits=True,
        )
        if not candidates:
            continue

        if "\n" not in seg_item.source and any(c.origin == "heading" for c in candidates):
            pure_heading_segments.add(seg_item.index)

        structural_sources_in_seg: set[str] = set()
        for c in candidates:
            if c.origin != "prompt_ref":
                s_key = normalize_source_key(c.source)
                if s_key:
                    structural_sources_in_seg.add(s_key)

        for cand in candidates:
            src = clean_control_text(cand.source).strip()
            tgt = clean_control_text(cand.target).strip()
            src_key = normalize_source_key(src)
            tgt_key = normalize_target_key(tgt)
            if not src_key or not tgt_key:
                continue
            if cand.origin == "prompt_ref" and src_key in structural_sources_in_seg:
                continue

            seen_sources.setdefault(src.lower(), tgt)

            if cand.origin != "prompt_ref":
                seg_obs_key = (seg_item.index, src_key)
                seg_list = segment_observed_renderings.setdefault(seg_obs_key, [])
                if not any(existing.lower() == tgt.lower() for existing in seg_list):
                    seg_list.append(tgt)

                doc_list = doc_observed_renderings.setdefault(src_key, [])
                if not any(existing.lower() == tgt.lower() for existing in doc_list):
                    doc_list.append(tgt)

            seq += 1
            bucket = source_buckets.get(src_key)
            if bucket is None:
                bucket = _SourceBucket(source_key=src_key, earliest_seg=seg_item.index)
                source_buckets[src_key] = bucket
            elif seg_item.index < bucket.earliest_seg:
                bucket.earliest_seg = seg_item.index

            prev_s = bucket.source_counts.get(src)
            bucket.source_counts[src] = (prev_s[0] + 1, prev_s[1]) if prev_s else (1, seq)

            variant = bucket.variants.get(tgt_key)
            if variant is None:
                variant = _VariantBucket(key=tgt_key, earliest_seg=seg_item.index)
                bucket.variants[tgt_key] = variant
            elif seg_item.index < variant.earliest_seg:
                variant.earliest_seg = seg_item.index
            variant.total_count += 1

            prev_t = variant.surface_counts.get(tgt)
            variant.surface_counts[tgt] = (prev_t[0] + 1, prev_t[1]) if prev_t else (1, seq)

            seg_rec = variant.by_segment.get(seg_item.index)
            if seg_rec is None:
                seg_rec = _SegmentSurfaceRecord()
                variant.by_segment[seg_item.index] = seg_rec
            seg_rec.count += 1
            if tgt not in seg_rec.surface_set:
                seg_rec.surface_set.add(tgt)
                seg_rec.surfaces.append(tgt)

    return _ExtractedCorpus(
        source_buckets=source_buckets,
        segment_observed_renderings=segment_observed_renderings,
        doc_observed_renderings=doc_observed_renderings,
        pure_heading_segments=pure_heading_segments,
    )


def _collect_repeat_segment_buckets(
    segments: Sequence[ConsistencySegment],
    skip_segments: set[int],
) -> dict[str, _SourceBucket]:
    """Group repeated identical normalized source segments across >=2 translated segments."""
    buckets: dict[str, _SourceBucket] = {}
    seq = 0
    for seg_item in segments:
        if seg_item.index in skip_segments:
            continue
        if _is_pure_number_or_punct(seg_item.source):
            continue
        src_key = normalize_source_key(seg_item.source)
        tgt_key = normalize_target_key(seg_item.target)
        if not src_key or not tgt_key:
            continue
        seq += 1
        bucket = buckets.get(src_key)
        if bucket is None:
            bucket = _SourceBucket(source_key=src_key, earliest_seg=seg_item.index)
            buckets[src_key] = bucket
        prev_s = bucket.source_counts.get(seg_item.source)
        bucket.source_counts[seg_item.source] = (prev_s[0] + 1, prev_s[1]) if prev_s else (1, seq)

        variant = bucket.variants.get(tgt_key)
        if variant is None:
            variant = _VariantBucket(key=tgt_key, earliest_seg=seg_item.index)
            bucket.variants[tgt_key] = variant
        variant.total_count += 1
        prev_t = variant.surface_counts.get(seg_item.target)
        variant.surface_counts[seg_item.target] = (prev_t[0] + 1, prev_t[1]) if prev_t else (1, seq)

        seg_rec = variant.by_segment.get(seg_item.index)
        if seg_rec is None:
            seg_rec = _SegmentSurfaceRecord()
            variant.by_segment[seg_item.index] = seg_rec
        seg_rec.count += 1
        if seg_item.target not in seg_rec.surface_set:
            seg_rec.surface_set.add(seg_item.target)
            seg_rec.surfaces.append(seg_item.target)
    return buckets


def _build_inconsistency_issues(
    buckets: Mapping[str, _SourceBucket],
    seg_by_index: Mapping[int, ConsistencySegment],
    *,
    kind: Literal["source_rendering_inconsistency", "repeat_segment_inconsistency"],
    id_prefix: str,
    whole_segment_spans: bool = False,
) -> list[SourceInconsistencyIssue]:
    issues: list[SourceInconsistencyIssue] = []
    for bucket in buckets.values():
        if len(bucket.variants) < 2:
            continue
        source_display = _best_display_form(bucket.source_counts)
        variants: list[RenderingVariant] = []
        all_segs: set[int] = set()
        for v in bucket.variants.values():
            seg_entries = sorted(v.by_segment.items(), key=lambda kv: kv[0])
            seg_indices: list[int] = []
            occurrences: list[RenderingVariantOccurrence] = []
            for seg_idx, rec in seg_entries:
                seg_indices.append(seg_idx)
                all_segs.add(seg_idx)
                seg_item = seg_by_index.get(seg_idx)
                target_needle = rec.surfaces[0] if rec.surfaces else ""
                if seg_item is None:
                    src_span, tgt_span = None, None
                elif whole_segment_spans:
                    src_span = _segment_fallback_span(seg_item.source_start, seg_item.source)
                    tgt_span = _segment_fallback_span(seg_item.target_start, seg_item.target)
                else:
                    src_span = _make_doc_span(seg_item.source_start, seg_item.source, source_display)
                    tgt_span = _make_doc_span(seg_item.target_start, seg_item.target, target_needle)
                occurrences.append(
                    RenderingVariantOccurrence(
                        segment_index=seg_idx,
                        surfaces=tuple(rec.surfaces),
                        count=rec.count,
                        source_span=src_span,
                        target_span=tgt_span,
                    )
                )
            variants.append(
                RenderingVariant(
                    key=v.key,
                    display=_best_display_form(v.surface_counts),
                    count=v.total_count,
                    segment_indices=tuple(seg_indices),
                    occurrences=tuple(occurrences),
                )
            )
        variants.sort(key=lambda item: (-item.count, item.segment_indices[0]))
        issues.append(
            SourceInconsistencyIssue(
                kind=kind,
                id=f"{id_prefix}:{bucket.source_key}",
                source=source_display,
                source_key=bucket.source_key,
                variants=tuple(variants),
                segment_indices=tuple(sorted(all_segs)),
            )
        )
    issues.sort(key=lambda item: (item.segment_indices[0], item.source_key))
    return issues


@dataclass(frozen=True)
class _ActivePersonalRule:
    entry_id: str
    source: str
    source_lower: str
    source_key: str
    raw_target: str
    expected_target: str
    expected_key: str
    entry_kind: PersonalRuleKind


def _compile_personal_rules(
    entries: Sequence[PersonalTermRule | Mapping[str, Any]] | None,
    direction: Direction,
    official_index: OfficialTermIndex,
) -> list[_ActivePersonalRule]:
    if not entries:
        return []
    rules: list[_ActivePersonalRule] = []
    seen_sources: set[str] = set()
    for raw in entries:
        if isinstance(raw, PersonalTermRule):
            e_dir, e_id, e_src, e_tgt, e_kind = raw.direction, raw.id, raw.source, raw.target, raw.kind
        else:
            e_dir = raw.get("direction")
            e_id = str(raw.get("id") or "")
            e_src = str(raw.get("source") or "")
            e_tgt = str(raw.get("target") or "")
            e_kind = raw.get("kind")
        if e_dir != direction or e_kind not in ("community_term", "preferred_term", "do_not_translate"):
            continue
        source = clean_control_text(e_src).strip()
        raw_target = clean_control_text(e_tgt).strip()
        if not source or not raw_target:
            continue
        if find_official_term_collision(source, direction, official_index) is not None:
            continue
        source_key = normalize_source_key(source)
        if not source_key or source_key in seen_sources:
            continue
        seen_sources.add(source_key)
        expected_target = source if e_kind == "do_not_translate" else raw_target
        expected_key = normalize_target_key(expected_target)
        if not expected_key:
            continue
        rules.append(
            _ActivePersonalRule(
                entry_id=e_id,
                source=source,
                source_lower=source.lower(),
                source_key=source_key,
                raw_target=raw_target,
                expected_target=expected_target,
                expected_key=expected_key,
                entry_kind=e_kind,
            )
        )
    return rules


def _evaluate_personal_rule_segment(
    seg_item: ConsistencySegment,
    seg_source_lower: str,
    use_prefilter: bool,
    rule: _ActivePersonalRule,
) -> Literal["not_applicable", "satisfied", "drifted"]:
    if use_prefilter and rule.source_lower not in seg_source_lower:
        return "not_applicable"
    if not has_surface_match(seg_item.source, rule.source):
        return "not_applicable"
    if has_surface_match(seg_item.target, rule.expected_target):
        return "satisfied"
    if rule.entry_kind == "do_not_translate" and rule.raw_target != rule.source:
        if has_surface_match(seg_item.target, rule.raw_target):
            return "satisfied"
    return "drifted"


def scan_consistency_segments(
    segments: Sequence[ConsistencySegment],
    direction: Direction,
    *,
    personal_terms: Sequence[PersonalTermRule | Mapping[str, Any]] | None = None,
    official_terms: OfficialTermIndex | Iterable[KnownOfficialTerm | Mapping[str, Any]] | None = None,
) -> ConsistencyScanResult:
    """Run the 0-LLM cross-segment consistency scan over already-extracted segments."""
    if not segments:
        return EMPTY_CONSISTENCY_SCAN

    official_index = _coerce_official_index(official_terms)
    corpus = _collect_extracted_corpus(segments, direction)
    seg_by_index = {s.index: s for s in segments}

    inconsistencies = _build_inconsistency_issues(
        corpus.source_buckets,
        seg_by_index,
        kind="source_rendering_inconsistency",
        id_prefix="inconsistency",
        whole_segment_spans=False,
    )

    repeat_buckets = _collect_repeat_segment_buckets(segments, corpus.pure_heading_segments)
    repeat_inconsistencies = _build_inconsistency_issues(
        repeat_buckets,
        seg_by_index,
        kind="repeat_segment_inconsistency",
        id_prefix="repeat",
        whole_segment_spans=True,
    )

    glossary_drifts: list[PersonalDriftIssue] = []
    active_rules = _compile_personal_rules(personal_terms, direction, official_index)
    if active_rules:
        lowered_sources: list[tuple[str, bool]] = []
        for seg_item in segments:
            low = seg_item.source.lower()
            lowered_sources.append((low, len(low) == len(seg_item.source)))
        for rule in active_rules:
            drifted: list[PersonalDriftSegment] = []
            seg_indices: list[int] = []
            for seg_item, (seg_low, use_prefilter) in zip(segments, lowered_sources, strict=True):
                if _evaluate_personal_rule_segment(seg_item, seg_low, use_prefilter, rule) != "drifted":
                    continue
                observed = tuple(corpus.segment_observed_renderings.get((seg_item.index, rule.source_key), ()))
                tgt_span = (
                    _make_doc_span(seg_item.target_start, seg_item.target, observed[0])
                    if len(observed) == 1
                    else _segment_fallback_span(seg_item.target_start, seg_item.target)
                )
                drifted.append(
                    PersonalDriftSegment(
                        segment_index=seg_item.index,
                        source_span=_make_doc_span(seg_item.source_start, seg_item.source, rule.source),
                        target_span=tgt_span,
                        observed_renderings=observed,
                    )
                )
                seg_indices.append(seg_item.index)
            if drifted:
                glossary_drifts.append(
                    PersonalDriftIssue(
                        kind="personal_glossary_drift",
                        id=f"glossary:{rule.entry_id}",
                        entry_id=rule.entry_id,
                        source=rule.source,
                        raw_target=rule.raw_target,
                        expected_target=rule.expected_target,
                        entry_kind=rule.entry_kind,
                        segment_indices=tuple(seg_indices),
                        segments=tuple(drifted),
                    )
                )

    all_issues: list[ConsistencyIssue] = [*repeat_inconsistencies, *inconsistencies, *glossary_drifts]
    return ConsistencyScanResult(
        issues=tuple(all_issues),
        inconsistencies=tuple(inconsistencies),
        repeat_inconsistencies=tuple(repeat_inconsistencies),
        glossary_drifts=tuple(glossary_drifts),
        scanned_segments=len(segments),
    )


def scan_consistency_lqa(
    source: str,
    target: str,
    direction: Direction,
    *,
    alignments: Sequence[Mapping[str, Any]] | None = None,
    personal_terms: Sequence[PersonalTermRule | Mapping[str, Any]] | None = None,
    official_terms: OfficialTermIndex | Iterable[KnownOfficialTerm | Mapping[str, Any]] | None = None,
    segment_prompt_refs: Mapping[int, Any] | None = None,
) -> ConsistencyScanResult:
    """Run the full 0-LLM cross-segment consistency LQA scan directly on a draft."""
    if direction not in ("en", "zh"):
        return EMPTY_CONSISTENCY_SCAN
    segments = extract_consistency_segments(
        source,
        target,
        alignments=alignments,
        segment_prompt_refs=segment_prompt_refs,
    )
    return scan_consistency_segments(
        segments,
        direction,
        personal_terms=personal_terms,
        official_terms=official_terms,
    )


# ---- Safe deterministic one-click propagation ----


def _spans_overlap(a: TextSpan, b: TextSpan) -> bool:
    return a.start < b.end and b.start < a.end


def _locate_unique_safe_span(
    seg_item: ConsistencySegment,
    old_surface: str,
    replacement: str,
) -> tuple[DocSpan | None, SkippedReason | None]:
    candidates = find_overlapping_scalar_spans(seg_item.target, old_surface)
    if not candidates:
        return None, "not_found"

    existing_replacements = find_overlapping_scalar_spans(seg_item.target, replacement)
    if len(candidates) > 1:
        non_overlapping = [
            span for span in candidates
            if not any(_spans_overlap(span, rep) for rep in existing_replacements)
        ]
        if not non_overlapping:
            return None, "overlap"
        if len(non_overlapping) > 1:
            return None, "ambiguous"
        only = non_overlapping[0]
        if only.text == replacement:
            return None, "already_matches"
        return (
            DocSpan(
                start=seg_item.target_start + only.start,
                end=seg_item.target_start + only.end,
                text=only.text,
            ),
            None,
        )

    only = candidates[0]
    if any(_spans_overlap(only, rep) for rep in existing_replacements):
        return None, "overlap"
    if only.text == replacement:
        return None, "already_matches"
    return (
        DocSpan(
            start=seg_item.target_start + only.start,
            end=seg_item.target_start + only.end,
            text=only.text,
        ),
        None,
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
    segment_prompt_refs: Mapping[int, Any] | None = None,
) -> ConsistencyPropagationPlan:
    """Compute a deterministic propagation plan on the live draft without guessing."""
    if direction not in ("en", "zh"):
        return ConsistencyPropagationPlan(patches=(), applied_segments=(), skipped_segments=())
    segments = extract_consistency_segments(
        source,
        target,
        alignments=alignments,
        segment_prompt_refs=segment_prompt_refs,
    )
    if not segments:
        return ConsistencyPropagationPlan(patches=(), applied_segments=(), skipped_segments=())

    seg_by_index = {s.index: s for s in segments}
    allowed_segs = set(request.segment_indices) if request.segment_indices is not None else None
    patches: list[ConsistencySegmentPatch] = []
    applied_segments: list[int] = []
    skipped_segments: list[ConsistencySkippedSegment] = []

    if request.kind in ("source_rendering_inconsistency", "repeat_segment_inconsistency"):
        replacement = clean_control_text(request.chosen_target).strip()
        if not replacement:
            return ConsistencyPropagationPlan(patches=(), applied_segments=(), skipped_segments=())
        source_key = normalize_source_key(request.source)
        chosen_key = normalize_target_key(replacement)

        if request.kind == "source_rendering_inconsistency":
            corpus = _collect_extracted_corpus(segments, direction)
            bucket = corpus.source_buckets.get(source_key)
        else:
            corpus = _collect_extracted_corpus(segments, direction)
            repeat_buckets = _collect_repeat_segment_buckets(segments, corpus.pure_heading_segments)
            bucket = repeat_buckets.get(source_key)

        if bucket is None or len(bucket.variants) < 2 or chosen_key not in bucket.variants:
            return ConsistencyPropagationPlan(patches=(), applied_segments=(), skipped_segments=())

        old_surfaces_by_seg: dict[int, list[str]] = {}
        for variant_key, variant in bucket.variants.items():
            if variant_key == chosen_key:
                continue
            for seg_idx, rec in variant.by_segment.items():
                if allowed_segs is not None and seg_idx not in allowed_segs:
                    continue
                lst = old_surfaces_by_seg.setdefault(seg_idx, [])
                for s in rec.surfaces:
                    if not any(existing.lower() == s.lower() for existing in lst):
                        lst.append(s)

        for seg_idx in sorted(old_surfaces_by_seg):
            seg_item = seg_by_index.get(seg_idx)
            if seg_item is None:
                skipped_segments.append(ConsistencySkippedSegment(seg_idx, "missing_segment"))
                continue
            if request.kind == "repeat_segment_inconsistency":
                if seg_item.target == replacement:
                    skipped_segments.append(ConsistencySkippedSegment(seg_idx, "already_matches"))
                    continue
                patches.append(
                    ConsistencySegmentPatch(
                        segment_index=seg_idx,
                        doc_span=DocSpan(
                            start=seg_item.target_start,
                            end=seg_item.target_end,
                            text=seg_item.target,
                        ),
                        replacement=replacement,
                        old_surface=seg_item.target,
                    )
                )
                applied_segments.append(seg_idx)
                continue

            old_surfaces = old_surfaces_by_seg[seg_idx]
            if len(old_surfaces) != 1:
                skipped_segments.append(ConsistencySkippedSegment(seg_idx, "ambiguous"))
                continue
            old_surface = old_surfaces[0]
            doc_span, skip_reason = _locate_unique_safe_span(seg_item, old_surface, replacement)
            if doc_span is None:
                skipped_segments.append(ConsistencySkippedSegment(seg_idx, skip_reason or "not_found"))
                continue
            patches.append(
                ConsistencySegmentPatch(
                    segment_index=seg_idx,
                    doc_span=doc_span,
                    replacement=replacement,
                    old_surface=old_surface,
                )
            )
            applied_segments.append(seg_idx)

        return ConsistencyPropagationPlan(
            patches=tuple(patches),
            applied_segments=tuple(applied_segments),
            skipped_segments=tuple(skipped_segments),
        )

    # personal_glossary_drift propagation
    official_index = _coerce_official_index(official_terms)
    active_rules = _compile_personal_rules(personal_terms, direction, official_index)
    live_rule = next((r for r in active_rules if r.entry_id == request.entry_id), None)
    if live_rule is None:
        return ConsistencyPropagationPlan(patches=(), applied_segments=(), skipped_segments=())

    if (
        live_rule.source != clean_control_text(request.source).strip()
        or live_rule.raw_target != clean_control_text(request.raw_target).strip()
        or live_rule.expected_target != clean_control_text(request.expected_target).strip()
        or live_rule.entry_kind != request.entry_kind
    ):
        return ConsistencyPropagationPlan(patches=(), applied_segments=(), skipped_segments=())

    corpus = _collect_extracted_corpus(segments, direction)
    replacement = live_rule.expected_target
    doc_observed = [
        cand for cand in corpus.doc_observed_renderings.get(live_rule.source_key, ())
        if normalize_target_key(cand) != live_rule.expected_key
    ]

    for seg_item in segments:
        if allowed_segs is not None and seg_item.index not in allowed_segs:
            continue
        seg_low = seg_item.source.lower()
        verdict = _evaluate_personal_rule_segment(seg_item, seg_low, len(seg_low) == len(seg_item.source), live_rule)
        if verdict == "not_applicable":
            continue
        if verdict == "satisfied":
            if allowed_segs is not None:
                skipped_segments.append(ConsistencySkippedSegment(seg_item.index, "already_matches"))
            continue

        seg_observed = [
            cand for cand in corpus.segment_observed_renderings.get((seg_item.index, live_rule.source_key), ())
            if normalize_target_key(cand) != live_rule.expected_key
        ]
        old_surface: str | None = None
        if len(seg_observed) > 1:
            skipped_segments.append(ConsistencySkippedSegment(seg_item.index, "ambiguous"))
            continue
        if len(seg_observed) == 1:
            old_surface = seg_observed[0]
        elif live_rule.source_key != live_rule.expected_key and has_surface_match(seg_item.target, live_rule.source):
            old_surface = live_rule.source
        elif doc_observed:
            matching_doc = [c for c in doc_observed if has_surface_match(seg_item.target, c)]
            if len(matching_doc) > 1:
                skipped_segments.append(ConsistencySkippedSegment(seg_item.index, "ambiguous"))
                continue
            if len(matching_doc) == 1:
                old_surface = matching_doc[0]

        if not old_surface:
            skipped_segments.append(ConsistencySkippedSegment(seg_item.index, "not_found"))
            continue

        doc_span, skip_reason = _locate_unique_safe_span(seg_item, old_surface, replacement)
        if doc_span is None:
            skipped_segments.append(ConsistencySkippedSegment(seg_item.index, skip_reason or "not_found"))
            continue

        patches.append(
            ConsistencySegmentPatch(
                segment_index=seg_item.index,
                doc_span=doc_span,
                replacement=replacement,
                old_surface=old_surface,
            )
        )
        applied_segments.append(seg_item.index)

    return ConsistencyPropagationPlan(
        patches=tuple(patches),
        applied_segments=tuple(applied_segments),
        skipped_segments=tuple(skipped_segments),
    )


def apply_consistency_patches_to_draft(
    source: str,
    target: str,
    alignments: list[dict[str, Any]] | None,
    patches: Sequence[ConsistencySegmentPatch],
) -> ConsistencyAppliedDraft:
    """Apply non-overlapping target patches from right to left so earlier offsets stay exact."""
    if not patches:
        return ConsistencyAppliedDraft(
            target=target,
            alignments=alignments,
            edits=[],
            remap=AlignmentRemap(alignments),
            applied_count=0,
            applied_segments=(),
        )

    ordered = sorted(patches, key=lambda p: p.doc_span.start, reverse=True)
    current_target = target
    current_alignments = alignments
    invalidated: list[dict[str, Any]] = []
    emptied: list[dict[str, Any]] = []
    applied_segments: list[int] = []
    edits: list[tuple[str, int, int, int]] = []
    prev_start = len(target) + 1

    for patch in ordered:
        start, end = patch.doc_span.start, patch.doc_span.end
        if end > prev_start or start < 0 or end > len(current_target) or start > end:
            continue
        if current_target[start:end] != patch.doc_span.text:
            continue
        next_target = current_target[:start] + patch.replacement + current_target[end:]
        step_remap = remap_splice(
            current_alignments,
            "target",
            source,
            next_target,
            start,
            end,
            len(patch.replacement),
        )
        current_target = next_target
        current_alignments = step_remap.alignments
        invalidated.extend(step_remap.invalidated)
        emptied.extend(step_remap.emptied_targets)
        edits.append(("target", start, end, len(patch.replacement)))
        applied_segments.append(patch.segment_index)
        prev_start = start

    if not applied_segments:
        return ConsistencyAppliedDraft(
            target=target,
            alignments=alignments,
            edits=[],
            remap=AlignmentRemap(alignments),
            applied_count=0,
            applied_segments=(),
        )

    applied_segments.sort()
    return ConsistencyAppliedDraft(
        target=current_target,
        alignments=current_alignments,
        edits=edits,
        remap=AlignmentRemap(current_alignments, tuple(invalidated), tuple(emptied)),
        applied_count=len(applied_segments),
        applied_segments=tuple(applied_segments),
    )


__all__ = [
    "ConsistencyAppliedDraft",
    "ConsistencyIssue",
    "ConsistencyPropagationPlan",
    "ConsistencyPropagationRequest",
    "ConsistencyPropagationResult",
    "ConsistencyScanResult",
    "ConsistencySegment",
    "ConsistencySegmentPatch",
    "ConsistencySkippedSegment",
    "Direction",
    "DocSpan",
    "EMPTY_CONSISTENCY_SCAN",
    "ExtractedOrigin",
    "ExtractedRenderingCandidate",
    "KnownOfficialTerm",
    "OfficialTermIndex",
    "PersonalDriftIssue",
    "PersonalDriftSegment",
    "PersonalRuleKind",
    "PersonalTermRule",
    "RenderingVariant",
    "RenderingVariantOccurrence",
    "SkippedReason",
    "SourceInconsistencyIssue",
    "TextSpan",
    "apply_consistency_patches_to_draft",
    "build_official_term_index",
    "clean_control_text",
    "collect_session_official_terms",
    "extract_consistency_segments",
    "extract_segment_rendering_candidates",
    "find_official_term_collision",
    "find_overlapping_scalar_spans",
    "find_scalar_spans",
    "has_surface_match",
    "normalize_source_key",
    "normalize_target_key",
    "official_target_for_direction",
    "plan_consistency_propagation",
    "scan_consistency_lqa",
    "scan_consistency_segments",
    "surface_match_in_text",
]
