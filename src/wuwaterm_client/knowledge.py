"""Client side of Core's ``knowledge-retrieval-v1`` and ``prompt-references-v1`` wire contracts.

Standard library only so the manuscript controller, translation runner, API
client and pure contract tests can import this module without Qt or HTTP.
"""

from __future__ import annotations

import dataclasses
import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

CAPABILITY_KNOWLEDGE_RETRIEVAL = "knowledge-retrieval-v1"
CAPABILITY_PROMPT_REFERENCES = "prompt-references-v1"
CAPABILITY_USER_MEMORY_CONTEXT = "user-memory-context-v1"
CAPABILITY_LONG_DOC_LEDGER = "long-doc-ledger-v1"

KNOWLEDGE_QUERY_MODE: Literal["lexical"] = "lexical"

KNOWLEDGE_TRUST_TIERS: tuple[str, ...] = (
    "official_authoritative",
    "official_derived",
    "community_curated",
)
KNOWLEDGE_RETRIEVAL_CHANNELS: tuple[str, ...] = (
    "lexical_alias",
    "short_ngram",
    "fts5_trigram",
    "dense_semantic",
    "graph_neighbor",
)
KNOWLEDGE_EVIDENCE_KINDS: tuple[str, ...] = ("surface", "gloss")
KNOWLEDGE_RELATION_DIRECTIONS: tuple[str, ...] = ("outgoing", "incoming")
KNOWLEDGE_DECISION_REASONS: tuple[str, ...] = (
    "matched",
    "no_candidates",
    "below_evidence_threshold",
    "homograph_suppressed",
)
TRANSLATION_RETRIEVAL_MODES: tuple[str, ...] = ("auto", "lexical", "off")
PROMPT_REFERENCE_KINDS: tuple[str, ...] = (
    "locked_term",
    "dictionary_reference",
    "domain_knowledge",
    "user_glossary",
    "memory_reference",
)
PROMPT_CALL_ATTEMPT_KINDS: tuple[str, ...] = (
    "initial",
    "timeout_fallback",
    "paragraph_repair",
)
PROMPT_CALL_OUTCOMES: tuple[str, ...] = ("response_received", "failed")

MAX_QUERY_SCALARS = 500
TOP_K_MIN = 1
TOP_K_MAX = 10
DEFAULT_TOP_K = 5
MAX_CATEGORIES = 32
MAX_CATEGORY_SCALARS = 128
MAX_REQUEST_BYTES = 32 * 1024
MAX_CONTEXTS_PER_HIT = 2
MAX_CONTEXT_ZH_SCALARS = 160
MAX_CONTEXT_EN_SCALARS = 320
MAX_RELATIONS_PER_HIT = 3
MAX_PROMPT_REFERENCE_CALLS = 64
MAX_PROMPT_REFERENCE_ITEMS = 128
MAX_GLOSSARY_ID_SCALARS = 64
MAX_GLOSSARY_NOTE_SCALARS = 160
USER_GLOSSARY_KINDS = ("community_term", "preferred_term", "do_not_translate")
MEMORY_REFERENCE_MATCH_KINDS = ("similar", "normalized", "masked")

_HEX64 = re.compile(r"[0-9a-f]{64}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_TEXT_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

_BASE_RESPONSE_KEYS = frozenset({"request_id", "knowledge_revision", "mode_used", "hits", "source_provenance"})
_OPTIONAL_RESPONSE_KEYS = frozenset({"abstained", "decision_reason"})
_PROVENANCE_NULLABLE_FIELDS = (
    "source_profile",
    "source_commit",
    "source_game_version",
    "source_resource_version",
    "source_changelist",
)
_PROVENANCE_KEYS = frozenset({*_PROVENANCE_NULLABLE_FIELDS, "terms_db_revision"})
_HIT_KEYS = frozenset(
    {
        "entity_id",
        "source_surface",
        "zh",
        "en",
        "entity_type",
        "trust_tier",
        "retrieval_channel",
        "score",
        "context_gloss",
        "lock_eligible",
        "source_file",
        "source_id",
        "match_reason",
        "contexts",
        "relations",
    }
)
_MATCH_REASON_KEYS = frozenset(
    {
        "primary_channel",
        "channels",
        "evidence_kind",
        "matched_spans",
        "graph_boosted",
        "anchor_entity_ids",
    }
)
_MATCHED_SPAN_KEYS = frozenset({"start", "end"})
_CONTEXT_KEYS = frozenset({"context_kind", "source_file", "text_key", "zh_text", "en_text", "truncated"})
_RELATION_KEYS = frozenset(
    {
        "relation_type",
        "direction",
        "related_entity_id",
        "related_zh",
        "related_en",
        "source_file",
        "evidence_key",
    }
)
_PROMPT_REFERENCES_KEYS = frozenset({"calls", "items", "knowledge_revisions", "truncated"})
_PROMPT_CALL_KEYS = frozenset({"index", "attempt_kind", "outcome", "knowledge_revision"})
_PROMPT_ITEM_KEYS = frozenset(
    {
        "kind",
        "source",
        "zh",
        "en",
        "category",
        "entity_id",
        "entity_type",
        "trust_tier",
        "retrieval_channel",
        "gloss",
        "call_indexes",
    }
)
_KNOWLEDGE_META_FIELDS = ("entity_id", "entity_type", "trust_tier", "retrieval_channel", "gloss")


# -- Primitive wire guards -------------------------------------------------


def _is_int(value: Any) -> bool:
    return type(value) is int


def _require_mapping(value: Any, name: str) -> Mapping[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object")
    return value


def _require_exact_keys(value: Any, keys: frozenset[str], name: str) -> Mapping[str, Any]:
    obj = _require_mapping(value, name)
    if obj.keys() != keys:
        raise ValueError(f"{name} has unexpected keys")
    return obj


def _require_list(
    value: Any, name: str, *, min_len: int = 0, max_len: int | None = None
) -> list[Any]:
    if not isinstance(value, list) or len(value) < min_len or (max_len is not None and len(value) > max_len):
        raise ValueError(f"{name} is invalid")
    return value


def _require_text(value: Any, field: str, maximum: int, *, allow_newlines: bool) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} is not a string")
    pattern = _TEXT_CONTROL if allow_newlines else _CONTROL
    if any("\ud800" <= ch <= "\udfff" for ch in value) or pattern.search(value) is not None:
        raise ValueError(f"{field} contains forbidden characters")
    if len(value) > maximum:
        raise ValueError(f"{field} exceeds {maximum} scalars")
    return value


def _require_safe_text(value: Any, field: str, maximum: int) -> str:
    return _require_text(value, field, maximum, allow_newlines=True)


def _require_no_control(value: Any, field: str, maximum: int) -> str:
    return _require_text(value, field, maximum, allow_newlines=False)


def _require_non_blank(value: Any, field: str, maximum: int) -> str:
    text = _require_no_control(value, field, maximum)
    if not text.strip():
        raise ValueError(f"{field} must not be blank")
    return text


def _require_nullable_non_blank(value: Any, field: str, maximum: int = 256) -> str | None:
    return None if value is None else _require_non_blank(value, field, maximum)


def _require_hex64(value: Any, field: str) -> str:
    if not isinstance(value, str) or _HEX64.fullmatch(value) is None:
        raise ValueError(f"{field} must be a 64-character lowercase hex digest")
    return value


def _require_bool(value: Any, field: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{field} must be a boolean")
    return value


def _require_enum(value: Any, allowed: tuple[str, ...], field: str) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise ValueError(f"{field} has unsupported value")
    return value


def _require_all_null(obj: Mapping[str, Any], fields: Sequence[str], message: str) -> None:
    if any(obj[field] is not None for field in fields):
        raise ValueError(message)


# -- Translation context & retrieval mode validation -----------------------


def validate_retrieval_mode(mode: Any) -> str:
    """Validate ``context.retrieval_mode`` (``auto``, ``lexical``, or ``off``)."""
    return _require_enum(mode, TRANSLATION_RETRIEVAL_MODES, "retrieval_mode")


# -- Knowledge query request & response models -----------------------------


@dataclass(frozen=True)
class KnowledgeQueryRequest:
    """Validated request body for ``POST /v1/knowledge/query`` (pinned to ``mode="lexical"``)."""

    query: str
    top_k: int = DEFAULT_TOP_K
    categories: tuple[str, ...] | None = None
    mode: Literal["lexical"] = KNOWLEDGE_QUERY_MODE

    def __post_init__(self) -> None:
        _require_safe_text(self.query, "query", MAX_QUERY_SCALARS)
        if not self.query.strip():
            raise ValueError("query must not be blank")
        if not _is_int(self.top_k) or not (TOP_K_MIN <= self.top_k <= TOP_K_MAX):
            raise ValueError(f"top_k must be an integer between {TOP_K_MIN} and {TOP_K_MAX}")
        if self.mode != KNOWLEDGE_QUERY_MODE:
            raise ValueError("mode must be 'lexical'")
        if self.categories is not None:
            if not isinstance(self.categories, tuple):
                raise ValueError("categories must be a tuple of strings or None")
            if len(self.categories) > MAX_CATEGORIES:
                raise ValueError(f"categories exceeds {MAX_CATEGORIES} items")
            for item in self.categories:
                _require_non_blank(item, "categories[]", MAX_CATEGORY_SCALARS)
        raw = json.dumps(self.to_json_dict(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(raw) > MAX_REQUEST_BYTES:
            raise ValueError("knowledge query request exceeds 32 KiB limit")

    @classmethod
    def build(
        cls,
        query: str,
        *,
        top_k: int = DEFAULT_TOP_K,
        categories: Sequence[str] | None = None,
        mode: str = KNOWLEDGE_QUERY_MODE,
    ) -> "KnowledgeQueryRequest":
        if categories is not None and isinstance(categories, (str, bytes)):
            raise ValueError("categories must be a sequence of strings")
        if mode != KNOWLEDGE_QUERY_MODE:
            raise ValueError("mode must be 'lexical'")
        normalized = None if categories is None else tuple(categories)
        return cls(query=query, top_k=top_k, categories=normalized, mode=KNOWLEDGE_QUERY_MODE)

    def to_json_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "query": self.query,
            "top_k": self.top_k,
            "mode": KNOWLEDGE_QUERY_MODE,
        }
        if self.categories is not None:
            payload["categories"] = list(self.categories)
        return payload


@dataclass(frozen=True)
class KnowledgeSourceProvenance:
    source_profile: str | None
    source_commit: str | None
    source_game_version: str | None
    source_resource_version: str | None
    source_changelist: str | None
    terms_db_revision: str

    @classmethod
    def from_json(cls, data: Any) -> "KnowledgeSourceProvenance":
        obj = _require_exact_keys(data, _PROVENANCE_KEYS, "source_provenance")
        return cls(
            **{name: _require_nullable_non_blank(obj[name], name) for name in _PROVENANCE_NULLABLE_FIELDS},
            terms_db_revision=_require_hex64(obj["terms_db_revision"], "terms_db_revision"),
        )


@dataclass(frozen=True)
class KnowledgeMatchedSpan:
    start: int
    end: int

    @classmethod
    def from_json(cls, data: Any, *, query_scalars: int | None = None) -> "KnowledgeMatchedSpan":
        obj = _require_exact_keys(data, _MATCHED_SPAN_KEYS, "matched_span")
        start, end = obj["start"], obj["end"]
        if not (_is_int(start) and _is_int(end) and 0 <= start < end):
            raise ValueError("matched_span offsets are invalid")
        if query_scalars is not None and end > query_scalars:
            raise ValueError("matched_span end exceeds query length")
        return cls(start=start, end=end)


@dataclass(frozen=True)
class KnowledgeMatchReason:
    primary_channel: str
    channels: tuple[str, ...]
    evidence_kind: str
    matched_spans: tuple[KnowledgeMatchedSpan, ...]
    graph_boosted: bool
    anchor_entity_ids: tuple[str, ...]

    @classmethod
    def from_json(
        cls,
        data: Any,
        *,
        retrieval_channel: str,
        query_scalars: int | None = None,
    ) -> "KnowledgeMatchReason":
        obj = _require_exact_keys(data, _MATCH_REASON_KEYS, "match_reason")
        primary = _require_enum(obj["primary_channel"], KNOWLEDGE_RETRIEVAL_CHANNELS, "primary_channel")
        if primary != retrieval_channel:
            raise ValueError("match_reason.primary_channel must match retrieval_channel")
        raw_channels = _require_list(
            obj["channels"], "match_reason.channels", min_len=1, max_len=len(KNOWLEDGE_RETRIEVAL_CHANNELS)
        )
        channels = tuple(
            _require_enum(ch, KNOWLEDGE_RETRIEVAL_CHANNELS, "match_reason.channels[]") for ch in raw_channels
        )
        if len(set(channels)) != len(channels) or channels[0] != primary:
            raise ValueError("match_reason.channels must be unique and begin with primary_channel")
        evidence_kind = _require_enum(obj["evidence_kind"], KNOWLEDGE_EVIDENCE_KINDS, "evidence_kind")
        matched_spans = tuple(
            KnowledgeMatchedSpan.from_json(span, query_scalars=query_scalars)
            for span in _require_list(obj["matched_spans"], "matched_spans")
        )
        graph_boosted = _require_bool(obj["graph_boosted"], "graph_boosted")
        anchors = tuple(
            _require_non_blank(item, "anchor_entity_ids[]", 512)
            for item in _require_list(obj["anchor_entity_ids"], "anchor_entity_ids")
        )
        if len(set(anchors)) != len(anchors):
            raise ValueError("anchor_entity_ids must be unique")
        if graph_boosted != bool(anchors):
            raise ValueError("graph_boosted must match presence of anchor_entity_ids")
        return cls(
            primary_channel=primary,
            channels=channels,
            evidence_kind=evidence_kind,
            matched_spans=matched_spans,
            graph_boosted=graph_boosted,
            anchor_entity_ids=anchors,
        )


@dataclass(frozen=True)
class KnowledgeContext:
    context_kind: str
    source_file: str
    text_key: str
    zh_text: str
    en_text: str
    truncated: bool

    @classmethod
    def from_json(cls, data: Any) -> "KnowledgeContext":
        obj = _require_exact_keys(data, _CONTEXT_KEYS, "context")
        return cls(
            context_kind=_require_non_blank(obj["context_kind"], "context_kind", 256),
            source_file=_require_no_control(obj["source_file"], "source_file", 1024),
            text_key=_require_no_control(obj["text_key"], "text_key", 512),
            zh_text=_require_safe_text(obj["zh_text"], "zh_text", MAX_CONTEXT_ZH_SCALARS),
            en_text=_require_safe_text(obj["en_text"], "en_text", MAX_CONTEXT_EN_SCALARS),
            truncated=_require_bool(obj["truncated"], "truncated"),
        )


@dataclass(frozen=True)
class KnowledgeRelation:
    relation_type: str
    direction: str
    related_entity_id: str
    related_zh: str
    related_en: str
    source_file: str
    evidence_key: str

    @classmethod
    def from_json(cls, data: Any) -> "KnowledgeRelation":
        obj = _require_exact_keys(data, _RELATION_KEYS, "relation")
        return cls(
            relation_type=_require_non_blank(obj["relation_type"], "relation_type", 256),
            direction=_require_enum(obj["direction"], KNOWLEDGE_RELATION_DIRECTIONS, "direction"),
            related_entity_id=_require_non_blank(obj["related_entity_id"], "related_entity_id", 512),
            related_zh=_require_safe_text(obj["related_zh"], "related_zh", 2000),
            related_en=_require_safe_text(obj["related_en"], "related_en", 2000),
            source_file=_require_no_control(obj["source_file"], "source_file", 1024),
            evidence_key=_require_no_control(obj["evidence_key"], "evidence_key", 512),
        )


@dataclass(frozen=True)
class KnowledgeHit:
    entity_id: str
    source_surface: str
    zh: str
    en: str
    entity_type: str
    trust_tier: str
    retrieval_channel: str
    score: float
    context_gloss: str
    source_file: str
    source_id: str
    match_reason: KnowledgeMatchReason
    contexts: tuple[KnowledgeContext, ...] = ()
    relations: tuple[KnowledgeRelation, ...] = ()
    lock_eligible: Literal[False] = False

    def __post_init__(self) -> None:
        if self.lock_eligible is not False:
            raise ValueError("knowledge hit lock_eligible must always be False")

    @classmethod
    def from_json(cls, data: Any, *, query_scalars: int | None = None) -> "KnowledgeHit":
        obj = _require_exact_keys(data, _HIT_KEYS, "hit")
        if obj["lock_eligible"] is not False:
            raise ValueError("knowledge hit lock_eligible must be false")
        raw_score = obj["score"]
        if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
            raise ValueError("score must be a number")
        score = float(raw_score)
        if not math.isfinite(score) or score < 0:
            raise ValueError("score must be a finite non-negative number")
        channel = _require_enum(obj["retrieval_channel"], KNOWLEDGE_RETRIEVAL_CHANNELS, "retrieval_channel")
        raw_contexts = _require_list(obj["contexts"], "contexts", max_len=MAX_CONTEXTS_PER_HIT)
        raw_relations = _require_list(obj["relations"], "relations", max_len=MAX_RELATIONS_PER_HIT)
        return cls(
            entity_id=_require_non_blank(obj["entity_id"], "entity_id", 512),
            source_surface=_require_safe_text(obj["source_surface"], "source_surface", 2000),
            zh=_require_safe_text(obj["zh"], "zh", 2000),
            en=_require_safe_text(obj["en"], "en", 2000),
            entity_type=_require_non_blank(obj["entity_type"], "entity_type", 256),
            trust_tier=_require_enum(obj["trust_tier"], KNOWLEDGE_TRUST_TIERS, "trust_tier"),
            retrieval_channel=channel,
            score=score,
            context_gloss=_require_safe_text(obj["context_gloss"], "context_gloss", 4000),
            lock_eligible=False,
            source_file=_require_no_control(obj["source_file"], "source_file", 1024),
            source_id=_require_no_control(obj["source_id"], "source_id", 512),
            match_reason=KnowledgeMatchReason.from_json(
                obj["match_reason"], retrieval_channel=channel, query_scalars=query_scalars
            ),
            contexts=tuple(KnowledgeContext.from_json(ctx) for ctx in raw_contexts),
            relations=tuple(KnowledgeRelation.from_json(rel) for rel in raw_relations),
        )


@dataclass(frozen=True)
class KnowledgeQueryResponse:
    request_id: str
    knowledge_revision: str
    mode_used: str
    hits: tuple[KnowledgeHit, ...]
    source_provenance: KnowledgeSourceProvenance
    abstained: bool = False
    decision_reason: str = "matched"

    @classmethod
    def from_json(
        cls,
        data: Any,
        *,
        query: str | None = None,
        top_k: int | None = None,
    ) -> "KnowledgeQueryResponse":
        obj = _require_mapping(data, "knowledge query response")
        keys = set(obj.keys())
        if not _BASE_RESPONSE_KEYS.issubset(keys):
            raise ValueError("knowledge query response missing required keys")
        extra = keys - _BASE_RESPONSE_KEYS
        if not extra.issubset(_OPTIONAL_RESPONSE_KEYS):
            raise ValueError(f"knowledge query response has unexpected keys: {sorted(extra - _OPTIONAL_RESPONSE_KEYS)}")
        request_id = _require_non_blank(obj["request_id"], "request_id", 256)
        knowledge_revision = _require_hex64(obj["knowledge_revision"], "knowledge_revision")
        if obj["mode_used"] != KNOWLEDGE_QUERY_MODE:
            raise ValueError("mode_used must be 'lexical'")
        provenance = KnowledgeSourceProvenance.from_json(obj["source_provenance"])
        has_abstained = "abstained" in obj
        if has_abstained != ("decision_reason" in obj):
            raise ValueError("abstained and decision_reason must appear together")
        raw_hits = _require_list(obj["hits"], "hits", max_len=top_k if top_k is not None else TOP_K_MAX)
        query_scalars = len(query) if isinstance(query, str) else None
        hits = tuple(KnowledgeHit.from_json(hit, query_scalars=query_scalars) for hit in raw_hits)
        if has_abstained:
            abstained = _require_bool(obj["abstained"], "abstained")
            decision_reason = _require_enum(obj["decision_reason"], KNOWLEDGE_DECISION_REASONS, "decision_reason")
            if abstained and (hits or decision_reason == "matched"):
                raise ValueError("abstained response must have empty hits and non-matched reason")
            if not abstained and (not hits or decision_reason != "matched"):
                raise ValueError("non-abstained response must contain at least one hit and decision_reason 'matched'")
        else:
            abstained = False
            decision_reason = "matched" if hits else "no_candidates"
        return cls(
            request_id=request_id,
            knowledge_revision=knowledge_revision,
            mode_used=KNOWLEDGE_QUERY_MODE,
            hits=hits,
            abstained=abstained,
            decision_reason=decision_reason,
            source_provenance=provenance,
        )


# -- Prompt references (prompt-references-v1) ------------------------------


@dataclass(frozen=True)
class PromptReferenceCall:
    index: int
    attempt_kind: str
    outcome: str
    knowledge_revision: str | None

    @classmethod
    def from_json(cls, data: Any, *, expected_index: int) -> "PromptReferenceCall":
        obj = _require_exact_keys(data, _PROMPT_CALL_KEYS, "prompt_references.calls[]")
        if not _is_int(obj["index"]) or obj["index"] != expected_index:
            raise ValueError("prompt reference call index must be sequential from 0")
        rev = obj["knowledge_revision"]
        return cls(
            index=expected_index,
            attempt_kind=_require_enum(obj["attempt_kind"], PROMPT_CALL_ATTEMPT_KINDS, "attempt_kind"),
            outcome=_require_enum(obj["outcome"], PROMPT_CALL_OUTCOMES, "outcome"),
            knowledge_revision=None if rev is None else _require_hex64(rev, "knowledge_revision"),
        )


@dataclass(frozen=True)
class PromptReferenceItem:
    kind: str
    source: str
    zh: str
    en: str
    category: str | None
    entity_id: str | None
    entity_type: str | None
    trust_tier: str | None
    retrieval_channel: str | None
    gloss: str | None
    call_indexes: tuple[int, ...]

    @classmethod
    def from_json(cls, data: Any, *, call_count: int) -> "PromptReferenceItem":
        obj = _require_exact_keys(data, _PROMPT_ITEM_KEYS, "prompt_references.items[]")
        kind = _require_enum(obj["kind"], PROMPT_REFERENCE_KINDS, "kind")
        raw_indexes = _require_list(obj["call_indexes"], "call_indexes", min_len=1, max_len=call_count)
        indexes: list[int] = []
        for idx in raw_indexes:
            if not _is_int(idx) or not (0 <= idx < call_count):
                raise ValueError("call_indexes contains out-of-range index")
            if indexes and idx <= indexes[-1]:
                raise ValueError("call_indexes must be strictly increasing")
            indexes.append(idx)

        category, entity_id, entity_type = obj["category"], obj["entity_id"], obj["entity_type"]
        trust_tier, retrieval_channel, gloss = obj["trust_tier"], obj["retrieval_channel"], obj["gloss"]

        if kind == "locked_term":
            _require_all_null(obj, ("category", *_KNOWLEDGE_META_FIELDS), "locked_term item must leave optional metadata null")
        elif kind == "dictionary_reference":
            category = _require_nullable_non_blank(category, "category", 256)
            _require_all_null(obj, _KNOWLEDGE_META_FIELDS, "dictionary_reference item must leave knowledge metadata null")
        elif kind == "user_glossary":
            category = _require_enum(category, USER_GLOSSARY_KINDS, "category")
            entity_id = _require_non_blank(entity_id, "entity_id", MAX_GLOSSARY_ID_SCALARS)
            _require_all_null(obj, ("entity_type", "trust_tier", "retrieval_channel"), "user_glossary item must leave knowledge metadata null")
            if gloss is not None:
                gloss = _require_safe_text(gloss, "gloss", MAX_GLOSSARY_NOTE_SCALARS)
        elif kind == "memory_reference":
            category = _require_enum(category, MEMORY_REFERENCE_MATCH_KINDS, "category")
            _require_all_null(obj, _KNOWLEDGE_META_FIELDS, "memory_reference item must leave knowledge metadata null")
        else:
            _require_all_null(obj, ("category",), "domain_knowledge item must leave category null")
            entity_id = _require_non_blank(entity_id, "entity_id", 512)
            entity_type = _require_non_blank(entity_type, "entity_type", 256)
            trust_tier = _require_enum(trust_tier, KNOWLEDGE_TRUST_TIERS, "trust_tier")
            retrieval_channel = _require_enum(retrieval_channel, KNOWLEDGE_RETRIEVAL_CHANNELS, "retrieval_channel")
            if gloss is not None:
                gloss = _require_safe_text(gloss, "gloss", 4000)

        return cls(
            kind=kind,
            source=_require_safe_text(obj["source"], "source", 2000),
            zh=_require_safe_text(obj["zh"], "zh", 2000),
            en=_require_safe_text(obj["en"], "en", 2000),
            category=category,
            entity_id=entity_id,
            entity_type=entity_type,
            trust_tier=trust_tier,
            retrieval_channel=retrieval_channel,
            gloss=gloss,
            call_indexes=tuple(indexes),
        )


@dataclass(frozen=True)
class PromptReferences:
    calls: tuple[PromptReferenceCall, ...]
    items: tuple[PromptReferenceItem, ...]
    knowledge_revisions: tuple[str, ...]
    truncated: bool

    def items_by_kind(self) -> dict[str, tuple[PromptReferenceItem, ...]]:
        grouped: dict[str, list[PromptReferenceItem]] = {kind: [] for kind in PROMPT_REFERENCE_KINDS}
        for item in self.items:
            if item.kind in grouped:
                grouped[item.kind].append(item)
        return {kind: tuple(entries) for kind, entries in grouped.items()}

    @classmethod
    def from_json(cls, data: Any) -> "PromptReferences":
        obj = _require_exact_keys(data, _PROMPT_REFERENCES_KEYS, "prompt_references")
        truncated = _require_bool(obj["truncated"], "truncated")
        raw_calls = _require_list(obj["calls"], "prompt_references.calls", max_len=MAX_PROMPT_REFERENCE_CALLS)
        raw_items = _require_list(obj["items"], "prompt_references.items", max_len=MAX_PROMPT_REFERENCE_ITEMS)
        raw_revisions = _require_list(obj["knowledge_revisions"], "prompt_references.knowledge_revisions", max_len=len(raw_calls))

        calls = tuple(
            PromptReferenceCall.from_json(raw_call, expected_index=idx)
            for idx, raw_call in enumerate(raw_calls)
        )
        expected_revisions = list(
            dict.fromkeys(call.knowledge_revision for call in calls if call.knowledge_revision is not None)
        )
        if raw_revisions != expected_revisions:
            raise ValueError("prompt_references.knowledge_revisions does not match calls")
        items = tuple(PromptReferenceItem.from_json(raw_item, call_count=len(calls)) for raw_item in raw_items)
        return cls(
            calls=calls,
            items=items,
            knowledge_revisions=tuple(expected_revisions),
            truncated=truncated,
        )


def merge_prompt_references(parts: Sequence[PromptReferences]) -> PromptReferences:
    """Combine per-request ``PromptReferences`` from a multi-piece translation run."""
    merged_calls: list[PromptReferenceCall] = []
    merged_items: list[PromptReferenceItem] = []
    item_index_by_key: dict[tuple[Any, ...], int] = {}
    merged_revisions: list[str] = []
    truncated = False

    for part in parts:
        truncated |= part.truncated
        offset = len(merged_calls)
        index_map: dict[int, int] = {}
        for call in part.calls:
            if len(merged_calls) >= MAX_PROMPT_REFERENCE_CALLS:
                truncated = True
                break
            new_index = offset + call.index
            index_map[call.index] = new_index
            merged_calls.append(dataclasses.replace(call, index=new_index))
            if call.knowledge_revision is not None and call.knowledge_revision not in merged_revisions:
                merged_revisions.append(call.knowledge_revision)
        for item in part.items:
            remapped = tuple(index_map[i] for i in item.call_indexes if i in index_map)
            if not remapped:
                truncated = True
                continue
            dedup_key = (item.kind, item.source, item.zh, item.en, item.category, item.entity_id)
            existing_pos = item_index_by_key.get(dedup_key)
            if existing_pos is not None:
                existing = merged_items[existing_pos]
                merged_items[existing_pos] = dataclasses.replace(
                    existing,
                    entity_type=existing.entity_type if existing.entity_type is not None else item.entity_type,
                    trust_tier=existing.trust_tier if existing.trust_tier is not None else item.trust_tier,
                    retrieval_channel=(
                        existing.retrieval_channel
                        if existing.retrieval_channel is not None
                        else item.retrieval_channel
                    ),
                    gloss=existing.gloss if existing.gloss else item.gloss,
                    call_indexes=tuple(dict.fromkeys((*existing.call_indexes, *remapped))),
                )
                continue
            if len(merged_items) >= MAX_PROMPT_REFERENCE_ITEMS:
                truncated = True
                break
            item_index_by_key[dedup_key] = len(merged_items)
            merged_items.append(dataclasses.replace(item, call_indexes=remapped))

    return PromptReferences(
        calls=tuple(merged_calls),
        items=tuple(merged_items),
        knowledge_revisions=tuple(merged_revisions),
        truncated=truncated,
    )


@dataclass(frozen=True)
class PromptReferenceRecord:
    """Ephemeral in-memory record of prompt references for one translation run."""

    scope: Literal["document", "segment"]
    segment_index: int | None
    entry_kind: Literal["translation", "tm_reuse"]
    translation_kind: str
    references: PromptReferences | None
    request_id: str | None
    source_text: str = ""
    target_text: str = ""
    document_revision: int | None = None
    receipt: str | None = None
    state_digest: str | None = None
    state_rev: int | None = None

    def is_stale(
        self,
        *,
        source_text: str | None = None,
        target_text: str | None = None,
        document_revision: int | None = None,
        state_digest: str | None = None,
        state_rev: int | None = None,
    ) -> bool:
        if self.state_rev is not None and state_rev is not None:
            if state_rev != self.state_rev:
                return True
        elif self.state_digest is not None and state_digest is not None:
            if state_digest != self.state_digest:
                return True
        elif (source_text is not None and source_text != self.source_text) or (
            target_text is not None and target_text != self.target_text
        ):
            return True
        return (
            self.document_revision is not None
            and document_revision is not None
            and document_revision != self.document_revision
        )
