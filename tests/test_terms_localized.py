"""Four-language official term lookup (``localized-terms-v1``, Core ADR 0027).

Three layers, each answering for its own claim:

* the wire module's closed-body validation - exact key sets, the echoed
  language, and the rule that a match always carries the language that was
  queried;
* the HTTP client - one endpoint, explicit ``source_lang``, and a 503 that
  becomes its own error code instead of an empty match list;
* the lookup area - mode switching, missing surfaces rendered as an em dash,
  per-language copy, and the capability gate that refuses to fall back to the
  Chinese/English endpoint.

The contract test reads the pinned Core's OpenAPI document rather than a copy
of it, so a server-side shape change shows up here.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

pytest.importorskip("PySide6")

from PySide6.QtCore import QPoint, QRect, Qt  # noqa: E402
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QApplication, QPushButton  # noqa: E402

from wuwaterm_client import strings  # noqa: E402
from wuwaterm_client.api import ApiClient  # noqa: E402
from wuwaterm_client.errors import (  # noqa: E402
    ERROR_LOCALIZED_TERMS_UNAVAILABLE,
    ERROR_UNKNOWN,
    ClientError,
)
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
from wuwaterm_client.ui.terms_view import TermsView  # noqa: E402


@pytest.fixture(scope="session")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


def _match(*, ja: str | None = "今汐", ko: str | None = "금석") -> dict:
    return {
        "zh": "今汐",
        "en": "Jinhsi",
        "ja": ja,
        "ko": ko,
        "category": "resonator",
    }


def _body(query: str, source_lang: str, matches: list[dict] | None = None) -> dict:
    return {
        "query": query,
        "source_lang": source_lang,
        "matches": [_match()] if matches is None else matches,
        "request_id": "req-terms",
    }


def _candidate_match(
    *,
    zh: str = "音感仪",
    en: str = "Sensate",
    ja: str | None = "音感儀",
    ko: str | None = "음",
    category: str = "weapon",
    match_kind: str = "prefix",
) -> dict:
    return {
        "zh": zh,
        "en": en,
        "ja": ja,
        "ko": ko,
        "category": category,
        "match_kind": match_kind,
    }


def _candidate_body(
    query: str, source_lang: str, matches: list[dict] | None = None
) -> dict:
    return {
        "query": query,
        "source_lang": source_lang,
        "matches": [_candidate_match()] if matches is None else matches,
        "request_id": "req-candidates",
    }


class _Service:
    """Records what was asked and answers with a fixed reply factory."""

    def __init__(self, reply) -> None:
        self.requests: list[httpx.Request] = []
        self._reply = reply

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._reply(request)


def _view(reply) -> tuple[TermsView, _Service]:
    service = _Service(reply)
    client = ApiClient(
        "https://test",
        _test_transport=httpx.MockTransport(service),
        token_provider=lambda: "wtd1.device.secret",
    )
    return TermsView(client), service


def _select_mode(view: TermsView, lang: str | None) -> None:
    index = view.source_lang_selector.findData(lang)
    assert index >= 0, f"mode {lang!r} is not in the selector"
    view.source_lang_selector.setCurrentIndex(index)


def _run_search(view: TermsView) -> None:
    async def scenario() -> None:
        view._on_search_clicked()
        task = view._task
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(scenario())


def _ok(request: httpx.Request) -> httpx.Response:
    query = request.url.params.get("q", "")
    if request.url.path == "/v1/terms/localized":
        lang = request.url.params.get("source_lang", "zh")
        return httpx.Response(200, json=_body(query, lang))
    return httpx.Response(
        200, json={"query": query, "matches": [], "request_id": "req-smart"}
    )


# -- the wire contract -----------------------------------------------------


def test_the_wire_shape_is_the_pinned_core_schema(contract_source) -> None:
    document = json.loads(
        (contract_source("core") / "docs" / "api" / "openapi.json").read_text(
            encoding="utf-8"
        )
    )
    schemas = document["components"]["schemas"]
    response = schemas["LocalizedTermsResponseBody"]
    assert set(response["required"]) == {"query", "source_lang", "matches", "request_id"}
    assert response["additionalProperties"] is False
    assert response["properties"]["source_lang"]["enum"] == list(LOCALIZED_SOURCE_LANGS)
    match = schemas["LocalizedTermMatchBody"]
    assert set(match["required"]) == {"zh", "en", "ja", "ko", "category"}
    assert match["additionalProperties"] is False
    # ja/ko are nullable, zh/en are not: the table's em dash is only honest for
    # the two languages the source may not localize.
    assert match["properties"]["ja"]["anyOf"][1]["type"] == "null"
    assert match["properties"]["ko"]["anyOf"][1]["type"] == "null"
    assert match["properties"]["zh"]["type"] == "string"
    assert match["properties"]["en"]["type"] == "string"
    operation = document["paths"]["/v1/terms/localized"]["get"]
    parameters = {parameter["name"]: parameter for parameter in operation["parameters"]}
    assert set(parameters) == {"q", "source_lang", "limit", "match"}
    assert parameters["source_lang"]["required"] is True
    assert parameters["source_lang"]["schema"]["enum"] == list(LOCALIZED_SOURCE_LANGS)
    assert parameters["limit"]["schema"]["minimum"] == 1
    assert parameters["limit"]["schema"]["maximum"] == LOCALIZED_TERM_LIMIT
    assert parameters["q"]["schema"]["maxLength"] == LOCALIZED_QUERY_MAX_SCALARS
    assert parameters["match"]["required"] is False
    assert parameters["match"]["schema"]["default"] == "exact"
    assert parameters["match"]["schema"]["enum"] == list(LOCALIZED_MATCH_MODES)
    assert "503" in operation["responses"]
    ok_schema = operation["responses"]["200"]["content"]["application/json"]["schema"]
    assert {"$ref": "#/components/schemas/LocalizedTermsResponseBody"} in ok_schema["anyOf"]
    assert {"$ref": "#/components/schemas/LocalizedTermCandidatesResponseBody"} in ok_schema["anyOf"]
    candidate_response = schemas["LocalizedTermCandidatesResponseBody"]
    assert set(candidate_response["required"]) == {"query", "source_lang", "matches", "request_id"}
    assert candidate_response["additionalProperties"] is False
    assert candidate_response["properties"]["source_lang"]["enum"] == list(LOCALIZED_SOURCE_LANGS)
    candidate_match = schemas["LocalizedTermCandidateMatchBody"]
    assert set(candidate_match["required"]) == {
        "zh", "en", "ja", "ko", "category", "match_kind"
    }
    assert candidate_match["additionalProperties"] is False
    assert candidate_match["properties"]["match_kind"]["enum"] == list(LOCALIZED_MATCH_KINDS)
    assert candidate_match["properties"]["ja"]["anyOf"][1]["type"] == "null"
    assert candidate_match["properties"]["ko"]["anyOf"][1]["type"] == "null"
    capabilities = schemas["CapabilitiesResponseBody"]["properties"]["capabilities"]
    assert CAPABILITY_LOCALIZED_TERMS in capabilities["items"]["enum"]
    assert CAPABILITY_LOCALIZED_TERMS_CANDIDATES in capabilities["items"]["enum"]
    assert CAPABILITY_LOCALIZED_TERMS_CANDIDATES == "localized-terms-candidates-v1"
    assert LOCALIZED_MATCH_MODES == ("exact", "candidates")
    assert LOCALIZED_MATCH_KINDS == ("exact", "prefix", "contains")


def test_a_closed_body_is_required() -> None:
    body = _body("今汐", "zh")
    assert LocalizedTermsResult.from_json(body).matches[0].ja == "今汐"
    extra = dict(body, extra=1)
    with pytest.raises(ValueError):
        LocalizedTermsResult.from_json(extra)
    # The exact parser stays closed: even a match_kind field is an extra key.
    with pytest.raises(ValueError):
        LocalizedTermsResult.from_json(
            _body("今汐", "zh", [dict(_match(), match_kind="exact")])
        )
    missing = {key: value for key, value in body.items() if key != "request_id"}
    with pytest.raises(ValueError):
        LocalizedTermsResult.from_json(missing)
    unknown_lang = dict(body, source_lang="fr")
    with pytest.raises(ValueError):
        LocalizedTermsResult.from_json(unknown_lang)
    # A null for the language that was queried would render as "not localized"
    # on the one surface the query matched.
    null_ja = _body("今汐", "ja", [dict(_match(), ja=None)])
    with pytest.raises(ValueError):
        LocalizedTermsResult.from_json(null_ja)
    # The reply must answer the question this client asked.
    with pytest.raises(ValueError):
        LocalizedTermsResult.from_json(body, expected_source_lang="ja")
    too_many = _body("今汐", "zh", [_match()] * (LOCALIZED_TERM_LIMIT + 1))
    with pytest.raises(ValueError):
        LocalizedTermsResult.from_json(too_many)


def test_a_candidate_body_requires_match_kind_and_stays_closed() -> None:
    body = _candidate_body(
        "音",
        "zh",
        [
            _candidate_match(match_kind="exact"),
            _candidate_match(match_kind="prefix"),
            _candidate_match(zh="回音之塔", en="Tower of Adversity", ko=None, match_kind="contains"),
        ],
    )
    result = LocalizedTermCandidatesResult.from_json(body)
    assert [match.match_kind for match in result.matches] == [
        "exact",
        "prefix",
        "contains",
    ]
    assert isinstance(result.matches[0], LocalizedTermMatch)
    with pytest.raises(ValueError):
        LocalizedTermCandidatesResult.from_json(dict(body, extra=1))
    missing_kind = _candidate_body(
        "音", "zh", [{key: value for key, value in _candidate_match().items() if key != "match_kind"}]
    )
    with pytest.raises(ValueError):
        LocalizedTermCandidatesResult.from_json(missing_kind)
    unknown_kind = _candidate_body(
        "音", "zh", [_candidate_match(match_kind="substring")]
    )
    with pytest.raises(ValueError):
        LocalizedTermCandidatesResult.from_json(unknown_kind)
    extra_match_key = _candidate_body(
        "音", "zh", [dict(_candidate_match(), extra="x")]
    )
    with pytest.raises(ValueError):
        LocalizedTermCandidatesResult.from_json(extra_match_key)
    null_queried = _candidate_body(
        "音", "ja", [_candidate_match(ja=None, match_kind="prefix")]
    )
    with pytest.raises(ValueError):
        LocalizedTermCandidatesResult.from_json(null_queried)
    with pytest.raises(ValueError):
        LocalizedTermCandidatesResult.from_json(body, expected_source_lang="ja")
    too_many = _candidate_body(
        "音", "zh", [_candidate_match()] * (LOCALIZED_TERM_LIMIT + 1)
    )
    with pytest.raises(ValueError):
        LocalizedTermCandidatesResult.from_json(too_many)


def test_only_exact_localized_matches_reach_the_collision_index() -> None:
    exact = LocalizedTermMatch("今汐", "Jinhsi", "今汐", "금석", "resonator")
    prefix = LocalizedTermCandidateMatch(
        zh="今州", en="Jinzhou", ja="今州", ko="금주", category="location", match_kind="prefix"
    )
    candidate_exact = LocalizedTermCandidateMatch(
        zh="今汐", en="Jinhsi", ja="今汐", ko="금석", category="resonator", match_kind="exact"
    )
    contains = LocalizedTermCandidateMatch(
        zh="古今天", en="Ancient", ja=None, ko=None, category="item", match_kind="contains"
    )
    assert filter_exact_localized_matches((exact, prefix, candidate_exact, contains)) == (
        exact,
        candidate_exact,
    )
    assert filter_exact_localized_matches((prefix, contains)) == ()
    assert filter_exact_localized_matches(()) == ()


# -- the HTTP client -------------------------------------------------------


def test_the_client_sends_the_explicit_language_and_projects_the_reply() -> None:
    def reply(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/terms/localized"
        assert request.url.params["source_lang"] == "ko"
        assert request.url.params["limit"] == str(LOCALIZED_TERM_LIMIT)
        assert "match" not in request.url.params
        return httpx.Response(200, json=_body("금석", "ko"))

    client = ApiClient(
        "https://test",
        _test_transport=httpx.MockTransport(_Service(reply)),
        token_provider=lambda: "wtd1.device.secret",
    )
    result = asyncio.run(client.lookup_localized_terms("금석", "ko"))
    assert result.source_lang == "ko"
    assert result.matches[0].ko == "금석"
    assert result.matches[0].ja == "今汐"
    with pytest.raises(ValueError):
        asyncio.run(client.lookup_localized_terms("今汐", "zh", limit=0))
    with pytest.raises(ValueError):
        asyncio.run(client.lookup_localized_terms("今汐", "fr"))
    with pytest.raises(ValueError):
        asyncio.run(client.lookup_localized_terms("今汐", "zh", match="fuzzy"))


def test_the_client_opts_into_candidates_and_refuses_a_malformed_tier() -> None:
    def reply(request: httpx.Request) -> httpx.Response:
        assert request.url.params["match"] == "candidates"
        return httpx.Response(
            200,
            json=_candidate_body(
                "音",
                "zh",
                [
                    _candidate_match(match_kind="prefix"),
                    _candidate_match(
                        zh="回音之塔",
                        en="Tower of Adversity",
                        ja=None,
                        ko="역경의 탑",
                        category="location",
                        match_kind="contains",
                    ),
                ],
            ),
        )

    client = ApiClient(
        "https://test",
        _test_transport=httpx.MockTransport(_Service(reply)),
        token_provider=lambda: "wtd1.device.secret",
    )
    result = asyncio.run(
        client.lookup_localized_terms("音", "zh", match="candidates")
    )
    assert isinstance(result, LocalizedTermCandidatesResult)
    assert [match.match_kind for match in result.matches] == ["prefix", "contains"]

    missing_kind = ApiClient(
        "https://test",
        _test_transport=httpx.MockTransport(
            lambda _request: httpx.Response(
                200, json=_candidate_body("音", "zh", [
                    {k: v for k, v in _candidate_match().items() if k != "match_kind"}
                ])
            )
        ),
        token_provider=lambda: "wtd1.device.secret",
    )
    with pytest.raises(ClientError) as raised:
        asyncio.run(
            missing_kind.lookup_localized_terms("音", "zh", match="candidates")
        )
    assert raised.value.code == ERROR_UNKNOWN


def test_a_503_becomes_the_unavailable_code() -> None:
    def reply(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            503,
            json={
                "error": {"code": "localized_terms_unavailable", "message": "no data"},
                "request_id": "req-503",
            },
        )

    client = ApiClient(
        "https://test",
        _test_transport=httpx.MockTransport(reply),
        token_provider=lambda: "wtd1.device.secret",
    )
    with pytest.raises(ClientError) as raised:
        asyncio.run(client.lookup_localized_terms("今汐", "zh"))
    assert raised.value.code == ERROR_LOCALIZED_TERMS_UNAVAILABLE
    assert raised.value.status_code == 503
    assert raised.value.request_id == "req-503"


# -- the lookup area -------------------------------------------------------


def test_naming_a_language_switches_endpoints_and_smart_stays_default(qapp) -> None:
    view, service = _view(_ok)
    view.query_edit.setText("今汐")
    _run_search(view)
    assert service.requests[-1].url.path == "/v1/terms"

    _select_mode(view, "ja")
    view.query_edit.setText("今汐")
    _run_search(view)

    assert service.requests[-1].url.path == "/v1/terms/localized"
    assert service.requests[-1].url.params["source_lang"] == "ja"
    assert view.table.model().headerData(2, Qt.Orientation.Horizontal) == strings.TERMS_COLUMN_JA


def test_a_missing_surface_is_a_dash_and_cannot_be_copied(qapp) -> None:
    def reply(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json=_body("今汐", "zh", [_match(ko=None)])
        )

    view, _service = _view(reply)
    _select_mode(view, "zh")
    view.query_edit.setText("今汐")
    _run_search(view)
    view.table.selectRow(0)

    assert view.table.model().index(0, 3).data() == strings.TERMS_MISSING_SURFACE
    assert view.copy_ko_button.isEnabled() is False
    QApplication.clipboard().clear()
    view._on_cell_double_clicked(0, 3)
    assert QApplication.clipboard().text() == ""

    # The localized languages that ARE present copy from the row itself.
    view._on_cell_double_clicked(0, 2)
    assert QApplication.clipboard().text() == "今汐"


def test_a_known_absent_capability_blocks_without_falling_back(qapp) -> None:
    view, service = _view(_ok)
    _select_mode(view, "ja")
    view.set_capabilities(frozenset())
    view.query_edit.setText("今汐")

    _run_search(view)

    assert service.requests == [], "a ja lookup fell back to another endpoint"
    assert view.empty_card.title_text == strings.TERMS_LOCALIZED_UNAVAILABLE_TITLE
    assert view.table.model().rowCount() == 0


def test_the_capability_gate_opens_when_the_dictionary_learns_localized_terms(
    qapp,
) -> None:
    view, service = _view(_ok)
    _select_mode(view, "ja")
    view.set_capabilities(frozenset())
    assert view.empty_card.title_text == strings.TERMS_LOCALIZED_UNAVAILABLE_TITLE

    view.set_capabilities(frozenset({CAPABILITY_LOCALIZED_TERMS}))
    view.query_edit.setText("今汐")
    _run_search(view)

    assert service.requests[-1].url.path == "/v1/terms/localized"
    assert view.empty_card.title_text != strings.TERMS_LOCALIZED_UNAVAILABLE_TITLE


def test_a_503_is_never_rendered_as_no_match(qapp) -> None:
    def reply(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            503,
            json={
                "error": {"code": "localized_terms_unavailable", "message": "no data"},
                "request_id": "req-503",
            },
        )

    view, _service = _view(reply)
    _select_mode(view, "ko")
    view.query_edit.setText("금석")
    _run_search(view)

    assert view.banner.is_showing() is True
    assert view.empty_card.title_text == strings.TERMS_LOCALIZED_UNAVAILABLE_TITLE
    assert view.empty_card.title_text != strings.EMPTY_TERMS_NO_MATCH_TITLE
    assert view.status_label.text() != strings.TERMS_LOCALIZED_EMPTY
    assert view._request_id == "req-503"
    # A failed request is not a miss: no conclusion, no actions, no pending.
    assert view.localized_summary_host.isHidden() is True
    assert view.pending_items == ()
    assert view.review_later_button.isHidden() is True


def test_endpoint_change_drops_capabilities_and_keeps_its_card(qapp) -> None:
    """The capability set belongs to the endpoint that was just left.

    A retained set would keep gating four-language lookup on the old server,
    and a retained ``_localized_blocked`` would let the ``None`` broadcast that
    follows an endpoint switch replace the endpoint-changed card with the idle
    one.
    """
    view, _service = _view(_ok)
    _select_mode(view, "ja")
    view.set_capabilities(frozenset())
    assert view.empty_card.title_text == strings.TERMS_LOCALIZED_UNAVAILABLE_TITLE

    view.reset_for_endpoint_change()

    assert view._capabilities is None
    assert view._localized_blocked is False
    assert view.empty_card.title_text == strings.ENDPOINT_CHANGED_TITLE
    view.set_capabilities(None)
    assert view.empty_card.title_text == strings.ENDPOINT_CHANGED_TITLE


def test_dictionary_refresh_keeps_the_unavailable_card(qapp) -> None:
    """A dictionary-state refresh must not retract the four-language refusal."""
    view, _service = _view(_ok)
    _select_mode(view, "ja")
    view.set_capabilities(frozenset())
    assert view.empty_card.title_text == strings.TERMS_LOCALIZED_UNAVAILABLE_TITLE

    view.refresh_for_dictionary_state()

    assert view.empty_card.title_text == strings.TERMS_LOCALIZED_UNAVAILABLE_TITLE
    assert view.empty_card.title_text != strings.EMPTY_TERMS_TITLE


def test_localized_values_follow_zoom_and_detail_weight(qapp, preserve_theme):
    from wuwaterm_client import theme

    theme.apply_theme(qapp, "light", zoom=100)
    view, _service = _view(lambda request: httpx.Response(200, json=_body("今汐", "zh", [_match()])))
    _select_mode(view, "zh")
    view.show()
    view.query_edit.setText("今汐")
    _run_search(view)
    initial = view.table.font().pointSizeF()
    theme.apply_theme(qapp, "light", zoom=150)
    qapp.processEvents()
    table_font = view.table.font()
    assert table_font.pointSizeF() > initial
    model = view.table.model()
    for column in range(4):
        cell_font = model.index(0, column).data(Qt.ItemDataRole.FontRole) or QFont()
        assert cell_font.resolve(table_font).pointSizeF() == table_font.pointSizeF()
    for label in (view.detail_ja, view.detail_ko_label, view.detail_ko):
        assert label.font().weight() == view.detail_zh.font().weight()
    view.close()


def test_detail_rows_are_labeled_and_copy_stays_pure(qapp) -> None:
    """今州 is valid Chinese AND Japanese: the rows must say which is which."""
    def reply(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_body("今州", "zh", [_match(ja="今州", ko=None)]))

    view, _service = _view(reply)
    _select_mode(view, "zh")
    view.query_edit.setText("今州")
    _run_search(view)
    view.table.selectRow(0)

    assert view.detail_ja.text() == "日文：今州"
    assert view.detail_ko_label.text() == "韩文："
    assert view.detail_ko.text() == strings.TERMS_MISSING_SURFACE
    QApplication.clipboard().clear()
    view.copy_ja_button.click()
    assert QApplication.clipboard().text() == "今州", "the label leaked into the copy"


def test_detail_actions_wrap_into_two_rows_and_stay_inside_the_pane(qapp) -> None:
    """Five link buttons in one line were clipped at 1.5x DPI / narrow widths.

    The detail pane scrolls vertically only, so a button past its right edge
    is simply unreachable. Geometry, not a screenshot: the 2x2 copy grid is a
    second row, the knowledge lookup starts below it, and every button's right
    edge is inside the scroll viewport.
    """
    view, _service = _view(_ok)
    _select_mode(view, "zh")
    view.query_edit.setText("今州")
    _run_search(view)
    view.resize(900, 640)
    view.show()
    qapp.processEvents()
    try:
        copy_buttons = (
            view.copy_zh_button,
            view.copy_en_button,
            view.copy_ja_button,
            view.copy_ko_button,
        )
        assert {button.parentWidget().objectName() for button in copy_buttons} == {
            "termCopyActions"
        }
        assert view.lookup_knowledge_button.parentWidget().objectName() == (
            "termKnowledgeActions"
        )
        rects = {
            button: QRect(button.mapTo(view, QPoint(0, 0)), button.size())
            for button in copy_buttons + (view.lookup_knowledge_button,)
        }
        assert rects[view.copy_zh_button].top() == rects[view.copy_en_button].top()
        assert rects[view.copy_ja_button].top() == rects[view.copy_ko_button].top()
        assert rects[view.copy_ja_button].top() > rects[view.copy_zh_button].top()
        assert rects[view.lookup_knowledge_button].top() > rects[view.copy_ja_button].top()
        viewport = view.detail_scroll.viewport()
        for button, rect in rects.items():
            assert button.isVisibleTo(view), button.text()
            right = button.mapTo(viewport, QPoint(button.width(), 0)).x()
            assert right <= viewport.width(), (button.text(), right, viewport.width())
    finally:
        view.close()


# -- candidates, pending review and the termbase boundary -------------------


def test_candidates_capability_requests_candidates_and_labels_tiers(qapp) -> None:
    def reply(request: httpx.Request) -> httpx.Response:
        assert request.url.params["match"] == "candidates"
        return httpx.Response(
            200,
            json=_candidate_body(
                "音",
                "zh",
                [
                    _candidate_match(match_kind="prefix"),
                    _candidate_match(
                        zh="回音之塔",
                        en="Tower of Adversity",
                        ja=None,
                        ko="역경의 탑",
                        category="location",
                        match_kind="contains",
                    ),
                ],
            ),
        )

    view, service = _view(reply)
    view.set_capabilities(
        frozenset({CAPABILITY_LOCALIZED_TERMS, CAPABILITY_LOCALIZED_TERMS_CANDIDATES})
    )
    _select_mode(view, "zh")
    view.query_edit.setText("音")
    official: list[object] = []
    view.official_matches_updated.connect(official.append)
    _run_search(view)

    assert service.requests[-1].url.params["match"] == "candidates"
    assert official == [()], "non-exact candidates entered the official collision index"
    model = view.table.model()
    assert model.columnCount() == 6
    assert model.headerData(5, Qt.Orientation.Horizontal) == strings.TERMS_COLUMN_MATCH_KIND
    assert model.index(0, 5).data() == strings.TERMS_MATCH_KIND_PREFIX
    assert model.index(1, 5).data() == strings.TERMS_MATCH_KIND_CONTAINS
    cells = " ".join(
        str(model.index(row, column).data())
        for row in range(model.rowCount())
        for column in range(model.columnCount())
    )
    assert "prefix" not in cells and "contains" not in cells
    assert view.localized_summary_label.text() == (
        strings.TERMS_LOCALIZED_SUMMARY_CANDIDATES_ONLY.format(query="音", n=2)
    )
    assert not view.review_later_button.isHidden()
    assert not view.add_personal_term_button.isHidden()

    QApplication.clipboard().clear()
    view.copy_summary_button.click()
    copied = QApplication.clipboard().text()
    assert "未精确命中「音」" in copied
    assert strings.TERMS_MATCH_KIND_PREFIX in copied
    assert strings.TERMS_MATCH_KIND_CONTAINS in copied
    assert "prefix" not in copied and "contains" not in copied

    view.table.selectRow(0)
    QApplication.clipboard().clear()
    view.copy_zh_button.click()
    assert QApplication.clipboard().text() == "音感仪"


def test_only_exact_rows_of_a_mixed_reply_feed_the_official_index(qapp) -> None:
    def reply(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=_candidate_body(
                "今",
                "zh",
                [
                    _candidate_match(
                        zh="今汐",
                        en="Jinhsi",
                        ja="今汐",
                        ko="금석",
                        category="resonator",
                        match_kind="exact",
                    ),
                    _candidate_match(
                        zh="今州",
                        en="Jinzhou",
                        ja="今州",
                        ko="금주",
                        category="location",
                        match_kind="prefix",
                    ),
                    _candidate_match(
                        zh="古今天",
                        en="Ancient",
                        ja=None,
                        ko=None,
                        category="item",
                        match_kind="contains",
                    ),
                ],
            ),
        )

    view, _service = _view(reply)
    view.set_capabilities(
        frozenset({CAPABILITY_LOCALIZED_TERMS, CAPABILITY_LOCALIZED_TERMS_CANDIDATES})
    )
    _select_mode(view, "zh")
    view.query_edit.setText("今")
    official: list[object] = []
    view.official_matches_updated.connect(official.append)
    _run_search(view)

    assert len(official) == 1
    emitted = official[0]
    assert len(emitted) == 1 and emitted[0].zh == "今汐"
    assert view.localized_summary_label.text() == (
        strings.TERMS_LOCALIZED_SUMMARY_EXACT_WITH_CANDIDATES.format(exact=1, extra=2)
    )
    assert view.review_later_button.isHidden() is True
    assert view.add_personal_term_button.isHidden() is True


def test_an_older_service_keeps_the_exact_request_without_candidates(qapp) -> None:
    def reply(request: httpx.Request) -> httpx.Response:
        assert "match" not in request.url.params
        return httpx.Response(200, json=_body("今汐", "ja"))

    view, service = _view(reply)
    view.set_capabilities(frozenset({CAPABILITY_LOCALIZED_TERMS}))
    _select_mode(view, "ja")
    view.query_edit.setText("今汐")
    _run_search(view)

    assert len(service.requests) == 1
    assert "match" not in service.requests[0].url.params
    assert view.table.model().rowCount() == 1 and view.table.model().columnCount() == 5
    assert view.localized_summary_label.text() == (
        strings.TERMS_LOCALIZED_SUMMARY_EXACT.format(n=1)
    )


def test_a_stale_reply_after_language_switch_is_not_rendered_or_a_miss(qapp) -> None:
    client = ApiClient(
        "https://test",
        _test_transport=httpx.MockTransport(_Service(_ok)),
        token_provider=lambda: "wtd1.device.secret",
    )
    view = TermsView(client)
    view.set_capabilities(
        frozenset({CAPABILITY_LOCALIZED_TERMS, CAPABILITY_LOCALIZED_TERMS_CANDIDATES})
    )

    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def late_lookup(query, source_lang, limit=LOCALIZED_TERM_LIMIT, match="exact"):
            started.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                # Simulate a reply that still lands after the task was cancelled.
                pass
            return LocalizedTermCandidatesResult(
                query=query,
                source_lang=source_lang,
                matches=(
                    LocalizedTermCandidateMatch(
                        zh="今汐",
                        en="Jinhsi",
                        ja="今汐",
                        ko="금석",
                        category="resonator",
                        match_kind="prefix",
                    ),
                ),
                request_id="req-old",
            )

        client.lookup_localized_terms = late_lookup  # type: ignore[method-assign]
        _select_mode(view, "ja")
        view.query_edit.setText("今汐")
        view._on_search_clicked()
        await started.wait()
        old_task = view._task

        _select_mode(view, "zh")
        release.set()
        await asyncio.gather(old_task, return_exceptions=True)

        assert view.table.model().rowCount() == 0
        assert view.pending_items == ()
        assert view.localized_summary_host.isHidden() is True

        async def fresh_lookup(query, source_lang, limit=LOCALIZED_TERM_LIMIT, match="exact"):
            return LocalizedTermCandidatesResult(
                query=query, source_lang=source_lang, matches=(), request_id="req-new"
            )

        client.lookup_localized_terms = fresh_lookup  # type: ignore[method-assign]
        view.query_edit.setText("新词")
        view._on_search_clicked()
        await asyncio.gather(view._task)
        assert view.localized_summary_label.text() == (
            strings.TERMS_LOCALIZED_SUMMARY_EMPTY.format(query="新词")
        )

    asyncio.run(scenario())


def test_a_new_query_generation_drops_a_slower_older_reply(qapp) -> None:
    client = ApiClient(
        "https://test",
        _test_transport=httpx.MockTransport(_Service(_ok)),
        token_provider=lambda: "wtd1.device.secret",
    )
    view = TermsView(client)
    view.set_capabilities(
        frozenset({CAPABILITY_LOCALIZED_TERMS, CAPABILITY_LOCALIZED_TERMS_CANDIDATES})
    )
    _select_mode(view, "zh")

    async def scenario() -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def lookup(query, source_lang, limit=LOCALIZED_TERM_LIMIT, match="exact"):
            if query == "旧":
                started.set()
                await release.wait()
            return LocalizedTermCandidatesResult(
                query=query,
                source_lang=source_lang,
                matches=(
                    LocalizedTermCandidateMatch(
                        zh=query,
                        en="Old" if query == "旧" else "New",
                        ja=None,
                        ko=None,
                        category="item",
                        match_kind="prefix",
                    ),
                ),
                request_id=f"req-{query}",
            )

        client.lookup_localized_terms = lookup  # type: ignore[method-assign]
        view._start_localized_search("旧", "zh")
        await started.wait()
        old_task = view._task
        view._start_localized_search("新", "zh")
        new_task = view._task
        release.set()
        await asyncio.gather(old_task, new_task)

        assert view.table.model().index(0, 0).data() == "新"
        assert view.localized_summary_label.text() == (
            strings.TERMS_LOCALIZED_SUMMARY_CANDIDATES_ONLY.format(query="新", n=1)
        )
        assert view._request_id == "req-新"

    asyncio.run(scenario())


def test_loading_state_is_not_a_miss_or_pending_entry(qapp) -> None:
    client = ApiClient(
        "https://test",
        _test_transport=httpx.MockTransport(_Service(_ok)),
        token_provider=lambda: "wtd1.device.secret",
    )
    view = TermsView(client)
    view.set_capabilities(
        frozenset({CAPABILITY_LOCALIZED_TERMS, CAPABILITY_LOCALIZED_TERMS_CANDIDATES})
    )
    _select_mode(view, "zh")

    async def scenario() -> None:
        started = asyncio.Event()

        async def held_lookup(query, source_lang, limit=LOCALIZED_TERM_LIMIT, match="exact"):
            started.set()
            await asyncio.Event().wait()

        client.lookup_localized_terms = held_lookup  # type: ignore[method-assign]
        view.query_edit.setText("音")
        view._on_search_clicked()
        await started.wait()

        assert view.localized_summary_host.isHidden() is True
        assert view.pending_items == ()
        assert view.review_later_button.isHidden() is True

        view._task.cancel()
        await asyncio.gather(view._task, return_exceptions=True)

    asyncio.run(scenario())


@pytest.mark.parametrize("candidates", [False, True])
def test_empty_lookup_actions_survive_capability_refresh(qapp, candidates) -> None:
    caps = frozenset({CAPABILITY_LOCALIZED_TERMS})
    if candidates:
        caps |= {CAPABILITY_LOCALIZED_TERMS_CANDIDATES}
    body = _candidate_body if candidates else _body
    view, _ = _view(lambda request: httpx.Response(200, json=body("新词", "zh", [])))
    view.set_capabilities(caps)
    _select_mode(view, "zh")
    view.query_edit.setText("新词")
    _run_search(view)
    assert view.table.model().rowCount() == 0

    view.set_capabilities(caps)
    requested = []
    view.personal_term_requested.connect(lambda text, direction: requested.append((text, direction)))
    assert not view.review_later_button.isHidden() and not view.add_personal_term_button.isHidden()
    view.review_later_button.click()
    view.add_personal_term_button.click()
    assert view.pending_items == (("zh", "新词"),)
    assert requested == [("新词", "en")]


def test_pending_review_dedupes_requeries_copies_and_removes(qapp) -> None:
    def reply(request: httpx.Request) -> httpx.Response:
        lang = request.url.params.get("source_lang", "zh")
        query = request.url.params.get("q", "")
        return httpx.Response(
            200,
            json=_candidate_body(
                query,
                lang,
                [
                    _candidate_match(
                        zh="音感仪",
                        en="Sensate",
                        ja="音感儀",
                        ko=None,
                        category="weapon",
                        match_kind="prefix",
                    )
                ],
            ),
        )

    view, service = _view(reply)
    view.set_capabilities(
        frozenset({CAPABILITY_LOCALIZED_TERMS, CAPABILITY_LOCALIZED_TERMS_CANDIDATES})
    )

    async def scenario() -> None:
        _select_mode(view, "zh")
        view.query_edit.setText("音")
        view._on_search_clicked()
        await asyncio.gather(view._task)

        assert view.review_later_button.text() == strings.TERMS_PENDING_REVIEW_ADD
        view.review_later_button.click()
        assert view.pending_items == (("zh", "音"),)
        assert view.review_later_button.text() == strings.TERMS_PENDING_REVIEW_ADDED
        assert view.review_later_button.isEnabled() is False
        assert not view.pending_panel.isHidden()
        assert view.pending_title_label.text() == strings.TERMS_PENDING_REVIEW_TITLE.format(n=1)
        assert view.pending_note_label.text() == strings.TERMS_PENDING_REVIEW_NOTE
        initial_row0 = view.pending_rows_layout.itemAt(0).widget()

        assert view.add_pending_item("zh", "音") is False
        assert view.add_pending_item("ja", "鳴鐘") is True
        assert view.pending_items == (("zh", "音"), ("ja", "鳴鐘"))

        row0 = view.pending_rows_layout.itemAt(0).widget()
        row1 = view.pending_rows_layout.itemAt(1).widget()
        assert row0 is initial_row0, "adding a pending item rebuilt the existing row"
        texts0 = [button.text() for button in row0.findChildren(QPushButton)]
        texts1 = [button.text() for button in row1.findChildren(QPushButton)]
        assert strings.TERMS_ADD_PERSONAL_TERM in texts0
        assert strings.TERMS_ADD_PERSONAL_TERM not in texts1

        retry = next(
            button
            for button in row0.findChildren(QPushButton)
            if button.text() == strings.TERMS_PENDING_REVIEW_RETRY
        )
        retry.click()
        await asyncio.gather(view._task)
        assert service.requests[-1].url.params["q"] == "音"
        assert service.requests[-1].url.params["source_lang"] == "zh"
        assert service.requests[-1].url.params["match"] == "candidates"

        copy_button = next(
            button
            for button in row0.findChildren(QPushButton)
            if button.text() == strings.TERMS_PENDING_REVIEW_COPY
        )
        QApplication.clipboard().clear()
        copy_button.click()
        assert QApplication.clipboard().text() == "音"

        remove_ja = next(
            button
            for button in row1.findChildren(QPushButton)
            if button.text() == strings.TERMS_PENDING_REVIEW_REMOVE
        )
        remove_ja.click()
        assert view.pending_items == (("zh", "音"),)
        fresh_row = view.pending_rows_layout.itemAt(0).widget()
        assert fresh_row is initial_row0, "removing another pending item rebuilt the surviving row"
        remove_zh = next(
            button
            for button in fresh_row.findChildren(QPushButton)
            if button.text() == strings.TERMS_PENDING_REVIEW_REMOVE
        )
        remove_zh.click()
        assert view.pending_items == ()
        assert view.pending_panel.isHidden() is True

    asyncio.run(scenario())


def test_zh_en_misses_use_the_personal_term_dialog_and_ja_ko_never_do(
    qapp, monkeypatch, tmp_path
) -> None:
    from wuwaterm_client.config import ClientConfig
    from wuwaterm_client.ui.main_window import MainWindow
    from wuwaterm_client.ui.manuscript_view import ManuscriptView

    monkeypatch.setenv("APPDATA", str(tmp_path))
    window = MainWindow(config=ClientConfig())
    try:
        calls: list[dict[str, object]] = []
        monkeypatch.setattr(
            ManuscriptView,
            "show_termbase_dialog",
            lambda self, _checked=False, **kwargs: calls.append(kwargs),
        )
        view = window.terms_view
        view.set_capabilities(
            frozenset(
                {CAPABILITY_LOCALIZED_TERMS, CAPABILITY_LOCALIZED_TERMS_CANDIDATES}
            )
        )

        _select_mode(view, "zh")
        view._render_localized_result(
            LocalizedTermCandidatesResult(
                query="音",
                source_lang="zh",
                matches=(
                    LocalizedTermCandidateMatch(
                        zh="音感仪",
                        en="Sensate",
                        ja="音感儀",
                        ko=None,
                        category="weapon",
                        match_kind="prefix",
                    ),
                ),
                request_id="req-zh",
            )
        )
        assert view.add_personal_term_button.isHidden() is False
        view.add_personal_term_button.click()
        assert calls[-1] == {
            "source": "音",
            "direction": "en",
            "kind": "preferred_term",
        }

        _select_mode(view, "en")
        view._render_localized_result(
            LocalizedTermCandidatesResult(
                query="Jinzhou",
                source_lang="en",
                matches=(
                    LocalizedTermCandidateMatch(
                        zh="今州",
                        en="Jinzhou",
                        ja="今州",
                        ko="금주",
                        category="location",
                        match_kind="contains",
                    ),
                ),
                request_id="req-en",
            )
        )
        view.add_personal_term_button.click()
        assert calls[-1] == {
            "source": "Jinzhou",
            "direction": "zh",
            "kind": "preferred_term",
        }

        _select_mode(view, "ja")
        view._render_localized_result(
            LocalizedTermCandidatesResult(
                query="今汐",
                source_lang="ja",
                matches=(
                    LocalizedTermCandidateMatch(
                        zh="今汐",
                        en="Jinhsi",
                        ja="今汐",
                        ko="금석",
                        category="resonator",
                        match_kind="prefix",
                    ),
                ),
                request_id="req-ja",
            )
        )
        assert view.add_personal_term_button.isHidden() is True
        before = len(calls)
        view._request_personal_term("ja", "今汐")
        view._request_personal_term("ko", "금석")
        assert len(calls) == before, "ja/ko reached the personal termbase"
        view.add_pending_item("ja", "今汐")
        pending_row = view.pending_rows_layout.itemAt(0).widget()
        pending_texts = [button.text() for button in pending_row.findChildren(QPushButton)]
        assert strings.TERMS_ADD_PERSONAL_TERM not in pending_texts
    finally:
        window.manuscript_view.cancel_background_work(clear_recovery_draft=True)
        window.hide()
        window.deleteLater()


def test_requerying_a_different_pending_word_clears_the_old_lookup_state(qapp) -> None:
    from wuwaterm_client.api import TermMatch, TermsResult

    def reply(request: httpx.Request) -> httpx.Response:
        lang = request.url.params.get("source_lang", "zh")
        query = request.url.params.get("q", "")
        return httpx.Response(
            200,
            json=_candidate_body(
                query,
                lang,
                [
                    _candidate_match(
                        zh="回音之塔",
                        en="Tower of Adversity",
                        ja="回音の塔",
                        ko=None,
                        category="location",
                        match_kind="prefix",
                    )
                ],
            ),
        )

    view, _service = _view(reply)
    view.set_capabilities(
        frozenset({CAPABILITY_LOCALIZED_TERMS, CAPABILITY_LOCALIZED_TERMS_CANDIDATES})
    )
    _select_mode(view, "zh")
    view.query_edit.setText("旧词")
    view._render_result(
        TermsResult(
            query="旧词",
            matches=(
                TermMatch(
                    zh="旧词",
                    en="Old Word",
                    category="item",
                    score=100.0,
                    reason="exact",
                ),
            ),
            request_id="req-smart",
        )
    )
    assert view.table.model().rowCount() == 1
    view.add_pending_item("zh", "回音")

    async def scenario() -> None:
        view._requery_pending("zh", "回音")
        assert view.table.model().rowCount() == 0, "the old lookup state survived the requery"
        assert view.detail_zh.text() == "" and view.detail_en.text() == ""
        await asyncio.gather(view._task)
        assert view.table.model().rowCount() == 1
        assert view.table.model().index(0, 0).data() == "回音之塔"
        assert view.localized_summary_label.text() == (
            strings.TERMS_LOCALIZED_SUMMARY_CANDIDATES_ONLY.format(query="回音", n=1)
        )

    asyncio.run(scenario())


def test_termbase_prefill_does_not_overwrite_a_draft_or_editing_entry(
    qapp, tmp_path
) -> None:
    from wuwaterm_client import termbase as tb
    from wuwaterm_client.ui.termbase_dialog import TermbaseDialog

    store = tb.TermbaseStore(
        tmp_path / "termbase.json", clock=lambda: "2026-12-15T00:00:00Z"
    )
    dialog = TermbaseDialog(store)
    try:
        dialog.prefill(source="音", direction="en")
        dialog.prefill(source="新词", direction="zh")
        assert dialog.source_edit.text() == "音"
        assert dialog.direction_combo.currentData() == "en"
        assert dialog.banner.is_showing() is True
        assert strings.TERMBASE_PREFILL_KEPT_DRAFT in dialog.banner.message_text
        assert len(store) == 0
    finally:
        dialog.close()

    entry = store.add(
        source="今州", target="Jinzhou", direction="en", kind="preferred_term"
    )
    editing = TermbaseDialog(store)
    try:
        editing.table.selectRow(0)
        editing._edit_selected()
        assert editing._editing == entry["id"]
        editing.prefill(source="其他", direction="zh")
        assert editing.source_edit.text() == "今州"
        assert editing.target_edit.text() == "Jinzhou"
        assert editing._editing == entry["id"]
        assert editing.banner.is_showing() is True
        assert strings.TERMBASE_PREFILL_KEPT_DRAFT in editing.banner.message_text
    finally:
        editing.close()


def test_termbase_prefill_focuses_and_selects_the_over_long_field(qapp, tmp_path) -> None:
    from wuwaterm_client import termbase as tb
    from wuwaterm_client.ui.termbase_dialog import TermbaseDialog

    cases = (
        ({"source": "长" * (tb.SOURCE_SCALARS[1] + 1)}, "source_edit",
         strings.TERMBASE_FIELD_SOURCE),
        ({"source": "音", "target": "长" * (tb.TARGET_SCALARS[1] + 1)}, "target_edit",
         strings.TERMBASE_FIELD_TARGET),
        ({"source": "音", "target": "音感仪", "note": "长" * (tb.NOTE_SCALARS[1] + 1)},
         "note_edit", strings.TERMBASE_FIELD_NOTE_SHORT),
    )
    for values, attr, field in cases:
        store = tb.TermbaseStore(
            tmp_path / f"termbase-{attr}.json", clock=lambda: "2026-12-15T00:00:00Z"
        )
        dialog = TermbaseDialog(store)
        dialog.show()
        dialog.activateWindow()
        qapp.processEvents()
        try:
            dialog.prefill(**values)
            qapp.processEvents()
            edit = getattr(dialog, attr)
            assert dialog.form_error.is_showing()
            assert field in dialog.form_error.text()
            assert dialog.focusWidget() is edit
            assert edit.selectedText() == edit.text()
            assert len(store) == 0
        finally:
            dialog.close()


def test_termbase_prefill_is_never_truncated_and_writes_nothing_before_submit(
    qapp, tmp_path
) -> None:
    from wuwaterm_client import termbase as tb
    from wuwaterm_client.ui.termbase_dialog import TermbaseDialog

    store = tb.TermbaseStore(
        tmp_path / "termbase.json", clock=lambda: "2026-12-15T00:00:00Z"
    )
    long_source = "长" * (tb.SOURCE_SCALARS[1] + 1)
    dialog = TermbaseDialog(store)
    try:
        dialog.prefill(source=long_source, direction="en")
        assert dialog.source_edit.text() == long_source
        assert dialog.form_error.is_showing() is True
        assert str(tb.SOURCE_SCALARS[1]) in dialog.form_error.text()
        assert "精简" in dialog.form_error.text()
        assert len(store) == 0
        dialog._submit()
        assert len(store) == 0
    finally:
        dialog.close()

    short = TermbaseDialog(store)
    try:
        short.prefill(source="音", direction="en")
        assert short.source_edit.text() == "音"
        assert short.direction_combo.currentData() == "en"
        assert len(store) == 0, "prefill wrote to the termbase before confirmation"
    finally:
        short.close()


def test_manuscript_selection_lookup_candidate_adoption_and_ja_ko_isolation(
    qapp, monkeypatch, tmp_path
) -> None:
    from wuwaterm_client.config import ClientConfig
    from wuwaterm_client.manuscript import empty_workfile
    from wuwaterm_client.ui.main_window import MainWindow, PAGE_MANUSCRIPT, PAGE_TERMS
    from wuwaterm_client.ui.manuscript_view import ManuscriptView

    monkeypatch.setenv("APPDATA", str(tmp_path))
    window = MainWindow(config=ClientConfig())
    try:
        calls: list[dict[str, object]] = []
        monkeypatch.setattr(
            ManuscriptView,
            "show_termbase_dialog",
            lambda self, _checked=False, **kwargs: calls.append(kwargs),
        )
        # Load an en->zh manuscript and select text to launch a Korean lookup.
        payload = empty_workfile()
        payload.update(source="Resonator waits in Jinzhou.", target="共鸣者在今州等候。", direction="zh")
        window.manuscript_view._replace_document(payload, None)
        cursor = window.manuscript_view.source_edit.textCursor()
        cursor.setPosition(0)
        cursor.setPosition(9, cursor.MoveMode.KeepAnchor)
        window.manuscript_view.source_edit.setTextCursor(cursor)

        assert window.manuscript_view.lookup_selection_in_terms(side="source", source_lang="ko") is True
        assert window.stack.currentIndex() == PAGE_TERMS
        assert window.terms_view.manuscript_context is not None
        assert window.terms_view.manuscript_context.document_token == window.manuscript_view.document_token
        assert window.terms_view.source_lang_selector.currentData() == "ko"
        assert not window.terms_view.manuscript_context_bar.isHidden()

        # Render a Korean prefix candidate: never treated as exact hit; explicit adoption
        # passes ONLY official (zh, en) ordered for manuscript direction="zh" -> (en, zh), empty note.
        emitted_official: list[tuple] = []
        window.terms_view.official_matches_updated.connect(emitted_official.append)
        window.terms_view._render_localized_result(
            LocalizedTermCandidatesResult(
                query="음파",
                source_lang="ko",
                matches=(
                    LocalizedTermCandidateMatch(
                        zh="音感仪",
                        en="Rectifier",
                        ja="増幅器",
                        ko="음파 증폭기",
                        category="weapon",
                        match_kind="prefix",
                    ),
                ),
                request_id="req-ko-cand",
            )
        )
        assert emitted_official[-1] == ()
        assert not window.terms_view.detail_candidate_note.isHidden()
        assert window.terms_view.add_personal_term_button.isHidden()
        assert window.terms_view.adopt_pair_button.isEnabled()

        window.terms_view.adopt_pair_button.click()
        assert window.stack.currentIndex() == PAGE_MANUSCRIPT
        assert len(calls) == 1
        assert calls[-1] == {
            "source": "Rectifier",
            "target": "音感仪",
            "direction": "zh",
            "kind": "preferred_term",
            "note": "",
        }
        # Hard boundary: no Japanese or Korean query/surface ever enters any termbase field.
        for val in calls[-1].values():
            assert "음파" not in str(val)
            assert "増幅器" not in str(val)
    finally:
        window.manuscript_view.cancel_background_work(clear_recovery_draft=True)
        window.hide()
        window.deleteLater()


def test_manuscript_lookup_return_callback_invalidates_on_cancel_error_and_doc_switch(
    qapp, monkeypatch, tmp_path
) -> None:
    from wuwaterm_client.config import ClientConfig
    from wuwaterm_client.manuscript import empty_workfile
    from wuwaterm_client.ui.main_window import MainWindow, PAGE_MANUSCRIPT, PAGE_TERMS
    from wuwaterm_client.ui.manuscript_view import ManuscriptView

    monkeypatch.setenv("APPDATA", str(tmp_path))
    window = MainWindow(config=ClientConfig())
    try:
        calls: list[dict[str, object]] = []
        monkeypatch.setattr(
            ManuscriptView,
            "show_termbase_dialog",
            lambda self, _checked=False, **kwargs: calls.append(kwargs),
        )
        p1 = empty_workfile()
        p1.update(source="主C：准备爆发。", target="Carry: Ready.", direction="en")
        window.manuscript_view._replace_document(p1, None)
        c = window.manuscript_view.source_edit.textCursor()
        c.setPosition(0)
        c.setPosition(2, c.MoveMode.KeepAnchor)
        window.manuscript_view.source_edit.setTextCursor(c)

        # 1. Explicit cancel/return restores manuscript page and writes nothing.
        assert not hasattr(window, "_manuscript_lookup_context")
        assert window.manuscript_view.lookup_selection_in_terms(side="source", source_lang="zh") is True
        assert window.stack.currentIndex() == PAGE_TERMS
        cancelled_ctx = window.terms_view.manuscript_context
        window.terms_view.return_to_manuscript_button.click()
        assert window.stack.currentIndex() == PAGE_MANUSCRIPT
        assert window.terms_view.manuscript_context is None
        window.terms_view.candidate_pair_selected.emit("今州", "Jinzhou", "exact", cancelled_ctx)
        assert calls == []

        # 2. Lookup error auto-invalidates return context without writing.
        assert window.manuscript_view.lookup_selection_in_terms(side="source", source_lang="zh") is True
        errored_ctx = window.terms_view.manuscript_context
        window.terms_view._render_error(ClientError(ERROR_UNKNOWN))
        assert window.terms_view.manuscript_context is None
        window.terms_view.candidate_pair_selected.emit("今州", "Jinzhou", "exact", errored_ctx)
        assert calls == []

        # 3. Switching to another document invalidates the old lookup context and blocks stale callbacks.
        window.show_page(PAGE_MANUSCRIPT)
        c = window.manuscript_view.source_edit.textCursor()
        c.setPosition(0)
        c.setPosition(2, c.MoveMode.KeepAnchor)
        window.manuscript_view.source_edit.setTextCursor(c)
        assert window.manuscript_view.lookup_selection_in_terms(side="source", source_lang="zh") is True
        stale_ctx = window.terms_view.manuscript_context
        assert stale_ctx is not None

        p2 = empty_workfile()
        p2.update(source="另一份稿件。", target="Another draft.", direction="en")
        window.manuscript_view._replace_document(p2, None)
        assert window.terms_view.manuscript_context is None

        # Even if a stale candidate callback arrives later with stale_ctx, it is ignored.
        window.terms_view.candidate_pair_selected.emit("今州", "Jinzhou", "exact", stale_ctx)
        assert calls == []
        assert window.manuscript_view.target_edit.raw_text() == "Another draft."

        # 4. Same document edited (revision bumped) invalidates lookup context & blocks stale callbacks.
        window.show_page(PAGE_MANUSCRIPT)
        c = window.manuscript_view.source_edit.textCursor()
        c.setPosition(0)
        c.setPosition(3, c.MoveMode.KeepAnchor)
        window.manuscript_view.source_edit.setTextCursor(c)
        assert window.manuscript_view.lookup_selection_in_terms(side="source", source_lang="zh") is True
        rev_ctx = window.terms_view.manuscript_context
        assert rev_ctx is not None
        assert window.manuscript_view.matches_lookup_context(rev_ctx) is True

        edited = {"target": "Another draft edited."}
        outcome = window.manuscript_view._controller.edits.apply_edit(edited)
        window.manuscript_view._finish(outcome, editors=True)
        assert window.manuscript_view.matches_lookup_context(rev_ctx) is False
        assert window.terms_view.manuscript_context is None
        window.terms_view.candidate_pair_selected.emit("今州", "Jinzhou", "exact", rev_ctx)
        assert calls == []

        # 5. Direction switch on the same document invalidates lookup context & blocks old-direction adoption.
        window.show_page(PAGE_MANUSCRIPT)
        c = window.manuscript_view.source_edit.textCursor()
        c.setPosition(0)
        c.setPosition(3, c.MoveMode.KeepAnchor)
        window.manuscript_view.source_edit.setTextCursor(c)
        assert window.manuscript_view.lookup_selection_in_terms(side="source", source_lang="zh") is True
        dir_ctx = window.terms_view.manuscript_context
        assert dir_ctx is not None and dir_ctx.direction == "en"
        window.manuscript_view.direction_combo.setCurrentIndex(
            window.manuscript_view.direction_combo.findData("zh")
        )
        assert window.manuscript_view.matches_lookup_context(dir_ctx) is False
        assert window.terms_view.manuscript_context is None
        window.terms_view.candidate_pair_selected.emit("今州", "Jinzhou", "exact", dir_ctx)
        assert calls == []
    finally:
        window.manuscript_view.cancel_background_work(clear_recovery_draft=True)
        window.hide()
        window.deleteLater()


def test_manuscript_lookup_supersedes_in_flight_request_clears_stale_candidates_and_drops_late_reply(
    qapp,
) -> None:
    from wuwaterm_client.ui.terms_view import ManuscriptLookupContext

    client = ApiClient(
        "https://test",
        _test_transport=httpx.MockTransport(_Service(_ok)),
        token_provider=lambda: "wtd1.device.secret",
    )
    view = TermsView(client)
    view.set_capabilities(
        frozenset({CAPABILITY_LOCALIZED_TERMS, CAPABILITY_LOCALIZED_TERMS_CANDIDATES})
    )

    async def scenario() -> None:
        gate_first = asyncio.Event()
        gate_second = asyncio.Event()
        started_queries: list[str] = []

        async def controlled_lookup(query, source_lang, limit=LOCALIZED_TERM_LIMIT, match="exact"):
            started_queries.append(query)
            if query == "旧词":
                try:
                    await gate_first.wait()
                except asyncio.CancelledError:
                    # Simulate a late reply ignoring cancellation or returning after supersede.
                    return LocalizedTermCandidatesResult(
                        query="旧词",
                        source_lang=source_lang,
                        matches=(
                            LocalizedTermCandidateMatch(
                                zh="旧官方词",
                                en="Old Official",
                                ja=None,
                                ko=None,
                                category="core_term",
                                match_kind="exact",
                            ),
                        ),
                        request_id="req-old",
                    )
            await gate_second.wait()
            return LocalizedTermCandidatesResult(
                query=query,
                source_lang=source_lang,
                matches=(
                    LocalizedTermCandidateMatch(
                        zh="新官方词",
                        en="New Official",
                        ja=None,
                        ko=None,
                        category="core_term",
                        match_kind="exact",
                    ),
                ),
                request_id="req-new",
            )

        client.lookup_localized_terms = controlled_lookup  # type: ignore[method-assign]

        # Pre-populate a prior candidate row to verify loading immediately clears it.
        view._render_localized_result(
            LocalizedTermCandidatesResult(
                query="先前的词",
                source_lang="zh",
                matches=(
                    LocalizedTermCandidateMatch(
                        zh="先前词",
                        en="Prior Term",
                        ja=None,
                        ko=None,
                        category="core_term",
                        match_kind="exact",
                    ),
                ),
                request_id="req-prior",
            )
        )
        assert view.table.model().rowCount() == 1
        assert view.adopt_pair_button.isEnabled()

        ctx1 = ManuscriptLookupContext(
            document_token=1,
            document_path=None,
            document_revision=1,
            document_title="稿件一",
            direction="en",
            side="source",
            query="旧词",
            source_lang="zh",
        )
        view.begin_manuscript_lookup(ctx1, auto_search=True)
        task1 = view._task
        assert task1 is not None
        await asyncio.sleep(0)
        assert started_queries == ["旧词"]
        # Loading immediately clears stale rows and disables adopt button.
        assert view.table.model().rowCount() == 0
        assert not view.adopt_pair_button.isEnabled()

        # Switch selection while first lookup is still in flight -> cancels first and starts second.
        ctx2 = ManuscriptLookupContext(
            document_token=1,
            document_path=None,
            document_revision=1,
            document_title="稿件一",
            direction="en",
            side="source",
            query="新词",
            source_lang="zh",
        )
        view.begin_manuscript_lookup(ctx2, auto_search=True)
        task2 = view._task
        assert task2 is not None and task2 is not task1
        await asyncio.sleep(0)
        assert started_queries == ["旧词", "新词"]
        # Even after old task finishes with a late reply, it must be dropped and never paint or clear ctx2.
        await asyncio.gather(task1, return_exceptions=True)
        assert view.table.model().rowCount() == 0
        assert view.manuscript_context == ctx2

        # Finish second lookup -> renders new candidate cleanly for ctx2.
        gate_second.set()
        await task2
        assert view.table.model().rowCount() == 1
        assert view.detail_zh.text() == "新官方词"
        assert view.adopt_pair_button.isEnabled()
        assert view.manuscript_context == ctx2

        # Cancelling the active task invalidates its tied manuscript context.
        gate_third = asyncio.Event()

        async def blocking_lookup(query, source_lang, limit=LOCALIZED_TERM_LIMIT, match="exact"):
            await gate_third.wait()

        client.lookup_localized_terms = blocking_lookup  # type: ignore[method-assign]
        ctx3 = ManuscriptLookupContext(
            document_token=1,
            document_path=None,
            document_revision=2,
            document_title="稿件一",
            direction="en",
            side="source",
            query="待取消",
            source_lang="zh",
        )
        view.begin_manuscript_lookup(ctx3, auto_search=True)
        task3 = view._task
        assert task3 is not None
        await asyncio.sleep(0)
        task3.cancel()
        await asyncio.gather(task3, return_exceptions=True)
        assert view.manuscript_context is None

    asyncio.run(scenario())


def test_category_filter_uses_proxy_without_resetting_source_and_routes_actions(qapp) -> None:
    from wuwaterm_client.ui.terms_view import ManuscriptLookupContext

    view, _service = _view(_ok)
    view.set_capabilities(
        frozenset({CAPABILITY_LOCALIZED_TERMS, CAPABILITY_LOCALIZED_TERMS_CANDIDATES})
    )
    _select_mode(view, "zh")
    ctx = ManuscriptLookupContext(
        document_token=7,
        document_path=None,
        document_revision=3,
        document_title="稿件",
        direction="en",
        side="source",
        query="今",
        source_lang="zh",
    )
    view.begin_manuscript_lookup(ctx, auto_search=False)
    view._render_localized_result(
        LocalizedTermCandidatesResult(
            query="今",
            source_lang="zh",
            matches=(
                LocalizedTermCandidateMatch(
                    zh="今汐", en="Jinhsi", ja="今汐", ko="금석", category="resonator", match_kind="exact"
                ),
                LocalizedTermCandidateMatch(
                    zh="今州", en="Jinzhou", ja="今州", ko="금주", category="location", match_kind="prefix"
                ),
            ),
            request_id="req-filter",
        )
    )

    resets: list[int] = []
    view._results_model.modelReset.connect(lambda: resets.append(1))

    loc_idx = view.category_filter.findData("location")
    assert loc_idx > 0
    view.category_filter.setCurrentIndex(loc_idx)
    assert resets == [], "category filtering must not reset the source model"
    assert view.table.model().rowCount() == 1
    assert view.table.model().index(0, 0).data() == "今州"
    assert view.detail_zh.text() == "今州" and view.detail_en.text() == "Jinzhou"

    QApplication.clipboard().clear()
    view._on_cell_double_clicked(0, 3)
    assert QApplication.clipboard().text() == "금주"

    QApplication.clipboard().clear()
    view.copy_ja_button.click()
    assert QApplication.clipboard().text() == "今州"

    adopted: list[tuple[str, str, str, object]] = []
    view.candidate_pair_selected.connect(lambda zh, en, kind, c: adopted.append((zh, en, kind, c)))
    view.adopt_pair_button.click()
    assert adopted == [("今州", "Jinzhou", "prefix", ctx)]
    assert view.manuscript_context is None


def test_switching_between_smart_and_localized_modes_clears_rows_in_same_reset(qapp) -> None:
    from wuwaterm_client.api import TermMatch, TermsResult

    view, _service = _view(_ok)
    view.show()
    try:
        view._render_result(
            TermsResult(
                query="今汐",
                matches=(TermMatch(zh="今汐", en="Jinhsi", category="resonator", score=100.0, reason="exact"),),
                request_id="req-smart",
            )
        )
        qapp.processEvents()
        assert view.table.model().rowCount() == 1

        observed_on_reset: list[tuple[int, int, list[object]]] = []

        def read_all_cells() -> None:
            model = view.table.model()
            cells = [
                model.index(r, c).data()
                for r in range(model.rowCount())
                for c in range(model.columnCount())
            ]
            observed_on_reset.append((model.rowCount(), model.columnCount(), cells))

        view._results_model.modelReset.connect(read_all_cells)

        _select_mode(view, "ja")
        qapp.processEvents()
        assert observed_on_reset == [(0, 5, [])]
        assert view.table.model().rowCount() == 0
        assert view.table.model().headerData(2, Qt.Orientation.Horizontal) == strings.TERMS_COLUMN_JA

        observed_on_reset.clear()
        view._render_localized_result(
            LocalizedTermsResult(
                query="今汐",
                source_lang="ja",
                matches=(LocalizedTermMatch("今汐", "Jinhsi", "今汐", "금석", "resonator"),),
                request_id="req-ja",
            )
        )
        qapp.processEvents()
        observed_on_reset.clear()

        _select_mode(view, None)
        qapp.processEvents()
        assert observed_on_reset == [(0, 5, [])]
        assert view.table.model().rowCount() == 0
        assert view.table.model().headerData(3, Qt.Orientation.Horizontal) == strings.TERMS_COLUMN_SCORE
    finally:
        view.close()
