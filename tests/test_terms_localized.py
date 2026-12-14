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

from PySide6.QtCore import QPoint, QRect  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from wuwaterm_client import strings  # noqa: E402
from wuwaterm_client.api import ApiClient  # noqa: E402
from wuwaterm_client.errors import (  # noqa: E402
    ERROR_LOCALIZED_TERMS_UNAVAILABLE,
    ClientError,
)
from wuwaterm_client.localized_terms import (  # noqa: E402
    CAPABILITY_LOCALIZED_TERMS,
    LOCALIZED_QUERY_MAX_SCALARS,
    LOCALIZED_SOURCE_LANGS,
    LOCALIZED_TERM_LIMIT,
    LocalizedTermsResult,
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
    assert set(parameters) == {"q", "source_lang", "limit"}
    assert parameters["source_lang"]["required"] is True
    assert parameters["source_lang"]["schema"]["enum"] == list(LOCALIZED_SOURCE_LANGS)
    assert parameters["limit"]["schema"]["minimum"] == 1
    assert parameters["limit"]["schema"]["maximum"] == LOCALIZED_TERM_LIMIT
    assert parameters["q"]["schema"]["maxLength"] == LOCALIZED_QUERY_MAX_SCALARS
    assert "503" in operation["responses"]
    capabilities = schemas["CapabilitiesResponseBody"]["properties"]["capabilities"]
    assert CAPABILITY_LOCALIZED_TERMS in capabilities["items"]["enum"]


def test_a_closed_body_is_required() -> None:
    body = _body("今汐", "zh")
    assert LocalizedTermsResult.from_json(body).matches[0].ja == "今汐"
    extra = dict(body, extra=1)
    with pytest.raises(ValueError):
        LocalizedTermsResult.from_json(extra)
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


# -- the HTTP client -------------------------------------------------------


def test_the_client_sends_the_explicit_language_and_projects_the_reply() -> None:
    def reply(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/terms/localized"
        assert request.url.params["source_lang"] == "ko"
        assert request.url.params["limit"] == str(LOCALIZED_TERM_LIMIT)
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
    assert view.table.horizontalHeaderItem(2).text() == strings.TERMS_COLUMN_JA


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

    assert view.table.item(0, 3).text() == strings.TERMS_MISSING_SURFACE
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
    assert view.table.rowCount() == 0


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


def test_detail_rows_are_labeled_and_copy_stays_pure(qapp) -> None:
    """今州 is valid Chinese AND Japanese: the rows must say which is which."""
    def reply(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_body("今州", "zh", [_match(ja="今州", ko=None)]))

    view, _service = _view(reply)
    _select_mode(view, "zh")
    view.query_edit.setText("今州")
    _run_search(view)
    view.table.selectRow(0)

    assert view.detail_ja.text() == f"{strings.TERMS_COLUMN_JA}：今州"
    assert view.detail_ko.text() == (
        f"{strings.TERMS_COLUMN_KO}：{strings.TERMS_MISSING_SURFACE}"
    )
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
