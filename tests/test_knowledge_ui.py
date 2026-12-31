"""Qt UI tests for knowledge lookup, retrieval mode, and prompt references."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import document_stream as ds
import pytest

pytest.importorskip("PySide6")

from PySide6.QtWidgets import QApplication, QLabel  # noqa: E402

from wuwaterm_client import knowledge, semantic, strings  # noqa: E402
from wuwaterm_client.api import ApiClient  # noqa: E402
from wuwaterm_client.manuscript import empty_workfile  # noqa: E402
from wuwaterm_client.config import ClientConfig  # noqa: E402
from wuwaterm_client.ui.knowledge_panel import KnowledgePanel  # noqa: E402
from wuwaterm_client.ui.main_window import MainWindow  # noqa: E402
from wuwaterm_client.ui.manuscript_view import ManuscriptView  # noqa: E402
from wuwaterm_client.ui.prompt_references_panel import (  # noqa: E402
    PromptReferencesPanel,
    RetrievalControlBar,
)
from wuwaterm_client.ui.translate_view import TranslateView  # noqa: E402

REV_A = "a" * 64
TERMS_REV = "c" * 64
ALL_CAPS = frozenset(
    {
        "document-translation-v1",
        semantic.CAPABILITY_TRANSLATION_CONTEXT,
        knowledge.CAPABILITY_KNOWLEDGE_RETRIEVAL,
        knowledge.CAPABILITY_PROMPT_REFERENCES,
    }
)


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def _client(handler) -> ApiClient:
    return ApiClient(
        "https://test",
        token_provider=lambda: "wtd1.device.secret",
        _test_transport=httpx.MockTransport(handler),
    )


def _k1_response_json(*, abstained: bool = False, decision_reason: str = "matched") -> dict[str, Any]:
    long_gloss = (
        "今州令尹今汐，岁主「角」的共鸣者，自幼在今州城中承担政务与防务，"
        "并在危机时刻以共鸣之力稳定今州周边残象频率，维系整座城池的安宁与秩序。"
        "在长时间的城防调度、礼仪主持与跨区域协同联络之中，她始终保持克制沉稳的处事风格，"
        "同时与边庭、天工以及夜归军各方密切配合以确保信息准确传达。"
        "此释义超过一百二十个字符以验证界面可折叠展开全文而不会在窄栏内撑破布局或截断。"
    )
    hits = (
        []
        if abstained
        else [
            {
                "entity_id": "ent-jinhsi",
                "source_surface": "今汐",
                "zh": "今汐",
                "en": "Jinhsi",
                "entity_type": "resonator",
                "trust_tier": "official_authoritative",
                "retrieval_channel": "lexical_alias",
                "score": 0.98,
                "context_gloss": long_gloss,
                "lock_eligible": False,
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
        ]
    )
    return {
        "request_id": "req-k1-ui",
        "knowledge_revision": REV_A,
        "mode_used": "lexical",
        "abstained": abstained,
        "decision_reason": decision_reason,
        "source_provenance": {
            "source_profile": "full",
            "source_commit": "d" * 40,
            "source_game_version": "2.4.0",
            "source_resource_version": "2.4.0.12",
            "source_changelist": "123456",
            "terms_db_revision": TERMS_REV,
        },
        "hits": hits,
    }


def _prompt_refs_json(*, truncated: bool = False) -> dict[str, Any]:
    return {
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
        "truncated": truncated,
    }


def test_knowledge_panel_displays_k1_hit_and_expands_evidence(qapp) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/knowledge/query"
        body = json.loads(request.content)
        assert body["mode"] == "lexical"
        return httpx.Response(200, json=_k1_response_json())

    panel = KnowledgePanel(_client(handler), collapsible=False, expanded=True)
    panel.set_capabilities(ALL_CAPS)
    panel.query_edit.setText("今汐")

    async def run() -> None:
        panel.submit_query()
        assert panel._task is not None
        await panel._task

    asyncio.run(run())

    assert panel.status_label.text() == strings.KNOWLEDGE_SUMMARY_HITS.format(n=1)
    assert len(panel.hit_cards) == 1
    card = panel.hit_cards[0]
    assert "今汐" in card.pair_label.text() and "Jinhsi" in card.pair_label.text()
    assert card.no_lock_badge.text() == strings.KNOWLEDGE_LOCK_NOTE
    assert card.trust_badge.property("trustTier") == "official_authoritative"
    assert card.source_label is not None and "RoleInfo.json" in card.source_label.text()
    assert card.match_reason_frame is not None
    assert any(label.text() == strings.KNOWLEDGE_MATCH_TEXT.format(text="今汐")
               for label in card.match_reason_frame.findChildren(QLabel))
    assert panel.request_id_label.isHidden()

    # Collapsible gloss, contexts and relations start collapsed and expand on toggle
    assert card.gloss_toggle is not None
    assert card.contexts_toggle is not None and card.contexts_body is not None
    assert card.relations_toggle is not None and card.relations_body is not None
    assert card.contexts_body.isHidden()
    assert card.relations_body.isHidden()

    card.contexts_toggle.setChecked(True)
    card.relations_toggle.setChecked(True)
    card.gloss_toggle.setChecked(True)
    assert not card.contexts_body.isHidden()
    assert not card.relations_body.isHidden()
    assert card.gloss_label is not None and "截断" in card.gloss_label.text()

    # Clear resets input and results
    panel.clear_query()
    assert panel.query_edit.text() == ""
    assert panel.hit_cards == []
    assert panel.last_response is None


@pytest.mark.parametrize(
    ("reason", "expected_snippet"),
    [
        ("below_evidence_threshold", "证据不足"),
        ("homograph_suppressed", "同形词"),
        ("no_candidates", "未检索到候选"),
    ],
)
def test_knowledge_panel_displays_wave1_abstained_states(qapp, reason: str, expected_snippet: str) -> None:
    panel = KnowledgePanel(_client(lambda req: httpx.Response(200, json={})), collapsible=False, expanded=True)
    resp = knowledge.KnowledgeQueryResponse.from_json(
        _k1_response_json(abstained=True, decision_reason=reason), query="椿"
    )
    panel.render_response(resp)
    assert not panel.abstain_card.isHidden()
    assert panel.abstain_card.property("tone") == "warn"
    assert panel.abstain_title.text() == strings.KNOWLEDGE_ABSTAINED_TITLE
    assert expected_snippet in panel.abstain_reason.text()
    assert panel.hit_cards == []


def test_knowledge_panel_handles_capability_unavailable_and_503(qapp) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            503,
            json={"error": {"code": "knowledge_unavailable", "message": "down"}, "request_id": "req-503"},
        )

    panel = KnowledgePanel(_client(handler), collapsible=False, expanded=True)
    panel.set_capabilities(frozenset({semantic.CAPABILITY_TRANSLATION_CONTEXT}))
    assert panel.is_capability_unavailable()
    assert not panel.submit_button.isEnabled()
    assert not panel.capability_notice.isHidden()

    panel.set_capabilities(ALL_CAPS)
    assert panel.submit_button.isEnabled()
    panel.query_edit.setText("今汐")

    async def run() -> None:
        panel.submit_query()
        assert panel._task is not None
        await panel._task

    asyncio.run(run())
    assert panel.banner.is_showing()
    assert panel.banner.message_text == strings.ERROR_MSG_KNOWLEDGE_UNAVAILABLE
    assert panel.status_label.text() == strings.STATUS_BAR_LAST_REQUEST_FAILED


def test_retrieval_control_bar_and_prompt_references_panel(qapp) -> None:
    bar = RetrievalControlBar()
    assert bar.isHidden()
    values = [bar.mode_combo.itemData(i) for i in range(bar.mode_combo.count())]
    assert values == ["auto", "lexical", "off"]
    assert "hybrid" not in values

    # knowledge-retrieval-v1 without translation-context-v1 disables retrieval mode with explanation
    bar.set_capabilities(frozenset({knowledge.CAPABILITY_KNOWLEDGE_RETRIEVAL}))
    assert not bar.isHidden()
    assert not bar.mode_combo.isEnabled()
    assert strings.RETRIEVAL_MODE_NO_CONTEXT == bar.note_label.text()

    bar.set_capabilities(ALL_CAPS)
    assert bar.mode_combo.isEnabled()
    assert bar.include_check.isEnabled()
    bar.set_retrieval_mode("lexical")
    assert bar.retrieval_mode() == "lexical"

    panel = PromptReferencesPanel(expanded=True)
    panel.set_enabled_capability(True)
    refs = knowledge.PromptReferences.from_json(_prompt_refs_json(truncated=True))
    record = knowledge.PromptReferenceRecord(
        scope="document",
        segment_index=None,
        entry_kind="translation",
        translation_kind="llm",
        references=refs,
        request_id="req-pr-1",
        source_text="今汐",
        target_text="Jinhsi",
        document_revision=1,
    )
    panel.set_record(record, stale=False)
    assert not panel.isHidden()
    assert set(panel.group_frames.keys()) == set(knowledge.PROMPT_REFERENCE_KINDS)
    assert not panel.truncated_banner.isHidden()
    assert panel.stale_badge.isHidden()
    assert panel.stale_banner.isHidden()

    panel.set_stale(True)
    assert not panel.stale_badge.isHidden()
    assert not panel.stale_banner.isHidden()
    assert any("已锁定术语" in lbl.text() for lbl in panel.findChildren(QLabel))


def test_memory_toggle_only_offered_on_the_manuscript_workbench(qapp) -> None:
    """The standalone translate page never sends local memory, so its shared
    retrieval bar must not offer the (would-be ineffective) authorization."""
    caps = ALL_CAPS | {knowledge.CAPABILITY_USER_MEMORY_CONTEXT}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    translate_view = TranslateView(_client(handler))
    translate_view.set_capabilities(caps)
    assert not translate_view.retrieval_bar.memory_check.isVisibleTo(
        translate_view.retrieval_bar
    )
    assert translate_view.retrieval_bar.send_user_memory_references() is False

    manuscript_view = ManuscriptView(_client(handler))
    manuscript_view.set_capabilities(caps)
    assert manuscript_view.retrieval_bar.memory_check.isVisibleTo(
        manuscript_view.retrieval_bar
    )


def test_translate_view_sends_retrieval_mode_and_marks_prompt_refs_stale_on_edit(qapp) -> None:
    seen_bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_bodies.append(json.loads(request.content))
        return ds.answer(request, "Jinhsi is the Magistrate of Jinzhou.", prompt_references=_prompt_refs_json())

    view = TranslateView(_client(handler))
    view._api_client._capabilities = ALL_CAPS
    view.set_capabilities(ALL_CAPS)
    view.retrieval_bar.set_retrieval_mode("lexical")
    view.retrieval_bar.set_include_prompt_references(True)
    view.input_edit.setPlainText("今汐是今州令尹。")

    asyncio.run(view._run_translate("今汐是今州令尹。", "en"))

    body, = seen_bodies
    assert body["retrieval_mode"] == "lexical" and body["include_prompt_references"]
    assert view.prompt_references_panel.record is not None
    assert not view.prompt_references_panel.is_stale

    # Editing source immediately marks prompt references stale
    view.input_edit.setPlainText("今汐是今州令尹（修订）。")
    assert view.prompt_references_panel.is_stale
    assert not view.prompt_references_panel.stale_banner.isHidden()


def test_manuscript_view_prompt_references_stale_and_never_persisted_in_workfile(qapp) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/capabilities":
            return httpx.Response(
                200,
                json={"api_version": "v1", "request_id": "c", "capabilities": sorted(ALL_CAPS)},
            )
        if request.url.path == "/v1/documents/translations":
            return ds.answer(request, "Jinhsi is the Magistrate of Jinzhou.", prompt_references=_prompt_refs_json())
        raise AssertionError(request.url.path)

    view = ManuscriptView(_client(handler))
    view.set_capabilities(ALL_CAPS)
    view.retrieval_bar.set_retrieval_mode("off")
    view.retrieval_bar.set_include_prompt_references(True)
    payload = empty_workfile()
    payload.update(source="今汐是今州令尹。", target="", direction="en")
    view._replace_document(payload)

    async def run() -> None:
        view._translate()
        assert view._controller.translator.translate_task is not None
        await view._controller.translator.translate_task

    asyncio.run(run())

    assert view.prompt_references_panel.record is not None
    assert not view.prompt_references_panel.is_stale
    assert view.inspector.isHidden()
    view._open_inspector(view.memory_scroll)
    view.retrieval_bar.include_check.click()
    assert view.inspector.currentWidget() is view.memory_scroll
    view.retrieval_bar.include_check.click()
    assert view.prompt_references_panel.isVisibleTo(view)
    # Prompt references and knowledge hits must never enter the manuscript workfile payload
    assert "prompt_references" not in view._payload
    assert "knowledge" not in json.dumps(view._payload, ensure_ascii=False)

    # Editing target flips prompt references to stale immediately
    view.target_edit.selectAll()
    view.target_edit.insertPlainText("Jinhsi is the Magistrate of Jinzhou (edited).")
    assert view.prompt_references_panel.is_stale
    view.undo_button.click()
    assert view.prompt_references_panel.record and not view.prompt_references_panel.is_stale
    view.source_edit.selectAll()
    view.source_edit.insertPlainText("另一个人物。")
    assert not view._collect_official_terms().terms
    view.close()


def test_one_remaining_unit_has_its_own_evidence_and_never_claims_the_whole_draft(qapp, monkeypatch):
    from wuwaterm_client.document.ownership import Document

    phrase = "今汐是今州令尹。"
    source = phrase + "\n\n" + phrase
    target = "Jinhsi is the Magistrate of Jinzhou."

    def handler(request):
        assert request.url.path == "/v1/documents/translations"
        return ds.answer(request, target, prompt_references=_prompt_refs_json())

    client = _client(handler)
    client._capabilities = ALL_CAPS
    view = ManuscriptView(client)
    view.set_capabilities(ALL_CAPS)
    view.retrieval_bar.set_include_prompt_references(True)
    doc = Document.seed(source, target, [dict(start=0, end=len(phrase), left=0, right=len(target))])
    view._replace_document(dict(empty_workfile(), source=source, target=target, direction="en"), None, doc)
    edits = view._controller.edits
    monkeypatch.setattr(edits, "memory_units", lambda: pytest.fail("reading evidence loaded the memory table"))

    async def translate():
        view._translate()
        await view._controller.translator.translate_task
        await client.aclose()

    def read(at):
        view.segment_list.setCurrentRow(-1)
        view.source_edit.set_raw_cursor_offset(at)
        view._caret_side = "source"
        view._render_prompt_references()
        return view.prompt_references_panel.record

    try:
        asyncio.run(translate())
        assert view.target_edit.raw_text() == target + "\n\n" + target
        assert read(0) is None
        assert read(len(phrase) + 2).segment_index == 1
        assert not view.prompt_references_panel.is_stale
        assert len(view._collect_official_terms().terms) == 2
        view.source_edit.selectAll()
        view.source_edit.insertPlainText("换了一篇稿件。")
        assert not view._collect_official_terms().terms
        view.undo_button.click()
        assert read(0) is None and read(len(phrase) + 2).segment_index == 1
        assert len(view._collect_official_terms().terms) == 2
        view.prompt_references_panel.clear_button.click()
        assert read(len(phrase) + 2) is None and not view._collect_official_terms().terms
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


@pytest.mark.parametrize("clear", [True, False])
def test_a_late_delivery_never_resets_references_after_an_edit_or_clear(qapp, clear):
    head = dict(start=0, end=5, core_start=0, core_end=3)
    tail = dict(start=5, end=8, core_start=5, core_end=8)

    class Events(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield ds.begin(2) + ds.frame("unit", **head)
            yield ds.frame("segment", **head, text="Jinhsi.", kind="llm", dictionary_miss=False,
                           prompt_references=_prompt_refs_json())
            view._follow_caret()
            assert view.prompt_references_panel.record.segment_index == 0
            if clear:
                view.prompt_references_panel.clear_button.click()
                assert not view._collect_official_terms().terms
            else:
                view.target_edit.set_raw_cursor_offset(2)
                view.target_edit.insertPlainText("!")
            yield ds.frame("unit", **tail)
            yield ds.frame("segment", **tail, text="Jiyan.", kind="llm", dictionary_miss=False,
                           prompt_references=_prompt_refs_json())
            yield ds.complete(2)

    client = _client(lambda _: httpx.Response(200, stream=Events()))
    client._capabilities = ALL_CAPS
    view = ManuscriptView(client)
    view.set_capabilities(ALL_CAPS)
    view.retrieval_bar.set_include_prompt_references(True)
    view._replace_document(dict(empty_workfile(), source="今汐。\n\n忌炎。", direction="en"))

    async def run():
        view._translate()
        await view._controller.translator.translate_task
        await client.aclose()

    try:
        asyncio.run(run())
        assert view._payload["target"] == ("Jinhsi." if clear else "Ji!nhsi.") + "\n\nJiyan."
        view._caret_side = "source"
        view._follow_caret()
        if clear:
            assert view.prompt_references_panel.record is None
        else:
            assert view.prompt_references_panel.record.segment_index == 0
            assert view.prompt_references_panel.is_stale
        view.source_edit.set_raw_cursor_offset(5)
        view._caret_side = "source"
        view._follow_caret()
        assert view.prompt_references_panel.record.segment_index == 1
        assert not view.prompt_references_panel.is_stale
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


def test_manuscript_batch_translation_segment_prompt_refs_not_falsely_stale(qapp) -> None:
    translations = {
        "今汐是今州令尹。": "Jinhsi is the Magistrate of Jinzhou.",
        "夜归军驻守边庭。": "The Midnight Rangers hold the frontier.",
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/capabilities":
            return httpx.Response(
                200,
                json={"api_version": "v1", "request_id": "c", "capabilities": sorted(ALL_CAPS)},
            )
        if request.url.path == "/v1/documents/translations":
            return ds.answer(request, translations.__getitem__, prompt_references=_prompt_refs_json())
        raise AssertionError(request.url.path)

    view = ManuscriptView(_client(handler))
    view.set_capabilities(ALL_CAPS)
    view.retrieval_bar.set_include_prompt_references(True)
    source = "今汐是今州令尹。\n\n角守护今州。\n\n夜归军驻守边庭。"
    target = "Jué guards Jinzhou."
    s1_start = source.index("角守护今州。")
    s1_end = s1_start + len("角守护今州。")
    payload = empty_workfile()
    payload.update(
        source=source,
        target=target,
        direction="en",
        alignments=[
            {
                "source": {"start": s1_start, "end": s1_end, "text": "角守护今州。"},
                "target": {"start": 0, "end": len(target), "text": target},
            }
        ],
    )
    view._replace_document(payload)

    async def run() -> None:
        view._translate()
        assert view._controller.translator.translate_task is not None
        await view._controller.translator.translate_task

    asyncio.run(run())

    # Batch translation translated segments 0 and 2 sequentially; segment 0 must NOT be falsely stale
    units = view._controller.edits.ownership.query("memory")
    assert set(view._segment_prompt_refs) == {units[0]["receipt"], units[2]["receipt"]}
    assert view._segment_prompt_refs[units[0]["receipt"]].document_revision is None
    view._segment_cursor = 0
    view._on_prompt_ref_scope_changed("segment")
    assert view.prompt_references_panel.record is not None
    assert view.prompt_references_panel.record.segment_index == 0
    assert not view.prompt_references_panel.is_stale

    # The review service can group the three units. Each answer still
    # belongs to a particular occurrence, reachable from either editor.
    def inspect(index):
        view.segment_list.setCurrentRow(-1)
        view.source_edit.set_raw_cursor_offset(units[index]["source"][0])
        view._caret_side = "source"
        view._render_prompt_references()
        return view.prompt_references_panel.record

    def revise(word, replacement):
        start = view._payload["target"].index(word)
        assert view.target_edit.select_raw_span({"start": start, "end": start + len(word), "text": word})
        view.target_edit.insertPlainText(replacement)

    assert inspect(1) is None
    assert inspect(2).segment_index == 2
    revise("hold", "defend")
    assert inspect(0).segment_index == 0
    assert not view.prompt_references_panel.is_stale
    assert inspect(2).segment_index == 2
    assert view.prompt_references_panel.is_stale

    revise("of Jinzhou.", "of Jinzhou City.")
    assert inspect(0).segment_index == 0
    assert view.prompt_references_panel.is_stale

    # Cancelling background work on KnowledgePanel stops an in-flight task cleanly
    async def check_cancel() -> None:
        async def never_finishes() -> None:
            await asyncio.sleep(60)

        task = asyncio.create_task(never_finishes())
        view.knowledge_panel._task = task
        gen_before = view.knowledge_panel._generation
        view.cancel_background_work()
        assert view.knowledge_panel._task is None
        assert view.knowledge_panel._generation == gen_before + 1
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(check_cancel())
    view.close()


def test_interrupted_short_translation_discards_draft_and_allows_source_transfer(qapp) -> None:
    def handler(request):
        assert request.url.path == "/v1/documents/translations"
        assert json.loads(request.content)["include_drafts"] is True
        return httpx.Response(200, text=ds.begin(1).decode() + ds.frame("unit", start=0, end=2, core_start=0, core_end=2).decode() + (
            'event: draft\ndata: {"index":0,"start":0,"end":2,"text":"draft"}\n\n'
            'event: error\ndata: {"code":"internal","request_id":"failed"}\n\n'
        ))

    client = _client(handler)
    client._capabilities = frozenset({"document-translation-v1"})
    view = TranslateView(client)
    view.set_capabilities(client.capabilities)
    view.input_edit.setPlainText("今汐")

    async def run():
        await view._run_translate("今汐", "en")
        await client.aclose()

    asyncio.run(run())
    assert view.preview.isHidden() and view.result_label.text() == strings.RESULT_LABEL
    assert not view.result_edit.toPlainText() and not view.copy_result_button.isEnabled()
    document, _ = view.manuscript_draft()
    assert view.open_manuscript.isEnabled() and (document.source, document.target) == ("今汐", "")
    view.close()


def test_an_interrupted_short_translation_takes_what_was_translated_to_the_manuscript(qapp) -> None:
    source = "今汐。\n\n忌炎。"
    head = dict(start=0, end=5, core_start=0, core_end=3)
    tail = dict(start=5, end=8, core_start=5, core_end=8)
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        unit = [ds.begin(1), ds.frame("unit", **tail)]
        if len(sent) == 1:
            unit = [ds.begin(2), ds.frame("unit", **head),
                    ds.frame("segment", **head, kind="llm", dictionary_miss=False, text="first half"),
                    ds.frame("unit", **tail), ds.frame("error", code="internal", request_id="failed")]
        else:
            unit += [ds.frame("segment", **tail, kind="llm", dictionary_miss=False, text="second half"), ds.complete(1)]
        return httpx.Response(200, content=b"".join(unit))

    client = _client(handler)
    client._capabilities = frozenset({"document-translation-v1"})
    window = MainWindow(ClientConfig(mode="remote"))
    quick, manuscript = window.translate_view, window.manuscript_view
    quick.set_api_client(client)
    manuscript.set_api_client(client)
    quick.input_edit.setPlainText(source)

    async def run():
        await quick._run_translate(source, "en")
        assert quick.result_edit.toPlainText() == "first half\n\n"
        window._continue_in_manuscript()
        assert manuscript._payload["source"] == source
        assert manuscript._payload["target"].strip() == "first half"
        assert manuscript.translate_button.text() == strings.MANUSCRIPT_TRANSLATE_RESUME
        manuscript._translate()
        await manuscript._controller.translator.translate_task
        await client.aclose()

    asyncio.run(run())
    assert [row["start"] for row in sent[1]["done"]] == [0] and len(sent) == 2
    assert manuscript._payload["target"] == "first half\n\nsecond half"
    manuscript._controller.edits.mark_saved()
    window.close()


def test_quick_delivery_handoff_keeps_the_checked_snapshot_and_points_to_the_risk(qapp):
    from wuwaterm_client.document.ownership import plan
    from wuwaterm_client.document.state import decode, encode

    left = "🌙今汐从今州城出发。" * 120
    right = "走下山坡，经过桥梁。" * 110
    source = left + "\n\n  " + right
    tail = "A lighthouse keeper waited for the ferry at the old pier."
    first, second = "At dawn.\n" + tail, "🪴 A path.\n" + tail + "\nAnd the next step."
    cut = source.index(right)
    a = dict(start=0, end=cut, core_start=0, core_end=len(left))
    b = dict(start=cut, end=len(source), core_start=cut, core_end=len(source))

    def handler(request):
        return httpx.Response(200, content=b"".join([
            ds.begin(2),
            ds.frame("unit", **a),
            ds.frame("segment", **a, text=first, kind="llm", dictionary_miss=False,
                     prompt_references=_prompt_refs_json()),
            ds.frame("unit", **b), ds.frame("segment", **b, text=second, kind="llm", dictionary_miss=False),
            ds.complete(2),
        ]))

    async def run():
        window = MainWindow(ClientConfig(mode="remote"))
        quick, work = window.translate_view, window.manuscript_view
        client = _client(handler)
        client._capabilities = ALL_CAPS
        quick.set_api_client(client)
        quick.input_edit.setPlainText(source)
        try:
            await quick._run_translate(source, "en")
            assert "核对第 2 段" in quick.status_label.text()
            doc, direction = quick.manuscript_draft()
            assert direction == "en" and doc.target == first + "\n\n  " + second
            quick.open_manuscript.click()
            store = work._controller.edits
            assert store.ownership is doc and store.dirty
            assert work.target_edit.selected_raw_text() == tail
            assert work.source_edit.selected_raw_text() == right
            saved = decode(encode(doc), source, doc.target)
            assert plan(saved).done == plan(doc).done
            assert plan(saved).done[0]["refs"][0]["target"] == "Jinhsi"
            assert saved.delivery_check == doc.delivery_check
            work._undo_replace()
            assert store.ownership.target == "" and store.ownership.source == source
            work._redo_edit()
            assert store.ownership is doc
        finally:
            work._controller.edits.mark_saved()
            await client.aclose()
            window.close()

    asyncio.run(run())


def test_a_completed_short_translation_carries_machine_ownership_unless_edited(qapp) -> None:
    from PySide6.QtGui import QTextCursor
    from wuwaterm_client.document.ownership import plan as ownership_plan

    source = "今汐。\n\n忌炎。"
    head = dict(start=0, end=5, core_start=0, core_end=3)
    tail = dict(start=5, end=8, core_start=5, core_end=8)
    sent = []

    def handler(request):
        body = json.loads(request.content)
        sent.append(body)
        if len(sent) == 1:
            return httpx.Response(200, content=b"".join([
                ds.begin(2),
                ds.frame("unit", **head),
                ds.frame("segment", **head, kind="llm", dictionary_miss=False, text="Jinhsi."),
                ds.frame("unit", **tail),
                ds.frame("segment", **tail, kind="llm", dictionary_miss=False, text="Jiyan."),
                ds.complete(2),
            ]))
        return ds.answer(request, "Changli.")

    client = _client(handler)
    client._capabilities = frozenset({"document-translation-v1"})
    window = MainWindow(ClientConfig(mode="remote"))
    quick, manuscript = window.translate_view, window.manuscript_view
    quick.set_api_client(client)
    manuscript.set_api_client(client)
    quick.input_edit.setPlainText(source)

    async def run():
        await quick._run_translate(source, "en")
        assert quick.result_edit.toPlainText() == "Jinhsi.\n\nJiyan."

        # 1. Untouched machine translation transferred to manuscript keeps ownership and retranslates on source edit.
        window._continue_in_manuscript()
        assert manuscript._payload["target"] == "Jinhsi.\n\nJiyan."
        cur = manuscript.source_edit.textCursor()
        cur.setPosition(0)
        cur.setPosition(2, QTextCursor.MoveMode.KeepAnchor)
        cur.insertText("长离")
        planned = ownership_plan(manuscript._controller.edits.ownership)
        assert [n.kind for n in planned.notices] == ["changed"]
        assert len(planned.pending) == 1 and planned.pending[0].replace is not None
        assert manuscript.translate_button.text() == strings.MANUSCRIPT_TRANSLATE_RESUME
        manuscript._translate()
        await manuscript._controller.translator.translate_task
        assert manuscript._payload["target"] == "Changli.\n\nJiyan."

        # 2. A result edited on the quick-translate page does NOT carry machine ownership -> rewrite only, never replaced.
        quick.result_edit.setPlainText("My Jinhsi.\n\nJiyan.")
        manuscript._controller.edits.mark_saved()
        window._continue_in_manuscript()
        assert manuscript._payload["target"] == "My Jinhsi.\n\nJiyan."
        cur = manuscript.source_edit.textCursor()
        cur.setPosition(0)
        cur.setPosition(2, QTextCursor.MoveMode.KeepAnchor)
        cur.insertText("长离")
        planned_edited = ownership_plan(manuscript._controller.edits.ownership)
        assert planned_edited.unresolved and not planned_edited.done
        assert not planned_edited.pending
        await client.aclose()

    asyncio.run(run())
    assert len(sent) == 2
    manuscript._controller.edits.mark_saved()
    window.close()


def test_stream_preview_cannot_replace_manual_edit(qapp, tmp_path) -> None:
    from wuwaterm_client.translation_memory import TranslationMemory

    memory = TranslationMemory(tmp_path / "tm.sqlite3")

    def assert_preview(text):
        assert view.preview.toPlainText() == text
        assert view._payload["target"] == view.target_edit.raw_text() == ""
        assert not view._controller.edits.can_undo() and len(memory) == 0

    class Events(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield ds.begin(1) + ds.frame("unit", start=0, end=2, core_start=0, core_end=2)
            yield b'event: draft\ndata: {"index":0,"start":0,"end":2,"text":"draft"}\n\n'
            assert_preview("draft")
            yield b'event: draft\ndata: {"index":0,"start":0,"end":2,"text":"draft extended"}\n\n'
            assert_preview("draft extended")
            yield b'event: draft\ndata: {"index":0,"start":0,"end":2,"text":"new"}\n\n'
            assert_preview("new")
            view.target_edit.insertPlainText("manual")
            yield ds.frame("segment", start=0, end=2, core_start=0, core_end=2,
                           kind="llm", dictionary_miss=False, text="checked")
            yield ds.complete(1)

    def handler(request):
        if request.url.path == "/v1/capabilities":
            return httpx.Response(200, json={
                "api_version": "v1", "request_id": "c", "capabilities": ["document-translation-v1"],
            })
        assert request.url.path == "/v1/documents/translations"
        assert json.loads(request.content)["include_drafts"] is True
        return httpx.Response(200, stream=Events())

    client = _client(handler)
    view = ManuscriptView(client, translation_memory=memory)
    view._replace_document(dict(empty_workfile(), source="今汐", direction="en"))

    async def run():
        view._translate()
        await view._controller.translator.translate_task
        await client.aclose()

    asyncio.run(run())
    assert view.preview.isHidden()
    assert view._payload["target"] == view.target_edit.raw_text() == "manual"
    view.close()


def test_inspect_the_second_delivery_and_edit_it_without_waiting_for_lookup(qapp):
    from PySide6.QtWidgets import QPlainTextEdit, QPushButton
    from wuwaterm_client.api import CAPABILITY_INSPECT
    from wuwaterm_client.document.ownership import Document

    phrase, translation = "今汐来了。", "😀 Jinhsi."
    source = phrase + "\n\n" + phrase

    async def handler(request):
        if request.url.path == "/v1/capabilities":
            return httpx.Response(200, json={
                "api_version": "v1", "request_id": "c", "capabilities": [CAPABILITY_INSPECT],
            })
        if request.url.path == "/v1/documents/translations":
            return ds.answer(request, translation, prompt_references=_prompt_refs_json())
        assert request.url.path == "/v1/knowledge/inspect"
        return httpx.Response(503, json={})

    client = _client(handler)
    client._capabilities = ALL_CAPS | {CAPABILITY_INSPECT}
    view = ManuscriptView(client)
    view.set_capabilities(client._capabilities)
    view.retrieval_bar.set_include_prompt_references(True)
    doc = Document.seed(source, translation, [dict(start=0, end=len(phrase), left=0, right=len(translation))])
    view._replace_document(dict(empty_workfile(), source=source, target=translation, direction="en"), None, doc)

    def inspect(start):
        assert view.target_edit.select_raw_span({"start": start, "end": start + 6, "text": "Jinhsi"})
        view.inspect_button.click()
        dialog = view.context_dialog
        return dialog, dialog.findChild(QPlainTextEdit)

    async def run():
        view._translate()
        await view._controller.translator.translate_task
        dialog, report = inspect(2)
        await dialog.lookup_task
        assert "给模型" not in report.toPlainText()
        dialog.reject()
        second = len(translation) + 4
        dialog, report = inspect(second)
        assert "今汐 · Jinhsi" in report.toPlainText()
        assert "今州" not in report.toPlainText()
        next(b for b in dialog.findChildren(QPushButton) if b.text() == "改这处译文").click()
        bar = view.find_bar
        assert bar.current_match().start == second
        bar.find_replace_edit.setText("her double")
        bar.find_replace_one_button.click()
        assert view.target_edit.raw_text() == translation + "\n\n😀 her double."
        assert view.source_edit.raw_text() == source
        view.undo_button.click()
        assert view.target_edit.raw_text() == translation + "\n\n" + translation
        dialog, report = inspect(second)
        await dialog.lookup_task
        assert "今汐 · Jinhsi" in report.toPlainText() and "查证暂不可用" in report.toPlainText()
        view.target_edit.set_raw_cursor_offset(0)
        next(b for b in dialog.findChildren(QPushButton) if b.text() == "改这处译文").click()
        assert "选区已变化" in report.toPlainText()
        assert view.target_edit.raw_text() == translation + "\n\n" + translation
        dialog.reject()
        await client.aclose()

    try:
        asyncio.run(run())
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


def test_selection_inspection_keeps_personal_translation_local(qapp, tmp_path) -> None:
    from PySide6.QtWidgets import QComboBox, QPlainTextEdit

    from wuwaterm_client.termbase import TermbaseStore

    store = TermbaseStore(tmp_path / "terms.json")
    store.add(source="今汐", target="Personal spelling", direction="en", kind="preferred_term")

    def handler(request):
        if request.url.path == "/v1/capabilities":
            return httpx.Response(200, json={
                "api_version": "v1", "request_id": "c", "capabilities": ["knowledge-inspect-v1"],
            })
        assert request.url.path == "/v1/knowledge/inspect"
        assert json.loads(request.content) == {
            "surface": "今汐", "context_excerpt": "今汐", "direction": "en",
        }
        return httpx.Response(200, json={
            "surface": "今汐", "provenance": "retrieval_candidate",
            "knowledge_status": "corpus_free", "examples_available": False,
            "dossiers": [{"zh": "今汐", "en": "Jinhsi"}],
            "senses": [
                {"surface": "今汐", "en_norm": "jinhsi", "field_role": role}
                for role in ("speaker_name", "resonator")
            ],
            "phrases": [{"phrase_zh": "今汐令尹", "phrase_en": "Magistrate Jinhsi"}],
        })

    client = _client(handler)
    view = ManuscriptView(client, termbase_store=store)
    view._replace_document(dict(empty_workfile(), source="今汐", direction="en"))
    view.source_edit.selectAll()

    async def run():
        view.inspect_button.click()
        dialog = view.context_dialog
        await dialog.lookup_task
        text = dialog.findChild(QPlainTextEdit).toPlainText()
        assert "用户确认 · Personal spelling" in text
        assert text.count("jinhsi") == 1 and "Magistrate Jinhsi" in text
        choices = dialog.findChild(QComboBox)
        assert [choices.itemText(i) for i in range(choices.count())] == ["Personal spelling", "Jinhsi"]
        assert "检索候选" in text and "Jinhsi" in text and "官方对照" not in text
        assert "暂无官方双语例句" in text
        dialog.reject()
        await client.aclose()

    asyncio.run(run())
    view.close()


def test_skill_owners_come_from_the_same_bilingual_card(qapp):
    from PySide6.QtWidgets import QComboBox, QPlainTextEdit, QPushButton

    surface = "Resonance Circuit"

    def handler(request):
        if request.url.path == "/v1/capabilities":
            return httpx.Response(200, json={
                "api_version": "v1", "request_id": "c", "capabilities": ["knowledge-inspect-v1"],
            })
        assert json.loads(request.content)["surface"] == surface
        return httpx.Response(200, json={
            "official": {"zh": "共鸣环导", "en": surface, "category": "skill"},
            "provenance": "official_confirmed",
            "dossiers": [
                {"entity_type": "combat_skill", "zh": zh, "en": surface, "relations": [
                    {"relation_type": "skill_of", "label_zh": owner, "label_en": en},
                ]}
                for zh, owner, en in (("同名技能", "其他对象", "Other"), ("共鸣环导", "先锋者", "Waybreaker"))
            ],
            "relations": [{"relation_type": "skill_of", "related_zh": "先锋者", "related_en": "Waybreaker"}],
        })

    client = _client(handler)
    view = ManuscriptView(client)
    original = "前文的环导，后文的环导。"
    view._replace_document(dict(empty_workfile(), source=surface, target=original, direction="zh"))
    assert view.target_edit.select_raw_span({"start": 9, "end": 11, "text": "环导"})
    view.source_edit.selectAll()
    view._last_side = "source"

    async def run():
        view.inspect_button.click()
        dialog = view.context_dialog
        await dialog.lookup_task
        text = dialog.findChild(QPlainTextEdit).toPlainText()
        assert "技能归属  先锋者 · Waybreaker" in text and text.count("先锋者") == 1
        assert "其他对象" not in text and "—" not in text
        choices = dialog.findChild(QComboBox)
        adopt = next(b for b in dialog.findChildren(QPushButton) if b.text() == "替换译文选区")
        assert not choices.currentText() and not adopt.isEnabled()
        choices.setCurrentText("同名技能")
        assert adopt.isEnabled()
        adopt.click()
        assert view.target_edit.raw_text() == "前文的环导，后文的同名技能。"
        assert view.source_edit.raw_text() == surface
        view.undo_button.click()
        assert view.target_edit.raw_text() == original
        await client.aclose()

    asyncio.run(run())
    view.close()


def test_target_inspection_reverses_lookup_but_preserves_glossary_direction(qapp, tmp_path):
    from PySide6.QtWidgets import QComboBox, QPlainTextEdit, QPushButton

    from wuwaterm_client.termbase import TermbaseStore

    store = TermbaseStore(tmp_path / "terms.json")
    store.add(source="今汐", target="Jinhsi", direction="en", kind="preferred_term")

    def handler(request):
        if request.url.path == "/v1/capabilities":
            return httpx.Response(200, json={
                "api_version": "v1", "request_id": "c", "capabilities": ["knowledge-inspect-v1"],
            })
        assert request.url.path == "/v1/knowledge/inspect"
        assert json.loads(request.content)["direction"] == "zh"
        return httpx.Response(200, json={
            "official": {"zh": "今汐", "en": "Jinhsi"}, "provenance": "official_confirmed",
            "knowledge_status": "unavailable", "examples_available": False,
        })

    client = _client(handler)
    view = ManuscriptView(client, termbase_store=store)
    view._replace_document(dict(empty_workfile(), source="今汐", target="Jinhsi", direction="en"))
    view.target_edit.selectAll()
    saved = []
    view.show_termbase_dialog = lambda **fields: saved.append(fields)

    async def run():
        view.inspect_button.click()
        dialog = view.context_dialog
        await dialog.lookup_task
        text = dialog.findChild(QPlainTextEdit).toPlainText()
        assert "用户确认 · 今汐" in text and "官方对照" in text
        assert "知识库暂不可用" in text and "暂无官方双语例句" not in text
        assert dialog.findChild(QComboBox).count() == 1
        next(b for b in dialog.findChildren(QPushButton) if b.text() == strings.TERMBASE_PROMOTE_BUTTON).click()
        assert saved == [{"source": "今汐", "target": "Jinhsi", "direction": "en"}]
        await client.aclose()

    asyncio.run(run())
    view.close()
