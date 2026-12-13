"""Unit tests for the direct-mode client's own logic.

The translation pipeline itself belongs to Core and is not re-tested here.
What is tested is this adapter: the unconfigured state, argument conversion
into Core's context types, the termbase-to-glossary bridge, the knowledge
wire projection, and the single error shape.

A full local translation needs a built ``terms.db`` plus a model, which is
what the packaged application's self-check and the owner's first run cover;
nothing here fakes a translation to claim otherwise.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from wuwaterm_client.config import ClientConfig
from wuwaterm_client.errors import ClientError
from wuwaterm_client.knowledge import KnowledgeQueryResponse
from wuwaterm_client.local_core_client import LocalCoreClient
from wuwaterm_client.services.dictionary_bootstrap import DictionaryBootstrapService
from wuwaterm_client.termbase import TermbaseStore


def _client(tmp_path: Path, **kwargs) -> LocalCoreClient:
    bootstrap = DictionaryBootstrapService(data_dir=tmp_path / "data")
    return LocalCoreClient(ClientConfig(), bootstrap=bootstrap, **kwargs)


def test_an_unconfigured_client_is_honest_and_sends_nothing(tmp_path: Path) -> None:
    client = _client(tmp_path)
    assert client.is_configured is False
    assert client.current_origin is None
    with pytest.raises(ClientError) as caught:
        asyncio.run(client.translate("hello"))
    assert caught.value.code == "not_configured"
    asyncio.run(client.aclose())


def test_an_unknown_target_language_is_refused_before_core(tmp_path: Path) -> None:
    client = _client(tmp_path)
    with pytest.raises(ClientError) as caught:
        asyncio.run(client.translate("hello", to="fr"))
    assert caught.value.code == "invalid_request"


def test_context_before_is_converted_to_cores_type() -> None:
    before = LocalCoreClient._context_before({"source": "你好", "target": "Hello"})
    assert (before.source, before.target) == ("你好", "Hello")
    assert LocalCoreClient._context_before({"source": "", "target": ""}) is None
    assert LocalCoreClient._context_before("not a mapping") is None


def test_precedents_flatten_the_anchor() -> None:
    precedents = LocalCoreClient._precedents(
        [
            {
                "surface": "今州",
                "choice": "official_pair",
                "rendering": "Jinzhou",
                "snippet": "今州",
                "anchor": {"segment_index": 4, "source_start": 10, "source_end": 12},
            }
        ]
    )
    assert len(precedents) == 1
    assert (precedents[0].surface, precedents[0].segment_index) == ("今州", 4)
    assert (precedents[0].source_start, precedents[0].source_end) == (10, 12)


def test_termbase_entries_become_source_directed_glossary_references(tmp_path: Path) -> None:
    store = TermbaseStore(tmp_path / "termbase.json")
    store.add(source="Wuthering", target="鸣潮", direction="en", kind="community_term")

    client = _client(tmp_path, termbase=store)

    references = client._user_glossary_references("Wuthering Waves", "zh")
    assert len(references) == 1
    assert (references[0].source, references[0].target) == ("Wuthering", "鸣潮")
    # The same entry is not a reference for a Chinese source.
    assert client._user_glossary_references("Wuthering Waves", "en") == ()


def test_a_broken_termbase_file_never_stops_translation(tmp_path: Path) -> None:
    broken = tmp_path / "termbase.json"
    broken.write_text("not json", encoding="utf-8")
    store = TermbaseStore(broken)
    client = _client(tmp_path, termbase=store)
    assert client._user_glossary_references("anything", "zh") == ()


def test_knowledge_result_is_projected_into_the_wire_shape() -> None:
    result = SimpleNamespace(
        knowledge_revision="b" * 64,
        mode_used="lexical",
        source_provenance=SimpleNamespace(
            source_profile="profile",
            source_commit="c" * 40,
            source_game_version="3.8.0",
            source_resource_version="3.8.9",
            source_changelist="1",
            terms_db_revision="a" * 64,
        ),
        hits=(
            SimpleNamespace(
                entity_id="character:jiyan",
                source_surface="忌炎",
                zh="忌炎",
                en="Jiyan",
                entity_type="character",
                trust_tier="official_authoritative",
                retrieval_channel="lexical_alias",
                score=2.5,
                context_gloss="General of the Midnight Rangers",
                source_file="zh/characters.json",
                source_id="1001",
                match_reason=SimpleNamespace(
                    primary_channel="lexical_alias",
                    channels=("lexical_alias", "graph_neighbor"),
                    evidence_kind="surface",
                    matched_spans=((0, 2),),
                    graph_boosted=False,
                    anchor_entity_ids=("faction:midnight-rangers",),
                ),
                contexts=(
                    SimpleNamespace(
                        context_kind="dialogue",
                        source_file="zh/story.json",
                        text_key="k1",
                        zh_text="中" * 200,
                        en_text="EN",
                        truncated=False,
                    ),
                ),
                relations=(
                    SimpleNamespace(
                        relation_type="member_of",
                        direction="outgoing",
                        related_entity_id="faction:midnight-rangers",
                        related_zh="夜归军",
                        related_en="Midnight Rangers",
                        source_file="zh/factions.json",
                        evidence_key="k2",
                    ),
                ),
            ),
        ),
        abstained=False,
        decision_reason="matched",
    )

    payload = LocalCoreClient._knowledge_payload(result)
    parsed = KnowledgeQueryResponse.from_json(payload, query="忌炎", top_k=5)

    assert parsed.knowledge_revision == "b" * 64
    assert parsed.mode_used == "lexical"
    assert len(parsed.hits) == 1
    hit = parsed.hits[0]
    assert hit.lock_eligible is False
    assert hit.match_reason is not None and hit.match_reason.primary_channel == "lexical_alias"
    # Core's own cap is applied here, not left to the client's validator.
    assert len(hit.contexts[0].zh_text) == 160
    assert hit.contexts[0].truncated is True


def test_every_core_failure_becomes_one_client_error_shape() -> None:
    coded = ClientError("invalid_request")
    assert LocalCoreClient._client_error(coded) is coded
    contract = SimpleNamespace(code="input_too_long")
    assert LocalCoreClient._client_error(contract).code == "input_too_long"  # type: ignore[arg-type]
    assert LocalCoreClient._client_error(RuntimeError("boom")).code == "unknown"


def test_timeouts_are_pushed_to_a_live_translator(tmp_path: Path) -> None:
    client = _client(tmp_path)
    client._runtime = SimpleNamespace(  # type: ignore[assignment]
        translator=SimpleNamespace(llm_timeout_seconds=1.0)
    )
    client.update_timeouts(5.0, 55.0)
    assert client._runtime.translator.llm_timeout_seconds == 55.0
    assert client._timeout == 5.0


# -- against a real (tiny) dictionary ---------------------------------------
#
# The database below is written with Core's own schema helpers, exactly the way
# Core's test suite writes one. That makes these tests exercise the real
# TermService, review, structure and targeted-review entry points through this
# adapter - no model, no network, no game data.

def _write_terms_db(path: Path) -> None:
    import contextlib

    from wuwaterm.db import connect, initialize, insert_records
    from wuwaterm.models import TermRecord

    path.parent.mkdir(parents=True, exist_ok=True)
    records = [
        TermRecord(
            category="character",
            source_file="zh/characters.json",
            source_id="1001",
            text_key="char_1001",
            zh="今州",
            en="Jinzhou",
        ),
        TermRecord(
            category="faction",
            source_file="zh/factions.json",
            source_id="2001",
            text_key="faction_2001",
            zh="夜归军",
            en="Midnight Rangers",
        ),
    ]
    with contextlib.closing(connect(path)) as conn:
        initialize(conn)
        conn.executemany(
            "INSERT INTO metadata(key, value) VALUES (?, ?)",
            (
                ("schema_version", "2"),
                ("source_profile", "arikatsu"),
                ("source_commit", "commit-v1"),
                ("source_game_version", "3.8.0"),
                ("source_resource_version", "3.8.9"),
                ("source_changelist", "100001"),
            ),
        )
        insert_records(conn, records)
        conn.commit()


class _StaticBootstrap:
    def __init__(self, snapshot) -> None:
        self._snapshot = snapshot

    def snapshot(self):
        return self._snapshot


def _dictionary_client(tmp_path: Path) -> LocalCoreClient:
    from wuwaterm_client.services.dictionary_bootstrap import DictionarySnapshot

    terms_db = tmp_path / "data" / "revisions" / "test" / "terms.db"
    _write_terms_db(terms_db)
    snapshot = DictionarySnapshot(
        state="ready_terms_only", revision="test", terms_db=terms_db
    )
    return LocalCoreClient(ClientConfig(), bootstrap=_StaticBootstrap(snapshot))  # type: ignore[arg-type]


def test_dictionary_lookup_meta_and_identity_through_the_real_core(tmp_path: Path) -> None:
    client = _dictionary_client(tmp_path)

    async def exercise():
        terms = await client.lookup_terms("今州")
        meta = await client.get_meta()
        identity = await client.get_dictionary()
        capabilities = await client.get_capabilities()
        await client.aclose()
        return terms, meta, identity, capabilities

    terms, meta, identity, capabilities = asyncio.run(exercise())

    assert terms.matches and terms.matches[0].en == "Jinzhou"
    assert meta.api_version == "v1" and meta.term_count == 2
    assert meta.llm_configured is False
    assert identity is not None and identity.term_count == 2
    assert len(identity.revision) == 64 and identity.revision == identity.revision.lower()
    assert "structure-check-v1" in capabilities
    assert "targeted-review-v1" in capabilities and "targeted-repair-v1" in capabilities
    # Not announced: nothing this adapter can actually serve.
    assert "prompt-references-v1" not in capabilities
    assert "protected-translation-v1" not in capabilities
    assert "knowledge-retrieval-v1" not in capabilities


def test_review_structure_and_targeted_calls_through_the_real_core(tmp_path: Path) -> None:
    client = _dictionary_client(tmp_path)
    request = {
        "check_version": "structure-check-v1",
        "segments": [{"segment_id": "s1", "source": "今州", "target": "Jinzhou"}],
    }

    async def exercise():
        report = await client.review_pair("今州", "Jinzhou", "en")
        structure = await client.structure_check(request)
        targets = await client.review_targets(
            "en", [{"segment_id": "s1", "source": "今州", "target": "Jinzhou"}]
        )
        preview = await client.review_repair_preview(
            "今州",
            "Jinzhou",
            "en",
            {"target_span": {"start": 0, "end": 7, "text": "Jinzhou"}, "replacement": "Jinzhou City"},
            segment_id="s1",
        )
        await client.aclose()
        return report, structure, targets, preview

    report, structure, targets, preview = asyncio.run(exercise())

    assert report["rule_version"] == "review-v2" and "matcher_revision" in report
    assert structure["segments"][0]["segment_id"] == "s1"
    assert structure["segments"][0]["layout"]["source_paragraphs"] == 1
    assert targets is not None and targets.targets_version == "targeted-review-v1"
    assert preview is not None and preview.segment_id == "s1"
    assert preview.repaired_target == "Jinzhou City"


def test_exact_dictionary_translation_needs_no_model(tmp_path: Path) -> None:
    client = _dictionary_client(tmp_path)

    async def exercise():
        exact = await client.translate("今州", to="en")
        # No model is configured: Core returns the text unchanged rather than
        # inventing a translation, and this adapter passes that through.
        passthrough = await client.translate(
            "a sentence with no dictionary term at all", to="zh"
        )
        await client.aclose()
        return exact, passthrough

    exact, passthrough = asyncio.run(exercise())

    assert exact.text == "Jinzhou"
    assert exact.direction == "en"
    assert passthrough.text == "a sentence with no dictionary term at all"
