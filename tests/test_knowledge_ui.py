"""Qt UI tests for knowledge lookup, retrieval mode, and prompt references."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import document_stream as ds
import httpx
import pytest

pytest.importorskip("PySide6")

from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QComboBox, QLabel, QPlainTextEdit, QPushButton  # noqa: E402

from wuwaterm_client import knowledge, manuscript, semantic, strings  # noqa: E402
from wuwaterm_client.api import CAPABILITY_INSPECT, ApiClient  # noqa: E402
from wuwaterm_client.config import ClientConfig  # noqa: E402
from wuwaterm_client.document.ownership import Document, plan  # noqa: E402
from wuwaterm_client.document.state import decode, encode  # noqa: E402
from wuwaterm_client.manuscript import empty_workfile  # noqa: E402
from wuwaterm_client.termbase import TermbaseStore  # noqa: E402
from wuwaterm_client.translation_memory import TranslationMemory  # noqa: E402
from wuwaterm_client.ui.knowledge_panel import KnowledgePanel  # noqa: E402
from wuwaterm_client.ui.main_window import MainWindow  # noqa: E402
from wuwaterm_client.ui.manuscript_view import ManuscriptView  # noqa: E402
from wuwaterm_client.ui.prompt_references_panel import PromptReferencesPanel, RetrievalControlBar  # noqa: E402

REV_A = "a" * 64
TERMS_REV = "c" * 64
ALL_CAPS = frozenset({
    "document-translation-v1",
    semantic.CAPABILITY_TRANSLATION_CONTEXT,
    knowledge.CAPABILITY_KNOWLEDGE_RETRIEVAL,
    knowledge.CAPABILITY_PROMPT_REFERENCES,
})


def _client(handler, *, caps: frozenset[str] | None = None) -> ApiClient:
    if caps is not None:
        inner = handler

        async def wrapped(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/v1/capabilities":
                return httpx.Response(200, json={"api_version": "v1", "request_id": "c", "capabilities": sorted(caps)})
            res = inner(request)
            return await res if asyncio.iscoroutine(res) else res

        transport = httpx.MockTransport(wrapped)
    else:
        transport = httpx.MockTransport(handler)
    return ApiClient("https://test", token_provider=lambda: "wtd1.device.secret", _test_transport=transport)


async def _wait_translated(view: ManuscriptView) -> None:
    for _ in range(200):
        await asyncio.sleep(0.005)
        if view.translate_button.isEnabled() and not view.cancel_button.isEnabled():
            return


async def _wait_panel(panel: KnowledgePanel) -> None:
    for _ in range(200):
        await asyncio.sleep(0.005)
        if panel.submit_button.isEnabled():
            return


def _open_workfile(
    view: ManuscriptView,
    tmp_path: Path,
    source: str,
    target: str = "",
    direction: str = "en",
    *,
    doc: Document | None = None,
    alignments: list | None = None,
) -> Path:
    value = {**empty_workfile(), "source": source, "target": target, "direction": direction}
    if alignments is not None:
        value["alignments"] = alignments
    if doc is not None:
        value["translation_state"] = encode(doc)
    path = tmp_path / f"work-{abs(hash((source, target, direction))) % 100000}.wuwaterm"
    manuscript.save_workfile(path, value)
    orig = view.confirm_discard
    view.confirm_discard = lambda: True
    try:
        assert view.open_path(path)
    finally:
        view.confirm_discard = orig
    return path


def _k1_response_json(*, abstained: bool = False, decision_reason: str = "matched") -> dict[str, Any]:
    long_gloss = (
        "今州令尹今汐，岁主「角」的共鸣者，自幼在今州城中承担政务与防务，"
        "并在危机时刻以共鸣之力稳定今州周边残象频率，维系整座城池的安宁与秩序。"
        "在长时间的城防调度、礼仪主持与跨区域协同联络之中，她始终保持克制沉稳的处事风格，"
        "同时与边庭、天工以及夜归军各方密切配合以确保信息准确传达。"
        "此释义超过一百二十个字符以验证界面可折叠展开全文而不会在窄栏内撑破布局或截断。"
    )
    hits = [] if abstained else [{
        "entity_id": "ent-jinhsi", "source_surface": "今汐", "zh": "今汐", "en": "Jinhsi",
        "entity_type": "resonator", "trust_tier": "official_authoritative",
        "retrieval_channel": "lexical_alias", "score": 0.98, "context_gloss": long_gloss,
        "lock_eligible": False, "source_file": "ConfigDB/RoleInfo.json", "source_id": "Role_1304",
        "match_reason": {
            "primary_channel": "lexical_alias", "channels": ["lexical_alias", "graph_neighbor"],
            "evidence_kind": "surface", "matched_spans": [{"start": 0, "end": 2}],
            "graph_boosted": True, "anchor_entity_ids": ["ent-jue"],
        },
        "contexts": [{
            "context_kind": "role_bio", "source_file": "TextMap/zh/MultiText.json",
            "text_key": "RoleInfo_1304_Desc", "zh_text": "今州令尹今汐，肩负守护今州之责。",
            "en_text": "Jinhsi, Magistrate of Jinzhou, bears the duty of protecting the city.", "truncated": False,
        }],
        "relations": [{
            "relation_type": "resonates_with", "direction": "outgoing",
            "related_entity_id": "ent-jue", "related_zh": "角", "related_en": "Jué",
            "source_file": "ConfigDB/RoleStory.json", "evidence_key": "Story_1304_01",
        }],
    }]
    return {
        "request_id": "req-k1-ui", "knowledge_revision": REV_A, "mode_used": "lexical",
        "abstained": abstained, "decision_reason": decision_reason,
        "source_provenance": {
            "source_profile": "full", "source_commit": "d" * 40, "source_game_version": "2.4.0",
            "source_resource_version": "2.4.0.12", "source_changelist": "123456", "terms_db_revision": TERMS_REV,
        },
        "hits": hits,
    }


def _prompt_refs_json(*, truncated: bool = False) -> dict[str, Any]:
    base = {"category": None, "entity_id": None, "entity_type": None, "trust_tier": None,
            "retrieval_channel": None, "gloss": None, "call_indexes": [0]}
    return {
        "calls": [{"index": 0, "attempt_kind": "initial", "outcome": "response_received", "knowledge_revision": REV_A}],
        "items": [
            {**base, "kind": "locked_term", "source": "今汐", "zh": "今汐", "en": "Jinhsi"},
            {**base, "kind": "dictionary_reference", "source": "今州", "zh": "今州", "en": "Jinzhou", "category": "location"},
            {**base, "kind": "domain_knowledge", "source": "令尹", "zh": "令尹", "en": "Magistrate",
             "entity_id": "ent-magistrate", "entity_type": "core_term", "trust_tier": "official_derived",
             "retrieval_channel": "lexical_alias", "gloss": "今州最高行政长官称号。"},
        ],
        "knowledge_revisions": [REV_A], "truncated": truncated,
    }


def test_knowledge_panel_displays_hit_expands_evidence_and_handles_503(qapp) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/knowledge/query" and json.loads(request.content)["mode"] == "lexical"
        return httpx.Response(200, json=_k1_response_json())

    panel = KnowledgePanel(_client(handler), collapsible=False, expanded=True)
    panel.set_capabilities(ALL_CAPS)
    panel.query_edit.setText("今汐")

    async def run_ok() -> None:
        panel.submit_query()
        await _wait_panel(panel)

    asyncio.run(run_ok())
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
    assert card.contexts_body.isHidden() and card.relations_body.isHidden()
    card.contexts_toggle.setChecked(True)
    card.relations_toggle.setChecked(True)
    card.gloss_toggle.setChecked(True)
    assert not card.contexts_body.isHidden() and not card.relations_body.isHidden()
    assert "截断" in card.gloss_label.text()

    panel.clear_query()
    assert panel.query_edit.text() == "" and panel.hit_cards == [] and panel.last_response is None

    # Capability unavailable + 503 surface
    err_panel = KnowledgePanel(
        _client(lambda _req: httpx.Response(
            503, json={"error": {"code": "knowledge_unavailable", "message": "down"}, "request_id": "req-503"}
        )),
        collapsible=False, expanded=True,
    )
    err_panel.set_capabilities(frozenset({semantic.CAPABILITY_TRANSLATION_CONTEXT}))
    assert err_panel.is_capability_unavailable() and not err_panel.submit_button.isEnabled() and not err_panel.capability_notice.isHidden()
    err_panel.set_capabilities(ALL_CAPS)
    err_panel.query_edit.setText("今汐")

    async def run_err() -> None:
        err_panel.submit_query()
        await _wait_panel(err_panel)

    asyncio.run(run_err())
    assert err_panel.banner.is_showing() and err_panel.banner.message_text == strings.ERROR_MSG_KNOWLEDGE_UNAVAILABLE
    assert err_panel.status_label.text() == strings.STATUS_BAR_LAST_REQUEST_FAILED


@pytest.mark.parametrize(("reason", "expected_snippet"), [
    ("below_evidence_threshold", "证据不足"),
    ("homograph_suppressed", "同形词"),
    ("no_candidates", "未检索到候选"),
])
def test_knowledge_panel_displays_wave1_abstained_states(qapp, reason: str, expected_snippet: str) -> None:
    panel = KnowledgePanel(_client(lambda req: httpx.Response(200, json={})), collapsible=False, expanded=True)
    resp = knowledge.KnowledgeQueryResponse.from_json(_k1_response_json(abstained=True, decision_reason=reason), query="椿")
    panel.render_response(resp)
    assert not panel.abstain_card.isHidden() and panel.abstain_card.property("tone") == "warn"
    assert panel.abstain_title.text() == strings.KNOWLEDGE_ABSTAINED_TITLE
    assert expected_snippet in panel.abstain_reason.text() and panel.hit_cards == []


def test_retrieval_control_bar_prompt_refs_panel_and_capability_propagation(qapp) -> None:
    bar = RetrievalControlBar()
    assert bar.isHidden()
    assert [bar.mode_combo.itemData(i) for i in range(bar.mode_combo.count())] == ["auto", "lexical", "off"]
    bar.set_capabilities(frozenset({knowledge.CAPABILITY_KNOWLEDGE_RETRIEVAL}))
    assert not bar.isHidden() and not bar.mode_combo.isEnabled() and strings.RETRIEVAL_MODE_NO_CONTEXT == bar.note_label.text()
    bar.set_capabilities(ALL_CAPS)
    assert bar.mode_combo.isEnabled() and bar.include_check.isEnabled()
    bar.set_retrieval_mode("lexical")
    assert bar.retrieval_mode() == "lexical"

    panel = PromptReferencesPanel(expanded=True)
    panel.set_enabled_capability(True)
    record = knowledge.PromptReferenceRecord(
        scope="document", segment_index=None, entry_kind="translation", translation_kind="llm",
        references=knowledge.PromptReferences.from_json(_prompt_refs_json(truncated=True)),
        request_id="req-pr-1", source_text="今汐", target_text="Jinhsi", document_revision=1,
    )
    panel.set_record(record, stale=False)
    assert not panel.isHidden() and set(panel.group_frames.keys()) == set(knowledge.PROMPT_REFERENCE_KINDS)
    assert not panel.truncated_banner.isHidden() and panel.stale_badge.isHidden() and panel.stale_banner.isHidden()
    panel.set_stale(True)
    assert not panel.stale_badge.isHidden() and not panel.stale_banner.isHidden()
    assert any("已锁定术语" in lbl.text() for lbl in panel.findChildren(QLabel))

    caps = ALL_CAPS | {knowledge.CAPABILITY_USER_MEMORY_CONTEXT}
    window = MainWindow(ClientConfig(mode="remote"))
    window.manuscript_view.set_capabilities(caps)
    assert not window.terms_view.knowledge_panel.is_capability_unavailable()
    assert not window.manuscript_view.retrieval_bar.send_user_memory_references()
    assert window.manuscript_view.retrieval_bar.memory_check.isVisibleTo(window.manuscript_view.retrieval_bar)
    window.close()


def test_manuscript_view_prompt_references_stale_and_never_persisted_in_workfile(qapp, tmp_path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/documents/translations":
            body = json.loads(request.content)
            assert body["retrieval_mode"] == "lexical" and body["include_prompt_references"]
            return ds.answer(request, "Jinhsi is the Magistrate of Jinzhou.", prompt_references=_prompt_refs_json())
        raise AssertionError(request.url.path)

    client = _client(handler, caps=ALL_CAPS)
    view = ManuscriptView(client)
    view.set_capabilities(ALL_CAPS)
    view.retrieval_bar.set_retrieval_mode("lexical")
    view.retrieval_bar.set_include_prompt_references(True)
    path = _open_workfile(view, tmp_path, "今汐是今州令尹。")

    async def run() -> None:
        view.translate_button.click()
        await _wait_translated(view)
        await client.aclose()

    asyncio.run(run())
    assert view.inspector.isHidden()
    assert view._document_prompt_ref is not None
    # Hidden reference panel skips background rendering until opened.
    assert view.prompt_references_panel.record is None
    view.inspector.setCurrentWidget(view.memory_scroll)
    view.set_inspector_visible(True)
    view.retrieval_bar.include_check.click()
    assert view.inspector.currentWidget() is view.memory_scroll
    view.retrieval_bar.include_check.click()
    assert view.prompt_references_panel.isVisibleTo(view)
    assert view.prompt_references_panel.record is not None and not view.prompt_references_panel.is_stale
    assert view.save_document()
    saved_doc = json.loads(path.read_text(encoding="utf-8"))
    assert "prompt_references" not in saved_doc and "knowledge" not in saved_doc

    view.target_edit.selectAll()
    view.target_edit.insertPlainText("Jinhsi is the Magistrate of Jinzhou (edited).")
    assert view.prompt_references_panel.is_stale
    view.undo_button.click()
    assert view.prompt_references_panel.record and not view.prompt_references_panel.is_stale
    view.source_edit.selectAll()
    view.source_edit.insertPlainText("另一个人物。")
    assert view.prompt_references_panel.is_stale and not view.prompt_references_panel.stale_banner.isHidden()
    view.close()


def test_hidden_prompt_references_skip_stale_and_set_record_until_visible(qapp, tmp_path, monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/documents/translations":
            return ds.answer(request, "Jinhsi is the Magistrate of Jinzhou.", prompt_references=_prompt_refs_json())
        raise AssertionError(request.url.path)

    client = _client(handler, caps=ALL_CAPS)
    view = ManuscriptView(client)
    view.set_capabilities(ALL_CAPS)
    view.retrieval_bar.set_include_prompt_references(True)
    _open_workfile(view, tmp_path, "今汐是今州令尹。")

    async def run() -> None:
        view.translate_button.click()
        await _wait_translated(view)
        await client.aclose()

    set_record_calls: list[bool] = []
    orig_set_record = view.prompt_references_panel.set_record

    def tracked_set_record(record, *, stale: bool = False):
        set_record_calls.append(stale)
        return orig_set_record(record, stale=stale)

    monkeypatch.setattr(view.prompt_references_panel, "set_record", tracked_set_record)
    stale_calls: list[int] = []
    orig_is_stale = knowledge.PromptReferenceRecord.is_stale

    def tracked_is_stale(self, **kwargs):
        stale_calls.append(1)
        return orig_is_stale(self, **kwargs)

    monkeypatch.setattr(knowledge.PromptReferenceRecord, "is_stale", tracked_is_stale)

    try:
        asyncio.run(run())
        assert view.inspector.isHidden()
        assert set_record_calls == [] and stale_calls == []
        view.target_edit.insertPlainText("!")
        view._follow_references()
        assert set_record_calls == [] and stale_calls == []

        view._open_inspector(view.reference_scroll)
        assert len(stale_calls) == 1
        assert set_record_calls == [True]
        assert view.prompt_references_panel.record is not None and view.prompt_references_panel.is_stale

        # Switching away and back without editing or moving caret skips redundant refreshes.
        view._open_inspector(view.memory_scroll)
        view._open_inspector(view.reference_scroll)
        assert len(stale_calls) == 1
        assert set_record_calls == [True]
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


def test_one_remaining_unit_has_its_own_evidence_and_never_claims_the_whole_draft(qapp, tmp_path, monkeypatch) -> None:
    phrase = "今汐是今州令尹。"
    source = phrase + "\n\n" + phrase
    target = "Jinhsi is the Magistrate of Jinzhou."
    client = _client(lambda req: ds.answer(req, target, prompt_references=_prompt_refs_json()), caps=ALL_CAPS)
    view = ManuscriptView(client)
    view.set_capabilities(ALL_CAPS)
    view.retrieval_bar.set_include_prompt_references(True)
    doc = Document.seed(source, target, [dict(start=0, end=len(phrase), left=0, right=len(target))])
    _open_workfile(view, tmp_path, source, target, "en", doc=doc)
    view.resize(1280, 760)
    view._open_inspector(view.reference_scroll)
    view.show()
    monkeypatch.setattr(view._controller.edits, "memory_units", lambda: pytest.fail("reading evidence loaded the memory table"))

    async def translate() -> None:
        view.translate_button.click()
        await _wait_translated(view)
        await client.aclose()

    def read(at: int):
        view.segments_page.segment_list.setCurrentRow(-1)
        view.source_edit.setFocus()
        view.source_edit.set_raw_cursor_offset(at)
        QTest.qWait(350)
        return view.prompt_references_panel.record

    try:
        asyncio.run(translate())
        assert view.target_edit.raw_text() == target + "\n\n" + target
        assert read(0) is None
        assert read(len(phrase) + 2).segment_index == 1 and not view.prompt_references_panel.is_stale
        view.source_edit.selectAll()
        view.source_edit.insertPlainText("换了一篇稿件。")
        assert read(0) is None
        view.undo_button.click()
        assert read(0) is None and read(len(phrase) + 2).segment_index == 1
        view.prompt_references_panel.clear_button.click()
        assert read(len(phrase) + 2) is None
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


@pytest.mark.parametrize("clear", [True, False])
def test_a_late_delivery_never_resets_references_after_an_edit_or_clear(qapp, tmp_path, clear: bool) -> None:
    head = dict(start=0, end=5, core_start=0, core_end=3)
    tail = dict(start=5, end=8, core_start=5, core_end=8)

    class Events(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield ds.begin(2) + ds.frame("unit", **head)
            yield ds.frame("segment", **head, text="Jinhsi.", kind="llm", dictionary_miss=False,
                           prompt_references=_prompt_refs_json())
            view.source_edit.setFocus()
            view.source_edit.set_raw_cursor_offset(0)
            QTest.qWait(350)
            assert view.prompt_references_panel.record.segment_index == 0
            if clear:
                view.prompt_references_panel.clear_button.click()
            else:
                view.target_edit.set_raw_cursor_offset(2)
                view.target_edit.insertPlainText("!")
            yield ds.frame("unit", **tail)
            yield ds.frame("segment", **tail, text="Jiyan.", kind="llm", dictionary_miss=False,
                           prompt_references=_prompt_refs_json())
            yield ds.complete(2)

    client = _client(lambda _: httpx.Response(200, stream=Events()), caps=ALL_CAPS)
    view = ManuscriptView(client)
    view.set_capabilities(ALL_CAPS)
    view.retrieval_bar.set_include_prompt_references(True)
    _open_workfile(view, tmp_path, "今汐。\n\n忌炎。")
    view.resize(1280, 760)
    view._open_inspector(view.reference_scroll)
    view.show()

    async def run() -> None:
        view.translate_button.click()
        await _wait_translated(view)
        await client.aclose()

    try:
        asyncio.run(run())
        assert view.target_edit.raw_text() == ("Jinhsi." if clear else "Ji!nhsi.") + "\n\nJiyan."
        view.source_edit.setFocus()
        view.source_edit.set_raw_cursor_offset(0)
        QTest.qWait(350)
        if clear:
            assert view.prompt_references_panel.record is None
        else:
            assert view.prompt_references_panel.record.segment_index == 0 and view.prompt_references_panel.is_stale
        view.source_edit.set_raw_cursor_offset(5)
        QTest.qWait(350)
        assert view.prompt_references_panel.record.segment_index == 1 and not view.prompt_references_panel.is_stale
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


def test_manuscript_batch_translation_segment_prompt_refs_not_falsely_stale(qapp, tmp_path) -> None:
    translations = {
        "今汐是今州令尹。": "Jinhsi is the Magistrate of Jinzhou.",
        "夜归军驻守边庭。": "The Midnight Rangers hold the frontier.",
    }
    client = _client(lambda req: ds.answer(req, translations.__getitem__, prompt_references=_prompt_refs_json()), caps=ALL_CAPS)
    view = ManuscriptView(client)
    view.set_capabilities(ALL_CAPS)
    view.retrieval_bar.set_include_prompt_references(True)
    source = "今汐是今州令尹。\n\n角守护今州。\n\n夜归军驻守边庭。"
    target = "Jué guards Jinzhou."
    s1_start = source.index("角守护今州。")
    _open_workfile(
        view, tmp_path, source, target, "en",
        alignments=[{
            "source": {"start": s1_start, "end": s1_start + len("角守护今州。"), "text": "角守护今州。"},
            "target": {"start": 0, "end": len(target), "text": target},
        }],
    )
    view.resize(1280, 760)
    view._open_inspector(view.reference_scroll)
    view.show()

    async def run() -> None:
        view.translate_button.click()
        await _wait_translated(view)
        await client.aclose()

    asyncio.run(run())

    def inspect(offset: int):
        view.segments_page.segment_list.setCurrentRow(-1)
        view.source_edit.setFocus()
        view.source_edit.set_raw_cursor_offset(offset)
        QTest.qWait(350)
        return view.prompt_references_panel.record

    def revise(word: str, replacement: str) -> None:
        start = view.target_edit.raw_text().index(word)
        assert view.target_edit.select_raw_span({"start": start, "end": start + len(word), "text": word})
        view.target_edit.insertPlainText(replacement)

    assert inspect(0).segment_index == 0 and not view.prompt_references_panel.is_stale
    assert inspect(s1_start) is None
    seg2_start = source.index("夜归军驻守边庭。")
    assert inspect(seg2_start).segment_index == 2
    revise("hold", "defend")
    assert inspect(0).segment_index == 0 and not view.prompt_references_panel.is_stale
    assert inspect(seg2_start).segment_index == 2 and view.prompt_references_panel.is_stale
    revise("of Jinzhou.", "of Jinzhou City.")
    assert inspect(0).segment_index == 0 and view.prompt_references_panel.is_stale
    view.close()


@pytest.mark.parametrize(("source", "target"), [
    ("안녕하세요", "zh"),
    ("Hello 안녕하세요", "zh"),
    ("今汐", "en"),
    ("𠀀", "en"),
])
def test_auto_direction_counts_han_but_not_hangul(qapp, source: str, target: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["to"] == target
        return ds.answer(request, "你好" if target == "zh" else "Answer")

    async def run() -> None:
        client = _client(handler, caps=ALL_CAPS)
        view = ManuscriptView(client)
        view.source_edit.insertPlainText(source)
        view.translate_button.click()
        await _wait_translated(view)
        assert view.direction_combo.currentData() == target
        await client.aclose()
        view.close()

    asyncio.run(run())


def test_short_translation_copy_retry_edit_and_interrupted_draft(qapp) -> None:
    requests: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["to"] == "zh"
        requests.append(request.headers.get("prefer"))
        if len(requests) == 1:
            return ds.answer(request, "漂泊者", kind="exact", request_id="first")
        if len(requests) == 2:
            return httpx.Response(503, json={"error": {"code": "llm_unavailable", "detail": "auth_failed"}, "request_id": "failed"})
        return ds.answer(request, "旅行者", kind="llm", dictionary_miss=True, request_id="third")

    async def run() -> None:
        client = _client(handler, caps=ALL_CAPS)
        view = ManuscriptView(client)
        view.source_edit.insertPlainText("Rover")
        assert view.direction_combo.currentData() == "auto" and not view.copy_result_button.isEnabled()

        async def translate() -> None:
            view.translate_button.click()
            await _wait_translated(view)
            assert view.inspector.isHidden()

        await translate()
        assert view.kind_badge.current_kind == "exact" and view.kind_badge.label_text == strings.KIND_LABEL_EXACT
        assert not view.copy_request_button.isVisibleTo(view)
        view.set_inspector_visible(True)
        view.details_button.click()
        assert view.copy_request_button.isVisibleTo(view)
        view.copy_request_button.click()
        assert qapp.clipboard().text() == "first"
        view.set_inspector_visible(False)
        view.copy_result_button.click()
        assert qapp.clipboard().text() == "漂泊者" and view.translate_button.text() == strings.TRANSLATE_AGAIN

        await translate()
        assert view.target_edit.raw_text() == "漂泊者"
        assert view.llm_hint_banner.request_id == "failed"
        assert view.llm_hint_banner.message_text == strings.ERROR_MSG_LLM_DETAIL_AUTH_FAILED

        await translate()
        assert view.target_edit.raw_text() == "旅行者" and view.kind_badge.label_text == strings.MODEL_MISS_BADGE
        assert not view.llm_hint_banner.is_showing()
        assert requests[0] is None and requests[1] == requests[2] and requests[1].startswith("retranslate=")
        view.target_edit.insertPlainText("改")
        assert view.copy_request_button.isHidden() and view.kind_badge.isHidden()
        assert view.translate_button.text() != strings.TRANSLATE_AGAIN
        await client.aclose()
        view.close()

    asyncio.run(run())

    # Interrupted short translation discards unchecked draft without touching target.
    def fail_handler(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["include_drafts"] is True
        return httpx.Response(200, text=ds.begin(1).decode() + ds.frame("unit", start=0, end=2, core_start=0, core_end=2).decode() + (
            'event: draft\ndata: {"index":0,"start":0,"end":2,"text":"draft"}\n\n'
            'event: error\ndata: {"code":"internal","request_id":"failed"}\n\n'
        ))

    fail_client = _client(fail_handler, caps=frozenset({"document-translation-v1"}))
    fail_view = ManuscriptView(fail_client)
    fail_view.source_edit.insertPlainText("今汐")

    async def run_fail() -> None:
        fail_view.translate_button.click()
        await _wait_translated(fail_view)
        await fail_client.aclose()

    asyncio.run(run_fail())
    assert fail_view.preview.isHidden() and not fail_view.target_edit.raw_text()
    assert not fail_view.copy_result_button.isEnabled() and fail_view.source_edit.raw_text() == "今汐"
    assert fail_view.llm_hint_banner.request_id == "failed"
    assert fail_view.translate_button.text() == strings.MANUSCRIPT_TRANSLATE_RETRY
    fail_view.close()


def test_delivery_keeps_the_checked_snapshot_and_points_to_the_risk(qapp, monkeypatch) -> None:
    left = "🌙今汐从今州城出发。" * 120
    right = "走下山坡，经过桥梁。" * 110
    source = left + "\n\n  " + right
    tail = "A lighthouse keeper waited for the ferry at the old pier."
    first, second = "At dawn.\n" + tail, "🪴 A path.\n" + tail + "\nAnd the next step."
    cut = source.index(right)
    a = dict(start=0, end=cut, core_start=0, core_end=len(left))
    b = dict(start=cut, end=len(source), core_start=cut, core_end=len(source))

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"".join([
            ds.begin(2),
            ds.frame("unit", **a),
            ds.frame("segment", **a, text=first, kind="llm", dictionary_miss=False, prompt_references=_prompt_refs_json()),
            ds.frame("unit", **b),
            ds.frame("segment", **b, text=second, kind="llm", dictionary_miss=False),
            ds.complete(2),
        ]))

    async def run() -> None:
        window = MainWindow(ClientConfig(mode="remote"))
        work = window.manuscript_view
        monkeypatch.setattr(work, "confirm_discard", lambda: True)
        client = _client(handler, caps=ALL_CAPS)
        work.set_api_client(client)
        work.source_edit.insertPlainText(source)
        try:
            work.translate_button.click()
            await _wait_translated(work)
            assert "第 2 段" in work.delivery_banner.message_text
            expected_target = first + "\n\n  " + second
            assert work.document_dirty and work.target_edit.raw_text() == expected_target
            next(btn for btn in work.delivery_banner.findChildren(QPushButton) if btn.text() == "对照这段").click()
            assert work.target_edit.selected_raw_text() == tail and work.source_edit.selected_raw_text() == right
            doc = work._controller.edits.ownership
            saved = decode(encode(doc), source, doc.target)
            assert plan(saved).done == plan(doc).done and plan(saved).done[0]["refs"][0]["target"] == "Jinhsi"
            assert saved.delivery_check == doc.delivery_check
            work.undo_button.click()
            assert work.target_edit.raw_text() == "" and work.source_edit.raw_text() == source
            work.redo_button.click()
            assert work.target_edit.raw_text() == expected_target
        finally:
            await client.aclose()
            window.close()

    asyncio.run(run())


def test_stream_preview_cannot_replace_manual_edit(qapp, tmp_path) -> None:
    memory = TranslationMemory(tmp_path / "tm.sqlite3")

    def assert_preview(text: str) -> None:
        assert view.preview.toPlainText() == text
        assert view.target_edit.raw_text() == "" and not view.undo_button.isEnabled() and len(memory) == 0

    class Events(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield ds.begin(1) + ds.frame("unit", start=0, end=2, core_start=0, core_end=2)
            for draft_text in ("draft", "draft extended", "new"):
                yield f'event: draft\ndata: {{"index":0,"start":0,"end":2,"text":"{draft_text}"}}\n\n'.encode()
                assert_preview(draft_text)
            view.target_edit.insertPlainText("manual")
            yield ds.frame("segment", start=0, end=2, core_start=0, core_end=2,
                           kind="llm", dictionary_miss=False, text="checked")
            yield ds.complete(1)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/documents/translations" and json.loads(request.content)["include_drafts"] is True
        return httpx.Response(200, stream=Events())

    client = _client(handler, caps=frozenset({"document-translation-v1"}))
    view = ManuscriptView(client, translation_memory=memory)
    _open_workfile(view, tmp_path, "今汐")

    async def run() -> None:
        view.translate_button.click()
        await _wait_translated(view)
        await client.aclose()

    asyncio.run(run())
    assert view.preview.isHidden() and view.target_edit.raw_text() == "manual"
    view.close()


def test_inspect_second_delivery_and_edit_without_waiting_for_lookup(qapp, tmp_path) -> None:
    phrase, translation = "今汐来了。", "😀 Jinhsi."
    source = phrase + "\n\n" + phrase

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/documents/translations":
            return ds.answer(request, translation, prompt_references=_prompt_refs_json())
        assert request.url.path == "/v1/knowledge/inspect"
        return httpx.Response(503, json={})

    client = _client(handler, caps=ALL_CAPS | {CAPABILITY_INSPECT})
    view = ManuscriptView(client)
    view.set_capabilities(ALL_CAPS | {CAPABILITY_INSPECT})
    view.retrieval_bar.set_include_prompt_references(True)
    doc = Document.seed(source, translation, [dict(start=0, end=len(phrase), left=0, right=len(translation))])
    _open_workfile(view, tmp_path, source, translation, "en", doc=doc)

    def inspect(start: int):
        assert view.target_edit.select_raw_span({"start": start, "end": start + 6, "text": "Jinhsi"})
        view.inspect_button.click()
        return view.context_dialog, view.context_dialog.findChild(QPlainTextEdit)

    async def run() -> None:
        view.translate_button.click()
        await _wait_translated(view)
        dialog, report = inspect(2)
        await dialog.lookup_task
        assert "给模型" not in report.toPlainText()
        dialog.reject()

        second = len(translation) + 4
        dialog, report = inspect(second)
        assert "今汐 · Jinhsi" in report.toPlainText() and "今州" not in report.toPlainText()
        next(b for b in dialog.findChildren(QPushButton) if b.text() == "改这处译文").click()
        bar = view.find_bar
        assert bar.current_match().start == second
        bar.find_replace_edit.setText("her double")
        bar.find_replace_one_button.click()
        assert view.target_edit.raw_text() == translation + "\n\n😀 her double." and view.source_edit.raw_text() == source
        view.undo_button.click()
        assert view.target_edit.raw_text() == translation + "\n\n" + translation

        dialog, report = inspect(second)
        await dialog.lookup_task
        assert "今汐 · Jinhsi" in report.toPlainText() and "查证暂不可用" in report.toPlainText()
        view.target_edit.set_raw_cursor_offset(0)
        next(b for b in dialog.findChildren(QPushButton) if b.text() == "改这处译文").click()
        assert "选区已变化" in report.toPlainText() and view.target_edit.raw_text() == translation + "\n\n" + translation
        dialog.reject()
        await client.aclose()

    try:
        asyncio.run(run())
    finally:
        view.cancel_background_work(clear_recovery_draft=True)
        view.close()


def test_selection_inspection_personal_skill_owners_and_target_reverse_lookup(qapp, tmp_path) -> None:
    store = TermbaseStore(tmp_path / "terms.json")
    store.add(source="今汐", target="Personal spelling", direction="en", kind="preferred_term")

    # 1) Personal translation stays local alongside retrieval candidate
    def h1(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/knowledge/inspect"
        assert json.loads(request.content) == {"surface": "今汐", "context_excerpt": "今汐", "direction": "en"}
        return httpx.Response(200, json={
            "surface": "今汐", "provenance": "retrieval_candidate",
            "knowledge_status": "corpus_free", "examples_available": False,
            "dossiers": [{"zh": "今汐", "en": "Jinhsi"}],
            "senses": [{"surface": "今汐", "en_norm": "jinhsi", "field_role": r} for r in ("speaker_name", "resonator")],
            "phrases": [{"phrase_zh": "今汐令尹", "phrase_en": "Magistrate Jinhsi"}],
        })

    c1 = _client(h1, caps=frozenset({CAPABILITY_INSPECT}))
    v1 = ManuscriptView(c1, termbase_store=store)
    _open_workfile(v1, tmp_path, "今汐")
    v1.source_edit.selectAll()

    async def run1() -> None:
        v1.inspect_button.click()
        await v1.context_dialog.lookup_task
        text = v1.context_dialog.findChild(QPlainTextEdit).toPlainText()
        assert "用户确认 · Personal spelling" in text and text.count("jinhsi") == 1 and "Magistrate Jinhsi" in text
        choices = v1.context_dialog.findChild(QComboBox)
        assert [choices.itemText(i) for i in range(choices.count())] == ["Personal spelling", "Jinhsi"]
        assert "检索候选" in text and "官方对照" not in text and "暂无官方双语例句" in text
        v1.context_dialog.reject()
        await c1.aclose()

    asyncio.run(run1())
    v1.close()

    # 2) Skill owners come from the same bilingual card & adopt replaces target selection
    surface, original = "Resonance Circuit", "前文的环导，后文的环导。"

    def h2(request: httpx.Request) -> httpx.Response:
        assert json.loads(request.content)["surface"] == surface
        return httpx.Response(200, json={
            "official": {"zh": "共鸣环导", "en": surface, "category": "skill"},
            "provenance": "official_confirmed",
            "dossiers": [
                {"entity_type": "combat_skill", "zh": zh, "en": surface,
                 "relations": [{"relation_type": "skill_of", "label_zh": owner, "label_en": en}]}
                for zh, owner, en in (("同名技能", "其他对象", "Other"), ("共鸣环导", "先锋者", "Waybreaker"))
            ],
            "relations": [{"relation_type": "skill_of", "related_zh": "先锋者", "related_en": "Waybreaker"}],
        })

    c2 = _client(h2, caps=frozenset({CAPABILITY_INSPECT}))
    v2 = ManuscriptView(c2)
    _open_workfile(v2, tmp_path, surface, original, "zh")
    v2.show()
    assert v2.target_edit.select_raw_span({"start": 9, "end": 11, "text": "环导"})
    v2.source_edit.setFocus()
    v2.source_edit.selectAll()
    qapp.processEvents()

    async def run2() -> None:
        v2.inspect_button.click()
        await v2.context_dialog.lookup_task
        text = v2.context_dialog.findChild(QPlainTextEdit).toPlainText()
        assert "技能归属  先锋者 · Waybreaker" in text and text.count("先锋者") == 1
        assert "其他对象" not in text and "—" not in text
        choices = v2.context_dialog.findChild(QComboBox)
        adopt = next(b for b in v2.context_dialog.findChildren(QPushButton) if b.text() == "替换译文选区")
        assert not choices.currentText() and not adopt.isEnabled()
        choices.setCurrentText("同名技能")
        assert adopt.isEnabled()
        adopt.click()
        assert v2.target_edit.raw_text() == "前文的环导，后文的同名技能。" and v2.source_edit.raw_text() == surface
        v2.undo_button.click()
        assert v2.target_edit.raw_text() == original
        await c2.aclose()

    asyncio.run(run2())
    v2.close()

    # 3) Target inspection reverses lookup direction but preserves glossary direction
    store2 = TermbaseStore(tmp_path / "terms2.json")
    store2.add(source="今汐", target="Jinhsi", direction="en", kind="preferred_term")

    def h3(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/knowledge/inspect" and json.loads(request.content)["direction"] == "zh"
        return httpx.Response(200, json={
            "official": {"zh": "今汐", "en": "Jinhsi"}, "provenance": "official_confirmed",
            "knowledge_status": "unavailable", "examples_available": False,
        })

    c3 = _client(h3, caps=frozenset({CAPABILITY_INSPECT}))
    v3 = ManuscriptView(c3, termbase_store=store2)
    _open_workfile(v3, tmp_path, "今汐", "Jinhsi", "en")
    v3.target_edit.setFocus()
    v3.target_edit.selectAll()
    saved: list[dict] = []
    v3.show_termbase_dialog = lambda **fields: saved.append(fields)

    async def run3() -> None:
        v3.inspect_button.click()
        await v3.context_dialog.lookup_task
        text = v3.context_dialog.findChild(QPlainTextEdit).toPlainText()
        assert "用户确认 · 今汐" in text and "官方对照" in text
        assert "知识库暂不可用" in text and "暂无官方双语例句" not in text
        assert v3.context_dialog.findChild(QComboBox).count() == 1
        next(b for b in v3.context_dialog.findChildren(QPushButton) if b.text() == strings.TERMBASE_PROMOTE_BUTTON).click()
        assert saved == [{"source": "今汐", "target": "Jinhsi", "direction": "en"}]
        await c3.aclose()

    asyncio.run(run3())
    v3.close()
