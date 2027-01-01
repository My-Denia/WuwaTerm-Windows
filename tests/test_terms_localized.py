"""Four-language official term lookup (``localized-terms-v1``, Core ADR 0027)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QPoint, QRect, Qt  # noqa: E402
from PySide6.QtGui import QFont  # noqa: E402
from PySide6.QtWidgets import QApplication, QPushButton  # noqa: E402

from wuwaterm_client import manuscript, strings, termbase as tb, theme  # noqa: E402
from wuwaterm_client.api import ApiClient  # noqa: E402
from wuwaterm_client.config import ClientConfig  # noqa: E402
from wuwaterm_client.errors import ERROR_LOCALIZED_TERMS_UNAVAILABLE, ERROR_UNKNOWN, ClientError  # noqa: E402
from wuwaterm_client.localized_terms import (  # noqa: E402
    CAPABILITY_LOCALIZED_TERMS,
    CAPABILITY_LOCALIZED_TERMS_CANDIDATES,
    LOCALIZED_MATCH_KINDS,
    LOCALIZED_MATCH_MODES,
    LOCALIZED_QUERY_MAX_SCALARS,
    LOCALIZED_SOURCE_LANGS,
    LOCALIZED_TERM_LIMIT,
    LocalizedTermCandidateMatch,
    LocalizedTermCandidatesResult,
    LocalizedTermMatch,
    LocalizedTermsResult,
    filter_exact_localized_matches,
)
from wuwaterm_client.manuscript import empty_workfile  # noqa: E402
from wuwaterm_client.ui.main_window import PAGE_TERMS, PAGE_TRANSLATE, MainWindow  # noqa: E402
from wuwaterm_client.ui.manuscript_view import ManuscriptView  # noqa: E402
from wuwaterm_client.ui.termbase_dialog import TermbaseDialog  # noqa: E402
from wuwaterm_client.ui.terms_view import ManuscriptLookupContext, TermsView  # noqa: E402

BOTH_CAPS = frozenset({CAPABILITY_LOCALIZED_TERMS, CAPABILITY_LOCALIZED_TERMS_CANDIDATES})


def _match(*, zh: str = "今汐", en: str = "Jinhsi", ja: str | None = "今汐", ko: str | None = "금석",
           category: str = "resonator") -> dict:
    return {"zh": zh, "en": en, "ja": ja, "ko": ko, "category": category}


def _body(query: str, source_lang: str, matches: list[dict] | None = None, req_id: str = "req-terms") -> dict:
    return {"query": query, "source_lang": source_lang, "matches": [_match()] if matches is None else matches, "request_id": req_id}


def _candidate_match(*, zh: str = "音感仪", en: str = "Sensate", ja: str | None = "音感儀", ko: str | None = "음",
                     category: str = "weapon", match_kind: str = "prefix") -> dict:
    return {"zh": zh, "en": en, "ja": ja, "ko": ko, "category": category, "match_kind": match_kind}


def _candidate_body(query: str, source_lang: str, matches: list[dict] | None = None, req_id: str = "req-candidates") -> dict:
    return {
        "query": query, "source_lang": source_lang,
        "matches": [_candidate_match()] if matches is None else matches, "request_id": req_id,
    }


class _Service:
    def __init__(self, reply) -> None:
        self.requests: list[httpx.Request] = []
        self._reply = reply

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        res = self._reply(request)
        return await res if asyncio.iscoroutine(res) else res


def _view(reply, *, caps: frozenset[str] | None = None) -> tuple[TermsView, _Service, ApiClient]:
    service = _Service(reply)
    client = ApiClient("https://test", _test_transport=httpx.MockTransport(service), token_provider=lambda: "wtd1.device.secret")
    view = TermsView(client)
    if caps is not None:
        view.set_capabilities(caps)
    return view, service, client


def _select_mode(view: TermsView, lang: str | None) -> None:
    index = view.source_lang_selector.findData(lang)
    assert index >= 0, f"mode {lang!r} is not in the selector"
    view.source_lang_selector.setCurrentIndex(index)


async def _wait_idle(view: TermsView) -> None:
    for _ in range(200):
        await asyncio.sleep(0.002)
        if not view.progress.is_running() and view.search_button.isEnabled():
            return


def _run_search(view: TermsView, query: str | None = None) -> None:
    if query is not None:
        view.query_edit.setText(query)

    async def scenario() -> None:
        view.search_button.click()
        await _wait_idle(view)

    asyncio.run(scenario())


def _ok(request: httpx.Request) -> httpx.Response:
    query = request.url.params.get("q", "")
    if request.url.path == "/v1/terms/localized":
        lang = request.url.params.get("source_lang", "zh")
        if request.url.params.get("match") == "candidates":
            return httpx.Response(200, json=_candidate_body(query, lang))
        return httpx.Response(200, json=_body(query, lang))
    return httpx.Response(200, json={"query": query, "matches": [], "request_id": "req-smart"})


def _open_doc(view: ManuscriptView, tmp_path: Path, source: str, target: str, direction: str) -> None:
    path = tmp_path / f"doc-{abs(hash((source, target, direction))) % 100000}.wuwaterm"
    manuscript.save_workfile(path, {**empty_workfile(), "source": source, "target": target, "direction": direction})
    orig = view.confirm_discard
    view.confirm_discard = lambda: True
    try:
        assert view.open_path(path)
    finally:
        view.confirm_discard = orig


# -- wire contract & HTTP client -------------------------------------------


def test_the_wire_shape_is_the_pinned_core_schema(contract_source) -> None:
    document = json.loads((contract_source("core") / "docs" / "api" / "openapi.json").read_text(encoding="utf-8"))
    schemas = document["components"]["schemas"]
    for name, match_name, req_match in (
        ("LocalizedTermsResponseBody", "LocalizedTermMatchBody", {"zh", "en", "ja", "ko", "category"}),
        ("LocalizedTermCandidatesResponseBody", "LocalizedTermCandidateMatchBody", {"zh", "en", "ja", "ko", "category", "match_kind"}),
    ):
        resp = schemas[name]
        assert set(resp["required"]) == {"query", "source_lang", "matches", "request_id"}
        assert resp["additionalProperties"] is False
        assert resp["properties"]["source_lang"]["enum"] == list(LOCALIZED_SOURCE_LANGS)
        match = schemas[match_name]
        assert set(match["required"]) == req_match and match["additionalProperties"] is False
        assert match["properties"]["ja"]["anyOf"][1]["type"] == "null"
        assert match["properties"]["ko"]["anyOf"][1]["type"] == "null"
    assert schemas["LocalizedTermMatchBody"]["properties"]["zh"]["type"] == "string"
    assert schemas["LocalizedTermMatchBody"]["properties"]["en"]["type"] == "string"
    assert schemas["LocalizedTermCandidateMatchBody"]["properties"]["match_kind"]["enum"] == list(LOCALIZED_MATCH_KINDS)

    operation = document["paths"]["/v1/terms/localized"]["get"]
    params = {p["name"]: p for p in operation["parameters"]}
    assert set(params) == {"q", "source_lang", "limit", "match"}
    assert params["source_lang"]["required"] is True and params["source_lang"]["schema"]["enum"] == list(LOCALIZED_SOURCE_LANGS)
    assert (params["limit"]["schema"]["minimum"], params["limit"]["schema"]["maximum"]) == (1, LOCALIZED_TERM_LIMIT)
    assert params["q"]["schema"]["maxLength"] == LOCALIZED_QUERY_MAX_SCALARS
    assert params["match"]["required"] is False and params["match"]["schema"]["default"] == "exact"
    assert params["match"]["schema"]["enum"] == list(LOCALIZED_MATCH_MODES) and "503" in operation["responses"]
    ok_schema = operation["responses"]["200"]["content"]["application/json"]["schema"]["anyOf"]
    assert {"$ref": "#/components/schemas/LocalizedTermsResponseBody"} in ok_schema
    assert {"$ref": "#/components/schemas/LocalizedTermCandidatesResponseBody"} in ok_schema
    caps = schemas["CapabilitiesResponseBody"]["properties"]["capabilities"]["items"]["enum"]
    assert CAPABILITY_LOCALIZED_TERMS in caps and CAPABILITY_LOCALIZED_TERMS_CANDIDATES in caps
    assert (CAPABILITY_LOCALIZED_TERMS_CANDIDATES, LOCALIZED_MATCH_MODES, LOCALIZED_MATCH_KINDS) == (
        "localized-terms-candidates-v1", ("exact", "candidates"), ("exact", "prefix", "contains"),
    )


def test_closed_body_validation_and_exact_filter() -> None:
    body = _body("今汐", "zh")
    assert LocalizedTermsResult.from_json(body).matches[0].ja == "今汐"
    for bad in (
        dict(body, extra=1),
        _body("今汐", "zh", [dict(_match(), match_kind="exact")]),
        {k: v for k, v in body.items() if k != "request_id"},
        dict(body, source_lang="fr"),
        _body("今汐", "ja", [dict(_match(), ja=None)]),
        _body("今汐", "zh", [_match()] * (LOCALIZED_TERM_LIMIT + 1)),
    ):
        with pytest.raises(ValueError):
            LocalizedTermsResult.from_json(bad)
    with pytest.raises(ValueError):
        LocalizedTermsResult.from_json(body, expected_source_lang="ja")

    cbody = _candidate_body("音", "zh", [
        _candidate_match(match_kind="exact"),
        _candidate_match(match_kind="prefix"),
        _candidate_match(zh="回音之塔", en="Tower of Adversity", ko=None, match_kind="contains"),
    ])
    res = LocalizedTermCandidatesResult.from_json(cbody)
    assert [m.match_kind for m in res.matches] == ["exact", "prefix", "contains"]
    assert isinstance(res.matches[0], LocalizedTermMatch)
    for bad in (
        dict(cbody, extra=1),
        _candidate_body("音", "zh", [{k: v for k, v in _candidate_match().items() if k != "match_kind"}]),
        _candidate_body("音", "zh", [_candidate_match(match_kind="substring")]),
        _candidate_body("音", "zh", [dict(_candidate_match(), extra="x")]),
        _candidate_body("音", "ja", [_candidate_match(ja=None, match_kind="prefix")]),
        _candidate_body("音", "zh", [_candidate_match()] * (LOCALIZED_TERM_LIMIT + 1)),
    ):
        with pytest.raises(ValueError):
            LocalizedTermCandidatesResult.from_json(bad)
    with pytest.raises(ValueError):
        LocalizedTermCandidatesResult.from_json(cbody, expected_source_lang="ja")

    exact = LocalizedTermMatch("今汐", "Jinhsi", "今汐", "금석", "resonator")
    prefix = LocalizedTermCandidateMatch("今州", "Jinzhou", "今州", "금주", "location", "prefix")
    cand_exact = LocalizedTermCandidateMatch("今汐", "Jinhsi", "今汐", "금석", "resonator", "exact")
    contains = LocalizedTermCandidateMatch("古今天", "Ancient", None, None, "item", "contains")
    assert filter_exact_localized_matches((exact, prefix, cand_exact, contains)) == (exact, cand_exact)
    assert filter_exact_localized_matches((prefix, contains)) == () and filter_exact_localized_matches(()) == ()


def test_http_client_localized_exact_candidates_malformed_and_503() -> None:
    def exact_reply(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/v1/terms/localized" and req.url.params["source_lang"] == "ko"
        assert req.url.params["limit"] == str(LOCALIZED_TERM_LIMIT) and "match" not in req.url.params
        return httpx.Response(200, json=_body("금석", "ko"))

    c_exact = ApiClient("https://test", _test_transport=httpx.MockTransport(_Service(exact_reply)), token_provider=lambda: "tok")
    r_exact = asyncio.run(c_exact.lookup_localized_terms("금석", "ko"))
    assert (r_exact.source_lang, r_exact.matches[0].ko, r_exact.matches[0].ja) == ("ko", "금석", "今汐")
    for kwargs in (dict(limit=0), dict(source_lang="fr"), dict(match="fuzzy")):
        args = {"source_lang": "zh", **kwargs}
        with pytest.raises(ValueError):
            asyncio.run(c_exact.lookup_localized_terms("今汐", **args))

    def cand_reply(req: httpx.Request) -> httpx.Response:
        assert req.url.params["match"] == "candidates"
        return httpx.Response(200, json=_candidate_body("音", "zh", [
            _candidate_match(match_kind="prefix"),
            _candidate_match(zh="回音之塔", en="Tower of Adversity", ja=None, ko="역경의 탑", category="location", match_kind="contains"),
        ]))

    c_cand = ApiClient("https://test", _test_transport=httpx.MockTransport(_Service(cand_reply)), token_provider=lambda: "tok")
    r_cand = asyncio.run(c_cand.lookup_localized_terms("音", "zh", match="candidates"))
    assert isinstance(r_cand, LocalizedTermCandidatesResult) and [m.match_kind for m in r_cand.matches] == ["prefix", "contains"]

    c_bad = ApiClient("https://test", _test_transport=httpx.MockTransport(
        lambda _r: httpx.Response(200, json=_candidate_body("音", "zh", [{k: v for k, v in _candidate_match().items() if k != "match_kind"}]))
    ), token_provider=lambda: "tok")
    with pytest.raises(ClientError) as bad_err:
        asyncio.run(c_bad.lookup_localized_terms("音", "zh", match="candidates"))
    assert bad_err.value.code == ERROR_UNKNOWN

    c_503 = ApiClient("https://test", _test_transport=httpx.MockTransport(
        lambda _r: httpx.Response(503, json={"error": {"code": "localized_terms_unavailable", "message": "no data"}, "request_id": "req-503"})
    ), token_provider=lambda: "tok")
    with pytest.raises(ClientError) as err503:
        asyncio.run(c_503.lookup_localized_terms("今汐", "zh"))
    assert (err503.value.code, err503.value.status_code, err503.value.request_id) == (ERROR_LOCALIZED_TERMS_UNAVAILABLE, 503, "req-503")


# -- lookup area UI --------------------------------------------------------


def test_mode_switch_missing_surface_copy_capability_gate_503_and_endpoint_reset(qapp) -> None:
    view, service, _ = _view(_ok)
    _run_search(view, "今汐")
    assert service.requests[-1].url.path == "/v1/terms"
    _select_mode(view, "ja")
    _run_search(view, "今汐")
    assert service.requests[-1].url.path == "/v1/terms/localized" and service.requests[-1].url.params["source_lang"] == "ja"
    assert view.table.model().headerData(2, Qt.Orientation.Horizontal) == strings.TERMS_COLUMN_JA

    # Missing ko surface renders em dash and cannot be copied; ja copies on double click.
    v_miss, _, _ = _view(lambda _r: httpx.Response(200, json=_body("今汐", "zh", [_match(ja="今州", ko=None)])))
    _select_mode(v_miss, "zh")
    _run_search(v_miss, "今汐")
    v_miss.table.selectRow(0)
    assert v_miss.table.model().index(0, 3).data() == strings.TERMS_MISSING_SURFACE
    assert v_miss.copy_ko_button.isEnabled() is False
    assert v_miss.detail_ja.text() == "日文：今州" and v_miss.detail_ko_label.text() == "韩文："
    assert v_miss.detail_ko.text() == strings.TERMS_MISSING_SURFACE
    QApplication.clipboard().clear()
    v_miss.table.doubleClicked.emit(v_miss.table.model().index(0, 3))
    assert QApplication.clipboard().text() == ""
    v_miss.table.doubleClicked.emit(v_miss.table.model().index(0, 2))
    assert QApplication.clipboard().text() == "今州"
    QApplication.clipboard().clear()
    v_miss.copy_ja_button.click()
    assert QApplication.clipboard().text() == "今州"

    # Absent capability blocks without fallback, survives dictionary refresh, opens on capability arrival, drops on endpoint change.
    v_gate, svc_gate, _ = _view(_ok)
    _select_mode(v_gate, "ja")
    v_gate.set_capabilities(frozenset())
    _run_search(v_gate, "今汐")
    assert svc_gate.requests == [] and v_gate.empty_card.title_text == strings.TERMS_LOCALIZED_UNAVAILABLE_TITLE
    v_gate.refresh_for_dictionary_state()
    assert v_gate.empty_card.title_text == strings.TERMS_LOCALIZED_UNAVAILABLE_TITLE

    v_gate.reset_for_endpoint_change()
    assert v_gate.empty_card.title_text == strings.ENDPOINT_CHANGED_TITLE
    v_gate.set_capabilities(None)
    assert v_gate.empty_card.title_text == strings.ENDPOINT_CHANGED_TITLE

    v_gate.set_capabilities(frozenset({CAPABILITY_LOCALIZED_TERMS}))
    _select_mode(v_gate, "ja")
    _run_search(v_gate, "今汐")
    assert svc_gate.requests[-1].url.path == "/v1/terms/localized"
    assert v_gate.empty_card.title_text != strings.TERMS_LOCALIZED_UNAVAILABLE_TITLE

    # 503 is never rendered as no-match.
    v_503, _, _ = _view(lambda _r: httpx.Response(
        503, json={"error": {"code": "localized_terms_unavailable", "message": "no data"}, "request_id": "req-503"}
    ))
    _select_mode(v_503, "ko")
    _run_search(v_503, "금석")
    assert v_503.banner.is_showing() and v_503.empty_card.title_text == strings.TERMS_LOCALIZED_UNAVAILABLE_TITLE
    assert v_503.status_label.text() != strings.TERMS_LOCALIZED_EMPTY
    assert v_503.localized_summary_host.isHidden() and v_503.pending_items == () and v_503.review_later_button.isHidden()


def test_localized_zoom_and_detail_actions_layout(qapp, preserve_theme) -> None:
    theme.apply_theme(qapp, "light", zoom=100)
    view, _, _ = _view(_ok)
    _select_mode(view, "zh")
    view.resize(900, 640)
    view.show()
    try:
        _run_search(view, "今汐")
        initial = view.table.font().pointSizeF()
        theme.apply_theme(qapp, "light", zoom=150)
        qapp.processEvents()
        table_font = view.table.font()
        assert table_font.pointSizeF() > initial
        model = view.table.model()
        for col in range(4):
            cell_font = model.index(0, col).data(Qt.ItemDataRole.FontRole) or QFont()
            assert cell_font.resolve(table_font).pointSizeF() == table_font.pointSizeF()
        for label in (view.detail_ja, view.detail_ko_label, view.detail_ko):
            assert label.font().weight() == view.detail_zh.font().weight()

        copy_buttons = (view.copy_zh_button, view.copy_en_button, view.copy_ja_button, view.copy_ko_button)
        assert {b.parentWidget().objectName() for b in copy_buttons} == {"termCopyActions"}
        assert view.lookup_knowledge_button.parentWidget().objectName() == "termKnowledgeActions"
        rects = {b: QRect(b.mapTo(view, QPoint(0, 0)), b.size()) for b in copy_buttons + (view.lookup_knowledge_button,)}
        assert rects[view.copy_zh_button].top() == rects[view.copy_en_button].top()
        assert rects[view.copy_ja_button].top() == rects[view.copy_ko_button].top()
        assert rects[view.copy_ja_button].top() > rects[view.copy_zh_button].top()
        assert rects[view.lookup_knowledge_button].top() > rects[view.copy_ja_button].top()
        viewport = view.detail_scroll.viewport()
        for b in rects:
            assert b.isVisibleTo(view) and b.mapTo(viewport, QPoint(b.width(), 0)).x() <= viewport.width()
    finally:
        view.close()


# -- candidates, pending review & concurrency ------------------------------


def test_candidates_tiers_mixed_official_index_and_older_service_exact_path(qapp) -> None:
    def cand_reply(req: httpx.Request) -> httpx.Response:
        assert req.url.params["match"] == "candidates"
        return httpx.Response(200, json=_candidate_body("音", "zh", [
            _candidate_match(match_kind="prefix"),
            _candidate_match(zh="回音之塔", en="Tower of Adversity", ja=None, ko="역경의 탑", category="location", match_kind="contains"),
        ]))

    view, service, _ = _view(cand_reply, caps=BOTH_CAPS)
    _select_mode(view, "zh")
    official: list[object] = []
    view.official_matches_updated.connect(official.append)
    _run_search(view, "音")
    assert service.requests[-1].url.params["match"] == "candidates" and official == [()]
    model = view.table.model()
    assert model.columnCount() == 6 and model.headerData(5, Qt.Orientation.Horizontal) == strings.TERMS_COLUMN_MATCH_KIND
    assert (model.index(0, 5).data(), model.index(1, 5).data()) == (strings.TERMS_MATCH_KIND_PREFIX, strings.TERMS_MATCH_KIND_CONTAINS)
    cells = " ".join(str(model.index(r, c).data()) for r in range(model.rowCount()) for c in range(model.columnCount()))
    assert "prefix" not in cells and "contains" not in cells
    assert view.localized_summary_label.text() == strings.TERMS_LOCALIZED_SUMMARY_CANDIDATES_ONLY.format(query="音", n=2)
    assert not view.review_later_button.isHidden() and not view.add_personal_term_button.isHidden()

    QApplication.clipboard().clear()
    view.copy_summary_button.click()
    copied = QApplication.clipboard().text()
    assert "未精确命中「音」" in copied and strings.TERMS_MATCH_KIND_PREFIX in copied and "prefix" not in copied
    view.table.selectRow(0)
    view.copy_zh_button.click()
    assert QApplication.clipboard().text() == "音感仪"

    # Mixed reply feeds only exact rows to official collision index.
    v_mix, _, _ = _view(lambda _r: httpx.Response(200, json=_candidate_body("今", "zh", [
        _candidate_match(zh="今汐", en="Jinhsi", ja="今汐", ko="금석", category="resonator", match_kind="exact"),
        _candidate_match(zh="今州", en="Jinzhou", ja="今州", ko="금주", category="location", match_kind="prefix"),
        _candidate_match(zh="古今天", en="Ancient", ja=None, ko=None, category="item", match_kind="contains"),
    ])), caps=BOTH_CAPS)
    _select_mode(v_mix, "zh")
    off_mix: list[object] = []
    v_mix.official_matches_updated.connect(off_mix.append)
    _run_search(v_mix, "今")
    assert len(off_mix) == 1 and len(off_mix[0]) == 1 and off_mix[0][0].zh == "今汐"
    assert v_mix.localized_summary_label.text() == strings.TERMS_LOCALIZED_SUMMARY_EXACT_WITH_CANDIDATES.format(exact=1, extra=2)
    assert v_mix.review_later_button.isHidden() and v_mix.add_personal_term_button.isHidden()

    # Older service without candidates capability omits match param.
    v_old, svc_old, _ = _view(lambda r: httpx.Response(200, json=_body("今汐", "ja")), caps=frozenset({CAPABILITY_LOCALIZED_TERMS}))
    _select_mode(v_old, "ja")
    _run_search(v_old, "今汐")
    assert len(svc_old.requests) == 1 and "match" not in svc_old.requests[0].url.params
    assert (v_old.table.model().rowCount(), v_old.table.model().columnCount()) == (1, 5)
    assert v_old.localized_summary_label.text() == strings.TERMS_LOCALIZED_SUMMARY_EXACT.format(n=1)


def test_stale_reply_generation_and_loading_states_never_pollute_results(qapp) -> None:
    # 1) Language switch ignores a late reply that survives cancellation; fresh search renders cleanly.
    started, release, late_switch_done = asyncio.Event(), asyncio.Event(), asyncio.Event()
    view, _, client = _view(lambda _r: httpx.Response(200, json=_candidate_body("", "zh", [])), caps=BOTH_CAPS)

    async def late_switch_lookup(query, source_lang, limit=LOCALIZED_TERM_LIMIT, match="exact"):
        if query == "今汐":
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                late_switch_done.set()
                return LocalizedTermCandidatesResult(
                    query=query,
                    source_lang=source_lang,
                    matches=(LocalizedTermCandidateMatch("今汐", "Jinhsi", None, None, "resonator", "exact"),),
                    request_id="req-old",
                )
        return LocalizedTermCandidatesResult(query=query, source_lang=source_lang, matches=(), request_id="req-new")

    client.lookup_localized_terms = late_switch_lookup  # type: ignore[method-assign]

    async def scenario_switch() -> None:
        _select_mode(view, "ja")
        view.query_edit.setText("今汐")
        view.search_button.click()
        await asyncio.wait_for(started.wait(), timeout=5)
        assert view.localized_summary_host.isHidden() and view.pending_items == () and view.review_later_button.isHidden()
        _select_mode(view, "zh")
        await asyncio.wait_for(late_switch_done.wait(), timeout=5)
        await asyncio.sleep(0.01)
        await _wait_idle(view)
        assert view.table.model().rowCount() == 0 and view.localized_summary_host.isHidden()
        view.query_edit.setText("新词")
        view.search_button.click()
        await _wait_idle(view)
        assert view.localized_summary_label.text() == strings.TERMS_LOCALIZED_SUMMARY_EMPTY.format(query="新词")
        await client.aclose()

    asyncio.run(scenario_switch())

    # 2) Manuscript lookup supersedes in-flight request, clears stale rows, and drops late reply ignoring cancel.
    g1, g2, g3 = asyncio.Event(), asyncio.Event(), asyncio.Event()
    late_supersede_done = asyncio.Event()
    started_q: list[str] = []
    v2, _, c2 = _view(lambda _r: httpx.Response(200, json=_candidate_body("", "zh", [])), caps=BOTH_CAPS)

    async def controlled_lookup(query, source_lang, limit=LOCALIZED_TERM_LIMIT, match="exact"):
        started_q.append(query)
        if query == "旧词":
            try:
                await g1.wait()
            except asyncio.CancelledError:
                late_supersede_done.set()
                return LocalizedTermCandidatesResult(
                    query=query,
                    source_lang=source_lang,
                    matches=(LocalizedTermCandidateMatch("旧官方词", "Old Official", None, None, "core_term", "exact"),),
                    request_id="req-old",
                )
        if query == "新词":
            await g2.wait()
            return LocalizedTermCandidatesResult(
                query=query,
                source_lang=source_lang,
                matches=(LocalizedTermCandidateMatch("新官方词", "New Official", None, None, "core_term", "exact"),),
                request_id="req-new",
            )
        if query == "先前的词":
            return LocalizedTermCandidatesResult(
                query=query,
                source_lang=source_lang,
                matches=(LocalizedTermCandidateMatch("先前词", "Prior Term", None, None, "core_term", "exact"),),
                request_id="req-prior",
            )
        await g3.wait()
        return LocalizedTermCandidatesResult(query=query, source_lang=source_lang, matches=(), request_id="req-3")

    c2.lookup_localized_terms = controlled_lookup  # type: ignore[method-assign]

    async def scenario_supersede() -> None:
        _select_mode(v2, "zh")
        v2.query_edit.setText("先前的词")
        v2.search_button.click()
        await _wait_idle(v2)
        assert v2.table.model().rowCount() == 1

        ctx1 = ManuscriptLookupContext(1, None, 1, "稿件一", "en", "source", "旧词", "zh")
        v2.begin_manuscript_lookup(ctx1, auto_search=True)
        await asyncio.sleep(0.01)
        assert v2.table.model().rowCount() == 0 and not v2.adopt_pair_button.isEnabled()

        ctx2 = ManuscriptLookupContext(1, None, 1, "稿件一", "en", "source", "新词", "zh")
        v2.begin_manuscript_lookup(ctx2, auto_search=True)
        await asyncio.wait_for(late_supersede_done.wait(), timeout=5)
        await asyncio.sleep(0.01)
        assert v2.table.model().rowCount() == 0
        assert v2.detail_zh.text() != "旧官方词"
        assert v2.manuscript_context == ctx2

        g2.set()
        await _wait_idle(v2)
        assert v2.table.model().rowCount() == 1 and v2.detail_zh.text() == "新官方词"
        assert v2.adopt_pair_button.isEnabled() and v2.manuscript_context == ctx2

        ctx3 = ManuscriptLookupContext(1, None, 2, "稿件一", "en", "source", "待取消", "zh")
        v2.begin_manuscript_lookup(ctx3, auto_search=True)
        await asyncio.sleep(0.01)
        v2.cancel_background_work()
        await asyncio.sleep(0.01)
        assert v2.manuscript_context is None
        await c2.aclose()

    asyncio.run(scenario_supersede())


@pytest.mark.parametrize("candidates", [False, True])
def test_empty_lookup_actions_survive_capability_refresh(qapp, candidates: bool) -> None:
    caps = BOTH_CAPS if candidates else frozenset({CAPABILITY_LOCALIZED_TERMS})
    body = _candidate_body if candidates else _body
    view, _, _ = _view(lambda _r: httpx.Response(200, json=body("新词", "zh", [])), caps=caps)
    _select_mode(view, "zh")
    _run_search(view, "新词")
    assert view.table.model().rowCount() == 0

    view.set_capabilities(caps)
    requested: list[tuple[str, str]] = []
    view.personal_term_requested.connect(lambda text, direction: requested.append((text, direction)))
    assert not view.review_later_button.isHidden() and not view.add_personal_term_button.isHidden()
    view.review_later_button.click()
    view.add_personal_term_button.click()
    assert view.pending_items == (("zh", "新词"),) and requested == [("新词", "en")]


def test_pending_review_dedupe_requery_copy_remove_and_clears_old_state(qapp) -> None:
    def reply(req: httpx.Request) -> httpx.Response:
        q = req.url.params.get("q", "")
        lang = req.url.params.get("source_lang", "zh")
        if req.url.path == "/v1/terms":
            return httpx.Response(200, json={"query": q, "request_id": "req-smart",
                                             "matches": [{"zh": "旧词", "en": "Old Word", "category": "item", "score": 100.0, "reason": "exact"}]})
        return httpx.Response(200, json=_candidate_body(q, lang, [_candidate_match(zh="回音之塔", en="Tower of Adversity", ja="回音の塔", ko=None, category="location", match_kind="prefix")]))

    view, service, client = _view(reply, caps=BOTH_CAPS)

    async def scenario() -> None:
        # Start with a smart lookup result so requerying pending item must clear it.
        view.query_edit.setText("旧词")
        view.search_button.click()
        await _wait_idle(view)
        assert view.table.model().rowCount() == 1

        _select_mode(view, "zh")
        view.query_edit.setText("音")
        view.search_button.click()
        await _wait_idle(view)

        assert view.review_later_button.text() == strings.TERMS_PENDING_REVIEW_ADD
        view.review_later_button.click()
        assert view.pending_items == (("zh", "音"),)
        assert view.review_later_button.text() == strings.TERMS_PENDING_REVIEW_ADDED and not view.review_later_button.isEnabled()
        assert not view.pending_panel.isHidden() and view.pending_title_label.text() == strings.TERMS_PENDING_REVIEW_TITLE.format(n=1)
        assert view.pending_note_label.text() == strings.TERMS_PENDING_REVIEW_NOTE
        initial_row0 = view.pending_rows_layout.itemAt(0).widget()

        assert view.add_pending_item("zh", "音") is False and view.add_pending_item("ja", "鳴鐘") is True
        row0, row1 = view.pending_rows_layout.itemAt(0).widget(), view.pending_rows_layout.itemAt(1).widget()
        assert row0 is initial_row0
        assert strings.TERMS_ADD_PERSONAL_TERM in [b.text() for b in row0.findChildren(QPushButton)]
        assert strings.TERMS_ADD_PERSONAL_TERM not in [b.text() for b in row1.findChildren(QPushButton)]

        next(b for b in row0.findChildren(QPushButton) if b.text() == strings.TERMS_PENDING_REVIEW_RETRY).click()
        assert view.table.model().rowCount() == 0
        await _wait_idle(view)
        assert (service.requests[-1].url.params["q"], service.requests[-1].url.params["source_lang"], service.requests[-1].url.params["match"]) == ("音", "zh", "candidates")
        assert view.table.model().index(0, 0).data() == "回音之塔"

        QApplication.clipboard().clear()
        next(b for b in row0.findChildren(QPushButton) if b.text() == strings.TERMS_PENDING_REVIEW_COPY).click()
        assert QApplication.clipboard().text() == "音"

        next(b for b in row1.findChildren(QPushButton) if b.text() == strings.TERMS_PENDING_REVIEW_REMOVE).click()
        assert view.pending_items == (("zh", "音"),) and view.pending_rows_layout.itemAt(0).widget() is initial_row0
        next(b for b in initial_row0.findChildren(QPushButton) if b.text() == strings.TERMS_PENDING_REVIEW_REMOVE).click()
        assert view.pending_items == () and view.pending_panel.isHidden()
        await client.aclose()

    asyncio.run(scenario())


def test_zh_en_personal_term_boundary_ja_ko_isolation_and_prefill_guards(qapp, monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("APPDATA", str(tmp_path))
    window = MainWindow(config=ClientConfig())
    try:
        calls: list[dict[str, object]] = []
        monkeypatch.setattr(ManuscriptView, "show_termbase_dialog", lambda self, _checked=False, **kw: calls.append(kw))
        reply_map = {
            "zh": _candidate_body("音", "zh", [_candidate_match(zh="音感仪", en="Sensate", match_kind="prefix")], "r-zh"),
            "en": _candidate_body("Jinzhou", "en", [_candidate_match(zh="今州", en="Jinzhou", match_kind="contains")], "r-en"),
            "ja": _candidate_body("今汐", "ja", [_candidate_match(zh="今汐", en="Jinhsi", ja="今汐", match_kind="prefix")], "r-ja"),
            "ko": _candidate_body("음파", "ko", [_candidate_match(zh="音感仪", en="Rectifier", ja="増幅器", ko="음파 증폭기", match_kind="prefix")], "r-ko"),
        }
        client = ApiClient(
            "https://test", token_provider=lambda: "tok",
            _test_transport=httpx.MockTransport(lambda req: httpx.Response(
                200, json={**reply_map[req.url.params["source_lang"]], "query": req.url.params["q"]}
            )),
        )
        view = window.terms_view
        view.set_api_client(client)
        view.set_capabilities(BOTH_CAPS)

        for lang, q, expected_dir in (("zh", "音", "en"), ("en", "Jinzhou", "zh")):
            _select_mode(view, lang)
            _run_search(view, q)
            assert not view.add_personal_term_button.isHidden()
            view.add_personal_term_button.click()
            assert calls[-1] == {"source": q, "direction": expected_dir, "kind": "preferred_term"}

        _select_mode(view, "ja")
        _run_search(view, "今汐")
        assert view.add_personal_term_button.isHidden()
        view.add_pending_item("ja", "今汐")
        row = view.pending_rows_layout.itemAt(0).widget()
        assert strings.TERMS_ADD_PERSONAL_TERM not in [b.text() for b in row.findChildren(QPushButton)]

        # Manuscript selection -> Korean lookup -> explicit adoption passes ONLY official (en, zh), no ja/ko.
        _open_doc(window.manuscript_view, tmp_path, "Resonator waits in Jinzhou.", "共鸣者在今州等候。", "zh")
        cur = window.manuscript_view.source_edit.textCursor()
        cur.setPosition(0)
        cur.setPosition(9, cur.MoveMode.KeepAnchor)
        window.manuscript_view.source_edit.setTextCursor(cur)

        async def run_ko_adopt() -> None:
            assert window.manuscript_view.lookup_selection_in_terms(side="source", source_lang="ko") is True
            assert window.stack.currentIndex() == PAGE_TERMS and view.source_lang_selector.currentData() == "ko"
            assert not view.manuscript_context_bar.isHidden()
            await _wait_idle(view)
            assert not view.detail_candidate_note.isHidden() and view.add_personal_term_button.isHidden() and view.adopt_pair_button.isEnabled()
            view.adopt_pair_button.click()
            await client.aclose()

        asyncio.run(run_ko_adopt())
        assert window.stack.currentIndex() == PAGE_TRANSLATE
        assert calls[-1] == {"source": "Rectifier", "target": "音感仪", "direction": "zh", "kind": "preferred_term", "note": ""}
        assert all("음파" not in str(v) and "増幅器" not in str(v) for v in calls[-1].values())
    finally:
        window.manuscript_view.cancel_background_work(clear_recovery_draft=True)
        window.hide()
        window.deleteLater()

    # TermbaseDialog prefill guards: never overwrites draft/editing, never truncates, focuses over-long field.
    store = tb.TermbaseStore(tmp_path / "termbase.json", clock=lambda: "2026-12-15T00:00:00Z")
    dialog = TermbaseDialog(store)
    try:
        dialog.prefill(source="音", direction="en")
        dialog.prefill(source="新词", direction="zh")
        assert dialog.source_edit.text() == "音" and dialog.direction_combo.currentData() == "en"
        assert dialog.banner.is_showing() and strings.TERMBASE_PREFILL_KEPT_DRAFT in dialog.banner.message_text and len(store) == 0
    finally:
        dialog.close()

    store.add(source="今州", target="Jinzhou", direction="en", kind="preferred_term")
    editing = TermbaseDialog(store)
    try:
        editing.table.selectRow(0)
        editing.edit_button.click()
        assert editing.submit_button.text() == strings.TERMBASE_UPDATE
        editing.prefill(source="其他", direction="zh")
        assert (editing.source_edit.text(), editing.target_edit.text()) == ("今州", "Jinzhou")
        assert editing.submit_button.text() == strings.TERMBASE_UPDATE and strings.TERMBASE_PREFILL_KEPT_DRAFT in editing.banner.message_text
    finally:
        editing.close()

    for values, attr, field in (
        ({"source": "长" * (tb.SOURCE_SCALARS[1] + 1)}, "source_edit", strings.TERMBASE_FIELD_SOURCE),
        ({"source": "音", "target": "长" * (tb.TARGET_SCALARS[1] + 1)}, "target_edit", strings.TERMBASE_FIELD_TARGET),
        ({"source": "音", "target": "音感仪", "note": "长" * (tb.NOTE_SCALARS[1] + 1)}, "note_edit", strings.TERMBASE_FIELD_NOTE_SHORT),
    ):
        st = tb.TermbaseStore(tmp_path / f"tb-{attr}.json", clock=lambda: "2026-12-15T00:00:00Z")
        dlg = TermbaseDialog(st)
        dlg.show()
        dlg.activateWindow()
        qapp.processEvents()
        try:
            dlg.prefill(**values)
            qapp.processEvents()
            edit = getattr(dlg, attr)
            assert dlg.form_error.is_showing() and field in dlg.form_error.text()
            assert dlg.focusWidget() is edit and edit.selectedText() == edit.text() and len(st) == 0
            dlg.submit_button.click()
            assert len(st) == 0
        finally:
            dlg.close()


def test_manuscript_lookup_return_context_invalidation_and_proxy_filter(qapp, monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("APPDATA", str(tmp_path))
    window = MainWindow(config=ClientConfig())
    try:
        calls: list[dict[str, object]] = []
        monkeypatch.setattr(ManuscriptView, "show_termbase_dialog", lambda self, _checked=False, **kw: calls.append(kw))
        work, terms = window.manuscript_view, window.terms_view
        err_client = ApiClient("https://test", token_provider=lambda: "tok",
                               _test_transport=httpx.MockTransport(lambda _r: httpx.Response(500, json={})))
        terms.set_api_client(err_client)
        _open_doc(work, tmp_path, "主C：准备爆发。", "Carry: Ready.", "en")

        def launch_lookup(end: int = 2):
            window.show_page(PAGE_TRANSLATE)
            c = work.source_edit.textCursor()
            c.setPosition(0)
            c.setPosition(end, c.MoveMode.KeepAnchor)
            work.source_edit.setTextCursor(c)
            assert work.lookup_selection_in_terms(side="source", source_lang="zh") is True
            return terms.manuscript_context

        # 1) Explicit return invalidates context.
        async def run_invalidation() -> None:
            ctx = launch_lookup()
            terms.return_to_manuscript_button.click()
            assert window.stack.currentIndex() == PAGE_TRANSLATE and terms.manuscript_context is None
            terms.candidate_pair_selected.emit("今州", "Jinzhou", "exact", ctx)
            assert calls == []

            # 2) Lookup error invalidates context.
            err_ctx = launch_lookup()
            await _wait_idle(terms)
            assert terms.manuscript_context is None
            terms.candidate_pair_selected.emit("今州", "Jinzhou", "exact", err_ctx)
            assert calls == []

            # 3) Switching documents invalidates context.
            doc_ctx = launch_lookup()
            _open_doc(work, tmp_path, "另一份稿件。", "Another draft.", "en")
            assert terms.manuscript_context is None
            terms.candidate_pair_selected.emit("今州", "Jinzhou", "exact", doc_ctx)
            assert calls == [] and work.target_edit.raw_text() == "Another draft."

            # 4) Editing same document invalidates context.
            rev_ctx = launch_lookup(3)
            assert work.matches_lookup_context(rev_ctx) is True
            work.target_edit.selectAll()
            work.target_edit.insertPlainText("Another draft edited.")
            assert work.matches_lookup_context(rev_ctx) is False and terms.manuscript_context is None
            terms.candidate_pair_selected.emit("今州", "Jinzhou", "exact", rev_ctx)
            assert calls == []

            # 5) Direction switch invalidates context.
            dir_ctx = launch_lookup(3)
            assert dir_ctx is not None and dir_ctx.direction == "en"
            work.direction_combo.setCurrentIndex(work.direction_combo.findData("zh"))
            assert work.matches_lookup_context(dir_ctx) is False and terms.manuscript_context is None
            terms.candidate_pair_selected.emit("今州", "Jinzhou", "exact", dir_ctx)
            assert calls == []
            terms.cancel_background_work()
            await asyncio.sleep(0)
            await err_client.aclose()

        asyncio.run(run_invalidation())
    finally:
        window.manuscript_view.cancel_background_work(clear_recovery_draft=True)
        window.hide()
        window.deleteLater()

    # Category proxy filter keeps source model un-reset & routes double-click/copy/adopt; mode switch resets atomically.
    def proxy_reply(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/terms":
            return httpx.Response(200, json={"query": "今汐", "request_id": "r-s",
                                             "matches": [{"zh": "今汐", "en": "Jinhsi", "category": "resonator", "score": 100.0, "reason": "exact"}]})
        return httpx.Response(200, json=_candidate_body("今", "zh", [
            _candidate_match(zh="今汐", en="Jinhsi", ja="今汐", ko="금석", category="resonator", match_kind="exact"),
            _candidate_match(zh="今州", en="Jinzhou", ja="今州", ko="금주", category="location", match_kind="prefix"),
        ], "req-filter"))

    v_proxy, _, _ = _view(proxy_reply, caps=BOTH_CAPS)
    v_proxy.show()
    try:
        ctx = ManuscriptLookupContext(7, None, 3, "稿件", "en", "source", "今", "zh")
        v_proxy.begin_manuscript_lookup(ctx, auto_search=False)
        _run_search(v_proxy, "今")
        resets: list[int] = []
        v_proxy.table.model().sourceModel().modelReset.connect(lambda: resets.append(1))
        v_proxy.category_filter.setCurrentIndex(v_proxy.category_filter.findData("location"))
        assert resets == [] and v_proxy.table.model().rowCount() == 1 and v_proxy.table.model().index(0, 0).data() == "今州"
        assert (v_proxy.detail_zh.text(), v_proxy.detail_en.text()) == ("今州", "Jinzhou")
        QApplication.clipboard().clear()
        v_proxy.table.doubleClicked.emit(v_proxy.table.model().index(0, 3))
        assert QApplication.clipboard().text() == "금주"
        v_proxy.copy_ja_button.click()
        assert QApplication.clipboard().text() == "今州"
        adopted: list[tuple] = []
        v_proxy.candidate_pair_selected.connect(lambda zh, en, kind, c: adopted.append((zh, en, kind, c)))
        v_proxy.adopt_pair_button.click()
        assert adopted == [("今州", "Jinzhou", "prefix", ctx)] and v_proxy.manuscript_context is None

        # Switching smart <-> localized clears rows in the same model reset.
        observed: list[tuple[int, int]] = []
        v_proxy.table.model().sourceModel().modelReset.connect(
            lambda: observed.append((v_proxy.table.model().rowCount(), v_proxy.table.model().columnCount()))
        )
        _select_mode(v_proxy, None)
        qapp.processEvents()
        assert observed[-1] == (0, 5) and v_proxy.table.model().headerData(3, Qt.Orientation.Horizontal) == strings.TERMS_COLUMN_SCORE
        _run_search(v_proxy, "今汐")
        assert v_proxy.table.model().rowCount() == 1
        observed.clear()
        _select_mode(v_proxy, "ja")
        qapp.processEvents()
        assert observed == [(0, 6)] and v_proxy.table.model().headerData(2, Qt.Orientation.Horizontal) == strings.TERMS_COLUMN_JA
    finally:
        v_proxy.close()
