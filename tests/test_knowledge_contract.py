"""Contract tests for ``knowledge-retrieval-v1`` and ``prompt-references-v1``.

Covers capability negotiation, Core ``v0.17.0`` / Core ``main`` K1 / Wave 1
abstention response parsing, ``retrieval_mode`` rejecting ``hybrid``,
``lock_eligible`` never ``True``, ``503 knowledge_unavailable`` handling, and
``TranslationRunner`` context/prompt-reference wiring.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest

from wuwaterm_client import document_controller as dc
from wuwaterm_client import errors, knowledge, semantic, strings
from wuwaterm_client.api import (
    CAPABILITY_KNOWLEDGE_RETRIEVAL,
    CAPABILITY_PROMPT_REFERENCES,
    ApiClient,
)
from wuwaterm_client.errors import (
    ERROR_KNOWLEDGE_UNAVAILABLE,
    ERROR_NOT_CONFIGURED,
    ERROR_UNKNOWN,
    ClientError,
)
from wuwaterm_client.manuscript import empty_workfile
from wuwaterm_client.ui import error_presentation

TOKEN = "wtd1.deadbeef.secret"
REV_A = "a" * 64
REV_B = "b" * 64
TERMS_REV = "c" * 64


def _client(handler) -> ApiClient:
    return ApiClient(
        "https://test",
        token_provider=lambda: TOKEN,
        _test_transport=httpx.MockTransport(handler),
    )


def _run(client: ApiClient, call):
    async def scenario():
        try:
            return await call(client)
        finally:
            await client.aclose()

    return asyncio.run(scenario())


def _legacy_hit(**overrides: Any) -> dict[str, Any]:
    hit: dict[str, Any] = {
        "entity_id": "ent-jinhsi",
        "source_surface": "今汐",
        "zh": "今汐",
        "en": "Jinhsi",
        "entity_type": "resonator",
        "trust_tier": "official_authoritative",
        "retrieval_channel": "lexical_alias",
        "score": 0.96,
        "context_gloss": "今州令尹，岁主「角」的共鸣者。",
        "lock_eligible": False,
    }
    hit.update(overrides)
    return hit


def _k1_hit(**overrides: Any) -> dict[str, Any]:
    hit = _legacy_hit()
    hit.update(
        {
            "source_file": "ConfigDB/RoleInfo.json",
            "source_id": "Role_1304",
            "match_reason": {
                "primary_channel": "lexical_alias",
                "channels": ["lexical_alias", "graph_neighbor"],
                "evidence_kind": "surface",
                "matched_spans": [{"start": 0, "end": 2}],
                "graph_boosted": True,
                "anchor_entity_ids": ["ent-jue"],
            },
            "contexts": [
                {
                    "context_kind": "role_bio",
                    "source_file": "TextMap/zh/MultiText.json",
                    "text_key": "RoleInfo_1304_Desc",
                    "zh_text": "今州令尹今汐，肩负守护今州之责。",
                    "en_text": "Jinhsi, Magistrate of Jinzhou, bears the duty of protecting the city.",
                    "truncated": False,
                }
            ],
            "relations": [
                {
                    "relation_type": "resonates_with",
                    "direction": "outgoing",
                    "related_entity_id": "ent-jue",
                    "related_zh": "角",
                    "related_en": "Jué",
                    "source_file": "ConfigDB/RoleStory.json",
                    "evidence_key": "Story_1304_01",
                }
            ],
        }
    )
    hit.update(overrides)
    return hit


def _provenance(**overrides: Any) -> dict[str, Any]:
    prov: dict[str, Any] = {
        "source_profile": "full",
        "source_commit": "d" * 40,
        "source_game_version": "2.4.0",
        "source_resource_version": "2.4.0.12",
        "source_changelist": "123456",
        "terms_db_revision": TERMS_REV,
    }
    prov.update(overrides)
    return prov


def _prompt_references_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "calls": [
            {
                "index": 0,
                "attempt_kind": "initial",
                "outcome": "response_received",
                "knowledge_revision": REV_A,
            }
        ],
        "items": [
            {
                "kind": "locked_term",
                "source": "今汐",
                "zh": "今汐",
                "en": "Jinhsi",
                "category": None,
                "entity_id": None,
                "entity_type": None,
                "trust_tier": None,
                "retrieval_channel": None,
                "gloss": None,
                "call_indexes": [0],
            },
            {
                "kind": "dictionary_reference",
                "source": "今州",
                "zh": "今州",
                "en": "Jinzhou",
                "category": "location",
                "entity_id": None,
                "entity_type": None,
                "trust_tier": None,
                "retrieval_channel": None,
                "gloss": None,
                "call_indexes": [0],
            },
            {
                "kind": "domain_knowledge",
                "source": "令尹",
                "zh": "令尹",
                "en": "Magistrate",
                "category": None,
                "entity_id": "ent-magistrate",
                "entity_type": "core_term",
                "trust_tier": "official_derived",
                "retrieval_channel": "lexical_alias",
                "gloss": "今州最高行政长官称号。",
                "call_indexes": [0],
            },
        ],
        "knowledge_revisions": [REV_A],
        "truncated": False,
    }
    payload.update(overrides)
    return payload


# -- Capability negotiation ------------------------------------------------


def test_capability_constants_and_negotiation() -> None:
    assert CAPABILITY_KNOWLEDGE_RETRIEVAL == "knowledge-retrieval-v1"
    assert CAPABILITY_PROMPT_REFERENCES == "prompt-references-v1"

    parsed = semantic.parse_capabilities(
        {
            "api_version": "v1",
            "capabilities": [
                "translation-context-v1",
                "knowledge-retrieval-v1",
                "prompt-references-v1",
            ],
            "request_id": "req-caps",
        }
    )
    assert CAPABILITY_KNOWLEDGE_RETRIEVAL in parsed
    assert CAPABILITY_PROMPT_REFERENCES in parsed


# -- KnowledgeQueryRequest validation --------------------------------------


def test_knowledge_request_pins_lexical_and_validates_bounds() -> None:
    req = knowledge.KnowledgeQueryRequest.build("今汐", top_k=5, categories=["resonator"])
    assert req.to_json_dict() == {
        "query": "今汐",
        "top_k": 5,
        "mode": "lexical",
        "categories": ["resonator"],
    }

    with pytest.raises(ValueError, match="lexical"):
        knowledge.KnowledgeQueryRequest.build("今汐", mode="hybrid")
    with pytest.raises(ValueError, match="blank"):
        knowledge.KnowledgeQueryRequest.build("   ")
    with pytest.raises(ValueError, match="500"):
        knowledge.KnowledgeQueryRequest.build("a" * 501)
    with pytest.raises(ValueError, match="top_k"):
        knowledge.KnowledgeQueryRequest.build("今汐", top_k=0)
    with pytest.raises(ValueError, match="top_k"):
        knowledge.KnowledgeQueryRequest.build("今汐", top_k=11)


# -- Multi-version response compatibility (v0.17 / main K1 / Wave 1) -------


def test_parses_core_v017_legacy_flat_response() -> None:
    payload = {
        "request_id": "req-legacy",
        "knowledge_revision": REV_A,
        "mode_used": "lexical",
        "hits": [_legacy_hit()],
    }
    resp = knowledge.KnowledgeQueryResponse.from_json(payload, query="今汐", top_k=5)
    assert resp.source_provenance is None
    assert resp.abstained is False
    assert resp.decision_reason == "matched"
    assert len(resp.hits) == 1
    assert resp.hits[0].match_reason is None
    assert resp.hits[0].contexts == ()
    assert resp.hits[0].relations == ()
    assert resp.hits[0].lock_eligible is False


def test_parses_core_main_k1_evidence_response() -> None:
    payload = {
        "request_id": "req-k1",
        "knowledge_revision": REV_A,
        "mode_used": "lexical",
        "source_provenance": _provenance(),
        "hits": [_k1_hit()],
    }
    resp = knowledge.KnowledgeQueryResponse.from_json(payload, query="今汐", top_k=5)
    assert resp.source_provenance is not None
    assert resp.source_provenance.source_game_version == "2.4.0"
    assert resp.abstained is False
    assert resp.decision_reason == "matched"
    hit = resp.hits[0]
    assert hit.source_file == "ConfigDB/RoleInfo.json"
    assert hit.match_reason is not None and hit.match_reason.graph_boosted is True
    assert hit.match_reason.anchor_entity_ids == ("ent-jue",)
    assert len(hit.contexts) == 1
    assert len(hit.relations) == 1
    assert hit.lock_eligible is False


@pytest.mark.parametrize(
    "reason",
    ["no_candidates", "below_evidence_threshold", "homograph_suppressed"],
)
def test_parses_wave1_abstained_and_decision_reason_fields(reason: str) -> None:
    payload = {
        "request_id": "req-abstain",
        "knowledge_revision": REV_A,
        "mode_used": "lexical",
        "abstained": True,
        "decision_reason": reason,
        "source_provenance": _provenance(),
        "hits": [],
    }
    resp = knowledge.KnowledgeQueryResponse.from_json(payload, query="椿", top_k=5)
    assert resp.abstained is True
    assert resp.decision_reason == reason
    assert resp.hits == ()


def test_abstained_and_decision_reason_consistency_and_legacy_zero_hits() -> None:
    # Legacy v0.17 / K1 response with zero hits maps to abstained=False, decision_reason="no_candidates"
    legacy_empty = {
        "request_id": "req-legacy-empty",
        "knowledge_revision": REV_A,
        "mode_used": "lexical",
        "hits": [],
    }
    resp = knowledge.KnowledgeQueryResponse.from_json(legacy_empty, query="未知词", top_k=5)
    assert resp.abstained is False
    assert resp.decision_reason == "no_candidates"
    assert resp.hits == ()

    # Half-pair fields are rejected
    only_abstained = {
        "request_id": "req-half-1",
        "knowledge_revision": REV_A,
        "mode_used": "lexical",
        "abstained": False,
        "hits": [_legacy_hit()],
    }
    with pytest.raises(ValueError, match="together"):
        knowledge.KnowledgeQueryResponse.from_json(only_abstained, query="今汐")

    only_reason = {
        "request_id": "req-half-2",
        "knowledge_revision": REV_A,
        "mode_used": "lexical",
        "decision_reason": "matched",
        "hits": [_legacy_hit()],
    }
    with pytest.raises(ValueError, match="together"):
        knowledge.KnowledgeQueryResponse.from_json(only_reason, query="今汐")

    # abstained=True cannot carry hits or decision_reason="matched"
    abstain_with_hits = {
        "request_id": "req-bad-1",
        "knowledge_revision": REV_A,
        "mode_used": "lexical",
        "abstained": True,
        "decision_reason": "below_evidence_threshold",
        "hits": [_legacy_hit()],
    }
    with pytest.raises(ValueError, match="empty hits"):
        knowledge.KnowledgeQueryResponse.from_json(abstain_with_hits, query="今汐")

    abstain_matched = {
        "request_id": "req-bad-2",
        "knowledge_revision": REV_A,
        "mode_used": "lexical",
        "abstained": True,
        "decision_reason": "matched",
        "hits": [],
    }
    with pytest.raises(ValueError, match="matched"):
        knowledge.KnowledgeQueryResponse.from_json(abstain_matched, query="今汐")

    # abstained=False requires decision_reason="matched" and at least one hit
    non_abstain_empty = {
        "request_id": "req-bad-3",
        "knowledge_revision": REV_A,
        "mode_used": "lexical",
        "abstained": False,
        "decision_reason": "matched",
        "hits": [],
    }
    with pytest.raises(ValueError, match="at least one hit"):
        knowledge.KnowledgeQueryResponse.from_json(non_abstain_empty, query="今汐")

    non_abstain_bad_reason = {
        "request_id": "req-bad-4",
        "knowledge_revision": REV_A,
        "mode_used": "lexical",
        "abstained": False,
        "decision_reason": "no_candidates",
        "hits": [_legacy_hit()],
    }
    with pytest.raises(ValueError, match="matched"):
        knowledge.KnowledgeQueryResponse.from_json(non_abstain_bad_reason, query="今汐")


def test_rejects_partial_mixed_k1_shape_and_unknown_decision_reason() -> None:
    mixed_k1 = {
        "request_id": "req-mixed",
        "knowledge_revision": REV_A,
        "mode_used": "lexical",
        "source_provenance": _provenance(),
        "hits": [_legacy_hit()],
    }
    with pytest.raises(ValueError):
        knowledge.KnowledgeQueryResponse.from_json(mixed_k1, query="今汐")

    bad_reason = {
        "request_id": "req-bad-reason",
        "knowledge_revision": REV_A,
        "mode_used": "lexical",
        "abstained": True,
        "decision_reason": "invented_reason",
        "hits": [],
    }
    with pytest.raises(ValueError, match="decision_reason"):
        knowledge.KnowledgeQueryResponse.from_json(bad_reason, query="今汐")

    extra_key = {
        "request_id": "req-extra",
        "knowledge_revision": REV_A,
        "mode_used": "lexical",
        "unexpected": 1,
        "hits": [],
    }
    with pytest.raises(ValueError, match="unexpected"):
        knowledge.KnowledgeQueryResponse.from_json(extra_key, query="今汐")


# -- ADR 0025: lock_eligible must never be True ----------------------------


def test_lock_eligible_true_is_rejected_in_wire_and_model() -> None:
    payload = {
        "request_id": "req-lock",
        "knowledge_revision": REV_A,
        "mode_used": "lexical",
        "hits": [_legacy_hit(lock_eligible=True)],
    }
    with pytest.raises(ValueError, match="lock_eligible"):
        knowledge.KnowledgeQueryResponse.from_json(payload, query="今汐")

    with pytest.raises(ValueError, match="lock_eligible"):
        knowledge.KnowledgeHit(
            entity_id="ent-1",
            source_surface="今汐",
            zh="今汐",
            en="Jinhsi",
            entity_type="resonator",
            trust_tier="official_authoritative",
            retrieval_channel="lexical_alias",
            score=1.0,
            context_gloss="",
            lock_eligible=True,  # type: ignore[arg-type]
        )


# -- retrieval_mode rejects hybrid -----------------------------------------


def test_retrieval_mode_allows_auto_lexical_off_and_rejects_hybrid() -> None:
    for mode in ("auto", "lexical", "off"):
        assert knowledge.validate_retrieval_mode(mode) == mode
        assert knowledge.validate_translation_context({"retrieval_mode": mode}) == {"retrieval_mode": mode}

    with pytest.raises(ValueError, match="retrieval_mode"):
        knowledge.validate_retrieval_mode("hybrid")

    sent: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={"kind": "llm", "text": "Jinhsi", "direction": "en", "dictionary_miss": False, "request_id": "r"},
        )

    with pytest.raises(ValueError, match="retrieval_mode"):
        _run(_client(handler), lambda c: c.translate("今汐", to="en", context={"retrieval_mode": "hybrid"}))
    assert sent == [], "hybrid retrieval_mode must be rejected before any request is sent"


# -- user-memory-context-v1 context validation ---------------------------


def test_translation_context_validates_user_memory_fields() -> None:
    out = knowledge.validate_translation_context(
        {
            "user_glossary_references": [
                {
                    "id": "term-1",
                    "source": "今汐",
                    "target": "Jinhsi",
                    "direction": "en",
                    "kind": "preferred_term",
                    "note": "多用此译",
                }
            ],
            "document_anchor": {
                "topic": "今州",
                "section_heading": "令尹",
                "active_entities": ["今汐"],
                "established_renderings": [{"source": "岁主", "target": "Sentinel"}],
            },
            "memory_references": [
                {"source": "开门", "target": "Open the door", "match_kind": "similar"}
            ],
        }
    )
    assert out["user_glossary_references"][0]["target"] == "Jinhsi"
    assert out["document_anchor"]["established_renderings"] == [
        {"source": "岁主", "target": "Sentinel"}
    ]
    assert out["memory_references"][0]["match_kind"] == "similar"

    glossary_entry = {
        "id": "t",
        "source": "词",
        "target": "Word",
        "direction": "en",
        "kind": "preferred_term",
    }
    with pytest.raises(ValueError, match="user_glossary_references"):
        knowledge.validate_translation_context(
            {"user_glossary_references": [dict(glossary_entry) for _ in range(17)]}
        )
    with pytest.raises(ValueError, match="kind"):
        knowledge.validate_translation_context(
            {"user_glossary_references": [{**glossary_entry, "kind": "official"}]}
        )
    with pytest.raises(ValueError, match="document_anchor"):
        knowledge.validate_translation_context(
            {
                "document_anchor": {
                    "topic": "题" * 120,
                    "section_heading": "节" * 120,
                    "active_entities": ["实" * 60, "体" * 60],
                }
            }
        )
    with pytest.raises(ValueError, match="established_renderings"):
        knowledge.validate_translation_context(
            {
                "document_anchor": {
                    "established_renderings": [{"source": "源" * 61, "target": "Target"}]
                }
            }
        )
    with pytest.raises(ValueError, match="memory_references"):
        knowledge.validate_translation_context(
            {
                "memory_references": [
                    {"source": "源" * 400, "target": "目" * 400, "match_kind": "similar"},
                    {"source": "源" * 400, "target": "目" * 400, "match_kind": "masked"},
                ]
            }
        )

    # Multi-line confirmed text is ordinary content (Core's rule): newlines,
    # carriage returns and tabs pass; only NUL/surrogates are refused.
    multiline = knowledge.validate_translation_context(
        {
            "user_glossary_references": [
                {**glossary_entry, "note": "第一行备注\n第二行"}
            ],
            "memory_references": [
                {
                    "source": "第一行\n第二行\r\n第三行",
                    "target": "Line one\nLine two\t(tab)",
                    "match_kind": "normalized",
                }
            ],
            "document_anchor": {"topic": "标题\n副题"},
        }
    )
    assert multiline["memory_references"][0]["source"].startswith("第一行\n")
    with pytest.raises(ValueError, match="surrogate or NUL"):
        knowledge.validate_translation_context(
            {
                "memory_references": [
                    {"source": "坏\x00文本", "target": "Bad", "match_kind": "similar"}
                ]
            }
        )


def test_prompt_references_accept_user_glossary_and_memory_kinds() -> None:
    payload = _prompt_references_payload()
    payload["items"] = [
        {
            "kind": "user_glossary",
            "source": "今汐",
            "zh": "今汐",
            "en": "Jinhsi",
            "category": "preferred_term",
            "entity_id": "term-1",
            "entity_type": None,
            "trust_tier": None,
            "retrieval_channel": None,
            "gloss": "多用此译",
            "call_indexes": [0],
        },
        {
            "kind": "memory_reference",
            "source": "开门",
            "zh": "开门",
            "en": "Open the door",
            "category": "similar",
            "entity_id": None,
            "entity_type": None,
            "trust_tier": None,
            "retrieval_channel": None,
            "gloss": None,
            "call_indexes": [0],
        },
    ]
    parsed = knowledge.PromptReferences.from_json(payload)
    grouped = parsed.items_by_kind()
    assert len(grouped["user_glossary"]) == 1
    assert len(grouped["memory_reference"]) == 1


def test_api_translate_strips_user_memory_fields_without_the_capability() -> None:
    memory_context = {
        "retrieval_mode": "auto",
        "user_glossary_references": [
            {
                "id": "term-1",
                "source": "今汐",
                "target": "Jinhsi",
                "direction": "en",
                "kind": "preferred_term",
                "note": "",
            }
        ],
        "memory_references": [{"source": "开门", "target": "Open", "match_kind": "masked"}],
    }

    def capabilities_handler(caps: list[str]):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/capabilities":
                return httpx.Response(
                    200,
                    json={"api_version": "v1", "capabilities": caps, "request_id": "req-caps"},
                )
            return httpx.Response(
                200,
                json={
                    "kind": "llm",
                    "text": "Jinhsi",
                    "direction": "en",
                    "dictionary_miss": False,
                    "request_id": "req-tr",
                },
            )

        return handler

    # Older server: the capability list lacks user-memory-context-v1.
    sent_old: list[dict[str, Any]] = []

    def old_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/translations":
            sent_old.append(json.loads(request.content))
        return capabilities_handler(["translation-context-v1"])(request)

    async def old_scenario(client: ApiClient) -> None:
        await client.get_capabilities()
        await client.translate("今汐", to="en", context=dict(memory_context))

    _run(_client(old_handler), old_scenario)
    assert sent_old[-1]["context"] == {"retrieval_mode": "auto"}

    # Newer server: the fields pass through once the capability is listed.
    sent_new: list[dict[str, Any]] = []

    def new_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/translations":
            sent_new.append(json.loads(request.content))
        return capabilities_handler(["translation-context-v1", "user-memory-context-v1"])(
            request
        )

    async def new_scenario(client: ApiClient) -> None:
        await client.get_capabilities()
        await client.translate("今汐", to="en", context=dict(memory_context))

    _run(_client(new_handler), new_scenario)
    assert sent_new[-1]["context"]["user_glossary_references"][0]["source"] == "今汐"
    assert sent_new[-1]["context"]["memory_references"][0]["match_kind"] == "masked"


def test_api_client_forgets_capabilities_when_the_address_changes() -> None:
    sent: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/capabilities":
            return httpx.Response(
                200,
                json={
                    "api_version": "v1",
                    "capabilities": ["translation-context-v1", "user-memory-context-v1"],
                    "request_id": "req-caps",
                },
            )
        sent.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "kind": "llm",
                "text": "Jinhsi",
                "direction": "en",
                "dictionary_miss": False,
                "request_id": "req-tr",
            },
        )

    context = {
        "retrieval_mode": "auto",
        "memory_references": [{"source": "开门", "target": "Open", "match_kind": "masked"}],
    }

    async def scenario(client: ApiClient) -> None:
        await client.get_capabilities()
        await client.translate("今汐", to="en", context=dict(context))
        client.update_base_url("https://other.example.invalid")
        await client.translate("今汐", to="en", context=dict(context))

    _run(_client(handler), scenario)
    assert sent[0]["context"].get("memory_references")
    # After the switch the old server's capability list no longer applies.
    assert sent[1]["context"] == {"retrieval_mode": "auto"}


# -- ApiClient.query_knowledge & 503 handling ------------------------------


def test_api_query_knowledge_sends_lexical_and_handles_503() -> None:
    captured: list[dict[str, Any]] = []

    def ok_handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.path == "/v1/knowledge/query"
        captured.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "request_id": "req-k-ok",
                "knowledge_revision": REV_A,
                "mode_used": "lexical",
                "source_provenance": _provenance(),
                "hits": [_k1_hit()],
            },
        )

    result = _run(_client(ok_handler), lambda c: c.query_knowledge("今汐", top_k=3, categories=["resonator"]))
    assert captured == [{"query": "今汐", "top_k": 3, "mode": "lexical", "categories": ["resonator"]}]
    assert result.request_id == "req-k-ok"
    assert len(result.hits) == 1

    # 503 with structured knowledge_unavailable error body
    def unavailable_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            503,
            json={
                "error": {"code": "knowledge_unavailable", "message": "companion knowledge db inactive"},
                "request_id": "req-503",
            },
        )

    with pytest.raises(ClientError) as raised:
        _run(_client(unavailable_handler), lambda c: c.query_knowledge("今汐"))
    assert raised.value.code == ERROR_KNOWLEDGE_UNAVAILABLE
    assert raised.value.status_code == 503
    assert raised.value.request_id == "req-503"
    assert raised.value.message == strings.ERROR_MSG_KNOWLEDGE_UNAVAILABLE
    presentation = error_presentation.presentation_for(ERROR_KNOWLEDGE_UNAVAILABLE)
    assert presentation.severity == error_presentation.SEVERITY_WARN
    assert presentation.surface == error_presentation.SURFACE_BANNER
    assert presentation.action == error_presentation.ACTION_RETRY

    # Plain 503 fallback also maps cleanly to knowledge_unavailable
    with pytest.raises(ClientError) as raised_plain:
        _run(_client(lambda req: httpx.Response(503, text="Service Unavailable")), lambda c: c.query_knowledge("今汐"))
    assert raised_plain.value.code == ERROR_KNOWLEDGE_UNAVAILABLE
    assert raised_plain.value.status_code == 503

    # Unconfigured client refuses without sending
    unconfigured = ApiClient(None, token_provider=lambda: None)
    with pytest.raises(ClientError) as raised_unconf:
        _run(unconfigured, lambda c: c.query_knowledge("今汐"))
    assert raised_unconf.value.code == ERROR_NOT_CONFIGURED


# -- ApiClient.translate with include_prompt_references --------------------


def test_api_translate_prompt_references_roundtrip_and_missing_guard() -> None:
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        captured.append(body)
        return httpx.Response(
            200,
            json={
                "kind": "llm",
                "text": "Jinhsi is the Magistrate of Jinzhou.",
                "direction": "en",
                "dictionary_miss": False,
                "request_id": "req-tr-pr",
                "prompt_references": _prompt_references_payload(),
            },
        )

    res = _run(
        _client(handler),
        lambda c: c.translate(
            "今汐是今州令尹。",
            to="en",
            context={"retrieval_mode": "lexical"},
            include_prompt_references=True,
        ),
    )
    assert captured == [
        {
            "text": "今汐是今州令尹。",
            "to": "en",
            "context": {"retrieval_mode": "lexical"},
            "include_prompt_references": True,
        }
    ]
    assert res.prompt_references is not None
    grouped = res.prompt_references.items_by_kind()
    assert len(grouped["locked_term"]) == 1
    assert len(grouped["dictionary_reference"]) == 1
    assert len(grouped["domain_knowledge"]) == 1

    # Missing prompt_references when explicitly requested is rejected as schema error
    def missing_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "kind": "llm",
                "text": "Jinhsi",
                "direction": "en",
                "dictionary_miss": False,
                "request_id": "req-no-pr",
            },
        )

    with pytest.raises(ClientError) as raised:
        _run(_client(missing_handler), lambda c: c.translate("今汐", to="en", include_prompt_references=True))
    assert raised.value.code == ERROR_UNKNOWN


# -- PromptReferences merging & staleness ----------------------------------


def test_merge_prompt_references_and_stale_detection() -> None:
    p1_payload = _prompt_references_payload()
    # Clear gloss on domain_knowledge item in first call to verify non-empty gloss preservation on merge
    p1_payload["items"][2]["gloss"] = None
    p1 = knowledge.PromptReferences.from_json(p1_payload)

    p2_payload = _prompt_references_payload(
        calls=[
            {
                "index": 0,
                "attempt_kind": "paragraph_repair",
                "outcome": "response_received",
                "knowledge_revision": REV_B,
            }
        ],
        knowledge_revisions=[REV_B],
        truncated=True,
    )
    p2_payload["items"].append(
        {
            "kind": "locked_term",
            "source": "角",
            "zh": "角",
            "en": "Jué",
            "category": None,
            "entity_id": None,
            "entity_type": None,
            "trust_tier": None,
            "retrieval_channel": None,
            "gloss": None,
            "call_indexes": [0],
        }
    )
    p2 = knowledge.PromptReferences.from_json(p2_payload)
    merged = knowledge.merge_prompt_references([p1, p2])
    assert [c.index for c in merged.calls] == [0, 1]
    assert merged.knowledge_revisions == (REV_A, REV_B)
    assert merged.truncated is True
    # Identical items from call 0 and call 1 are deduplicated with ordered unique call_indexes
    assert len(merged.items) == 4
    assert merged.items[0].call_indexes == (0, 1)
    assert merged.items[1].call_indexes == (0, 1)
    assert merged.items[2].call_indexes == (0, 1)
    assert merged.items[2].gloss == "今州最高行政长官称号。"
    assert merged.items[3].zh == "角"
    assert merged.items[3].call_indexes == (1,)

    record = knowledge.PromptReferenceRecord(
        scope="document",
        segment_index=None,
        entry_kind="translation",
        translation_kind="llm",
        references=merged,
        request_id="req-1",
        source_text="今汐",
        target_text="Jinhsi",
        document_revision=3,
    )
    assert not record.is_stale(source_text="今汐", target_text="Jinhsi", document_revision=3)
    assert record.is_stale(source_text="今汐。", target_text="Jinhsi", document_revision=3)
    assert record.is_stale(source_text="今汐", target_text="Jinhsi!", document_revision=3)
    assert record.is_stale(source_text="今汐", target_text="Jinhsi", document_revision=4)


# -- TranslationRunner user-memory-context assembly ------------------------


def test_translation_runner_assembles_user_memory_context_and_harvests() -> None:
    from types import SimpleNamespace

    from wuwaterm_client.services.translation_runner import TranslationRunner

    host = SimpleNamespace(
        termbase_entries=lambda: [
            {
                "id": "term-1",
                "source": "今汐",
                "target": "Jinhsi",
                "direction": "en",
                "kind": "preferred_term",
                "note": "",
            }
        ]
    )
    runner = TranslationRunner(
        get_api_client=lambda: None,
        host=host,
        edits=None,
        alignment=None,
        translation_memory=None,
        tm_provenance=lambda: (None, None),
        refresh_identity=lambda: None,
        set_capabilities=lambda caps: None,
        structure_known_unavailable=lambda: False,
        start_structure_check=lambda **kwargs: False,
        note_structure_progress=lambda text: None,
    )
    segments = ["# 今州指南\n今汐登场。", "今汐走进酒馆。"]
    ctx = runner._build_translation_context(
        context_on=True,
        knowledge_on=False,
        retrieval_mode="auto",
        before=None,
        precedents=[],
        memory_on=True,
        authorized=True,
        source_text="今汐走进酒馆。",
        direction="en",
        segments=segments,
        segment_index=1,
        established_renderings=(("岁主", "Sentinel"),),
    )
    assert ctx is not None
    assert ctx["user_glossary_references"][0]["source"] == "今汐"
    assert ctx["document_anchor"]["topic"] == "今州指南"
    assert ctx["document_anchor"]["established_renderings"] == [
        {"source": "岁主", "target": "Sentinel"}
    ]
    assert "memory_references" not in ctx  # no memory attached to this runner

    # The three authorization/capability behaviors: local-store content needs
    # BOTH the capability and the explicit opt-in; the manuscript-derived
    # anchor follows context + capability alone; without the capability
    # nothing new is attached at all.
    unauthorized = runner._build_translation_context(
        context_on=True,
        knowledge_on=False,
        retrieval_mode="auto",
        before=None,
        precedents=[],
        memory_on=True,
        authorized=False,
        source_text="今汐走进酒馆。",
        direction="en",
        segments=segments,
        segment_index=1,
        established_renderings=(("岁主", "Sentinel"),),
    )
    assert unauthorized is not None
    assert "user_glossary_references" not in unauthorized
    assert unauthorized["document_anchor"]["established_renderings"] == [
        {"source": "岁主", "target": "Sentinel"}
    ]

    no_capability = runner._build_translation_context(
        context_on=True,
        knowledge_on=False,
        retrieval_mode="auto",
        before=None,
        precedents=[],
        memory_on=False,
        authorized=True,
        source_text="今汐走进酒馆。",
        direction="en",
        segments=segments,
        segment_index=1,
        established_renderings=(("岁主", "Sentinel"),),
    )
    assert no_capability is None

    legacy = runner._build_translation_context(
        context_on=True,
        knowledge_on=False,
        retrieval_mode="auto",
        before={"source": "前文", "target": "Before"},
        precedents=[],
        source_text="今汐走进酒馆。",
        direction="en",
        segments=segments,
        segment_index=1,
    )
    assert legacy == {"before": {"source": "前文", "target": "Before"}}

    payload = _prompt_references_payload()
    payload["items"] = payload["items"][:1]  # locked 今汐 -> Jinhsi
    refs = knowledge.PromptReferences.from_json(payload)
    harvested = runner._harvest_established(
        "今汐：我们走。",
        "Jinhsi: Let's go.",
        direction="en",
        references=refs,
        already=(),
    )
    assert ("今汐", "Jinhsi") in [entry.as_pair() for entry in harvested]
    # An official locked term is the dictionary's automatic decision, not a
    # translator's, so it must not outrank this segment's own matches.
    assert harvested[0].authority == knowledge.RENDERING_AUTHORITY_AUTO

    glossary_payload = _prompt_references_payload()
    glossary_payload["items"] = [
        {
            **glossary_payload["items"][0],
            "kind": "user_glossary",
            "category": "preferred_term",
            "entity_id": "term-1",
        }
    ]
    glossary = runner._harvest_established(
        "今汐：我们走。",
        "Jinhsi: Let's go.",
        direction="en",
        references=knowledge.PromptReferences.from_json(glossary_payload),
        already=(),
    )
    assert glossary[0].authority == knowledge.RENDERING_AUTHORITY_HUMAN
    # A host without the authorization switch is unauthorized by default.
    assert runner._memory_authorized() is False


def test_established_ledger_keeps_harvesting_past_the_projection_cap() -> None:
    """The six-pair bound belongs to one request, never to the whole run.

    A long manuscript must keep collecting names after the first few pairs:
    a name first seen in segment 8 still has to reach the request for a later
    segment that repeats it.
    """
    from types import SimpleNamespace

    from wuwaterm_client.services.translation_runner import TranslationRunner

    host = SimpleNamespace(termbase_entries=lambda: [])
    runner = TranslationRunner(
        get_api_client=lambda: None,
        host=host,
        edits=None,
        alignment=None,
        translation_memory=None,
        tm_provenance=lambda: (None, None),
        refresh_identity=lambda: None,
        set_capabilities=lambda caps: None,
        structure_known_unavailable=lambda: False,
        start_structure_check=lambda **kwargs: False,
        note_structure_progress=lambda text: None,
    )
    ledger: tuple[tuple[str, str], ...] = ()
    names = [f"角色{index}" for index in range(10)]
    for index, name in enumerate(names):
        ledger = runner._harvest_established(
            f"{name}：我们走。",
            f"Character{index}: Let's go.",
            direction="en",
            references=None,
            already=ledger,
        )
    # Nothing past the sixth pair was dropped from the ledger.
    assert [entry.source for entry in ledger] == names

    # Both hit this text, so the more recent one wins the first slot.
    projected = runner._project_established(ledger, "角色0和角色9")
    assert projected[0].as_pair() == ("角色9", "Character9")
    assert projected[1].as_pair() == ("角色0", "Character0")
    assert len(projected) == knowledge.MAX_DOCUMENT_ANCHOR_RENDERINGS_LEGACY

    # Segment 10 repeats only the name first established in segment 8.
    segments = [f"第{index}段。" for index in range(10)] + ["角色8回来了。"]
    ctx = runner._build_translation_context(
        context_on=True,
        knowledge_on=False,
        retrieval_mode="auto",
        before=None,
        precedents=[],
        memory_on=True,
        authorized=True,
        source_text=segments[-1],
        direction="en",
        segments=segments,
        segment_index=10,
        established_renderings=ledger,
    )
    assert ctx is not None
    renderings = ctx["document_anchor"]["established_renderings"]
    assert renderings[0] == {"source": "角色8", "target": "Character8"}
    assert len(renderings) == knowledge.MAX_DOCUMENT_ANCHOR_RENDERINGS_LEGACY


# -- long-doc-ledger-v1 wire shape -------------------------------------------


def test_translation_runner_sends_profiles_only_to_a_long_doc_backend() -> None:
    """The anchor carries the profiles of the wide contract only, and its own
    projection (dedupe, caps) never changes the caller's list."""
    from types import SimpleNamespace

    from wuwaterm_client.services.translation_runner import TranslationRunner

    host = SimpleNamespace(termbase_entries=lambda: [])
    runner = TranslationRunner(
        get_api_client=lambda: None,
        host=host,
        edits=None,
        alignment=None,
        translation_memory=None,
        tm_provenance=lambda: (None, None),
        refresh_identity=lambda: None,
        set_capabilities=lambda caps: None,
        structure_known_unavailable=lambda: False,
        start_structure_check=lambda **kwargs: False,
        note_structure_progress=lambda text: None,
    )
    # Straße and STRASSE collide only under the anchor's casefold projection.
    profiles = (
        {"name": "Straße", "rendering": "Strasse", "pronoun": "she", "address": ""},
        {"name": "STRASSE", "rendering": "Street", "pronoun": "", "address": "大人"},
    )
    original = [dict(profile) for profile in profiles]
    # A heading gives the legacy anchor a base field: without profiles the
    # projection may then still be non-empty (and never carries them). The
    # context is built at the second segment, after the tracker has fed the
    # heading.
    segments = ["# 今州指南\nStraße geht.", "STRASSE kommt."]

    def context(long_doc: bool) -> dict:
        value = runner._build_translation_context(
            context_on=True,
            knowledge_on=False,
            retrieval_mode="auto",
            before=None,
            precedents=[],
            memory_on=True,
            authorized=True,
            source_text=segments[1],
            direction="en",
            segments=segments,
            segment_index=1,
            long_doc=long_doc,
            entity_profiles=profiles,
        )
        assert value is not None
        return value

    wide = context(True)["document_anchor"]
    # The projection keeps the first colliding entry, drops the empty fields
    # and never writes back into the saved list.
    assert wide["entity_profiles"] == [{"name": "Straße", "rendering": "Strasse", "pronoun": "she"}]
    assert [dict(profile) for profile in profiles] == original
    legacy = context(False)["document_anchor"]
    assert legacy.get("topic") or legacy.get("section_heading")
    assert "entity_profiles" not in legacy


def test_long_doc_anchor_normalization_keeps_the_wide_shape() -> None:
    anchor = {
        "topic": "今州",
        "section_path": ["卷一", "第一章"],
        "active_entities": ["今汐"],
        "established_renderings": [
            {
                "source": f"角色{index}来源",
                "target": f"Hero{index}译名",
                "authority": "auto",
            }
            for index in range(11)
        ]
        + [{"source": "岁主", "target": "Sentinel", "authority": "human"}],
        "entity_profiles": [
            {"name": "今汐", "rendering": "Jinhsi", "pronoun": "she", "address": "令尹"}
        ],
    }
    wide = knowledge.normalize_document_anchor(anchor, long_doc=True)
    assert wide is not None
    assert wide["section_path"] == ["卷一", "第一章"]
    assert "section_heading" not in wide
    assert wide["established_renderings"][0] == {
        "source": "岁主",
        "target": "Sentinel",
        "authority": "human",
    }
    assert len(wide["established_renderings"]) == knowledge.MAX_DOCUMENT_ANCHOR_RENDERINGS
    assert wide["entity_profiles"][0]["pronoun"] == "she"


def test_long_doc_anchor_normalization_stays_inside_720_scalars() -> None:
    anchor = {
        "topic": "题" * 20,
        "established_renderings": [
            {"source": f"角色{index}" + "源" * 20, "target": f"Hero{index}" + "译" * 20}
            for index in range(12)
        ]
        + [{"source": "岁主", "target": "Sentinel", "authority": "human"}],
    }
    wide = knowledge.normalize_document_anchor(anchor, long_doc=True)
    assert wide is not None
    assert wide["established_renderings"][0]["source"] == "岁主"
    total = (
        len(wide["topic"])
        + sum(len(level) for level in wide.get("section_path", ()))
        + len(wide.get("section_heading", ""))
        + sum(len(entity) for entity in wide["active_entities"])
        + sum(
            len(pair["source"]) + len(pair["target"])
            for pair in wide["established_renderings"]
        )
    )
    assert total <= knowledge.MAX_DOCUMENT_ANCHOR_SCALARS


def test_legacy_anchor_normalization_folds_the_path_and_drops_the_new_fields() -> None:
    anchor = {
        "topic": "今州",
        "section_path": ["卷一", "第一章"],
        "established_renderings": [
            {"source": f"角色{index}", "target": f"Hero{index}"} for index in range(8)
        ]
        + [{"source": "岁主", "target": "Sentinel", "authority": "human"}],
        "entity_profiles": [{"name": "今汐", "rendering": "Jinhsi"}],
    }
    legacy = knowledge.normalize_document_anchor(anchor, long_doc=False)
    assert legacy is not None
    # The breadcrumb leaf is the most specific heading the old field can hold.
    assert legacy["section_heading"] == "第一章"
    assert "section_path" not in legacy
    assert "entity_profiles" not in legacy
    assert len(legacy["established_renderings"]) == (
        knowledge.MAX_DOCUMENT_ANCHOR_RENDERINGS_LEGACY
    )
    assert all(set(pair) == {"source", "target"} for pair in legacy["established_renderings"])
    assert legacy["established_renderings"][0] == {"source": "岁主", "target": "Sentinel"}
    total = (
        len(legacy["topic"])
        + len(legacy["section_heading"])
        + sum(len(entity) for entity in legacy["active_entities"])
        + sum(
            len(pair["source"]) + len(pair["target"])
            for pair in legacy["established_renderings"]
        )
    )
    assert total <= knowledge.MAX_DOCUMENT_ANCHOR_SCALARS_LEGACY


def test_translation_context_accepts_the_long_document_anchor_and_its_bounds() -> None:
    anchor = {
        "topic": "今州",
        "section_path": ["卷一", "第一章"],
        "established_renderings": [
            {"source": f"角色{index}", "target": f"Hero{index}", "authority": "auto"}
            for index in range(12)
        ],
        "entity_profiles": [
            {"name": "今汐", "rendering": "Jinhsi", "pronoun": "she", "address": "令尹"}
        ],
    }
    out = knowledge.validate_translation_context({"document_anchor": anchor})
    assert out["document_anchor"]["section_path"] == ["卷一", "第一章"]
    assert out["document_anchor"]["established_renderings"][0]["authority"] == "auto"

    with pytest.raises(ValueError, match="at most 12"):
        knowledge.validate_translation_context(
            {
                "document_anchor": {
                    "established_renderings": [
                        {"source": f"S{index}", "target": f"T{index}"}
                        for index in range(13)
                    ]
                }
            }
        )
    with pytest.raises(ValueError, match="720"):
        knowledge.validate_translation_context(
            {
                "document_anchor": {
                    "established_renderings": [
                        {"source": "源" * 60, "target": "译" * 60}
                        for _ in range(7)
                    ]
                }
            }
        )
    with pytest.raises(ValueError, match="pronoun"):
        knowledge.validate_translation_context(
            {"document_anchor": {"entity_profiles": [{"name": "今汐", "pronoun": "xe"}]}}
        )


class _FakeSectionPathTracker:
    """Test double for Core's tracker: one heading level, no segment window."""

    def __init__(self) -> None:
        self._path: tuple[str, ...] = ()

    @property
    def path(self) -> tuple[str, ...]:
        return self._path

    def feed(self, segment: str) -> tuple[str, ...]:
        for line in segment.splitlines():
            if line.startswith("#"):
                self._path = (line.lstrip("#").strip(),)
        return self._path


class _FakeAnchorModule:
    """Stand-in for ``wuwaterm.document_anchor`` with the wide contract.

    Windows CI pins Core v0.24.0, so the long-document branches are exercised
    through this seam instead of depending on whichever Core is installed.
    """

    MAX_DOCUMENT_ANCHOR_ESTABLISHED_RENDERINGS = knowledge.MAX_DOCUMENT_ANCHOR_RENDERINGS
    SectionPathTracker = _FakeSectionPathTracker

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def extract_document_anchor(
        self,
        segments,
        index,
        *,
        established_renderings=(),
        section_path=(),
        entity_profiles=(),
    ):
        from types import SimpleNamespace

        self.calls.append(
            {
                "index": index,
                "established_renderings": tuple(established_renderings),
                "section_path": tuple(section_path),
                "entity_profiles": tuple(entity_profiles),
            }
        )
        renderings = []
        for item in established_renderings:
            if isinstance(item, dict):
                renderings.append(dict(item))
            elif isinstance(item, (tuple, list)) and len(item) == 3:
                renderings.append(
                    {"source": item[0], "target": item[1], "authority": item[2]}
                )
            elif isinstance(item, (tuple, list)) and len(item) == 2:
                renderings.append({"source": item[0], "target": item[1]})
        return SimpleNamespace(
            as_prompt_dict=lambda: {
                "topic": "",
                "section_heading": "第八章",
                "active_entities": [],
                "established_renderings": renderings,
                "section_path": list(section_path),
                "entity_profiles": [dict(profile) for profile in entity_profiles],
            }
        )


def _anchor_runner():
    from types import SimpleNamespace

    from wuwaterm_client.services.translation_runner import TranslationRunner

    return TranslationRunner(
        get_api_client=lambda: None,
        host=SimpleNamespace(termbase_entries=lambda: []),
        edits=None,
        alignment=None,
        translation_memory=None,
        tm_provenance=lambda: (None, None),
        refresh_identity=lambda: None,
        set_capabilities=lambda caps: None,
        structure_known_unavailable=lambda: False,
        start_structure_check=lambda **kwargs: False,
        note_structure_progress=lambda text: None,
    )


def test_long_doc_anchor_keeps_the_breadcrumb_across_fifteen_segments(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from wuwaterm_client.services import translation_runner as runner_module

    fake = _FakeAnchorModule()
    monkeypatch.setattr(runner_module, "_core_anchor_module", lambda: fake)
    runner = _anchor_runner()
    segments = ["# 卷一"] + [f"第{index}段。" for index in range(1, 15)] + ["尾段。"]
    paths = runner._section_paths(segments)
    # The chapter opened in segment 0 is still known at segment 15, far past
    # the extractor's eight-segment window.
    assert paths[0] == ()
    assert paths[15] == ("卷一",)
    ledger = tuple(
        runner_module.Established(f"角色{index}", f"Hero{index}") for index in range(11)
    ) + (
        runner_module.Established("岁主", "Sentinel", knowledge.RENDERING_AUTHORITY_HUMAN),
    )
    ctx = runner._build_translation_context(
        context_on=True,
        knowledge_on=False,
        retrieval_mode="auto",
        before=None,
        precedents=[],
        memory_on=True,
        authorized=False,
        source_text=segments[15],
        direction="en",
        segments=segments,
        segment_index=15,
        established_renderings=ledger,
        long_doc=True,
        section_path=paths[15],
        entity_profiles=(
            {"name": "今汐", "rendering": "Jinhsi", "pronoun": "she"},
        ),
    )
    assert ctx is not None
    anchor = ctx["document_anchor"]
    assert anchor["section_path"] == ["卷一"]
    assert "section_heading" not in anchor
    assert anchor["established_renderings"][0] == {
        "source": "岁主",
        "target": "Sentinel",
        "authority": "human",
    }
    assert len(anchor["established_renderings"]) == knowledge.MAX_DOCUMENT_ANCHOR_RENDERINGS
    assert anchor["entity_profiles"][0]["pronoun"] == "she"
    assert fake.calls[-1]["section_path"] == ("卷一",)
    assert fake.calls[-1]["entity_profiles"]


def test_anchor_degrades_without_the_long_doc_capability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from wuwaterm_client.services import translation_runner as runner_module

    fake = _FakeAnchorModule()
    monkeypatch.setattr(runner_module, "_core_anchor_module", lambda: fake)
    runner = _anchor_runner()
    segments = ["# 卷一", "# 第一章", "正文。"]
    ledger = tuple(
        runner_module.Established(f"角色{index}", f"Hero{index}") for index in range(7)
    ) + (
        runner_module.Established("岁主", "Sentinel", knowledge.RENDERING_AUTHORITY_HUMAN),
    )
    ctx = runner._build_translation_context(
        context_on=True,
        knowledge_on=False,
        retrieval_mode="auto",
        before=None,
        precedents=[],
        memory_on=True,
        authorized=False,
        source_text=segments[2],
        direction="en",
        segments=segments,
        segment_index=2,
        established_renderings=ledger,
        long_doc=False,
        section_path=("卷一", "第一章"),
        entity_profiles=(
            {"name": "今汐", "rendering": "Jinhsi", "pronoun": "she"},
        ),
    )
    assert ctx is not None
    anchor = ctx["document_anchor"]
    # The old single heading field keeps the breadcrumb's most specific level.
    assert anchor["section_heading"] == "第一章"
    assert "section_path" not in anchor
    assert "entity_profiles" not in anchor
    assert len(anchor["established_renderings"]) == (
        knowledge.MAX_DOCUMENT_ANCHOR_RENDERINGS_LEGACY
    )
    assert all(set(pair) == {"source", "target"} for pair in anchor["established_renderings"])
    assert anchor["established_renderings"][0] == {"source": "岁主", "target": "Sentinel"}


class _FakeLegacyAnchorModule:
    """Stand-in for Core v0.24.0's anchor module: no breadcrumb, no grades."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []

    def extract_document_anchor(self, segments, index, *, established_renderings=()):
        from types import SimpleNamespace

        self.calls.append(tuple(established_renderings))
        return SimpleNamespace(
            as_prompt_dict=lambda: {
                "topic": "今州",
                "section_heading": "第八章",
                "active_entities": ["今汐"],
                "established_renderings": [
                    {"source": source, "target": target}
                    for source, target in established_renderings
                ],
            }
        )


def test_a_remote_long_doc_backend_gets_the_wide_anchor_from_an_old_local_core(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The target backend decides the wire shape, not the embedded Core.

    Windows embeds Core v0.24.0 while a remote v0.25.0 server already accepts
    long-doc-ledger-v1; the old local extractor may only supply the document
    fields, and the ledger projection must still go out graded and wide.
    """
    from wuwaterm_client.services import translation_runner as runner_module

    fake = _FakeLegacyAnchorModule()
    monkeypatch.setattr(runner_module, "_core_anchor_module", lambda: fake)
    runner = _anchor_runner()
    segments = ["# 卷一", "# 第八章", "正文。"]
    ledger = tuple(
        runner_module.Established("角" * 26 + f"{index:02d}", "色" * 26 + f"{index:02d}")
        for index in range(14)
    )
    ctx = runner._build_translation_context(
        context_on=True,
        knowledge_on=False,
        retrieval_mode="auto",
        before=None,
        precedents=[],
        memory_on=True,
        authorized=False,
        source_text=segments[2],
        direction="en",
        segments=segments,
        segment_index=2,
        established_renderings=ledger,
        long_doc=True,
        section_path=("卷一", "第八章"),
        entity_profiles=(
            {"name": "今汐", "rendering": "Jinhsi", "pronoun": "she"},
        ),
    )
    assert ctx is not None
    anchor = ctx["document_anchor"]
    # The old extractor never sees pairs; the projection fills them in after.
    assert fake.calls == [()]
    assert "section_path" not in anchor
    assert anchor["section_heading"] == "第八章"
    assert anchor["entity_profiles"][0]["pronoun"] == "she"
    assert len(anchor["established_renderings"]) == knowledge.MAX_DOCUMENT_ANCHOR_RENDERINGS
    assert all(
        "authority" in pair for pair in anchor["established_renderings"]
    )
    total = (
        len(anchor["topic"])
        + len(anchor["section_heading"])
        + sum(len(entity) for entity in anchor["active_entities"])
        + sum(
            len(pair["source"]) + len(pair["target"])
            for pair in anchor["established_renderings"]
        )
        + sum(sum(len(value) for value in profile.values()) for profile in anchor["entity_profiles"])
    )
    assert total <= knowledge.MAX_DOCUMENT_ANCHOR_SCALARS


def test_projection_prefers_this_segment_over_unrelated_history() -> None:
    from wuwaterm_client.services.translation_runner import Established

    runner = _anchor_runner()
    ledger = tuple(
        Established(f"旧名{index}", f"Old{index}", knowledge.RENDERING_AUTHORITY_HUMAN)
        for index in range(12)
    ) + (Established("今汐", "Jinhsi"),)
    projected = runner._project_established(ledger, "今汐登场。", limit=12)
    # Twelve historical human entries must not squeeze out the name this very
    # segment repeats.
    assert projected[0].source == "今汐"

    tied = (
        Established("甲", "A"),
        Established("乙", "B", knowledge.RENDERING_AUTHORITY_HUMAN),
    )
    assert [entry.source for entry in runner._project_established(tied, "甲和乙")] == [
        "乙",
        "甲",
    ]


def test_a_full_ledger_still_lets_a_human_override_an_existing_auto() -> None:
    from wuwaterm_client.services.translation_runner import (
        _ESTABLISHED_POOL_MAX_PAIRS,
        Established,
    )

    runner = _anchor_runner()
    pool = tuple(
        Established(f"名{index}", f"Name{index}")
        for index in range(_ESTABLISHED_POOL_MAX_PAIRS)
    )
    merged = runner._merge_established(
        pool,
        (("名0", "HumanName"), ("新名", "NewName")),
        authority=knowledge.RENDERING_AUTHORITY_HUMAN,
    )
    assert len(merged) == _ESTABLISHED_POOL_MAX_PAIRS
    # An existing source is still upgraded at capacity; a new one is skipped.
    assert merged[0] == Established("名0", "HumanName", knowledge.RENDERING_AUTHORITY_HUMAN)
    assert "新名" not in [entry.source for entry in merged]


# -- TranslationRunner capability-gated retrieval_mode & prompt_references -


def test_translation_runner_gates_retrieval_mode_and_records_prompt_references() -> None:
    sent_calls: list[dict[str, Any]] = []
    recorded: list[knowledge.PromptReferenceRecord] = []

    class _FakeClient:
        is_configured = True

        def __init__(self, caps: frozenset[str]) -> None:
            self._caps = caps

        async def get_capabilities(self) -> frozenset[str]:
            return self._caps

        async def translate(
            self,
            text: str,
            *,
            to: str | None = None,
            context: dict[str, Any] | None = None,
            include_prompt_references: bool = False,
        ):
            sent_calls.append(
                {
                    "text": text,
                    "to": to,
                    "context": context,
                    "include_prompt_references": include_prompt_references,
                }
            )
            return type(
                "Res",
                (),
                {
                    "kind": "llm",
                    "text": "Jinhsi",
                    "direction": "en",
                    "dictionary_miss": False,
                    "request_id": "req-run",
                    "prompt_references": (
                        knowledge.PromptReferences.from_json(_prompt_references_payload())
                        if include_prompt_references
                        else None
                    ),
                },
            )()

    class _Host:
        def __init__(self, ctrl_box: list[Any], mode: str, want_refs: bool) -> None:
            self._ctrl_box = ctrl_box
            self._mode = mode
            self._want_refs = want_refs

        def editor_state(self) -> dict[str, Any]:
            return {}

        def precedents_selected(self) -> bool:
            return False

        def selected_segment(self):
            return None

        def retrieval_mode(self) -> str:
            return self._mode

        def include_prompt_references(self) -> bool:
            return self._want_refs

        def record_prompt_references(self, record: knowledge.PromptReferenceRecord) -> None:
            recorded.append(record)

        def apply_target_write(self, changed: str, edit: tuple[Any, ...], *, remap=None) -> bool:
            ctrl = self._ctrl_box[0]
            val = ctrl.draft_snapshot()
            val["target"] = changed
            if remap is not None:
                val["alignments"] = remap.alignments
            return ctrl.apply_edit(val, edits=[edit], remap=remap).committed

        def __getattr__(self, name: str):
            return lambda *args, **kwargs: None

    # Case 1: full capabilities -> sends context.retrieval_mode and include_prompt_references
    box: list[Any] = []
    caps = frozenset(
        {
            semantic.CAPABILITY_TRANSLATION_CONTEXT,
            CAPABILITY_KNOWLEDGE_RETRIEVAL,
            CAPABILITY_PROMPT_REFERENCES,
        }
    )
    ctrl = dc.DocumentRunController(_FakeClient(caps), _Host(box, "lexical", True))
    box.append(ctrl)
    payload = empty_workfile()
    payload.update(source="今汐", target="", direction="en")
    ctrl.payload = payload

    async def run_one() -> None:
        ctrl.start_translation()
        assert ctrl.translate_task is not None
        await ctrl.translate_task

    asyncio.run(run_one())
    assert sent_calls[-1]["context"] == {"retrieval_mode": "lexical"}
    assert sent_calls[-1]["include_prompt_references"] is True
    assert len(recorded) == 1
    assert recorded[0].scope == "document"
    assert recorded[0].references is not None
    assert not recorded[0].is_stale(
        source_text=ctrl.payload["source"],
        target_text=ctrl.payload["target"],
        document_revision=ctrl.document_revision,
    )

    # Case 2: knowledge-retrieval-v1 WITHOUT translation-context-v1 -> must NOT send context
    sent_calls.clear()
    box2: list[Any] = []
    ctrl2 = dc.DocumentRunController(
        _FakeClient(frozenset({CAPABILITY_KNOWLEDGE_RETRIEVAL})),
        _Host(box2, "lexical", True),
    )
    box2.append(ctrl2)
    payload2 = empty_workfile()
    payload2.update(source="今汐", target="", direction="en")
    ctrl2.payload = payload2

    async def run_two() -> None:
        ctrl2.start_translation()
        assert ctrl2.translate_task is not None
        await ctrl2.translate_task

    asyncio.run(run_two())
    assert sent_calls[-1]["context"] is None
    assert sent_calls[-1]["include_prompt_references"] is False


def test_revoking_authorization_mid_run_stops_memory_on_the_next_piece() -> None:
    """Authorization is read per piece, not cached for the whole run."""
    sent_contexts: list[dict[str, Any] | None] = []
    authorized = {"on": True}

    class _FakeClient:
        is_configured = True

        async def get_capabilities(self) -> frozenset[str]:
            return frozenset(
                {
                    semantic.CAPABILITY_TRANSLATION_CONTEXT,
                    knowledge.CAPABILITY_USER_MEMORY_CONTEXT,
                }
            )

        async def translate(self, text, *, to=None, context=None, include_prompt_references=False):
            sent_contexts.append(context)
            # The user revokes authorization while the first piece is in flight.
            authorized["on"] = False
            return type(
                "Res",
                (),
                {
                    "kind": "llm",
                    "text": "Jinhsi entered the tavern.",
                    "direction": "en",
                    "dictionary_miss": False,
                    "request_id": "req-revoke",
                    "prompt_references": None,
                },
            )()

    class _Host:
        def __init__(self, ctrl_box: list[Any]) -> None:
            self._ctrl_box = ctrl_box

        def editor_state(self) -> dict[str, Any]:
            return {}

        def precedents_selected(self) -> bool:
            return False

        def selected_segment(self):
            return None

        def retrieval_mode(self) -> str:
            return "auto"

        def include_prompt_references(self) -> bool:
            return False

        def record_prompt_references(self, record: knowledge.PromptReferenceRecord) -> None:
            return None

        def send_user_memory_references(self) -> bool:
            return authorized["on"]

        def termbase_entries(self) -> list[dict[str, Any]]:
            return [
                {
                    "id": "term-1",
                    "source": "今汐",
                    "target": "Jinhsi",
                    "direction": "en",
                    "kind": "preferred_term",
                    "note": "",
                }
            ]

        def apply_target_write(self, changed: str, edit: tuple[Any, ...], *, remap=None) -> bool:
            ctrl = self._ctrl_box[0]
            val = ctrl.draft_snapshot()
            val["target"] = changed
            if remap is not None:
                val["alignments"] = remap.alignments
            return ctrl.apply_edit(val, edits=[edit], remap=remap).committed

        def __getattr__(self, name: str):
            return lambda *args, **kwargs: None

    box: list[Any] = []
    ctrl = dc.DocumentRunController(_FakeClient(), _Host(box))
    box.append(ctrl)
    payload = empty_workfile()
    payload.update(source="今汐走进酒馆。" * 400, target="", direction="en")
    ctrl.payload = payload

    async def run_one() -> None:
        ctrl.start_translation()
        assert ctrl.translate_task is not None
        await ctrl.translate_task

    asyncio.run(run_one())
    assert len(sent_contexts) >= 2
    assert sent_contexts[0] is not None
    assert sent_contexts[0].get("user_glossary_references")
    assert sent_contexts[1] is not None
    assert "user_glossary_references" not in sent_contexts[1]
    assert "memory_references" not in sent_contexts[1]
