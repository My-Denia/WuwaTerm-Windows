"""Client side of Core's ``knowledge-retrieval-v1`` and ``prompt-references-v1`` wire contracts.

Standard library only so the manuscript controller, translation runner, API
client and pure contract tests can import this module without Qt or HTTP.

Design invariants (ADR 0025):
* Knowledge lookup hits are strictly read-only soft background context:
  ``lock_eligible`` is always ``False`` and any response claiming otherwise is
  refused.
* ``POST /v1/knowledge/query`` always pins ``mode="lexical"`` from this client.
* Translation ``context.retrieval_mode`` accepts only ``auto``, ``lexical``,
  and ``off``; ``hybrid`` is rejected.
* Response parsing accepts Core ``v0.17.0`` (flat hits), Core ``main`` K1/K2
  (``source_provenance``, ``match_reason``, ``contexts``, ``relations``,
  ``prompt_references``), and optional Wave 1 top-level abstention metadata
  (``abstained`` and ``decision_reason``).
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

CAPABILITY_KNOWLEDGE_RETRIEVAL = "knowledge-retrieval-v1"
CAPABILITY_PROMPT_REFERENCES = "prompt-references-v1"
CAPABILITY_USER_MEMORY_CONTEXT = "user-memory-context-v1"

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
# user-memory-context-v1 bounds, aligned with Core's schemas.py:
# user glossary references (at most 16, per-field scalar caps).
MAX_USER_GLOSSARY_REFERENCES = 16
MAX_GLOSSARY_ID_SCALARS = 64
MAX_GLOSSARY_SOURCE_SCALARS = 120
MAX_GLOSSARY_TARGET_SCALARS = 160
MAX_GLOSSARY_NOTE_SCALARS = 160
USER_GLOSSARY_DIRECTIONS: tuple[str, ...] = ("en", "zh")
USER_GLOSSARY_KINDS: tuple[str, ...] = (
    "community_term",
    "preferred_term",
    "do_not_translate",
)
# document_anchor: topic/heading/entities share a 280-scalar base budget;
# established_renderings bring the total budget to 420 scalars.
MAX_DOCUMENT_ANCHOR_TOPIC_SCALARS = 120
MAX_DOCUMENT_ANCHOR_HEADING_SCALARS = 120
MAX_DOCUMENT_ANCHOR_ENTITY_SCALARS = 60
MAX_DOCUMENT_ANCHOR_ENTITIES = 8
MAX_DOCUMENT_ANCHOR_RENDERINGS = 6
MAX_DOCUMENT_ANCHOR_RENDERING_SIDE_SCALARS = 60
MAX_DOCUMENT_ANCHOR_BASE_SCALARS = 280
MAX_DOCUMENT_ANCHOR_SCALARS = 420
# memory_references: at most 3 confirmed pairs, <=400 scalars per side and
# <=1200 scalars across the whole list on this client.
MAX_MEMORY_REFERENCES = 3
MAX_MEMORY_REFERENCE_SIDE_SCALARS = 400
MAX_MEMORY_REFERENCES_SCALARS = 1200
MEMORY_REFERENCE_MATCH_KINDS: tuple[str, ...] = ("similar", "normalized", "masked")

_HEX64 = re.compile(r"[0-9a-f]{64}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_TEXT_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

_BASE_RESPONSE_KEYS = frozenset({"request_id", "knowledge_revision", "mode_used", "hits"})
_OPTIONAL_RESPONSE_KEYS = frozenset({"source_provenance", "abstained", "decision_reason"})
_PROVENANCE_KEYS = frozenset(
    {
        "source_profile",
        "source_commit",
        "source_game_version",
        "source_resource_version",
        "source_changelist",
        "terms_db_revision",
    }
)
_LEGACY_HIT_KEYS = frozenset(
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
    }
)
_K1_HIT_EXTRA_KEYS = frozenset({"source_file", "source_id", "match_reason", "contexts", "relations"})
_K1_HIT_KEYS = _LEGACY_HIT_KEYS | _K1_HIT_EXTRA_KEYS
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
_TRANSLATION_CONTEXT_KEYS = frozenset(
    {
        "before",
        "precedents",
        "retrieval_mode",
        "user_glossary_references",
        "document_anchor",
        "memory_references",
    }
)
_USER_GLOSSARY_KEYS = frozenset({"id", "source", "target", "direction", "kind", "note"})
_USER_GLOSSARY_REQUIRED_KEYS = _USER_GLOSSARY_KEYS - {"note"}
_DOCUMENT_ANCHOR_KEYS = frozenset(
    {"topic", "section_heading", "active_entities", "established_renderings"}
)
_RENDERING_KEYS = frozenset({"source", "target"})
_MEMORY_REFERENCE_KEYS = frozenset({"source", "target", "match_kind"})


# -- Primitive wire guards -------------------------------------------------


def _is_int(value: Any) -> bool:
    return type(value) is int


def _has_surrogate(text: str) -> bool:
    return any("\ud800" <= ch <= "\udfff" for ch in text)


def _require_mapping(value: Any, name: str) -> Mapping[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be an object")
    return value


def _require_exact_keys(value: Any, keys: frozenset[str], name: str) -> Mapping[str, Any]:
    obj = _require_mapping(value, name)
    if obj.keys() != keys:
        raise ValueError(f"{name} has unexpected keys")
    return obj


def _require_safe_text(value: Any, field: str, maximum: int) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} is not a string")
    if _has_surrogate(value) or _TEXT_CONTROL.search(value) is not None:
        raise ValueError(f"{field} contains forbidden characters")
    if len(value) > maximum:
        raise ValueError(f"{field} exceeds {maximum} scalars")
    return value


def _require_no_control(value: Any, field: str, maximum: int) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} is not a string")
    if _has_surrogate(value) or _CONTROL.search(value) is not None:
        raise ValueError(f"{field} contains control or surrogate characters")
    if len(value) > maximum:
        raise ValueError(f"{field} exceeds {maximum} scalars")
    return value


def _require_non_blank(value: Any, field: str, maximum: int) -> str:
    text = _require_no_control(value, field, maximum)
    if not text.strip():
        raise ValueError(f"{field} must not be blank")
    return text


def _require_core_text(value: Any, field: str, maximum: int) -> str:
    """Text held to Core's own rule: no isolated surrogate, no NUL, bounded.

    Newlines, carriage returns and tabs are legal content here (a confirmed
    memory pair or a glossary note is ordinary multi-line text), exactly as
    Core's schemas accept them; only ``\x00`` and surrogates are refused.
    """
    if not isinstance(value, str):
        raise ValueError(f"{field} is not a string")
    if _has_surrogate(value) or "\x00" in value:
        raise ValueError(f"{field} contains a surrogate or NUL")
    if len(value) > maximum:
        raise ValueError(f"{field} exceeds {maximum} scalars")
    return value


def _require_core_non_blank(value: Any, field: str, maximum: int) -> str:
    text = _require_core_text(value, field, maximum)
    if not text.strip():
        raise ValueError(f"{field} must not be blank")
    return text


def _require_nullable_non_blank(value: Any, field: str, maximum: int = 256) -> str | None:
    if value is None:
        return None
    return _require_non_blank(value, field, maximum)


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


# -- Translation context & retrieval mode validation -----------------------


def validate_retrieval_mode(mode: Any) -> str:
    """Validate a translation ``context.retrieval_mode`` value.

    Only ``auto``, ``lexical``, and ``off`` are permitted; ``hybrid`` is
    explicitly rejected.
    """
    return _require_enum(mode, TRANSLATION_RETRIEVAL_MODES, "retrieval_mode")


def _validated_user_glossary_references(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list) or len(value) > MAX_USER_GLOSSARY_REFERENCES:
        raise ValueError("user_glossary_references must be a list of at most 16 entries")
    out: list[dict[str, Any]] = []
    for index, item in enumerate(value):
        name = f"user_glossary_references[{index}]"
        obj = _require_mapping(item, name)
        keys = set(obj.keys())
        if not _USER_GLOSSARY_REQUIRED_KEYS.issubset(keys) or not keys.issubset(_USER_GLOSSARY_KEYS):
            raise ValueError(f"{name} has unexpected or missing keys")
        out.append(
            {
                "id": _require_core_non_blank(obj["id"], f"{name}.id", MAX_GLOSSARY_ID_SCALARS),
                "source": _require_core_non_blank(
                    obj["source"], f"{name}.source", MAX_GLOSSARY_SOURCE_SCALARS
                ),
                "target": _require_core_non_blank(
                    obj["target"], f"{name}.target", MAX_GLOSSARY_TARGET_SCALARS
                ),
                "direction": _require_enum(
                    obj["direction"], USER_GLOSSARY_DIRECTIONS, f"{name}.direction"
                ),
                "kind": _require_enum(obj["kind"], USER_GLOSSARY_KINDS, f"{name}.kind"),
                "note": _require_core_text(
                    obj.get("note", ""), f"{name}.note", MAX_GLOSSARY_NOTE_SCALARS
                ),
            }
        )
    return out


def _validated_document_anchor(value: Any) -> dict[str, Any]:
    obj = _require_mapping(value, "document_anchor")
    if not set(obj.keys()).issubset(_DOCUMENT_ANCHOR_KEYS):
        raise ValueError("document_anchor has unexpected keys")
    topic = _require_core_text(
        obj.get("topic", ""), "document_anchor.topic", MAX_DOCUMENT_ANCHOR_TOPIC_SCALARS
    )
    heading = _require_core_text(
        obj.get("section_heading", ""),
        "document_anchor.section_heading",
        MAX_DOCUMENT_ANCHOR_HEADING_SCALARS,
    )
    raw_entities = obj.get("active_entities", [])
    if not isinstance(raw_entities, list) or len(raw_entities) > MAX_DOCUMENT_ANCHOR_ENTITIES:
        raise ValueError("document_anchor.active_entities must be a list of at most 8 entries")
    entities = [
        _require_core_text(
            entity, "document_anchor.active_entities[]", MAX_DOCUMENT_ANCHOR_ENTITY_SCALARS
        )
        for entity in raw_entities
    ]
    raw_renderings = obj.get("established_renderings", [])
    if (
        not isinstance(raw_renderings, list)
        or len(raw_renderings) > MAX_DOCUMENT_ANCHOR_RENDERINGS
    ):
        raise ValueError("document_anchor.established_renderings must be a list of at most 6 pairs")
    renderings: list[dict[str, Any]] = []
    for index, pair in enumerate(raw_renderings):
        name = f"document_anchor.established_renderings[{index}]"
        pair_obj = _require_exact_keys(pair, _RENDERING_KEYS, name)
        renderings.append(
            {
                "source": _require_core_non_blank(
                    pair_obj["source"], f"{name}.source", MAX_DOCUMENT_ANCHOR_RENDERING_SIDE_SCALARS
                ),
                "target": _require_core_non_blank(
                    pair_obj["target"], f"{name}.target", MAX_DOCUMENT_ANCHOR_RENDERING_SIDE_SCALARS
                ),
            }
        )
    base_scalars = len(topic) + len(heading) + sum(len(entity) for entity in entities)
    if base_scalars > MAX_DOCUMENT_ANCHOR_BASE_SCALARS:
        raise ValueError("document_anchor base fields exceed 280 scalars in total")
    total_scalars = base_scalars + sum(
        len(pair["source"]) + len(pair["target"]) for pair in renderings
    )
    if total_scalars > MAX_DOCUMENT_ANCHOR_SCALARS:
        raise ValueError("document_anchor exceeds 420 scalars in total")
    return {
        "topic": topic,
        "section_heading": heading,
        "active_entities": entities,
        "established_renderings": renderings,
    }


def _validated_memory_references(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list) or len(value) > MAX_MEMORY_REFERENCES:
        raise ValueError("memory_references must be a list of at most 3 entries")
    out: list[dict[str, Any]] = []
    total = 0
    for index, item in enumerate(value):
        name = f"memory_references[{index}]"
        obj = _require_exact_keys(item, _MEMORY_REFERENCE_KEYS, name)
        entry = {
            "source": _require_core_non_blank(
                obj["source"], f"{name}.source", MAX_MEMORY_REFERENCE_SIDE_SCALARS
            ),
            "target": _require_core_non_blank(
                obj["target"], f"{name}.target", MAX_MEMORY_REFERENCE_SIDE_SCALARS
            ),
            "match_kind": _require_enum(
                obj["match_kind"], MEMORY_REFERENCE_MATCH_KINDS, f"{name}.match_kind"
            ),
        }
        total += len(entry["source"]) + len(entry["target"])
        out.append(entry)
    if total > MAX_MEMORY_REFERENCES_SCALARS:
        raise ValueError("memory_references exceed 1200 scalars in total")
    return out


def validate_translation_context(context: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and copy a translation ``context`` payload before sending.

    The ``user-memory-context-v1`` fields (``user_glossary_references``,
    ``document_anchor``, ``memory_references``) are checked against the same
    bounds Core's schemas enforce, so a malformed local payload fails here
    instead of at the server. ``before``/``precedents`` keep their existing
    pass-through validation.
    """
    if not isinstance(context, Mapping):
        raise ValueError("context must be a mapping")
    unknown = set(context.keys()) - _TRANSLATION_CONTEXT_KEYS
    if unknown:
        raise ValueError(f"context has unexpected keys: {sorted(unknown)}")
    out = dict(context)
    if "retrieval_mode" in out and out["retrieval_mode"] is not None:
        out["retrieval_mode"] = validate_retrieval_mode(out["retrieval_mode"])
    if "user_glossary_references" in out:
        out["user_glossary_references"] = _validated_user_glossary_references(
            out["user_glossary_references"]
        )
    if "document_anchor" in out and out["document_anchor"] is not None:
        out["document_anchor"] = _validated_document_anchor(out["document_anchor"])
    if "memory_references" in out:
        out["memory_references"] = _validated_memory_references(out["memory_references"])
    return out


# -- Knowledge query request & response models -----------------------------


@dataclass(frozen=True)
class KnowledgeQueryRequest:
    """Validated request body for ``POST /v1/knowledge/query``.

    ``mode`` is pinned to ``"lexical"`` on this client.
    """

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
        normalized_categories: tuple[str, ...] | None
        if categories is None:
            normalized_categories = None
        else:
            if isinstance(categories, (str, bytes)):
                raise ValueError("categories must be a sequence of strings")
            normalized_categories = tuple(categories)
        if mode != KNOWLEDGE_QUERY_MODE:
            raise ValueError("mode must be 'lexical'")
        return cls(query=query, top_k=top_k, categories=normalized_categories, mode=KNOWLEDGE_QUERY_MODE)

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
            source_profile=_require_nullable_non_blank(obj["source_profile"], "source_profile"),
            source_commit=_require_nullable_non_blank(obj["source_commit"], "source_commit"),
            source_game_version=_require_nullable_non_blank(obj["source_game_version"], "source_game_version"),
            source_resource_version=_require_nullable_non_blank(
                obj["source_resource_version"], "source_resource_version"
            ),
            source_changelist=_require_nullable_non_blank(obj["source_changelist"], "source_changelist"),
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
        raw_channels = obj["channels"]
        if not isinstance(raw_channels, list) or not (1 <= len(raw_channels) <= len(KNOWLEDGE_RETRIEVAL_CHANNELS)):
            raise ValueError("match_reason.channels is invalid")
        channels = tuple(
            _require_enum(ch, KNOWLEDGE_RETRIEVAL_CHANNELS, "match_reason.channels[]") for ch in raw_channels
        )
        if len(set(channels)) != len(channels) or channels[0] != primary:
            raise ValueError("match_reason.channels must be unique and begin with primary_channel")
        evidence_kind = _require_enum(obj["evidence_kind"], KNOWLEDGE_EVIDENCE_KINDS, "evidence_kind")
        raw_spans = obj["matched_spans"]
        if not isinstance(raw_spans, list):
            raise ValueError("matched_spans must be a list")
        matched_spans = tuple(
            KnowledgeMatchedSpan.from_json(span, query_scalars=query_scalars) for span in raw_spans
        )
        graph_boosted = _require_bool(obj["graph_boosted"], "graph_boosted")
        raw_anchors = obj["anchor_entity_ids"]
        if not isinstance(raw_anchors, list):
            raise ValueError("anchor_entity_ids must be a list")
        anchors = tuple(_require_non_blank(item, "anchor_entity_ids[]", 512) for item in raw_anchors)
        if len(set(anchors)) != len(anchors):
            raise ValueError("anchor_entity_ids must be unique")
        if graph_boosted and not anchors:
            raise ValueError("graph_boosted hit must provide anchor_entity_ids")
        if not graph_boosted and anchors:
            raise ValueError("non-graph-boosted hit must have empty anchor_entity_ids")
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
    source_file: str | None = None
    source_id: str | None = None
    match_reason: KnowledgeMatchReason | None = None
    contexts: tuple[KnowledgeContext, ...] = ()
    relations: tuple[KnowledgeRelation, ...] = ()
    lock_eligible: Literal[False] = False

    def __post_init__(self) -> None:
        if self.lock_eligible is not False:
            raise ValueError("knowledge hit lock_eligible must always be False")

    @classmethod
    def from_json(
        cls,
        data: Any,
        *,
        expect_k1: bool,
        query_scalars: int | None = None,
    ) -> "KnowledgeHit":
        obj = _require_exact_keys(data, _K1_HIT_KEYS if expect_k1 else _LEGACY_HIT_KEYS, "hit")
        if obj["lock_eligible"] is not False:
            raise ValueError("knowledge hit lock_eligible must be false")
        raw_score = obj["score"]
        if isinstance(raw_score, bool) or not isinstance(raw_score, (int, float)):
            raise ValueError("score must be a number")
        score = float(raw_score)
        if not math.isfinite(score) or score < 0:
            raise ValueError("score must be a finite non-negative number")
        channel = _require_enum(obj["retrieval_channel"], KNOWLEDGE_RETRIEVAL_CHANNELS, "retrieval_channel")
        base_kwargs = {
            "entity_id": _require_non_blank(obj["entity_id"], "entity_id", 512),
            "source_surface": _require_safe_text(obj["source_surface"], "source_surface", 2000),
            "zh": _require_safe_text(obj["zh"], "zh", 2000),
            "en": _require_safe_text(obj["en"], "en", 2000),
            "entity_type": _require_non_blank(obj["entity_type"], "entity_type", 256),
            "trust_tier": _require_enum(obj["trust_tier"], KNOWLEDGE_TRUST_TIERS, "trust_tier"),
            "retrieval_channel": channel,
            "score": score,
            "context_gloss": _require_safe_text(obj["context_gloss"], "context_gloss", 4000),
            "lock_eligible": False,
        }
        if not expect_k1:
            return cls(**base_kwargs)
        raw_contexts = obj["contexts"]
        if not isinstance(raw_contexts, list) or len(raw_contexts) > MAX_CONTEXTS_PER_HIT:
            raise ValueError("contexts must be a list of at most 2 entries")
        raw_relations = obj["relations"]
        if not isinstance(raw_relations, list) or len(raw_relations) > MAX_RELATIONS_PER_HIT:
            raise ValueError("relations must be a list of at most 3 entries")
        return cls(
            **base_kwargs,
            source_file=_require_no_control(obj["source_file"], "source_file", 1024),
            source_id=_require_no_control(obj["source_id"], "source_id", 512),
            match_reason=KnowledgeMatchReason.from_json(
                obj["match_reason"],
                retrieval_channel=channel,
                query_scalars=query_scalars,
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
    abstained: bool = False
    decision_reason: str = "matched"
    source_provenance: KnowledgeSourceProvenance | None = None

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
        mode_used = obj["mode_used"]
        if mode_used != KNOWLEDGE_QUERY_MODE:
            raise ValueError("mode_used must be 'lexical'")
        has_k1 = "source_provenance" in obj
        provenance = KnowledgeSourceProvenance.from_json(obj["source_provenance"]) if has_k1 else None
        has_abstained = "abstained" in obj
        has_decision_reason = "decision_reason" in obj
        if has_abstained != has_decision_reason:
            raise ValueError("abstained and decision_reason must appear together")
        raw_hits = obj["hits"]
        max_hits = top_k if top_k is not None else TOP_K_MAX
        if not isinstance(raw_hits, list) or len(raw_hits) > max_hits:
            raise ValueError("hits must be a list within top_k limit")
        query_scalars = len(query) if isinstance(query, str) else None
        hits = tuple(
            KnowledgeHit.from_json(hit, expect_k1=has_k1, query_scalars=query_scalars) for hit in raw_hits
        )
        if has_abstained:
            abstained = _require_bool(obj["abstained"], "abstained")
            decision_reason = _require_enum(
                obj["decision_reason"], KNOWLEDGE_DECISION_REASONS, "decision_reason"
            )
            if abstained:
                if hits:
                    raise ValueError("abstained response must have empty hits")
                if decision_reason == "matched":
                    raise ValueError("abstained response cannot use decision_reason 'matched'")
            else:
                if decision_reason != "matched":
                    raise ValueError("non-abstained response must use decision_reason 'matched'")
                if not hits:
                    raise ValueError("non-abstained response must contain at least one hit")
        else:
            abstained = False
            decision_reason = "matched" if hits else "no_candidates"
        return cls(
            request_id=request_id,
            knowledge_revision=knowledge_revision,
            mode_used=mode_used,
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
        attempt_kind = _require_enum(obj["attempt_kind"], PROMPT_CALL_ATTEMPT_KINDS, "attempt_kind")
        outcome = _require_enum(obj["outcome"], PROMPT_CALL_OUTCOMES, "outcome")
        rev = obj["knowledge_revision"]
        if rev is not None:
            rev = _require_hex64(rev, "knowledge_revision")
        return cls(
            index=expected_index,
            attempt_kind=attempt_kind,
            outcome=outcome,
            knowledge_revision=rev,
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
        source = _require_safe_text(obj["source"], "source", 2000)
        zh = _require_safe_text(obj["zh"], "zh", 2000)
        en = _require_safe_text(obj["en"], "en", 2000)
        raw_indexes = obj["call_indexes"]
        if not isinstance(raw_indexes, list) or not (1 <= len(raw_indexes) <= call_count):
            raise ValueError("call_indexes must be a non-empty list within call count")
        indexes: list[int] = []
        for pos, idx in enumerate(raw_indexes):
            if not _is_int(idx) or not (0 <= idx < call_count):
                raise ValueError("call_indexes contains out-of-range index")
            if pos > 0 and idx <= indexes[-1]:
                raise ValueError("call_indexes must be strictly increasing")
            indexes.append(idx)

        category = obj["category"]
        entity_id = obj["entity_id"]
        entity_type = obj["entity_type"]
        trust_tier = obj["trust_tier"]
        retrieval_channel = obj["retrieval_channel"]
        gloss = obj["gloss"]

        if kind == "locked_term":
            if any(v is not None for v in (category, entity_id, entity_type, trust_tier, retrieval_channel, gloss)):
                raise ValueError("locked_term item must leave optional metadata null")
        elif kind == "dictionary_reference":
            category = _require_nullable_non_blank(category, "category", 256)
            if any(v is not None for v in (entity_id, entity_type, trust_tier, retrieval_channel, gloss)):
                raise ValueError("dictionary_reference item must leave knowledge metadata null")
        elif kind == "user_glossary":
            category = _require_enum(category, USER_GLOSSARY_KINDS, "category")
            entity_id = _require_non_blank(entity_id, "entity_id", MAX_GLOSSARY_ID_SCALARS)
            if any(v is not None for v in (entity_type, trust_tier, retrieval_channel)):
                raise ValueError("user_glossary item must leave knowledge metadata null")
            if gloss is not None:
                gloss = _require_safe_text(gloss, "gloss", MAX_GLOSSARY_NOTE_SCALARS)
        elif kind == "memory_reference":
            category = _require_enum(category, MEMORY_REFERENCE_MATCH_KINDS, "category")
            if any(
                v is not None
                for v in (entity_id, entity_type, trust_tier, retrieval_channel, gloss)
            ):
                raise ValueError("memory_reference item must leave knowledge metadata null")
        else:
            if category is not None:
                raise ValueError("domain_knowledge item must leave category null")
            entity_id = _require_non_blank(entity_id, "entity_id", 512)
            entity_type = _require_non_blank(entity_type, "entity_type", 256)
            trust_tier = _require_enum(trust_tier, KNOWLEDGE_TRUST_TIERS, "trust_tier")
            retrieval_channel = _require_enum(
                retrieval_channel, KNOWLEDGE_RETRIEVAL_CHANNELS, "retrieval_channel"
            )
            if gloss is not None:
                gloss = _require_safe_text(gloss, "gloss", 4000)

        return cls(
            kind=kind,
            source=source,
            zh=zh,
            en=en,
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
        raw_calls = obj["calls"]
        raw_items = obj["items"]
        raw_revisions = obj["knowledge_revisions"]
        if not isinstance(raw_calls, list) or len(raw_calls) > MAX_PROMPT_REFERENCE_CALLS:
            raise ValueError("prompt_references.calls is invalid")
        if not isinstance(raw_items, list) or len(raw_items) > MAX_PROMPT_REFERENCE_ITEMS:
            raise ValueError("prompt_references.items is invalid")
        if not isinstance(raw_revisions, list) or len(raw_revisions) > len(raw_calls):
            raise ValueError("prompt_references.knowledge_revisions is invalid")

        calls: list[PromptReferenceCall] = []
        expected_revisions: list[str] = []
        for idx, raw_call in enumerate(raw_calls):
            call = PromptReferenceCall.from_json(raw_call, expected_index=idx)
            calls.append(call)
            if call.knowledge_revision is not None and call.knowledge_revision not in expected_revisions:
                expected_revisions.append(call.knowledge_revision)
        if raw_revisions != expected_revisions:
            raise ValueError("prompt_references.knowledge_revisions does not match calls")
        items = tuple(PromptReferenceItem.from_json(raw_item, call_count=len(calls)) for raw_item in raw_items)
        return cls(
            calls=tuple(calls),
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
        if part.truncated:
            truncated = True
        offset = len(merged_calls)
        index_map: dict[int, int] = {}
        for call in part.calls:
            if len(merged_calls) >= MAX_PROMPT_REFERENCE_CALLS:
                truncated = True
                break
            new_index = offset + call.index
            index_map[call.index] = new_index
            merged_calls.append(
                PromptReferenceCall(
                    index=new_index,
                    attempt_kind=call.attempt_kind,
                    outcome=call.outcome,
                    knowledge_revision=call.knowledge_revision,
                )
            )
            if call.knowledge_revision is not None and call.knowledge_revision not in merged_revisions:
                merged_revisions.append(call.knowledge_revision)
        for item in part.items:
            remapped = tuple(index_map[i] for i in item.call_indexes if i in index_map)
            if not remapped:
                truncated = True
                continue
            dedup_key = (
                item.kind,
                item.source,
                item.zh,
                item.en,
                item.category,
                item.entity_id,
            )
            existing_pos = item_index_by_key.get(dedup_key)
            if existing_pos is not None:
                existing = merged_items[existing_pos]
                merged_call_indexes = tuple(dict.fromkeys((*existing.call_indexes, *remapped)))
                merged_gloss = existing.gloss if existing.gloss else item.gloss
                merged_items[existing_pos] = PromptReferenceItem(
                    kind=existing.kind,
                    source=existing.source,
                    zh=existing.zh,
                    en=existing.en,
                    category=existing.category,
                    entity_id=existing.entity_id,
                    entity_type=existing.entity_type if existing.entity_type is not None else item.entity_type,
                    trust_tier=existing.trust_tier if existing.trust_tier is not None else item.trust_tier,
                    retrieval_channel=(
                        existing.retrieval_channel
                        if existing.retrieval_channel is not None
                        else item.retrieval_channel
                    ),
                    gloss=merged_gloss,
                    call_indexes=merged_call_indexes,
                )
                continue
            if len(merged_items) >= MAX_PROMPT_REFERENCE_ITEMS:
                truncated = True
                break
            item_index_by_key[dedup_key] = len(merged_items)
            merged_items.append(
                PromptReferenceItem(
                    kind=item.kind,
                    source=item.source,
                    zh=item.zh,
                    en=item.en,
                    category=item.category,
                    entity_id=item.entity_id,
                    entity_type=item.entity_type,
                    trust_tier=item.trust_tier,
                    retrieval_channel=item.retrieval_channel,
                    gloss=item.gloss,
                    call_indexes=remapped,
                )
            )

    return PromptReferences(
        calls=tuple(merged_calls),
        items=tuple(merged_items),
        knowledge_revisions=tuple(merged_revisions),
        truncated=truncated,
    )


@dataclass(frozen=True)
class PromptReferenceRecord:
    """Ephemeral in-memory record of prompt references for one translation run.

    Never persisted to manuscript files, translation memory, or local user glossaries.
    """

    scope: Literal["document", "segment"]
    segment_index: int | None
    entry_kind: Literal["translation", "tm_reuse"]
    translation_kind: str
    references: PromptReferences | None
    request_id: str | None
    source_text: str
    target_text: str
    document_revision: int | None = None

    def is_stale(
        self,
        *,
        source_text: str,
        target_text: str,
        document_revision: int | None = None,
    ) -> bool:
        if source_text != self.source_text or target_text != self.target_text:
            return True
        if self.document_revision is not None and document_revision is not None:
            if document_revision != self.document_revision:
                return True
        return False
