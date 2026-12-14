"""Unit tests for the direct-mode client's own logic.

The translation pipeline itself belongs to Core and is not re-tested here.
What is tested is this adapter: the unconfigured state, argument conversion
into Core's context types, the knowledge wire projection, and the single
error shape.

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
                    anchor_entity_ids=(),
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

    # The adapter now sends Core's shared #513 projection, not a local copy:
    # the dict it produces must pass this client's own wire validator.
    from wuwaterm.application import project_knowledge_query_result

    payload = project_knowledge_query_result(result, request_id="local-test")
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


def test_query_knowledge_clears_anchors_on_non_graph_boosted_hits(tmp_path: Path, monkeypatch) -> None:
    """Through the public path: Core may carry anchors on a non-boosted hit,
    the client's wire validator must still accept the response."""
    client = _dictionary_client(tmp_path)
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
                context_gloss="General",
                source_file="zh/characters.json",
                source_id="1001",
                match_reason=SimpleNamespace(
                    primary_channel="lexical_alias",
                    channels=("lexical_alias",),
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
                relations=(),
            ),
        ),
        abstained=False,
        decision_reason="matched",
    )

    async def _ready(_runtime) -> bool:
        return True

    monkeypatch.setattr(client, "_knowledge_ready", _ready)
    monkeypatch.setattr(
        "wuwaterm.application.query_domain_knowledge",
        lambda *_args, **_kwargs: result,
    )

    async def exercise():
        parsed = await client.query_knowledge("忌炎")
        await client.aclose()
        return parsed

    parsed = asyncio.run(exercise())
    hit = parsed.hits[0]
    assert hit.match_reason is not None
    assert hit.match_reason.graph_boosted is False
    assert hit.match_reason.anchor_entity_ids == ()
    assert len(hit.contexts[0].zh_text) == 160


def test_every_core_failure_becomes_one_client_error_shape() -> None:
    from wuwaterm.knowledge_runtime import KnowledgeUnavailableError

    coded = ClientError("invalid_request")
    assert LocalCoreClient._client_error(coded) is coded
    contract = SimpleNamespace(code="input_too_long")
    assert LocalCoreClient._client_error(contract).code == "input_too_long"  # type: ignore[arg-type]
    assert LocalCoreClient._client_error(KnowledgeUnavailableError("no kb")).code == "knowledge_unavailable"
    assert LocalCoreClient._client_error(RuntimeError("boom")).code == "unknown"


def test_a_cancelled_call_reports_the_cancelled_code(tmp_path: Path, monkeypatch) -> None:
    """ApiClient consumes the cancellation; direct mode must match it."""
    import contextlib

    client = _client(tmp_path)

    @contextlib.asynccontextmanager
    async def cancelled_slot():
        raise asyncio.CancelledError
        yield  # pragma: no cover

    monkeypatch.setattr(client, "_slot", cancelled_slot)
    with pytest.raises(ClientError) as caught:
        asyncio.run(client.lookup_terms("今州"))
    assert caught.value.code == "cancelled"


def test_timeouts_are_pushed_to_a_live_translator(tmp_path: Path) -> None:
    """The edited timeout must be the one Core resolves, not just a stored field.

    Core prefers ``request_llm_config.timeout_seconds`` over the translator's
    own, so the test asks the translator what it would actually use.
    """
    from wuwaterm.llm_transport import LlmRuntimeConfig
    from wuwaterm.sentence import SentenceTranslator

    client = _client(tmp_path)
    translator = SentenceTranslator(tmp_path / "unused.db")
    llm_config = LlmRuntimeConfig(
        base_url="https://models.example.invalid/v1",
        api_key="sk-test",
        model="test-model",
        timeout_seconds=1.0,
    )
    client._runtime = SimpleNamespace(  # type: ignore[assignment]
        translator=translator, llm_config=llm_config
    )

    client.update_timeouts(5.0, 55.0)

    assert client._timeout == 5.0
    assert translator.llm_timeout_seconds == 55.0
    assert client._runtime.llm_config.timeout_seconds == 55.0
    assert translator.effective_timeout_seconds(client._runtime.llm_config) == 55.0
    asyncio.run(translator.aclose())


# -- against a real (tiny) dictionary ---------------------------------------
#
# The database below is written with Core's own schema helpers, exactly the way
# Core's test suite writes one. That makes these tests exercise the real
# TermService, review, structure and targeted-review entry points through this
# adapter - no model, no network, no game data.

def _write_terms_db(
    path: Path, *, schema_version: str = "2", localized: bool = False
) -> None:
    import contextlib

    from wuwaterm.db import connect, initialize, insert_records
    from wuwaterm.models import TermRecord
    from wuwaterm.normalize import normalize_text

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
                ("schema_version", schema_version),
                ("source_profile", "arikatsu"),
                ("source_commit", "commit-v1"),
                ("source_game_version", "3.8.0"),
                ("source_resource_version", "3.8.9"),
                ("source_changelist", "100001"),
            ),
        )
        insert_records(conn, records)
        if localized:
            conn.execute(
                "INSERT INTO term_localizations(term_id, lang, surface, normalized) "
                "VALUES (1, 'ja', '今州', ?)",
                (normalize_text("今州"),),
            )
        conn.commit()


class _StaticBootstrap:
    def __init__(self, snapshot) -> None:
        self._snapshot = snapshot

    def snapshot(self):
        return self._snapshot


def _dictionary_client(
    tmp_path: Path, *, schema_version: str = "2", localized: bool = False
) -> LocalCoreClient:
    from wuwaterm_client.services.dictionary_bootstrap import DictionarySnapshot

    terms_db = tmp_path / "data" / "revisions" / "test" / "terms.db"
    _write_terms_db(terms_db, schema_version=schema_version, localized=localized)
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
    # Announced only when this adapter can actually serve it: prompt
    # references need no model, user-memory-context-v1 does.
    assert "prompt-references-v1" in capabilities
    assert "user-memory-context-v1" not in capabilities
    assert "protected-translation-v1" not in capabilities
    assert "knowledge-retrieval-v1" not in capabilities


def test_direct_localized_capability_is_withdrawn_for_an_unlocalized_dictionary(
    tmp_path: Path,
) -> None:
    """A schema-2/empty side table must not advertise four-language lookup.

    And the lookup itself must fail with the explicit unavailable code, not
    with an empty match list that would read as "no such term".
    """
    from wuwaterm_client.errors import ERROR_LOCALIZED_TERMS_UNAVAILABLE

    client = _dictionary_client(tmp_path)

    async def exercise():
        capabilities = await client.get_capabilities()
        with pytest.raises(ClientError) as caught:
            await client.lookup_localized_terms("今州", "ja")
        await client.aclose()
        return capabilities, caught.value

    capabilities, error = asyncio.run(exercise())

    assert "localized-terms-v1" not in capabilities
    assert "localized-terms-candidates-v1" not in capabilities
    assert error.code == ERROR_LOCALIZED_TERMS_UNAVAILABLE


def test_direct_localized_capability_and_lookup_on_a_schema3_dictionary(
    tmp_path: Path,
) -> None:
    client = _dictionary_client(tmp_path, schema_version="3", localized=True)

    async def exercise():
        capabilities = await client.get_capabilities()
        result = await client.lookup_localized_terms("今州", "ja")
        await client.aclose()
        return capabilities, result

    capabilities, result = asyncio.run(exercise())

    assert "localized-terms-v1" in capabilities
    assert "localized-terms-candidates-v1" not in capabilities
    assert result.source_lang == "ja"
    assert result.matches and result.matches[0].ja == "今州"
    assert result.matches[0].zh == "今州"


def test_direct_candidate_request_falls_back_to_exact_on_the_pinned_core(
    tmp_path: Path,
) -> None:
    """The pinned Core predates candidates: declaring only exact and falling back cleanly."""
    from wuwaterm_client.localized_terms import LocalizedTermCandidatesResult

    client = _dictionary_client(tmp_path, schema_version="3", localized=True)

    async def exercise():
        capabilities = await client.get_capabilities()
        result = await client.lookup_localized_terms(
            "今州", "ja", match="candidates"
        )
        with pytest.raises(ValueError):
            await client.lookup_localized_terms("今州", "ja", match="fuzzy")
        await client.aclose()
        return capabilities, result

    capabilities, result = asyncio.run(exercise())

    assert "localized-terms-v1" in capabilities
    assert "localized-terms-candidates-v1" not in capabilities
    assert isinstance(result, LocalizedTermCandidatesResult)
    assert result.matches and result.matches[0].ja == "今州"
    assert result.matches[0].match_kind == "exact"


def test_direct_candidate_lookup_uses_the_new_core_when_it_is_served(
    tmp_path: Path, monkeypatch
) -> None:
    import wuwaterm.lookup as core_lookup
    from wuwaterm_client import local_core_client as lcc
    from wuwaterm_client.localized_terms import (
        CAPABILITY_LOCALIZED_TERMS_CANDIDATES,
        LocalizedTermCandidatesResult,
        LocalizedTermsResult,
    )

    real_application = lcc._application()

    class _CandidateApplication:
        CAPABILITY_LOCALIZED_TERMS_CANDIDATES = (
            CAPABILITY_LOCALIZED_TERMS_CANDIDATES
        )

        def __getattr__(self, name):
            return getattr(real_application, name)

        def service_capabilities(self, **kwargs):
            capabilities = list(real_application.service_capabilities(**kwargs))
            if kwargs.get("localized_terms_available"):
                capabilities.append(CAPABILITY_LOCALIZED_TERMS_CANDIDATES)
            return tuple(sorted(set(capabilities)))

        @staticmethod
        def lookup_localized_term_candidates(service, query, *, source_lang, limit=5):
            return [
                SimpleNamespace(
                    zh="音感仪",
                    en="Sensate",
                    ja="音感儀",
                    ko=None,
                    category="weapon",
                    match_kind="prefix",
                )
            ]

    monkeypatch.setattr(lcc, "_application", lambda: _CandidateApplication())
    client = _dictionary_client(tmp_path, schema_version="3", localized=True)

    async def exercise():
        # Capability is advertised only when the service really exposes the
        # lookup entry point, not merely because the application names it.
        caps_without = await client.get_capabilities()
        monkeypatch.setattr(
            core_lookup.TermService,
            "lookup_localized_candidates",
            lambda self, query, source_lang, limit: [],
            raising=False,
        )
        caps_with = await client.get_capabilities()
        candidates = await client.lookup_localized_terms(
            "音", "zh", match="candidates"
        )
        exact = await client.lookup_localized_terms("今州", "ja")
        await client.aclose()
        return caps_without, caps_with, candidates, exact

    caps_without, caps_with, candidates, exact = asyncio.run(exercise())

    assert "localized-terms-candidates-v1" not in caps_without
    assert "localized-terms-candidates-v1" in caps_with
    assert isinstance(candidates, LocalizedTermCandidatesResult)
    assert candidates.matches[0].zh == "音感仪"
    assert candidates.matches[0].match_kind == "prefix"
    assert isinstance(exact, LocalizedTermsResult)
    assert exact.matches[0].ja == "今州"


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
        await client.aclose()
        return exact

    exact = asyncio.run(exercise())

    assert exact.text == "Jinzhou"
    assert exact.direction == "en"


def test_direct_translate_returns_prompt_references_only_when_requested(tmp_path: Path) -> None:
    """Direct mode mirrors the HTTP route: references only on request."""
    client = _dictionary_client(tmp_path)

    async def exercise():
        plain = await client.translate("今州", to="en")
        with_refs = await client.translate("今州", to="en", include_prompt_references=True)
        await client.aclose()
        return plain, with_refs

    plain, with_refs = asyncio.run(exercise())

    assert plain.prompt_references is None
    assert with_refs.prompt_references is not None
    assert with_refs.text == "Jinzhou"


def test_direct_capabilities_announce_user_memory_only_with_a_model(tmp_path: Path) -> None:
    from wuwaterm_client.services.dictionary_bootstrap import DictionarySnapshot

    terms_db = tmp_path / "data" / "revisions" / "test" / "terms.db"
    _write_terms_db(terms_db)
    snapshot = DictionarySnapshot(
        state="ready_terms_only", revision="test", terms_db=terms_db
    )
    client = LocalCoreClient(
        ClientConfig(
            mode="direct",
            llm_base_url="https://models.example.invalid/v1",
            llm_model="test-model",
        ),
        bootstrap=_StaticBootstrap(snapshot),  # type: ignore[arg-type]
        llm_key_reader=lambda *, origin: "sk-test",
    )

    async def exercise():
        capabilities = await client.get_capabilities()
        await client.aclose()
        return capabilities

    capabilities = asyncio.run(exercise())
    assert "user-memory-context-v1" in capabilities
    assert "prompt-references-v1" in capabilities


def test_direct_translation_context_maps_the_user_memory_fields(tmp_path: Path) -> None:
    client = _client(tmp_path)
    context = client._translation_context(
        {
            "before": {"source": "前文", "target": "Before"},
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
            "document_anchor": {
                "topic": "今州",
                "section_heading": "",
                "active_entities": ["今汐"],
                "established_renderings": [{"source": "岁主", "target": "Sentinel"}],
            },
            "memory_references": [
                {"source": "开门", "target": "Open the door", "match_kind": "similar"}
            ],
        }
    )
    assert context is not None
    assert context.user_glossary_references[0].source == "今汐"
    assert context.user_glossary_references[0].target == "Jinhsi"
    assert context.document_anchor is not None
    assert context.document_anchor.topic == "今州"
    rendering = context.document_anchor.established_renderings[0]
    # Core <= 0.24 yields a plain pair; long-doc-ledger-v1 wraps it with an
    # authority, so read the pair through whichever shape is installed.
    assert (rendering.as_pair() if hasattr(rendering, "as_pair") else tuple(rendering)) == (
        "岁主",
        "Sentinel",
    )
    assert context.memory_references[0].match_kind == "similar"


def test_direct_translation_context_maps_the_long_document_anchor_when_core_offers_it(
    tmp_path: Path,
) -> None:
    """The adapter follows whichever anchor dataclass the embedded Core has.

    Core v0.24.0 has only the flat heading and plain pairs; long-doc-ledger-v1
    adds a breadcrumb, graded pairs and profiles. The same wire payload must
    work against both without a TypeError, and must not silently lose the
    fields the installed Core can carry.
    """
    from wuwaterm import application

    client = _client(tmp_path)
    context = client._translation_context(
        {
            "document_anchor": {
                "topic": "今州",
                "section_path": ["卷一", "第一章"],
                "active_entities": [],
                "established_renderings": [
                    {"source": "岁主", "target": "Sentinel", "authority": "human"}
                ],
                "entity_profiles": [
                    {"name": "今汐", "rendering": "Jinhsi", "pronoun": "she"}
                ],
            }
        }
    )
    assert context is not None and context.document_anchor is not None
    anchor = context.document_anchor
    rendering = anchor.established_renderings[0]
    pair = rendering.as_pair() if hasattr(rendering, "as_pair") else tuple(rendering)
    assert pair == ("岁主", "Sentinel")
    wide = "section_path" in getattr(anchor.__class__, "__dataclass_fields__", {})
    if wide:
        assert anchor.section_path == ("卷一", "第一章")
        assert rendering.authority == "human"
        assert anchor.entity_profiles[0].pronoun == "she"
    else:
        # Pre-ledger Core keeps one heading field: the leaf survives there.
        assert anchor.section_heading == "第一章"
        assert not hasattr(anchor, "section_path")


def test_the_model_path_without_a_model_is_an_error_not_a_passthrough(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A host model key must neither be used nor turned into a silent answer.

    The empty explicit configuration keeps Core from reading the process
    environment, and the adapter reports the same ``llm_unavailable`` the
    HTTP route reports instead of returning the source text as a translation.
    """
    monkeypatch.setenv("OPENAI_API_KEY", "sk-host-secret")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://host.example.invalid/v1")
    monkeypatch.setenv("WUWATERM_OPENAI_MODEL", "host-model")
    client = _dictionary_client(tmp_path)

    async def exercise():
        with pytest.raises(ClientError) as caught:
            await client.translate("a sentence with no dictionary term at all", to="zh")
        await client.aclose()
        return caught.value.code

    assert asyncio.run(exercise()) == "llm_unavailable"


# -- runtime lifecycle -----------------------------------------------------
#
# The dictionary can be switched or the client closed while a call is in
# flight. These use a fake runtime so the interleaving is exact, not timing
# dependent: the handles must close only after the last call releases them,
# and a closed client must never build another runtime.

class _FakeRuntime:
    def __init__(self, snapshot) -> None:
        self.revision = snapshot.revision
        self.terms_db = snapshot.terms_db
        self.knowledge_db = snapshot.knowledge_db
        self.in_flight = 0
        self.retired = False
        self.closing = False
        self.closes = 0

    def matches(self, snapshot) -> bool:
        return (
            self.terms_db == snapshot.terms_db
            and self.knowledge_db == snapshot.knowledge_db
            and self.revision == snapshot.revision
        )

    async def close(self) -> None:
        self.closes += 1


class _MutableBootstrap:
    def __init__(self, snapshot) -> None:
        self.current = snapshot

    def snapshot(self):
        return self.current


def _snapshot(tmp_path: Path, revision: str):
    from wuwaterm_client.services.dictionary_bootstrap import DictionarySnapshot

    return DictionarySnapshot(
        state="ready_terms_only",
        revision=revision,
        terms_db=tmp_path / f"{revision}.db",
    )


def _fake_runtime_client(tmp_path: Path, snapshot):
    client = LocalCoreClient(ClientConfig(), bootstrap=_MutableBootstrap(snapshot))
    built: list[_FakeRuntime] = []

    async def build(snap):
        runtime = _FakeRuntime(snap)
        built.append(runtime)
        return runtime

    client._build_runtime = build  # type: ignore[method-assign]
    return client, built


def test_close_waits_for_an_in_flight_call(tmp_path: Path) -> None:
    async def scenario() -> None:
        client, built = _fake_runtime_client(tmp_path, _snapshot(tmp_path, "r1"))
        entered = asyncio.Event()
        finish = asyncio.Event()

        async def call() -> None:
            async with client._slot():
                entered.set()
                await finish.wait()

        task = asyncio.create_task(call())
        await entered.wait()
        runtime = built[0]
        closing = asyncio.create_task(client.aclose())
        await asyncio.sleep(0)
        assert runtime.closes == 0  # still in use
        finish.set()
        await task
        await closing
        assert runtime.closes == 1

    asyncio.run(scenario())


def test_no_runtime_is_built_after_close(tmp_path: Path) -> None:
    async def scenario() -> None:
        client, built = _fake_runtime_client(tmp_path, _snapshot(tmp_path, "r1"))
        await client.aclose()
        with pytest.raises(ClientError):
            async with client._slot():
                pass
        assert built == []

    asyncio.run(scenario())


def test_a_switch_retires_the_old_runtime_after_its_last_call(tmp_path: Path) -> None:
    async def scenario() -> None:
        client, _ = _fake_runtime_client(tmp_path, _snapshot(tmp_path, "r1"))
        first = client._slot()
        first_runtime = await first.__aenter__()
        client._bootstrap.current = _snapshot(tmp_path, "r2")

        async with client._slot() as second_runtime:
            assert second_runtime is not first_runtime
            assert first_runtime.retired and first_runtime.closes == 0

        await first.__aexit__(None, None, None)
        assert first_runtime.closes == 1

    asyncio.run(scenario())


def test_close_during_a_build_discards_the_new_runtime(tmp_path: Path) -> None:
    async def scenario() -> None:
        client, _ = _fake_runtime_client(tmp_path, _snapshot(tmp_path, "r1"))
        build_started = asyncio.Event()
        allow = asyncio.Event()
        created: list[_FakeRuntime] = []

        async def slow_build(snap):
            build_started.set()
            await allow.wait()
            runtime = _FakeRuntime(snap)
            created.append(runtime)
            return runtime

        client._build_runtime = slow_build  # type: ignore[method-assign]

        async def call() -> None:
            async with client._slot():
                pass

        task = asyncio.create_task(call())
        await build_started.wait()
        closing = asyncio.create_task(client.aclose())
        await asyncio.sleep(0)
        allow.set()
        with pytest.raises(ClientError):
            await task
        await closing
        assert created[0].closes == 1

    asyncio.run(scenario())


def test_refresh_runtime_rebuilds_with_new_llm_config_and_key(tmp_path: Path) -> None:
    """Editing direct LLM settings or API key retires the active runtime immediately."""
    keys = {"https://models-a.example.invalid": "sk-key-a"}
    initial = ClientConfig(
        mode="direct",
        llm_base_url="https://models-a.example.invalid/v1",
        llm_model="model-a",
        llm_provider_preset="deepseek",
    )
    snap = _snapshot(tmp_path, "r1")
    client = LocalCoreClient(
        initial,
        bootstrap=_MutableBootstrap(snap),  # type: ignore[arg-type]
        llm_key_reader=lambda *, origin: keys.get(origin),
    )
    built: list[tuple[_FakeRuntime, str | None, str | None]] = []

    async def build(s):
        rt = _FakeRuntime(s)
        built.append((rt, client.config.llm_model, client._llm_key_reader(origin=client.config.llm_base_url.rstrip("/v1"))))
        return rt

    client._build_runtime = build  # type: ignore[method-assign]

    async def scenario() -> None:
        async with client._slot() as first:
            assert first is built[0][0]
            assert built[0][1] == "model-a"

        keys["https://models-b.example.invalid"] = "sk-key-b"
        updated = ClientConfig(
            mode="direct",
            llm_base_url="https://models-b.example.invalid/v1",
            llm_model="model-b",
            llm_provider_preset="openai",
        )
        await client.refresh_runtime(updated)
        assert built[0][0].retired is True
        assert built[0][0].closes == 1

        async with client._slot() as second:
            assert second is built[1][0]
            assert second is not first
            assert built[1][1] == "model-b"
            assert built[1][2] == "sk-key-b"

        await client.aclose()

    asyncio.run(scenario())


def test_invalidate_during_runtime_build_discards_stale_config(tmp_path: Path) -> None:
    """A runtime built for an older config generation is discarded, never published."""
    client, _ = _fake_runtime_client(tmp_path, _snapshot(tmp_path, "r1"))
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    built: list[tuple[_FakeRuntime, str | None]] = []

    async def build(snap):
        model = client.config.llm_model
        if len(built) == 0:
            first_started.set()
            await release_first.wait()
        rt = _FakeRuntime(snap)
        built.append((rt, model))
        return rt

    client._build_runtime = build  # type: ignore[method-assign]

    async def scenario() -> None:
        async def acquire():
            async with client._slot() as rt:
                return rt

        task = asyncio.create_task(acquire())
        await first_started.wait()
        client.invalidate_runtime(
            ClientConfig(
                mode="direct",
                llm_base_url="https://models.example.invalid/v1",
                llm_model="new-model",
            )
        )
        release_first.set()
        active = await task
        assert len(built) == 2
        assert built[0][0].closes == 1
        assert active is built[1][0]
        assert built[1][1] == "new-model"
        await client.aclose()

    asyncio.run(scenario())
